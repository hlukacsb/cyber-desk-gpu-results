#!/bin/bash
# A stand-in for Cyber-Desk's scripts/gpu_check.sh in tests/test_runner.sh. FAKE_MODE: done | slow | sleep | fail | doctor
W=${GPU_CHECK_DIR:?}
mkdir -p "$W"
say() { echo "$(date -u +%H:%M:%S) $*" >> "$W/gpu-check.log"; }
pack() { (cd "$W" && zip -q "$W.zip" ./*.log ./*.json 2> /dev/null); say "done: $W.zip"; }
if [ "${1:-}" = --pack ]; then pack; exit 0; fi
say "Cyber-Desk fake on test, options: $*"
case ${FAKE_MODE:-done} in
  done) echo '{"models": {}}' > "$W/llm-eval.json"; say "llm-eval: exit code 0"; pack ;;
  slow) say "ERROR: this GPU runs the model too slowly; stop this pod"; exit 1 ;;
  doctor) say "ERROR: cyberdesk doctor failed (see $W/doctor.log); not starting."; exit 1 ;;
  sleep) say "llm-eval: python scripts/llm_eval.py"; echo '{}' > "$W/llm-eval.json"; sleep 60 ;;
  fail) say "llm-eval: exit code 2"; exit 2 ;;
esac
