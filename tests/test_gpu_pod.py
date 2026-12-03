"""claude/gpu_pod.py without RunPod or GitHub: options, hours, caps and the verdict of `status`.

    python3 -m unittest discover -s tests
"""

import datetime as dt
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "claude"))
import gpu_pod  # noqa: E402


def iso(minutes_ago: float) -> str:
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Options(unittest.TestCase):
    def test_known_options_pass(self):
        self.assertEqual(gpu_pod.parse_options("--repeat=3 --models=qwen3.6:27b,gemma3:12b --docs=DOC-01"),
                         ["--repeat=3", "--models=qwen3.6:27b,gemma3:12b", "--docs=DOC-01"])
        self.assertEqual(gpu_pod.parse_options("--mock --slow-ok"), ["--mock", "--slow-ok"])

    def test_unknown_or_unsafe_options_fail(self):
        for bad in ("--bogus", "--models=a;rm", "--pack", "$(id)", "--docs=a b", "--repeat=0",
                    "--repeat=9", "--repeat=x", "--models=*", "--held-out"):
            with self.assertRaises(gpu_pod.Fail, msg=bad):
                gpu_pod.parse_options(bad)

    def test_hours(self):
        self.assertEqual(gpu_pod.expected_hours([]), 0.7)
        self.assertEqual(gpu_pod.expected_hours(["--repeat=1"]), 0.6)
        self.assertEqual(gpu_pod.expected_hours(["--models=a,b"]), 1.1)
        self.assertEqual(gpu_pod.expected_hours(["--mock"]), 0.2)

    def test_cap_is_one_and_a_half_times_at_least_an_hour(self):
        self.assertEqual(gpu_pod.cap_hours(0.7), 1.0)
        self.assertEqual(gpu_pod.cap_hours(1.1), 1.7)
        self.assertEqual(gpu_pod.cap_hours(0.2), 1.0)


class Status(unittest.TestCase):
    def setUp(self):
        self.pod = {"status": "RUNNING"}
        self.status = {}
        gpu_pod.runpod = lambda method, path, body=None: self.pod
        gpu_pod.asset_bytes = lambda asset: json.dumps(self.status).encode()

    def verdict(self, assets=(), created=60, cap_in=300, state="started"):
        record = {"run_id": "r", "pod_id": "p1", "created": iso(created), "cap_end": iso(-cap_in),
                  "state": state, "cost_per_hr": 0.72}
        rel = {"id": 1, "body": gpu_pod.body_of(record),
               "assets": [{"name": n, "id": i, "size": 1} for i, n in enumerate(assets)]}
        return gpu_pod.run_status(rel)["verdict"]

    def test_running(self):
        self.status = {"state": "running", "phase": "running", "updated": iso(10)}
        self.assertEqual(self.verdict(["status.json"]), "running")

    def test_finished(self):
        self.status = {"state": "done", "phase": "uploaded", "updated": iso(1)}
        self.pod = None
        self.assertEqual(self.verdict(["status.json", "gpu-check.zip", "runner.log"]), "finished")

    def test_slow_pod_ends_early(self):
        self.status = {"state": "slow", "phase": "uploaded", "updated": iso(1)}
        self.pod = None
        self.assertEqual(self.verdict(["status.json", "gpu-check-logs.zip"]), "ended-early")

    def test_stalled(self):
        self.status = {"state": "running", "phase": "running", "updated": iso(120)}
        self.assertEqual(self.verdict(["status.json"], created=300), "stalled")

    def test_overdue(self):
        self.status = {"state": "running", "phase": "running", "updated": iso(5)}
        self.assertEqual(self.verdict(["status.json"], created=600, cap_in=-45), "overdue")

    def test_never_reported(self):
        self.assertEqual(self.verdict([], created=120), "no-status")

    def test_pod_gone_without_results(self):
        self.pod = None
        self.status = {"state": "running", "phase": "running", "updated": iso(5)}
        self.assertEqual(self.verdict(["status.json"]), "pod-gone-no-results")

    def test_upload_failed_pod_stopped(self):
        self.pod = {"status": "EXITED"}
        self.status = {"state": "upload-failed", "phase": "stopped", "updated": iso(5)}
        self.assertEqual(self.verdict(["status.json"]), "upload-failed")

    def test_without_runpod_key_the_release_decides(self):
        def refuse(method, path, body=None):
            raise gpu_pod.RunPodError(401, "no key")
        gpu_pod.runpod = refuse
        self.status = {"state": "running", "phase": "running", "updated": iso(10)}
        self.assertEqual(self.verdict(["status.json"]), "running")
        self.status = {"state": "done", "phase": "uploaded", "updated": iso(1)}
        self.assertEqual(self.verdict(["status.json", "gpu-check.zip"]), "finished")

    def test_a_run_without_release_yet(self):
        record = {"run_id": "r", "pod_id": "p1", "created": iso(20), "cap_end": iso(-300), "state": "started"}
        rel = {"id": None, "body": "", "assets": [], "record": record}
        self.assertEqual(gpu_pod.run_status(rel)["verdict"], "running")
        record["created"] = iso(120)
        self.assertEqual(gpu_pod.run_status(rel)["verdict"], "no-status")

    def test_finished_hours_stop_at_the_last_status(self):
        self.status = {"state": "done", "phase": "uploaded", "updated": iso(40)}
        self.pod = None
        record = {"run_id": "r", "pod_id": "p1", "created": iso(60), "cap_end": iso(-300),
                  "state": "started", "cost_per_hr": 0.72}
        rel = {"id": 1, "body": gpu_pod.body_of(record),
               "assets": [{"name": n, "id": i, "size": 1} for i, n in enumerate(["status.json", "gpu-check.zip"])]}
        out = gpu_pod.run_status(rel)
        self.assertEqual((out["verdict"], out["hours_so_far"]), ("finished", 0.33))

    def test_pod_stopped_by_runpod(self):
        self.pod = {"status": "EXITED"}
        self.status = {"state": "running", "phase": "running", "updated": iso(5)}
        self.assertEqual(self.verdict(["status.json"]), "pod-stopped")


class Records(unittest.TestCase):
    def test_local_record_lies_over_the_release(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            gpu_pod.RECORDS = Path(d)
            gpu_pod.save_record({"run_id": "a", "created": iso(30), "state": "collected"})
            gpu_pod.save_record({"run_id": "b", "created": iso(10), "state": "started", "pod_id": "p"})
            rel = {"id": 5, "assets": [], "body": gpu_pod.body_of({"run_id": "a", "state": "started", "pod_id": "q"})}
            gpu_pod.releases = lambda: [rel]
            runs = gpu_pod.all_runs()
            self.assertEqual([(r["id"], r["record"]["run_id"], r["record"]["state"]) for r in runs],
                             [(5, "a", "collected"), (None, "b", "started")])
            self.assertEqual(runs[0]["record"]["pod_id"], "q")
            self.assertEqual(gpu_pod.find_run(None)["record"]["run_id"], "b")


if __name__ == "__main__":
    unittest.main()
