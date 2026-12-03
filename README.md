# Cyber-Desk GPU runs

Runs Cyber-Desk's GPU check (`scripts/gpu_check.sh` in [hlukacsb/Cyber-Desk](https://github.com/hlukacsb/Cyber-Desk))
on a rented RunPod pod with no hands on the pod: Claude proposes a run, the owner approves it,
Claude starts the pod, the pod runs the check, uploads the results here and deletes itself, and
Claude collects and compares them. Taken over from DVET's runner (`hlukacsb/dvet-gpu-results`,
first real run 2026-12-02), with Cyber-Desk's repositories, secrets, options and scores.

The only part of Cyber-Desk that needs a GPU is the local model, which proposes (never decides)
what a manufacturer's documents declare. A run scores those proposals on a synthetic corpus with
an answer key (`samples/llm-eval/` in Cyber-Desk; design/GPU_RUNS.md there). Pods get synthetic
data only: never a standard's wording, a real manual or a customer document. The standard packs
hold IDs only, and the wording stays on the owner's PC.

This repository holds no Cyber-Desk code and has no workflows: it is the runner and the mailbox.
The pod's write token reaches only this repository, never the code repository.

| Path | What it is |
| --- | --- |
| `pod/run.sh` | Runs on the pod: clone, `gpu_check.sh` under a time cap, status, upload, self-delete |
| `claude/gpu_pod.py` | Claude's side: plan, start (with guards), status, collect, stop, list, check |
| `claude/compare_runs.py` | Run health and scores of a results zip against an earlier run, as Markdown |
| `tests/` | All of it without RunPod or GitHub (`bash tests/test_runner.sh`, `python3 -m unittest discover -s tests`) |

## The check's options

| Options | What runs | Hours (estimate) | Cost at $0.72/h |
| --- | --- | --- | --- |
| (none) | The default model (`qwen3.6:27b`) over the corpus, twice | 0.7, cap 1.0 | about $0.50, at most $0.72 |
| `--repeat=N` | N passes (1 to 5): are the answers the same each time? | +0.15 per pass | |
| `--models=a,b` | Several models one after the other (which model fits the lab's PCs, #74) | +0.4 per extra model at 2 passes | |
| `--docs=DOC-01,DOC-05` | Only these documents | less | |
| `--mock` | No GPU work: answers from the answer key (plumbing check) | 0.2, cap 1.0 | about $0.15 |
| `--slow-ok` | Go on when the speed gate says the GPU is slow | | |

The hours are estimates until the smoke test measures them: correct `SETUP_HOURS`, `PASS_HOURS`
and `MODEL_PULL_HOURS` in `claude/gpu_pod.py` after it.

## A run

1. **Propose.** Claude posts a decision card: branch and commit, options, hours, cap and cost
   (`python3 claude/gpu_pod.py plan --options="--repeat=3"`). Nothing starts without the owner's tap.
2. **Start.** `python3 claude/gpu_pod.py start --branch <branch> --options="<options>" --approved-by <card id>`
   refuses while another `cyberdesk-` pod runs, writes the run's record to the records folder
   (`/mnt/project-files/gpu-runs/records/` in the Claude project, `~/.cyberdesk-gpu-runs/`
   elsewhere, or `CD_RECORDS_DIR`) and creates the pod: Secure Cloud, on demand, RTX PRO 4500
   (`NVIDIA RTX PRO 4500 Blackwell`, then the Server Edition if none is free), image
   `runpod/pytorch:2.2.0-cu1320-torch280-ubuntu2404`. It prints the expected end and the cap.
3. **The pod** (`BOOTSTRAP` in `gpu_pod.py`, then `pod/run.sh`) clones this repository with the
   results token, opens a draft release `run-<id>` here with the run's record in its body (Claude's
   cloud sessions may read releases but not create, edit or delete them, so the pod does it),
   deletes the releases of runs Claude has collected (`CD_PRUNE_RELEASES`), clones Cyber-Desk at
   the pinned commit with the read token, and runs `gpu_check.sh` under `timeout` (1.5 times the
   expected hours, at least an hour). Every 30 minutes it replaces `status.json` on the release
   (state, phase, the log's last 40 lines). At the end it uploads `gpu-check.zip` (or
   `gpu-check-logs.zip` after an early stop) and `runner.log`, then deletes itself. If the upload
   fails for 2 hours it stops instead, so `/workspace` survives.
