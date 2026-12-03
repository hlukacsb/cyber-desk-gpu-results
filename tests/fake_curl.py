#!/usr/bin/env python3
"""A stand-in `curl` for tests/test_runner.sh: answers the GitHub and RunPod calls pod/run.sh
makes and keeps what it was sent in $FAKE_GITHUB (payloads, uploaded files, deletions)."""
import json
import os
import re
import sys
from pathlib import Path

args = sys.argv[1:]
store = Path(os.environ["FAKE_GITHUB"])
store.mkdir(parents=True, exist_ok=True)
method, data, url, write_out = "GET", None, "", None
i = 0
while i < len(args):
    a = args[i]
    if a == "-X":
        method = args[i + 1]; i += 1
    elif a in ("--data", "--data-binary"):
        data = args[i + 1]; i += 1
    elif a == "-w":
        write_out = args[i + 1]; i += 1
    elif a in ("-H", "-o", "--max-time", "--retry", "--retry-delay"):
        i += 1
    elif a.startswith("http"):
        url = a
    i += 1

def log(line):
    with open(store / "calls.log", "a") as f:
        f.write(line + "\n")

log(f"{method} {url}")
if "api.runpod.io" in url:
    print(write_out.replace("%{http_code}", "204") if write_out else "", end="")
elif url.startswith("https://uploads.github.com/"):
    name = re.search(r"name=([^&]+)", url).group(1)
    blob = Path(data[1:]).read_bytes()
    (store / "assets").mkdir(exist_ok=True)
    (store / "assets" / name).write_bytes(blob)
    print(json.dumps({"size": len(blob)}))
elif method == "POST" and url.endswith("/releases"):
    (store / "release.json").write_text(data)
    print(json.dumps({"id": 42}))
elif re.search(r"/releases/\d+/assets", url):
    print(json.dumps([{"name": p.name, "id": 7} for p in (store / "assets").glob("*")]
                     if (store / "assets").is_dir() else []))
elif method == "GET" and re.search(r"/releases/\d+$", url):
    rid = url.rsplit("/", 1)[1]
    print(json.dumps({"id": int(rid), "draft": rid != "999", "name": "GPU run old" if rid != "999" else "v1.0"}))
elif method == "DELETE" and re.search(r"/releases/\d+$", url):
    log("deleted release " + url.rsplit("/", 1)[1])
else:
    print("{}")
