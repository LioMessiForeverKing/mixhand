import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--target-path")
ap.add_argument("--staging")
args = ap.parse_args()
target = Path(args.target_path)
side = target.stem
behaviour = json.loads(os.environ.get("FAKE_BOUNCE", "{}")).get(side, "ok")
with open(os.environ["FAKE_BOUNCE_CALLS"], "a") as f:
    f.write(json.dumps({"side": side, "target": str(target), "staging": args.staging}) + "\n")

if behaviour == "hang":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    Path(os.environ["FAKE_BOUNCE_PIDS"]).write_text(f"{os.getpid()} {child.pid}")
    time.sleep(600)
if behaviour == "silent":
    sys.exit(1)
result = {"name": side, "output_dir": str(target.parent), "target_path": str(target), "bounce_fired": True}
if behaviour == "fail":
    print(json.dumps({**result, "success": False, "error": "artifact_not_produced_in_staging"}))
    sys.exit(1)
artifact = target.with_suffix(".aif")
if behaviour == "ok":
    target.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(b"FORM")
print(json.dumps({**result, "success": True, "artifact": str(artifact)}))
