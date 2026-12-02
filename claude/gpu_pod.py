#!/usr/bin/env python3
"""Claude's side of an automated Cyber-Desk GPU run (see README.md): start a RunPod pod, watch it,
collect its results, delete it.

    python3 claude/gpu_pod.py plan  [--options="--repeat=3"]           hours, cap and cost; no calls
    python3 claude/gpu_pod.py start --branch B [--commit SHA] [--options "..."] [--gpu ID ...]
    python3 claude/gpu_pod.py status [RUN_ID]                          the newest run by default
    python3 claude/gpu_pod.py collect RUN_ID --dest DIR                results into DIR, pod + draft gone
    python3 claude/gpu_pod.py stop RUN_ID | --pod POD_ID               delete the pod now
    python3 claude/gpu_pod.py pods                                     every Cyber-Desk pod and its cost
    python3 claude/gpu_pod.py runs                                     every run, from both places
    python3 claude/gpu_pod.py check                                    the key, the secrets, the repos

A run lives in two places. `start` writes its record (JSON) to the records folder (RECORDS:
/mnt/project-files/gpu-runs/records in a Claude project, else ~/.cyberdesk-gpu-runs, or
CD_RECORDS_DIR). The pod opens a draft release for the run in the results repository, with the
same record in its body, and uploads status.json there while it runs and the results zip at the
end: any session or machine can pick a run up from the release. The pod, not this script, makes
the release because Claude's cloud sessions may read releases but not create, edit or delete
them; a release `collect` could not delete is deleted by the next pod (CD_PRUNE_RELEASES).

RunPod: the REST API v2, https://api.runpod.io/v2 (v1 at rest.runpod.io was retired in November
2026). In a Claude cloud session the API key is a network secret that the proxy adds to each
request, so this script never holds it; elsewhere (the owner's PC) it reads RUNPOD_API_KEY. GitHub: the `gh` CLI. Standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

CODE_REPO = "hlukacsb/Cyber-Desk"
RESULTS_REPO = "hlukacsb/cyber-desk-gpu-results"
RUNPOD = "https://api.runpod.io/v2"
POD_PREFIX = "cyberdesk-"
# The card the speed gate (scripts/gpu_speed.py in Cyber-Desk, taken over from DVET) is
# calibrated on, then the same chip as a server card ($0.72/h Secure Cloud each, GET
# /v2/catalog/gpus, 2026-12-01). Cyber-Desk uses DVET's chat model (qwen3.6:27b), so DVET's card
# and its gate fit. `start` tries them in order: RunPod places one GPU type per call and does not
# look for capacity itself.
GPU_TYPES = ["NVIDIA RTX PRO 4500 Blackwell", "NVIDIA RTX PRO 4500 Blackwell Server Edition"]
# The image DVET's runs use (CUDA 13.2, Ubuntu 24.04): known to work with Ollama there.
IMAGE = "runpod/pytorch:2.2.0-cu1320-torch280-ubuntu2404"
ACTIVE = ("PROVISIONING", "STARTING", "RUNNING")
CONTAINER_DISK_GB = 60  # Ollama's models (about 17 GB each), the Python environment
VOLUME_GB = 30  # /workspace: the checkout, gpu-check/ and the zip; survives a stop
RUNNER_REF = "main"  # the branch of this repository the pod runs pod/run.sh from
RECORDS = Path(os.environ.get("CD_RECORDS_DIR") or (
    "/mnt/project-files/gpu-runs/records" if Path("/mnt/project-files").is_dir()
    else Path.home() / ".cyberdesk-gpu-runs"))
STATUS_MINUTES = 30
STALL_MINUTES = 90  # no status update for this long while the pod runs: stalled
CAP_FACTOR = 1.5

# gpu_check.sh's options and the hours they take. Estimates until the first runs measure them
# (correct them after the smoke test): setup is apt, Ollama, the default model's pull (about
# 17 GB), the Python environment, the doctor and the speed gate; a pass is the synthetic corpus
# once through the model; another model adds its pull.
SETUP_HOURS = 0.4
PASS_HOURS = 0.15
MODEL_PULL_HOURS = 0.1
MOCK_HOURS = 0.2
DEFAULT_REPEAT = 2  # gpu_check.sh's default: every document twice, to see that answers repeat
KNOWN_OPTIONS = {"--mock", "--slow-ok"}
VALUE_OPTIONS = ("--repeat=", "--models=", "--docs=")

# The pod's start command. It clones this repository with the results token and runs
# pod/run.sh. It never ends on its own: RunPod would restart the container and the run with it.
BOOTSTRAP = r"""
set -u
mkdir -p /workspace
L=/workspace/bootstrap.log
if [ -x /start.sh ]; then (nohup /start.sh > /workspace/start.log 2>&1 &); fi
{
  export DEBIAN_FRONTEND=noninteractive
  # zstd: Ollama's installer unpacks .tar.zst; flock (util-linux): gpu_check.sh's lock
  apt-get update -qq && apt-get install -y -qq git curl zip zstd python3 ca-certificates util-linux
  rm -rf /opt/cyberdesk-runner
  git clone -q --depth 1 --branch "${CD_RUNNER_REF:-main}" \
    "https://x-access-token:${GH_RESULTS_TOKEN:-}@github.com/${CD_RESULTS_REPO}.git" /opt/cyberdesk-runner
} >> "$L" 2>&1
if [ -f /opt/cyberdesk-runner/pod/run.sh ]; then
  bash /opt/cyberdesk-runner/pod/run.sh