4. **Watch.** Claude schedules a check for the expected end plus 20 minutes, then every 30
   minutes: `python3 claude/gpu_pod.py status`. Verdicts: `running`, `finished`, `ended-early`
   (slow pod, doctor failed: logs only), `stalled` (no status for 90 min), `overdue` (30 min past
   the cap), `no-status` (never reported: tokens or bootstrap), `pod-gone-no-results`,
   `pod-stopped`, `upload-failed`. Stalled or overdue: `stop`, then report. Without the RunPod
   key (a cloud session before its network secret is set) the release alone decides and the
   pod's status is `UNKNOWN`.
5. **Collect.** `python3 claude/gpu_pod.py collect <run id> --dest /mnt/project-files/gpu-results/<date>/`
   downloads and checks the files, deletes the pod if it still exists, marks the record collected
   and deletes the draft release where it may (the owner's PC); otherwise the next pod deletes it.
6. **Process.** `python3 -I claude/compare_runs.py <zip> --baseline-root /mnt/project-files/gpu-results`
   gives run health and scores against the newest earlier run that scored the same model on the
   same documents. Claude writes the review to `/mnt/project-files/reviews/<date>-gpu-run/`,
   updates the baseline in project memory and posts a short summary.

A slow pod (the speed gate in `gpu_check.sh`) ends early and deletes itself after the set-up.
One approval covers one retry on another pod (`--attempt 2`), no more.

**When Claude proposes a run:** when a change to a prompt, the answer schemas, the client's
settings or the default model is ready and not yet measured; before a batch with such a change
is merged; and for the model comparison of #74. Not for changes that do not touch the model layer.

## Cost guards

1. The owner's tap per run; one approval covers at most two pods.
2. One `cyberdesk-` pod at a time (`start` refuses a second).
3. The speed gate stops a slow pod after the set-up.
4. The pod deletes itself on every exit; RunPod restarting the container does not start the run
   again (`/workspace/.runner-started`, `.runner-finished`).
5. A time cap inside the pod: 1.5 times the expected hours (at least an hour), then pack, upload,
   delete.
6. Claude's own checks delete a stalled or overdue pod.
7. RunPod is prepaid: auto top-up off or capped.
8. On demand, not spot.

## Secrets

| Secret | Where | Scope |
| --- | --- | --- |
| RunPod API key | Network secret of the Claude cloud environment, for `api.runpod.io` (header `Authorization: Bearer ...`); or `RUNPOD_API_KEY` on the owner's PC | Claude never sees it |
| `cyberdesk_gh_read` | RunPod secret, in the pod's environment as `GH_READ_TOKEN` | fine-grained, `hlukacsb/Cyber-Desk` only, Contents read |
| `cyberdesk_gh_results` | RunPod secret, `GH_RESULTS_TOKEN` | fine-grained, this repository only, Contents read and write |
| `RUNPOD_API_KEY` in the pod | set by RunPod, pod-scoped | deletes its own pod |

`gpu_check.sh` and Cyber-Desk run without the tokens in their environment, and the scoring runs
inside Cyber-Desk's offline guard (only 127.0.0.1); `llm-eval.json` records any attempt to reach
anything else.

## Set-up (once)

1. This repository, private (done when you read this).
2. The two fine-grained tokens above, with an expiry; note the dates in the project's memory.
3. The two RunPod secrets with those tokens (RunPod: Settings > Secrets).
4. The RunPod key: the network secret in the Claude cloud environment, or `RUNPOD_API_KEY` on
   the owner's PC for a Remote Control session. DVET's key (`claude-dvet`) works for both
   projects: its scopes (Pods read/write, Catalog read, Secrets read, Billing read) are enough.
5. `python3 claude/gpu_pod.py check`: the key, both secrets and both repositories, free.
6. One smoke test, approved like any run: the routine run (about 40 minutes, about $0.50).

## RunPod API

Both sides use RunPod's REST API v2 at `https://api.runpod.io/v2` (pods, `pods/{id}/action`,
`account/secrets`). The v1 host `rest.runpod.io` was retired in November 2026 and no longer
resolves.

## On the owner's PC instead

`gpu_pod.py` also runs where `RUNPOD_API_KEY` is set and `gh` is signed in, for example through a
Remote Control session, if the cloud cannot reach RunPod. Remote Control blocks paid actions
(creating a pod) unless the owner's own typed message in the thread approves it; a tap on a card
does not reach that check.
