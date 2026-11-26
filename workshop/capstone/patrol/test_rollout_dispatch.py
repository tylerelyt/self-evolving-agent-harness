"""Check interrupted trial evidence survives worker restart."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from environment import load_json, write_json

CAPSTONE = Path(__file__).resolve().parents[1]
if str(CAPSTONE) not in sys.path:
    sys.path.insert(0, str(CAPSTONE))

import rollout_dispatch


class RolloutDispatchTests(unittest.TestCase):
    def test_restart_marks_abandoned_trials_and_processes_unstarted_job(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            queue = root / "rollout" / "queue"
            runs = root / "rollout" / "runs"
            queue.mkdir(parents=True)
            runs.mkdir()
            running, missing, completed, queued = (character * 16 for character in "abcd")
            for job in (running, missing, completed, queued):
                write_json(queue / f"{job}.json", {"job_id": job})
            for job in (running, missing, completed):
                (runs / job).mkdir()
            write_json(runs / running / "status.json", {"status": "running", "job_id": running})
            write_json(runs / completed / "status.json", {"status": "complete", "job_id": completed})
            write_json(runs / running / "measurements.json", {"requests": ["preserved"]})

            with patch.object(rollout_dispatch, "run_job") as run_job, patch.object(
                    rollout_dispatch.time, "sleep", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    rollout_dispatch.serve(root)
            run_job.assert_called_once_with(root, queue / f"{queued}.json", runs / queued)
            for job in (running, missing):
                status = load_json(runs / job / "status.json")
                self.assertEqual(status["status"], "interrupted")
                self.assertEqual(status["reason"], "trial_worker_restarted_before_completion")
            self.assertEqual(load_json(runs / completed / "status.json")["status"], "complete")
            self.assertEqual(load_json(runs / running / "measurements.json")["requests"], ["preserved"])


if __name__ == "__main__":
    unittest.main()