else
  echo "bootstrap: could not get the runner; deleting the pod" >> "$L"
  curl -sS -X DELETE -H "Authorization: Bearer ${RUNPOD_API_KEY:-}" \
    "https://api.runpod.io/v2/pods/${RUNPOD_POD_ID:-}" >> "$L" 2>&1
fi
sleep infinity
"""


class Fail(Exception):
    """An error to report to the person, without a traceback."""


class RunPodError(Fail):
    def __init__(self, code: int, text: str):
        super().__init__(text)
        self.code = code


# --- plan ----------------------------------------------------------------------------------------
def parse_options(text: str) -> list[str]:
    opts = shlex.split(text or "")
    for o in opts:
        if o in KNOWN_OPTIONS:
            continue
        if o.startswith(VALUE_OPTIONS) and re.fullmatch(r"--[a-z-]+=[A-Za-z0-9_.:,-]+", o):
            continue
        raise Fail(f"unknown gpu_check.sh option {o!r}")
    if "--pack" in opts:
        raise Fail("--pack is for a stopped run, not a new one")
    repeat = option_value(opts, "--repeat")
    if repeat is not None and not (repeat.isdigit() and 1 <= int(repeat) <= 5):
        raise Fail(f"--repeat takes 1 to 5, not {repeat!r}")
    return opts


def option_value(opts: list[str], name: str) -> str | None:
    for o in opts:
        if o.startswith(name + "="):
            return o.split("=", 1)[1]
    return None


def expected_hours(opts: list[str]) -> float:
    """The hours gpu_check.sh takes with these options on a sound pod, setup included."""
    if "--mock" in opts:
        return MOCK_HOURS
    repeat = int(option_value(opts, "--repeat") or DEFAULT_REPEAT)
    models = [m for m in (option_value(opts, "--models") or "").split(",") if m] or ["default"]
    hours = SETUP_HOURS + (len(models) - 1) * MODEL_PULL_HOURS + len(models) * repeat * PASS_HOURS
    return round(hours, 1)


def cap_hours(expected: float) -> float:
    return max(1.0, round(expected * CAP_FACTOR, 1))


def plan(opts: list[str], cost_per_hr: float | None = None) -> dict:
    exp = expected_hours(opts)
    cap = cap_hours(exp)
    out = {"options": " ".join(opts), "expected_hours": exp, "cap_hours": cap}
    if cost_per_hr:
        out["cost_per_hr"] = cost_per_hr
        out["expected_cost_usd"] = round(exp * cost_per_hr, 2)
        out["cap_cost_usd"] = round(cap * cost_per_hr, 2)
    return out


# --- RunPod --------------------------------------------------------------------------------------
def runpod(method: str, path: str, body: dict | None = None):
    headers = {"Accept": "application/json"}
    key = os.environ.get("RUNPOD_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(RUNPOD + path, data=data, headers=headers, method=method)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:600]
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
            if e.code == 404 and method in ("GET", "DELETE"):
                return None
            if e.code == 401:
                raise RunPodError(401, "RunPod refused the key (401): is the network secret for api.runpod.io set (or RUNPOD_API_KEY)?")
            raise RunPodError(e.code, f"RunPod {method} {path}: HTTP {e.code}: {text}")
        except urllib.error.URLError as e:
            if attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
            raise Fail(f"RunPod not reachable ({e.reason}): is api.runpod.io allowed?")
    raise AssertionError("unreachable")


def project_pods() -> list[dict]:
    pods, cursor = [], None
    for _ in range(20):
        page = runpod("GET", "/pods" + (f"?cursor={urllib.parse.quote(cursor)}" if cursor else "")) or {}
        pods += page.get("pods") or []
        cursor = (page.get("pagination") or {}).get("nextCursor")
        if not cursor:
            break
    return [p for p in pods if str(p.get("name", "")).startswith(POD_PREFIX)]


def pod_status(p: dict | None) -> str:
    return "GONE" if p is None else str(p.get("status") or "UNKNOWN")


def pod_line(p: dict) -> dict:
    return {
        "id": p.get("id"),
        "name": p.get("name"),
        "status": pod_status(p),
        "cost_per_hr": p.get("cost"),
        "started": p.get("startedAt"),
        "data_center": p.get("dataCenterId"),
        "gpu": (p.get("gpu") or {}).get("id"),
    }


def delete_pod(pod_id: str) -> bool:
    runpod("DELETE", f"/pods/{pod_id}")
    for _ in range(6):
        if pod_status(runpod("GET", f"/pods/{pod_id}")) in ("GONE", "TERMINATED"):
            return True
        time.sleep(5)
    return False


# --- GitHub (the results repository) -------------------------------------------------------------
def gh(*args: str, data: dict | None = None, raw: bool = False):
    cmd = ["gh", "api", *args]
    inp = None
    if data is not None:
        cmd += ["--input", "-"]
        inp = json.dumps(data)
    r = subprocess.run(cmd, input=inp.encode() if inp else None, capture_output=True)
    if r.returncode:
        raise Fail(f"gh api {' '.join(args)}: {r.stderr.decode(errors='replace').strip()[:400]}")
    if raw:
        return r.stdout
    out = r.stdout.decode()
    return json.loads(out) if out.strip() else None


def releases() -> list[dict]:
    rels = []
    for page in range(1, 6):
        batch = gh(f"repos/{RESULTS_REPO}/releases?per_page=100&page={page}") or []
        rels += batch
        if len(batch) < 100:
            break
    # GitHub shows a draft's tag as "untagged-..." until it is published, so a run is known by
    # the record in its body, not by its tag.
    return [r for r in rels if record_of(r).get("run_id")]


def record_of(rel: dict) -> dict:
    body = rel.get("body") or ""
    try:
        return json.loads(body[body.index("{"): body.rindex("}") + 1])
    except ValueError:
        return {}


def body_of(record: dict) -> str:
    return (
        "Automated Cyber-Desk GPU run: the record below is read and written by claude/gpu_pod.py; "
        "the pod uploads status.json and the results here.\n\n```json\n"
        + json.dumps(record, indent=1)
        + "\n```\n"
    )


def save_record(record: dict) -> None:
    RECORDS.mkdir(parents=True, exist_ok=True)
    (RECORDS / f"{record['run_id']}.json").write_text(json.dumps(record, indent=1) + "\n")


def local_records() -> dict[str, dict]:
    out = {}
    for f in sorted(RECORDS.glob("*.json")) if RECORDS.is_dir() else []:
        try:
            r = json.loads(f.read_text())
            out[r["run_id"]] = r
        except (ValueError, KeyError):
            continue
    return out


def all_runs() -> list[dict]:
    """Every run as a release-shaped dict: the release when the pod opened one, else an empty
    stand-in, with the local record (Claude's view: state, cost) laid over the pod's."""
    local = local_records()
    runs = {}
    for rel in releases():
        rid = record_of(rel)["run_id"]
        runs[rid] = dict(rel, record={**record_of(rel), **local.pop(rid, {})})
    for rid, rec in local.items():
        runs[rid] = {"id": None, "body": "", "assets": [], "created_at": rec.get("created"), "record": rec}
    return sorted(runs.values(), key=lambda r: r["record"].get("created") or "")


def find_run(run_id: str | None) -> dict:
    runs = all_runs()
    if not runs:
        raise Fail(f"no runs: no draft releases in {RESULTS_REPO}, no records in {RECORDS}")
    if run_id:
        for r in runs:
            if r["record"].get("run_id") == run_id:
                return r
        raise Fail(f"no run {run_id}")
    return runs[-1]


def asset_bytes(asset: dict) -> bytes:
    return gh(
        "-H", "Accept: application/octet-stream",
        f"repos/{RESULTS_REPO}/releases/assets/{asset['id']}", raw=True,
    )


# --- commands ------------------------------------------------------------------------------------
def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def cmd_plan(a) -> dict:
    return plan(parse_options(a.options), a.cost_per_hr)


def cmd_start(a) -> dict:
    opts = parse_options(a.options)
    p = plan(opts)
    if a.cap_hours:
        p["cap_hours"] = a.cap_hours
    commit = a.commit or gh(f"repos/{CODE_REPO}/commits/{a.branch}")["sha"]
    if a.commit:
        commit = gh(f"repos/{CODE_REPO}/commits/{a.commit}")["sha"]  # it exists, in full
    started = now()
    run_id = f"{started:%Y%m%d-%H%M}-{commit[:7]}"
    record = {
        "run_id": run_id, "branch": a.branch, "commit": commit, "options": p["options"],
        "expected_hours": p["expected_hours"], "cap_hours": p["cap_hours"],
        "created": iso(started),
        "expected_end": iso(started + dt.timedelta(hours=p["expected_hours"])),
        "cap_end": iso(started + dt.timedelta(hours=p["cap_hours"])),
        "gpu_types": a.gpu or GPU_TYPES, "image": a.image, "attempt": a.attempt,
        "approved_by": a.approved_by, "pod_id": None, "state": "starting",
    }
    env = {
        "CD_RUN_ID": run_id, "CD_BRANCH": a.branch, "CD_COMMIT": commit,
        "CD_OPTIONS": p["options"], "CD_CAP_HOURS": str(p["cap_hours"]),
        "CD_STATUS_MINUTES": str(STATUS_MINUTES), "CD_RESULTS_REPO": RESULTS_REPO,
        "CD_CODE_REPO": CODE_REPO, "CD_RUNNER_REF": a.runner_ref,
        "GH_READ_TOKEN": "{{ RUNPOD_SECRET_cyberdesk_gh_read }}",
        "GH_RESULTS_TOKEN": "{{ RUNPOD_SECRET_cyberdesk_gh_results }}",
        # The pod opens the run's draft release with this record in its body (see the docstring).
        "CD_RECORD": json.dumps(dict(record, state="started"), separators=(",", ":")),
    }
    # Releases of collected runs that `collect` could not delete: the pod deletes them.
    prune = [str(r["id"]) for r in all_runs() if r["id"] and r["record"].get("state") == "collected"]
    if prune:
        env["CD_PRUNE_RELEASES"] = ",".join(prune)
    # The entrypoint replaces the image's own, so nothing else runs first and the run always starts.
    spec = {
        "name": POD_PREFIX + run_id, "image": a.image, "gpu": {"id": record["gpu_types"][0], "count": 1},
        "cloud": "SECURE", "disk": CONTAINER_DISK_GB,
        "mounts": {"persistent": {"size": VOLUME_GB, "path": "/workspace"}},
        "ports": ["22/tcp"], "startSsh": True, "env": env,
        "entrypoint": ["bash", "-c", BOOTSTRAP],
    }
    if a.dry_run:
        return {"dry_run": True, "record": record, "pod": spec}

    # Guards: one Cyber-Desk pod at a time.
    running = [pod_line(x) for x in project_pods() if pod_status(x) in ACTIVE]
    if running:
        raise Fail(f"a Cyber-Desk pod is already running, not starting a second: {running}")

    pod, tried = None, []
    for gpu in record["gpu_types"]:
        spec["gpu"]["id"] = gpu
        try:
            pod = runpod("POST", "/pods", spec)
            break
        except RunPodError as e:
            tried.append(f"{gpu}: {e}")
            if e.code in (400, 403):  # this GPU could not be placed now: the next one
                continue
            break  # 402 no balance, 409 account limit, 422 a wrong request: no GPU will do
    if pod is None:
        record["state"] = "not-started"
        record["error"] = tried
        save_record(record)
        raise Fail("no pod: " + " | ".join(tried))
    record.update(
        pod_id=pod.get("id"), state="started", cost_per_hr=pod.get("cost"),
        gpu=(pod.get("gpu") or {}).get("id") or spec["gpu"]["id"], data_center=pod.get("dataCenterId"),
        not_placed=tried,
    )
    if record["cost_per_hr"]:
        record["expected_cost_usd"] = round(record["expected_hours"] * record["cost_per_hr"], 2)
        record["cap_cost_usd"] = round(record["cap_hours"] * record["cost_per_hr"], 2)
    save_record(record)
    return {"started": True, "record_file": str(RECORDS / f"{run_id}.json"), **record}


def run_status(rel: dict) -> dict:
    record = rel.get("record") or record_of(rel)
    assets = {x["name"]: x for x in rel.get("assets", [])}
    status = {}
    if "status.json" in assets:
        try:
            status = json.loads(asset_bytes(assets["status.json"]))
        except (Fail, ValueError):
            status = {}
    status_of_pod, runpod_error = pod_status_or_unknown(record.get("pod_id"))
    t = now()
    created = parse_iso(record.get("created"))
    cap_end = parse_iso(record.get("cap_end"))
    updated = parse_iso(status.get("updated"))
    results = [n for n in assets if n in ("gpu-check.zip", "gpu-check-logs.zip")]
    hours = round((t - created).total_seconds() / 3600, 2) if created else None
    if record.get("state") == "collected":
        verdict = "collected"
    elif record.get("state") == "not-started":
        verdict = "not-started"
    elif "gpu-check.zip" in assets and status.get("phase") == "uploaded":
        verdict = "finished"
    elif results and status.get("phase") == "uploaded":
        verdict = "ended-early"  # slow pod, doctor failed, clone failed: logs only
    elif status_of_pod == "EXITED" and status.get("state") == "upload-failed":
        verdict = "upload-failed"  # the pod is stopped, /workspace kept
    elif status_of_pod in ("GONE", "TERMINATED"):
        verdict = "pod-gone-no-results"
    elif status_of_pod in ("ERROR", "EXITED"):
        verdict = "pod-stopped"  # not by the runner: delete it, read runner.log if any
    elif cap_end and t > cap_end + dt.timedelta(minutes=30):
        verdict = "overdue"  # past the cap: delete it
    elif updated and t - updated > dt.timedelta(minutes=STALL_MINUTES):
        verdict = "stalled"
    elif not updated and created and t - created > dt.timedelta(minutes=STALL_MINUTES):
        verdict = "no-status"  # never reported (no release, or no status in it): tokens or bootstrap
    else:
        verdict = "running"
    if verdict in ("finished", "ended-early", "collected", "upload-failed") and updated and created:
        hours = round((updated - created).total_seconds() / 3600, 2)  # the pod's last word, not now
    cost = record.get("cost_per_hr")
    return {
        "run_id": record.get("run_id"), "verdict": verdict, "pod_status": status_of_pod,
        "state": status.get("state"), "phase": status.get("phase"),
        "hours_so_far": hours, "cost_so_far_usd": round(hours * cost, 2) if cost and hours else None,
        "expected_end": record.get("expected_end"), "cap_end": record.get("cap_end"),
        "status_updated": status.get("updated"), "assets": sorted(assets),
        "last_log_lines": (status.get("check_log_tail") or [])[-8:], "record": record,
        "release_id": rel["id"], **({"runpod_error": runpod_error} if runpod_error else {}),
    }


def pod_status_or_unknown(pod_id: str | None) -> tuple[str, str | None]:
    """The pod's status, or UNKNOWN when RunPod cannot be asked from here (no key: the verdict
    then rests on the release alone)."""
    if not pod_id:
        return "GONE", None
    try:
        return pod_status(runpod("GET", f"/pods/{pod_id}")), None
    except Fail as e:
        return "UNKNOWN", str(e)


def cmd_status(a) -> dict:
    return run_status(find_run(a.run_id))


def cmd_collect(a) -> dict:
    rel = find_run(a.run_id)
    record = rel["record"]
    if not rel["id"]:
        raise Fail(f"run {record['run_id']} has no release yet: nothing to collect")
    dest = Path(a.dest)
    dest.mkdir(parents=True, exist_ok=True)
    saved = []
    for asset in rel.get("assets", []):
        name = asset["name"]
        target = dest / (f"gpu-check_{record['run_id']}.zip" if name == "gpu-check.zip" else name)
        data = asset_bytes(asset)
        if len(data) != asset.get("size", len(data)):
            raise Fail(f"{name}: got {len(data)} bytes of {asset['size']}")
        target.write_bytes(data)
        if target.suffix == ".zip":
            with zipfile.ZipFile(target) as z:
                bad = z.testzip()
                if bad:
                    raise Fail(f"{target}: damaged member {bad}")
        saved.append(str(target))
    (dest / "run-record.json").write_text(json.dumps(record, indent=1) + "\n")
    saved.append(str(dest / "run-record.json"))
    deleted = None
    state, runpod_error = pod_status_or_unknown(record.get("pod_id"))
    if state in ("GONE", "TERMINATED"):
        deleted = True
    elif state != "UNKNOWN":
        deleted = delete_pod(record["pod_id"])
    # Without RunPod the pod's end is unconfirmed: keep the release (and the pod id in it) so
    # that `stop` from a machine with the key can still find the pod. A cloud session may not
    # delete releases: the next pod does (start passes it the collected runs' releases).
    record.update(state="collected", collected=iso(now()), release_id=rel["id"], results=str(dest))
    save_record(record)
    release_deleted = False
    if not a.keep_release and deleted is not None:
        try:
            gh(f"repos/{RESULTS_REPO}/releases/{rel['id']}", "-X", "DELETE")
            release_deleted = True
        except Fail as e:
            release_deleted = f"no: {e} (the next pod deletes it)"
    out = {"collected": saved, "pod_deleted": deleted, "release_deleted": release_deleted}
    if runpod_error:
        out["runpod_error"] = runpod_error
    return out


def cmd_stop(a) -> dict:
    pod_id = a.pod
    if not pod_id:
        pod_id = find_run(a.run_id)["record"].get("pod_id")
    if not pod_id:
        raise Fail("no pod id")
    return {"pod": pod_id, "deleted": delete_pod(pod_id)}


def cmd_pods(a) -> dict:
    return {"pods": [pod_line(p) for p in project_pods()]}


def cmd_runs(a) -> dict:
    return {"records": str(RECORDS), "runs": [
        {"run_id": r["record"].get("run_id"), "release_id": r["id"], "created": r["record"].get("created"),
         "assets": [x["name"] for x in r.get("assets", [])],
         "state": r["record"].get("state"), "pod_id": r["record"].get("pod_id")}
        for r in all_runs()
    ]}


def cmd_check(a) -> dict:
    """Setup check, free of charge: the key works, both secrets exist, both repositories answer."""
    out = {"runpod_key": "ok", "cyberdesk_pods": len(project_pods())}
    try:
        listed = (runpod("GET", "/account/secrets") or {}).get("secrets") or []
        names = sorted(str(x.get("name")) for x in listed)
        out["secrets_missing"] = [n for n in ("cyberdesk_gh_read", "cyberdesk_gh_results") if n not in names]
    except Fail as e:
        out["secrets"] = f"not checked: {e}"
    for repo in (CODE_REPO, RESULTS_REPO):
        try:
            gh(f"repos/{repo}")
            out[repo] = "ok"
        except Fail as e:
            out[repo] = str(e)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("plan")
    s.add_argument("--options", default="")
    s.add_argument("--cost-per-hr", type=float, default=0.72)
    s.set_defaults(func=cmd_plan)
    s = sub.add_parser("start")
    s.add_argument("--branch", required=True)
    s.add_argument("--commit")
    s.add_argument("--options", default="")
    s.add_argument("--gpu", action="append", help="a RunPod gpuTypeId (repeat for fallbacks)")
    s.add_argument("--image", default=IMAGE)
    s.add_argument("--cap-hours", type=float)
    s.add_argument("--runner-ref", default=RUNNER_REF)
    s.add_argument("--attempt", type=int, default=1, help="2 for the one retry after a slow pod")
    s.add_argument("--approved-by", default="", help="the owner's approval: card or message id")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_start)
    s = sub.add_parser("status")
    s.add_argument("run_id", nargs="?")
    s.set_defaults(func=cmd_status)
    s = sub.add_parser("collect")
    s.add_argument("run_id")
    s.add_argument("--dest", required=True)
    s.add_argument("--keep-release", action="store_true")
    s.set_defaults(func=cmd_collect)
    s = sub.add_parser("stop")
    s.add_argument("run_id", nargs="?")
    s.add_argument("--pod")
    s.set_defaults(func=cmd_stop)
    sub.add_parser("pods").set_defaults(func=cmd_pods)
    sub.add_parser("runs").set_defaults(func=cmd_runs)
    sub.add_parser("check").set_defaults(func=cmd_check)
    a = ap.parse_args(argv)
    try:
        out = a.func(a)
    except Fail as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
