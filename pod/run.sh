#!/bin/bash
# One automated Cyber-Desk GPU run on a RunPod pod (see README.md):
#   1. clone the code repository at the branch/commit Claude chose (read-only token),
#   2. run scripts/gpu_check.sh with the chosen options under a hard time cap,
#   3. open a draft release for the run in the results repository (Claude's cloud sessions may
#      not create releases) and publish status.json there every CD_STATUS_MINUTES and, at the
#      end, the results zip,
#   4. delete the pod (or stop it, keeping /workspace, when the results could not be uploaded).
#
# The pod's start command (claude/gpu_pod.py, BOOTSTRAP) clones this repository and runs this
# script. Every exit path goes through finish(): nothing leaves a pod running and billing.
#
# Environment (set on the pod by claude/gpu_pod.py; the tokens are RunPod secrets):
#   CD_RUN_ID, CD_BRANCH, CD_COMMIT, CD_OPTIONS, CD_CAP_HOURS
#   CD_RECORD          the run's record (JSON) for the release body
#   CD_PRUNE_RELEASES  release ids of runs Claude has collected: deleted at the start
#   CD_RELEASE_ID      an existing release to use instead of opening one (optional)
#   GH_READ_TOKEN     fine-grained, code repository only, Contents read
#   GH_RESULTS_TOKEN  fine-grained, results repository only, Contents read and write
#   RUNPOD_POD_ID, RUNPOD_API_KEY (pod-scoped): set by RunPod in every pod
# For a local test without GitHub or RunPod: CD_UPLOAD_DIR=<dir> copies the files there instead
# of uploading them, and CD_LOCAL_REPO=<path> copies that checkout instead of cloning.
set -u

RUN_ID=${CD_RUN_ID:?CD_RUN_ID is not set}
BRANCH=${CD_BRANCH:?CD_BRANCH is not set}
COMMIT=${CD_COMMIT:-}
OPTIONS=${CD_OPTIONS:-}
CAP_HOURS=${CD_CAP_HOURS:-8}
RELEASE_ID=${CD_RELEASE_ID:-}
RECORD=${CD_RECORD:-}
PRUNE=${CD_PRUNE_RELEASES:-}
CODE_REPO=${CD_CODE_REPO:-hlukacsb/Cyber-Desk}
RESULTS_REPO=${CD_RESULTS_REPO:-hlukacsb/cyber-desk-gpu-results}
STATUS_MINUTES=${CD_STATUS_MINUTES:-30}
UPLOAD_RETRY_HOURS=${CD_UPLOAD_RETRY_HOURS:-2}
WORK=${CD_WORK:-/workspace}
UPLOAD_DIR=${CD_UPLOAD_DIR:-}
LOCAL_REPO=${CD_LOCAL_REPO:-}

CODE=$WORK/cyber-desk
CHECK_DIR=$WORK/gpu-check            # gpu_check.sh's default GPU_CHECK_DIR
LOG=$WORK/runner.log
STARTED=$(date -u +%FT%TZ)
FINISHED=0
mkdir -p "$WORK"
# A restarted container finds the release it opened before.
[ -z "$RELEASE_ID" ] && [ -f "$WORK/.runner-release" ] && RELEASE_ID=$(cat "$WORK/.runner-release")
# State and phase live in files: the status loop runs in a subshell and must see the changes.
set_state() { echo "$1" > "$WORK/.runner-state"; }
set_phase_quiet() { echo "$1" > "$WORK/.runner-phase"; }
get_state() { cat "$WORK/.runner-state" 2> /dev/null; }
get_phase() { cat "$WORK/.runner-phase" 2> /dev/null; }
set_state running
set_phase_quiet setup

log() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG" >&2; }

# --- the results repository -------------------------------------------------------------------
gh_api() {  # gh_api METHOD PATH [curl args...]: the GitHub REST API with the results token
  local method=$1 path=$2
  shift 2
  curl -sS --fail-with-body --retry 3 --retry-delay 10 --max-time 120 -X "$method" \
    -H "Authorization: Bearer ${GH_RESULTS_TOKEN:-}" -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" "https://api.github.com/repos/$RESULTS_REPO$path" "$@"
}

