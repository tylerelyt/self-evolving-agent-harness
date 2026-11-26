"""Request one local recovery, confirm it separately, and consume approval once."""

import argparse
from contextlib import closing, contextmanager
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


TTL_SECONDS = 120
MAX_CODE_ATTEMPTS = 5
REQUEST_FIELDS = ("source", "incident_id", "operation", "scope", "environment_id")
SCOPE_FIELDS = (*REQUEST_FIELDS, "action", "service", "session_id", "report_item_id",
                "report_sha256", "page_sha256", "skill_sha256", "fault_generation")


def binding(request):
    return {"tenant": "local-workbench", **{field: request[field] for field in SCOPE_FIELDS}}


def digest(challenge, value):
    return hashlib.sha256(f"{challenge}:{value}".encode()).hexdigest()


def terminal_delivery(challenge, scope, code, expiry):
    print(json.dumps({"challenge": challenge, "scope": scope, "code": code,
                      "expires_at": expiry}, ensure_ascii=False), file=sys.stderr, flush=True)


class RecoveryAuthorization:
    def __init__(self, root, *, deliver=terminal_delivery, clock=time.time):
        self.path = Path(root) / "recovery" / "cli-approval.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with self.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS approvals (
                challenge TEXT PRIMARY KEY, binding TEXT NOT NULL, continuation TEXT NOT NULL,
                code TEXT NOT NULL, expiry REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                granted_at REAL, consumed_at REAL
            )''')
        self.deliver = deliver
        self.clock = clock

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def issue(self, scope):
        challenge = secrets.token_urlsafe(16)
        continuation = secrets.token_urlsafe(32)
        code = secrets.token_hex(6)
        expiry = self.clock() + TTL_SECONDS
        with self.transaction() as db:
            db.execute('''INSERT INTO approvals(challenge, binding, continuation, code, expiry)
                          VALUES (?, ?, ?, ?, ?)''',
                       (challenge, json.dumps(scope, sort_keys=True), digest(challenge, continuation),
                        digest(challenge, code), expiry))
        self.deliver(challenge, scope, code, expiry)
        return {"challenge": challenge, "continuation": continuation, "binding": scope,
                "expires_at": expiry, "status": "awaiting_approval"}

    @staticmethod
    def available(db, challenge, now):
        row = db.execute("SELECT * FROM approvals WHERE challenge=?", (challenge,)).fetchone()
        if row is None:
            raise ValueError("找不到这笔恢复授权。")
        if row["consumed_at"] is not None:
            raise ValueError("这笔恢复授权已消费，不能重复执行。")
        if now >= row["expiry"]:
            raise ValueError("这笔恢复授权已过期。")
        return row

    def confirm(self, challenge, code):
        if not isinstance(code, str) or len(code) != 12:
            raise ValueError("输入工作台启动终端显示的验证码。")
        with self.transaction() as db:
            now = self.clock()
            row = self.available(db, challenge, now)
            if row["granted_at"] is not None:
                raise ValueError("这笔恢复授权已批准。")
            if row["attempts"] >= MAX_CODE_ATTEMPTS:
                raise ValueError("验证码尝试次数已用完，请重新申请。")
            match = hmac.compare_digest(row["code"], digest(challenge, code))
            if match:
                db.execute("UPDATE approvals SET granted_at=? WHERE challenge=?", (now, challenge))
            else:
                db.execute("UPDATE approvals SET attempts=attempts+1 WHERE challenge=?", (challenge,))
        if not match:
            raise ValueError("验证码不匹配。")
        return {"challenge": challenge, "binding": json.loads(row["binding"]), "status": "approved",
                "approval_channel": "local_operator_terminal", "identity_verified": False}

    def consume(self, challenge, continuation, scope):
        if not isinstance(continuation, str) or len(continuation) > 128:
            raise ValueError("恢复授权凭条无效。")
        with self.transaction() as db:
            now = self.clock()
            row = self.available(db, challenge, now)
            if (not hmac.compare_digest(row["continuation"], digest(challenge, continuation))
                    or json.loads(row["binding"]) != scope):
                raise ValueError("授权与事故、环境、操作或证据不匹配。")
            if row["granted_at"] is None:
                raise ValueError("这笔恢复操作尚未获得人工批准。")
            db.execute("UPDATE approvals SET consumed_at=? WHERE challenge=?", (now, challenge))


def check_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None
            or parsed.netloc != f"127.0.0.1:{parsed.port}" or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise ValueError("请使用本机工作台地址 http://127.0.0.1:PORT。")
    return f"http://{parsed.netloc}"


def dispatch(workbench, body, request_context):
    if not workbench.require_cli_approval:
        raise ValueError("工作台未启用 CLI 逐笔授权。")
    if request_context is not None:
        url = check_url("http://" + (request_context.get("host") or ""))
        origin = request_context.get("origin")
        if origin and origin != url:
            raise ValueError("逐笔授权必须来自同一个本机工作台。")
    authorization = getattr(workbench, "recovery_cli", None)
    if authorization is None:
        authorization = workbench.recovery_cli = RecoveryAuthorization(workbench.root)
    action = body["action"]
    if action == "recovery_cli_request":
        request = workbench.request_recovery({"source": body["source"], "incident_id": body["incident_id"]})
        if request["execution"]:
            raise ValueError("这笔事故已有恢复执行回执。")
        return authorization.issue(binding(request))
    if action == "recovery_cli_confirm":
        return authorization.confirm(body["challenge"], body["code"])
    if action == "recovery_cli_execute":
        request = workbench.recovery_snapshot(body["incident_id"])
        if request is None or any(body.get(field) != request[field] for field in REQUEST_FIELDS):
            raise ValueError("没有与这张凭条匹配的恢复请求。")
        authorization.consume(body["challenge"], body["continuation"], binding(request))
        if request["execution"]:
            raise ValueError("这笔事故已有恢复执行回执。")
        result = workbench.approve_recovery({"confirmed": True, **{field: request[field] for field in REQUEST_FIELDS}},
                                           {"transport": "local_cli_approval", "challenge": body["challenge"]})
        return {"challenge": body["challenge"], "status": result["status"], "approval": result["approval"],
                "execution": result["execution"]}
    raise ValueError("不支持的逐笔授权操作。")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def call(url, action, **fields):
    request = Request(check_url(url) + "/api/actions", data=json.dumps({"action": action, **fields}).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with build_opener(ProxyHandler({}), NoRedirects()).open(request, timeout=15) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.headers.get_content_type() == "application/json":
            raise ValueError(json.load(exc).get("error", f"HTTP {exc.code}")) from None
        raise ValueError(f"HTTP {exc.code}") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="On-call workbench loopback HTTP origin")
    commands = parser.add_subparsers(dest="command", required=True)
    issue = commands.add_parser("request", help="Request to recover one reported incident")
    issue.add_argument("--source", required=True, help="The incident's run/instance")
    issue.add_argument("--incident", required=True)
    issue.add_argument("--ticket", required=True, type=Path, help="New private file for the requester")
    confirm = commands.add_parser("confirm", help="Confirm with the code shown in the operator's terminal")
    confirm.add_argument("--challenge", required=True)
    execute = commands.add_parser("execute", help="Apply the recovery once")
    execute.add_argument("--ticket", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "request":
            if args.ticket.exists():
                raise ValueError("请为恢复凭条使用一个新文件。")
            response = call(args.url, "recovery_cli_request", source=args.source, incident_id=args.incident)
            token = response.pop("continuation")
            descriptor = os.open(args.ticket, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w") as ticket:
                json.dump({**response, "continuation": token, "origin": check_url(args.url)}, ticket)
        elif args.command == "confirm":
            code = getpass.getpass("工作台启动终端的验证码: ").strip()
            response = call(args.url, "recovery_cli_confirm", challenge=args.challenge, code=code)
        else:
            ticket = json.loads(args.ticket.read_bytes())
            if ticket["origin"] != check_url(args.url):
                raise ValueError("凭条绑定了另一个工作台地址。")
            response = call(args.url, "recovery_cli_execute", challenge=ticket["challenge"],
                            continuation=ticket["continuation"],
                            **{field: ticket["binding"][field] for field in REQUEST_FIELDS})
    except (EOFError, OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(response, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
