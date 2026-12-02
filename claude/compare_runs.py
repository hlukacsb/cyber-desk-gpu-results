#!/usr/bin/env python3
"""Run health and scores of a Cyber-Desk GPU run, compared with an earlier run, as Markdown.

    python3 -I claude/compare_runs.py NEW [--baseline OLD | --baseline-root DIR] [--out FILE]

NEW and OLD are results zips (gpu-check.zip as scripts/gpu_check.sh packs it, or
gpu-check_<run id>.zip as `gpu_pod.py collect` saves it) or unpacked folders. With
--baseline-root (for example /mnt/project-files/gpu-results), NEW is compared with the newest
other run there that scored a model NEW also scored, on the same documents.

Reads only what gpu_check.sh writes: gpu-check.log (steps, exit codes, the speed gate, warnings)
and llm-eval.json (scripts/llm_eval.py: recall, precision, field rates, failures, repeatability
and the proposals per document). A model's scores are those of its last pass; the passes before
it only show in the repeatability line. Standard library only. The corpus is synthetic, so the
numbers say how the prompt and model read made-up documents, not how they read a real manual.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from pathlib import Path


# --- reading a run -------------------------------------------------------------------------------
class Run:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.files: dict[str, bytes] = {}
        if self.path.is_dir():
            for f in self.path.iterdir():
                if f.is_file():
                    self.files[f.name] = f.read_bytes()
        else:
            with zipfile.ZipFile(self.path) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    parts = info.filename.split("/")
                    # gpu_check.sh zips flat; a hand-made zip of the folder has gpu-check/ first
                    if len(parts) == 1 or (len(parts) == 2 and parts[0] == "gpu-check"):
                        self.files[parts[-1]] = z.read(info)

    def text(self, name: str) -> str:
        return self.files.get(name, b"").decode("utf-8", errors="replace")

    @property
    def eval(self) -> dict:
        try:
            return json.loads(self.files["llm-eval.json"])
        except (KeyError, ValueError):
            return {}

    def models(self) -> list[str]:
        return list((self.eval.get("models") or {}).keys())

    def last_pass(self, model: str) -> dict:
        passes = ((self.eval.get("models") or {}).get(model) or {}).get("passes") or []
        return passes[-1] if passes else {}

    @property
    def label(self) -> str:
        return self.path.name


# --- health --------------------------------------------------------------------------------------
STEP_END = re.compile(r"^(\d\d):(\d\d):(\d\d) ([\w.-]+): exit code (\d+)$")
STEP_START = re.compile(r"^(\d\d):(\d\d):(\d\d) ([\w.-]+): (.+)$")


def seconds(h: str, m: str, s: str) -> int:
    return int(h) * 3600 + int(m) * 60 + int(s)


def steps(log: str) -> list[dict]:
    """Each step of gpu-check.log: name, exit code, seconds (midnight wraps handled)."""
    starts: dict[str, int] = {}
    out = []
    day = 0
    last = None
    for line in log.splitlines():
        m = STEP_START.match(line)
        if not m:
            continue
        t = seconds(*m.groups()[:3])
        if last is not None and t < last:
            day += 86400
        last = t
        t += day
        end = STEP_END.match(line)
        if end:
            name = end.group(4)
            out.append({"step": name, "exit": int(end.group(5)), "seconds": t - starts.get(name, t)})
        elif m.group(4) not in starts:
            starts[m.group(4)] = t
    return out


def duration(log: str) -> int | None:
    times = [seconds(*m.groups()[:3]) for m in map(STEP_START.match, log.splitlines()) if m]
    if not times:
        return None
    total, day = 0, 0
    for a, b in zip(times, times[1:]):
        if b < a:
            day += 86400
    total = times[-1] + day - times[0]
    return total


def health(run: Run) -> list[str]:
    log = run.text("gpu-check.log")
    lines = []
    head = log.splitlines()[0] if log else "(no gpu-check.log)"
    lines.append(f"- Start: `{head}`")
    total = duration(log)
    if total is not None:
        lines.append(f"- Duration in the log: {total // 3600} h {total % 3600 // 60} min")
    failed = [s for s in steps(log) if s["exit"]]
    lines.append("- Steps: " + ", ".join(f"{s['step']} {s['seconds'] // 60} min" for s in steps(log))
                 if steps(log) else "- Steps: none recorded")
    if failed:
        lines.append("- **Failed steps:** " + ", ".join(f"{s['step']} (exit {s['exit']})" for s in failed))
    for line in log.splitlines():
        if "gpu-speed:" in line and ("tokens/s" in line or "not measured" in line):
            lines.append(f"- Speed gate: `{line.split('gpu-speed: ', 1)[1]}`")
        if "WARNING" in line or "ERROR" in line:
            lines.append(f"- `{line}`")
    data = run.eval
    if data:
        attempts = data.get("network_attempts") or []
        lines.append(f"- Network attempts outside the pod during scoring: {len(attempts)}"
                     + (f" ({', '.join(attempts)})" if attempts else ""))
        prompts = ", ".join(f"{k} {v}" for k, v in (data.get("prompts") or {}).items())
        lines.append(f"- Cyber-Desk {str(data.get('commit', ''))[:10] or '?'}, prompts: {prompts or '?'}, "
                     f"{len(data.get('documents') or [])} documents, {data.get('repeat')} pass(es)"
                     + (", **mock answers**" if data.get("mock") else ""))
    else:
        lines.append("- **No llm-eval.json: nothing was scored.**")
    return lines


# --- scores --------------------------------------------------------------------------------------
RATES = [
    ("recall", "Recall", True), ("usable_recall", "Recall, usable (quote found)", True),
    ("precision", "Precision", True), ("transport_rate", "Transport right", True),
    ("protocol_rate", "Protocol right", True), ("interface_rate", "Interface right", True),
    ("status_rate", "Rules' status as expected", True),
]
COUNTS = [
    # (key, label, higher is better: True, False, or None for no judgement)
    ("false_positives", "False positives", False), ("negative_hits", "of them negatives", False),
    ("duplicates", "Duplicates", False), ("unquoted", "Quotes not in the text", False),
    ("schema_failures", "Answers outside the schema", False),
    ("runtime_failures", "Runtime failures", False), ("think_blocks", "Thinking blocks", None),
    ("calls", "Calls", None), ("seconds", "Seconds in model calls", None),
]


def pct(v) -> str:
    return "-" if v is None else f"{v * 100:.0f} %"


def arrow(new, old, higher_better) -> str:
    if new is None or old is None or new == old or higher_better is None:
        return ""
    better = (new > old) == higher_better
    return " (better)" if better else " (**worse**)"


def score_table(new: dict, old: dict | None, old_label: str) -> list[str]:
    head = "| Measure | This run |" + (f" {old_label} |" if old is not None else "")
    rule = "|---|---|" + ("---|" if old is not None else "")
    lines = [head, rule]
    for key, label, higher in RATES:
        v = new.get(key)
        row = f"| {label} | {pct(v)}"
        if old is not None:
            row += f"{arrow(v, old.get(key), higher)} | {pct(old.get(key))}"
        lines.append(row + " |")
    for key, label, higher in COUNTS:
        v = new.get(key)
        row = f"| {label} | {v if v is not None else '-'}"
        if old is not None:
            row += f"{arrow(v, old.get(key), higher)} | {old.get(key, '-')}"
        lines.append(row + " |")
    return lines


def doc_changes(new_pass: dict, old_pass: dict | None) -> list[str]:
    lines = ["| Document | Found | Missed | False positives | Error | Change against the baseline |",
             "|---|---|---|---|---|---|"]
    for doc_id, d in (new_pass.get("documents") or {}).items():
        s = d.get("score") or {}
        error = (d.get("error") or {}).get("kind") or "-"
        change = "-"
        if old_pass is not None and doc_id in (old_pass.get("documents") or {}):
            o = old_pass["documents"][doc_id].get("score") or {}
            newly_missed = sorted(set(s.get("missed", [])) - set(o.get("missed", [])))
            newly_found = sorted(set(o.get("missed", [])) - set(s.get("missed", [])))
            new_false = sorted(set(s.get("false", [])) - set(o.get("false", [])))
            gone_false = sorted(set(o.get("false", [])) - set(s.get("false", [])))
            parts = []
            if newly_missed:
                parts.append("now missed: " + ", ".join(newly_missed))
            if newly_found:
                parts.append("now found: " + ", ".join(newly_found))
            if new_false:
                parts.append("new false positives: " + ", ".join(new_false))
            if gone_false:
                parts.append("false positives gone: " + ", ".join(gone_false))
            change = "; ".join(parts) or "same"
        lines.append(f"| {doc_id} | {s.get('found', 0)}/{s.get('gold', 0)} | {', '.join(s.get('missed', [])) or '-'} "
                     f"| {', '.join(s.get('false', [])) or '-'} | {error} | {change} |")
    return lines


# --- baseline ------------------------------------------------------------------------------------
def candidates(root: Path, new: Path) -> list[Path]:
    found = [p for p in root.rglob("*.zip") if p.name.startswith("gpu-check") and "logs" not in p.name]
    found = [p for p in found if p.resolve() != new.resolve()]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def pick_baseline(new: Run, root: Path) -> Run | None:
    for path in candidates(root, new.path):
        try:
            old = Run(path)
        except (zipfile.BadZipFile, OSError):
            continue
        if old.eval.get("mock"):
            continue
        if set(old.models()) & set(new.models()) and old.eval.get("documents") == new.eval.get("documents"):
            return old
    return None


# --- report --------------------------------------------------------------------------------------
def report(new: Run, old: Run | None) -> str:
    lines = [f"# Cyber-Desk GPU run: {new.label}", ""]
    lines += ["## Run health", ""] + health(new) + [""]
    if old is not None:
        lines += [f"Baseline: {old.label} (Cyber-Desk {str(old.eval.get('commit', ''))[:10] or '?'}, "
                  f"prompts {', '.join(f'{k} {v}' for k, v in (old.eval.get('prompts') or {}).items()) or '?'})", ""]
    else:
        lines += ["No baseline: no earlier run scored the same model on the same documents.", ""]
    for model in new.models():
        last = new.last_pass(model)
        base = old.last_pass(model) if old is not None and model in old.models() else None
        lines += [f"## {model}", ""]
        rep = (new.eval["models"][model] or {}).get("repeatability")
        if rep:
            lines += [f"Repeatability: {rep['identical']} of {rep['documents']} documents identical over "
                      f"{rep['passes']} passes" + (f"; differing: {', '.join(rep['differing'])}" if rep["differing"] else "") + ".", ""]
        lines += score_table(last.get("totals") or {}, (base or {}).get("totals") if base else None,
                             old.label if old is not None else "") + [""]
        lines += doc_changes(last, base) + [""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("new")
    ap.add_argument("--baseline")
    ap.add_argument("--baseline-root")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    new = Run(a.new)
    old = None
    if a.baseline:
        old = Run(a.baseline)
    elif a.baseline_root:
        old = pick_baseline(new, Path(a.baseline_root))
    text = report(new, old)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