asset_id() {  # the id of the release asset with this name, or nothing
  gh_api GET "/releases/$RELEASE_ID/assets?per_page=100" 2> /dev/null \
    | python3 -c 'import json, sys
name = sys.argv[1]
for a in json.load(sys.stdin):
    if a.get("name") == name:
        print(a["id"])
        break' "$1"
}

open_release() {  # the run's draft release, with the record in its body; sets RELEASE_ID
  [ -n "$UPLOAD_DIR" ] && return 0
  if [ -z "$RELEASE_ID" ]; then
    local payload i
    payload=$(CD_POD="${RUNPOD_POD_ID:-}" python3 -c 'import json, os, sys
run_id = sys.argv[1]
try:
    record = json.loads(os.environ.get("CD_RECORD") or "{}")
except ValueError:
    record = {}
record.setdefault("run_id", run_id)
record["pod_id"] = os.environ.get("CD_POD") or record.get("pod_id")
body = ("Automated Cyber-Desk GPU run: the record below is read by claude/gpu_pod.py; "
        "the pod uploads status.json and the results here.\n\n```json\n"
        + json.dumps(record, indent=1) + "\n```\n")
print(json.dumps({"tag_name": "run-" + run_id, "name": "GPU run " + run_id,
                  "draft": True, "body": body}))' "$RUN_ID")
    for i in 1 2 3 4 5; do
      RELEASE_ID=$(gh_api POST /releases --data "$payload" 2>> "$LOG" \
        | python3 -c 'import json, sys; print(json.load(sys.stdin).get("id", ""))' 2> /dev/null)
      [ -n "$RELEASE_ID" ] && break
      log "could not open the release (attempt $i); trying again in 30 s"
      sleep 30
    done
    [ -n "$RELEASE_ID" ] || return 1
  fi
  echo "$RELEASE_ID" > "$WORK/.runner-release"
  log "results go to draft release $RELEASE_ID"
}

prune_releases() {  # delete the draft releases of runs Claude has collected (CD_PRUNE_RELEASES)
  [ -n "$UPLOAD_DIR" ] && return 0
  local id
  for id in ${PRUNE//,/ }; do
    case $id in *[!0-9]*|"") continue ;; esac
    # Only a draft of an automated run: never a published release or anything else.
    if gh_api GET "/releases/$id" 2> /dev/null | python3 -c 'import json, sys
r = json.load(sys.stdin)
sys.exit(0 if r.get("draft") and str(r.get("name", "")).startswith("GPU run ") else 1)' 2> /dev/null; then
      gh_api DELETE "/releases/$id" > /dev/null 2>&1 && log "deleted the collected run release $id"
    fi
  done
}

upload() {  # upload FILE [NAME]: replace the release asset NAME with FILE; 0 when it arrived whole
  local file=$1 name=${2:-$(basename "$1")}
  [ -f "$file" ] || return 1
  if [ -n "$UPLOAD_DIR" ]; then
    mkdir -p "$UPLOAD_DIR" && cp "$file" "$UPLOAD_DIR/$name"
    return
  fi
  [ -n "$RELEASE_ID" ] && [ -n "${GH_RESULTS_TOKEN:-}" ] || return 1
  local old size got
  old=$(asset_id "$name")
  [ -n "$old" ] && gh_api DELETE "/releases/assets/$old" > /dev/null 2>&1
  size=$(stat -c %s "$file")
  got=$(curl -sS --fail-with-body --retry 3 --retry-delay 10 --max-time 1800 -X POST \
    -H "Authorization: Bearer $GH_RESULTS_TOKEN" -H "Accept: application/vnd.github+json" \
    -H "Content-Type: application/octet-stream" --data-binary "@$file" \
    "https://uploads.github.com/repos/$RESULTS_REPO/releases/$RELEASE_ID/assets?name=$name" \
    | python3 -c 'import json, sys; print(json.load(sys.stdin).get("size", -1))' 2> /dev/null)
  [ "$got" = "$size" ]
}

write_status() {  # status.json: where the run is, for Claude's checks (claude/gpu_pod.py status)
  python3 - "$WORK/status.json" "$CHECK_DIR/gpu-check.log" << EOF
import json, os, sys, time
path, check_log = sys.argv[1], sys.argv[2]
tail = []
if os.path.exists(check_log):
    with open(check_log, encoding="utf-8", errors="replace") as f:
        tail = [line.rstrip("\n") for line in f.readlines()[-40:]]
json.dump({
    "run_id": "$RUN_ID", "state": "$(get_state)", "phase": "$(get_phase)", "started": "$STARTED",
    "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "branch": "$BRANCH", "commit": "$(git -C "$CODE" rev-parse HEAD 2> /dev/null)",
    "options": "$OPTIONS", "cap_hours": "$CAP_HOURS", "pod_id": "${RUNPOD_POD_ID:-}",
    "gpu": "$(nvidia-smi --query-gpu=name --format=csv,noheader 2> /dev/null | head -1)",
    "check_log_tail": tail,
}, open(path, "w"), indent=1)
EOF
}

publish_status() {
  write_status
  upload "$WORK/status.json" status.json || log "status upload failed (will retry)"
}

set_phase() { set_phase_quiet "$1"; log "phase: $1"; publish_status; }

# --- the pod -------------------------------------------------------------------------------------
runpod_api() {  # runpod_api METHOD PATH [JSON]: RunPod's REST API v2 with the pod-scoped key
  curl -sS -o /dev/null -w '%{http_code}' --max-time 60 -X "$1" \
    -H "Authorization: Bearer ${RUNPOD_API_KEY:-}" -H "Content-Type: application/json" \
    ${3:+--data "$3"} "https://api.runpod.io/v2$2"
}

end_pod() {  # end_pod delete|stop
  [ -n "${RUNPOD_POD_ID:-}" ] || { log "not on a RunPod pod: nothing to $1"; return 0; }
  local i code
  for i in 1 2 3 4 5; do
    if [ "$1" = delete ]; then
      code=$(runpod_api DELETE "/pods/$RUNPOD_POD_ID")
    else
      code=$(runpod_api POST "/pods/$RUNPOD_POD_ID/action" '{"action":"stop"}')
    fi
    log "pod $1: HTTP $code"
    case $code in 2*) return 0 ;; esac
    if command -v runpodctl > /dev/null; then
      if [ "$1" = delete ]; then
        runpodctl remove pod "$RUNPOD_POD_ID" >> "$LOG" 2>&1 && return 0
      else
        runpodctl stop pod "$RUNPOD_POD_ID" >> "$LOG" 2>&1 && return 0
      fi
    fi
    sleep 30
  done
  log "could not $1 the pod; Claude's next check deletes it"
}

