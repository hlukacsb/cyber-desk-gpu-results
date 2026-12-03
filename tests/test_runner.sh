#!/bin/bash
# The pod runner (pod/run.sh) on this machine, without GitHub or RunPod: each mode of a stand-in
# gpu_check.sh must end in the right state, upload the right files and never hang.
#   bash tests/test_runner.sh
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
RUNNER=$HERE/../pod/run.sh
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fails=0
mkdir -p "$T/repo/scripts"
cp "$HERE/fake_gpu_check.sh" "$T/repo/scripts/gpu_check.sh"
git -C "$T/repo" init -q && git -C "$T/repo" add -A
git -C "$T/repo" -c user.email=t@t -c user.name=t commit -qm fake

run() {  # run MODE CAP_HOURS EXPECTED_STATE EXPECTED_FILE...
  local mode=$1 cap=$2 want=$3 got
  shift 3
  rm -rf "$T/ws" "$T/up"
  FAKE_MODE=$mode CD_RUN_ID=t-$mode CD_BRANCH=main CD_CAP_HOURS=$cap CD_WORK=$T/ws \
    CD_UPLOAD_DIR=$T/up CD_LOCAL_REPO=$T/repo timeout 300 bash "$RUNNER" > /dev/null 2>&1
  got=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["state"], d["phase"])' "$T/up/status.json" 2> /dev/null)
  if [ "$got" != "$want uploaded" ]; then
    echo "FAIL $mode: state '$got', expected '$want uploaded'"; fails=$((fails + 1))
  fi
  for f in "$@"; do
    [ -f "$T/up/$f" ] || { echo "FAIL $mode: $f not uploaded"; fails=$((fails + 1)); }
  done
  # A restarted container must not run again.
  FAKE_MODE=$mode CD_RUN_ID=t-$mode CD_BRANCH=main CD_WORK=$T/ws CD_UPLOAD_DIR=$T/up2 \
    CD_LOCAL_REPO=$T/repo timeout 60 bash "$RUNNER" > /dev/null 2>&1
  [ -e "$T/up2" ] && { echo "FAIL $mode: ran again after a restart"; fails=$((fails + 1)); }
  echo "ok $mode: $got"
}
run done 1 done gpu-check.zip runner.log status.json
run slow 1 slow gpu-check-logs.zip runner.log
run fail 1 failed gpu-check-logs.zip runner.log
run doctor 1 doctor-failed gpu-check-logs.zip runner.log
run sleep 0.003 capped gpu-check.zip runner.log
# Against a stand-in GitHub (tests/fake_curl.py): the pod opens the run's release with the record
# in its body, deletes only collected drafts, uploads there and deletes the pod.
mkdir -p "$T/bin"
printf '#!/bin/bash\nexec python3 %s "$@"\n' "$HERE/fake_curl.py" > "$T/bin/curl"
chmod +x "$T/bin/curl"
rm -rf "$T/ws" "$T/gh"
PATH=$T/bin:$PATH FAKE_GITHUB=$T/gh FAKE_MODE=done CD_RUN_ID=t-gh CD_BRANCH=main CD_CAP_HOURS=1 \
  CD_WORK=$T/ws CD_LOCAL_REPO=$T/repo GH_RESULTS_TOKEN=x RUNPOD_POD_ID=pod1 \
  CD_RECORD='{"run_id":"t-gh","cost_per_hr":0.72}' CD_PRUNE_RELEASES=41,999,x \
  timeout 300 bash "$RUNNER" > /dev/null 2>&1
got=$(python3 - "$T/gh" << 'PY'
import json, sys
from pathlib import Path
g = Path(sys.argv[1])
rel = json.loads((g / "release.json").read_text())
body = rel["body"]
rec = json.loads(body[body.index("{"): body.rindex("}") + 1])
calls = (g / "calls.log").read_text()
ok = [rel["tag_name"] == "run-t-gh", rel["draft"] is True, rec.get("pod_id") == "pod1",
      rec.get("cost_per_hr") == 0.72, "deleted release 41" in calls, "deleted release 999" not in calls,
      (g / "assets" / "gpu-check.zip").is_file(), (g / "assets" / "runner.log").is_file(),
      "DELETE https://api.runpod.io/v2/pods/pod1" in calls]
print(" ".join("1" if x else "0" for x in ok))
PY
)
if [ "$got" = "1 1 1 1 1 1 1 1 1" ]; then echo "ok release: opened, pruned, uploaded, pod deleted"
else echo "FAIL release: $got"; fails=$((fails + 1)); fi

[ "$fails" = 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
