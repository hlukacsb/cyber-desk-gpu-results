"""claude/compare_runs.py on made-up results: health, scores against a baseline, the baseline pick.

    python3 -m unittest discover -s tests
"""

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "claude"))
import compare_runs  # noqa: E402

LOG = """08:00:00 Cyber-Desk abc1234 on pod, options: none
08:00:01 doctor: python scripts/llm_eval.py --doctor
08:01:01 doctor: exit code 0
08:01:02 gpu-speed: python scripts/gpu_speed.py
08:03:02 gpu-speed: exit code 0
08:03:03 gpu-speed: fast enough: prompts 1290 tokens/s (minimum 900), answers 75 tokens/s
08:03:04 llm-eval: python scripts/llm_eval.py samples/llm-eval
08:23:04 llm-eval: exit code 0
08:23:05 done: /workspace/gpu-check.zip (40K)
"""


def result(recall, false, missed, mock=False):
    doc = {"score": {"gold": 4, "found": 4 - len(missed), "missed": missed, "false": false},
           "error": None}
    totals = {"recall": recall, "usable_recall": recall, "precision": 0.9, "false_positives": len(false),
              "negative_hits": 0, "seconds": 600.0, "calls": 6}
    return {"commit": "abc1234def", "prompts": {"extract-services": "1.0.0"}, "mock": mock, "repeat": 2,
            "documents": ["DOC-01"], "network_attempts": [],
            "models": {"m:1": {"passes": [{"pass": 1, "documents": {"DOC-01": doc}, "totals": totals}],
                               "repeatability": {"passes": 2, "documents": 1, "identical": 1, "differing": []}}}}


def write_zip(path, data, log=LOG):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("gpu-check.log", log)
        z.writestr("llm-eval.json", json.dumps(data))


class Compare(unittest.TestCase):
    def test_worse_recall_and_new_false_positive_are_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            old, new = Path(d) / "gpu-check_old.zip", Path(d) / "gpu-check_new.zip"
            write_zip(old, result(1.0, [], []))
            write_zip(new, result(0.75, ["tcp/8080 http (negative)"], ["tcp/80 http"]))
            text = compare_runs.report(compare_runs.Run(new), compare_runs.Run(old))
        self.assertIn("| Recall | 75 % (**worse**) | 100 % |", text)
        self.assertIn("| False positives | 1 (**worse**) | 0 |", text)
        self.assertIn("now missed: tcp/80 http", text)
        self.assertIn("new false positives: tcp/8080 http (negative)", text)
        self.assertIn("Speed gate: `fast enough", text)
        self.assertIn("doctor 1 min", text)

    def test_baseline_skips_mock_runs_and_other_corpora(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            write_zip(root / "gpu-check_real.zip", result(1.0, [], []))
            write_zip(root / "gpu-check_mock.zip", result(1.0, [], [], mock=True))
            other = result(1.0, [], [])
            other["documents"] = ["DOC-09"]
            write_zip(root / "gpu-check_other.zip", other)
            new = root / "new" / "gpu-check_new.zip"
            new.parent.mkdir()
            write_zip(new, result(0.9, [], []))
            base = compare_runs.pick_baseline(compare_runs.Run(new), root)
        self.assertEqual(base.label, "gpu-check_real.zip")

    def test_a_run_without_scores_says_so(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "gpu-check-logs.zip"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("gpu-check.log", "08:00:00 Cyber-Desk x on pod\n08:00:01 ERROR: cyberdesk doctor failed\n")
            text = compare_runs.report(compare_runs.Run(path), None)
        self.assertIn("No llm-eval.json: nothing was scored.", text)
        self.assertIn("ERROR: cyberdesk doctor failed", text)


if __name__ == "__main__":
    unittest.main()