# --- the end: every exit comes here --------------------------------------------------------------
outcome() {  # what happened, from gpu_check.sh's log and exit code ($1)
  local code=$1 check_log=$CHECK_DIR/gpu-check.log
  if [ "$code" = 124 ] || [ "$code" = 137 ]; then echo capped
  elif grep -q "runs the model too slowly" "$check_log" 2> /dev/null; then echo slow
  elif grep -q "cyberdesk doctor failed" "$check_log" 2> /dev/null; then echo doctor-failed
  elif [ "$code" = 0 ] && grep -q " done: " "$check_log" 2> /dev/null; then echo done
  else echo failed
  fi
}

finish() {
  [ "$FINISHED" = 1 ] && return
  FINISHED=1
  touch "$WORK/.runner-finished"  # a restarted container must not run again (see below)
  [ -n "${STATUS_LOOP:-}" ] && kill "$STATUS_LOOP" 2> /dev/null
  log "finishing: state $(get_state)"
  set_phase_quiet uploading
  local zip=$WORK/gpu-check.zip deadline delivered=no
  if [ ! -f "$zip" ] && [ -d "$CHECK_DIR" ]; then
    # No results zip (an early stop): the logs say why.
    (cd "$CHECK_DIR" && shopt -s nullglob && zip -q "$WORK/gpu-check-logs.zip" ./*.log ./*.md ./*.json)
    zip=$WORK/gpu-check-logs.zip
  fi
  if [ ! -f "$zip" ]; then
    delivered=yes  # nothing ran, so nothing to keep: runner.log says why
  else
    deadline=$(( $(date +%s) + UPLOAD_RETRY_HOURS * 3600 ))
    while :; do
      if upload "$zip" "$(basename "$zip")"; then delivered=yes; break; fi
      [ "$(date +%s)" -ge "$deadline" ] && break
      log "results upload failed; trying again in 10 minutes"
      sleep 600
    done
  fi
  if [ "$delivered" = yes ]; then
    set_phase_quiet uploaded
    upload "$LOG" runner.log
    publish_status
    log "results uploaded; deleting the pod"
    end_pod delete
  else
    set_state upload-failed
    set_phase_quiet stopped
    publish_status
    log "results NOT uploaded after ${UPLOAD_RETRY_HOURS} h; stopping the pod so /workspace survives"
    end_pod stop
  fi
}
trap finish EXIT
trap 'set_state interrupted; exit 130' INT TERM

# --- the run -------------------------------------------------------------------------------------
# RunPod restarts a container whose start command ends. The bootstrap sleeps after this script,
# but if the container restarts anyway, /workspace (the volume) remembers: a finished run only
# deletes the pod again; a run cut off in the middle packs what it finished and ends.
if [ -f "$WORK/.runner-finished" ]; then
  FINISHED=1
  log "run $RUN_ID already finished; deleting the pod"
  end_pod delete
  exit 0
fi
if [ -f "$WORK/.runner-started" ]; then
  log "the container restarted in the middle of run $RUN_ID; packing what finished"
  set_state restarted
  if [ -d "$CODE" ]; then
    (cd "$CODE" && env -u GH_READ_TOKEN -u GH_RESULTS_TOKEN -u RUNPOD_API_KEY \
      GPU_CHECK_DIR="$CHECK_DIR" bash scripts/gpu_check.sh --pack >> "$LOG" 2>&1)
  fi
  exit 0
fi
touch "$WORK/.runner-started"
log "run $RUN_ID: branch $BRANCH ${COMMIT:+commit $COMMIT }options '${OPTIONS}' cap ${CAP_HOURS} h"
if ! open_release; then
  # Nowhere to deliver results: end before anything runs (finish deletes the pod).
  set_state no-release
  log "could not open the run's release in $RESULTS_REPO: is cyberdesk_gh_results valid?"
  exit 1
fi
prune_releases
publish_status
( while sleep $((STATUS_MINUTES * 60)); do publish_status; done ) &
STATUS_LOOP=$!

set_phase cloning
rm -rf "$CODE"
if [ -n "$LOCAL_REPO" ]; then
  cp -r "$LOCAL_REPO" "$CODE"
else
  if ! git clone -q --filter=blob:none --branch "$BRANCH" \
      "https://x-access-token:${GH_READ_TOKEN:-}@github.com/$CODE_REPO.git" "$CODE" >> "$LOG" 2>&1; then
    set_state clone-failed
    exit 1
  fi
  git -C "$CODE" remote set-url origin "https://github.com/$CODE_REPO.git"
fi
if [ -n "$COMMIT" ] && ! git -C "$CODE" checkout -q "$COMMIT" >> "$LOG" 2>&1; then
  set_state clone-failed
  log "commit $COMMIT is not on $BRANCH"
  exit 1
fi
log "code at $(git -C "$CODE" log --oneline -1)"

set_phase running
cd "$CODE" || exit 1
# The tokens stay with this script: gpu_check.sh and Cyber-Desk never see them.
# shellcheck disable=SC2086  # OPTIONS is a list of options
timeout --kill-after=10m "${CAP_HOURS}h" \
  env -u GH_READ_TOKEN -u GH_RESULTS_TOKEN -u RUNPOD_API_KEY GPU_CHECK_DIR="$CHECK_DIR" \
  bash scripts/gpu_check.sh $OPTIONS
CODE_EXIT=$?
set_state "$(outcome "$CODE_EXIT")"
log "gpu_check.sh exit code $CODE_EXIT: $(get_state)"
if [ "$(get_state)" = capped ]; then
  # Stopped at the time cap: pack what finished (gpu_check.sh --pack), as after a Ctrl-C.
  set_phase packing
  env -u GH_READ_TOKEN -u GH_RESULTS_TOKEN -u RUNPOD_API_KEY GPU_CHECK_DIR="$CHECK_DIR" \
    bash scripts/gpu_check.sh --pack >> "$LOG" 2>&1
fi
exit 0
