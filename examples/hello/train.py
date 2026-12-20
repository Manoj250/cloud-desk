"""Toy 'experiment': a numpy power iteration with checkpoints, so a spot retry resumes."""

import json
import os
import time
from pathlib import Path

import numpy as np

steps = int(os.environ.get("STEPS", 10))
pause = float(os.environ.get("STEP_SECONDS", 1))
ck = Path("checkpoint.json")
state = json.loads(ck.read_text()) if ck.exists() else {"step": 0, "eigenvalue": None}
start, lam = state["step"], state["eigenvalue"]
print(
    f"attempt {os.environ.get('CDESK_ATTEMPT')} (resumed={os.environ.get('CDESK_RESUMED')}), starting at step {start}",
    flush=True,
)

rng = np.random.default_rng(0)
a = rng.standard_normal((800, 800))
a = a @ a.T
v = np.ones(800)
for step in range(start, steps):
    for _ in range(50):
        v = a @ v
        v /= np.linalg.norm(v)
    lam = float(v @ a @ v)
    print(f"step {step + 1}/{steps}  top eigenvalue ~ {lam:.3f}", flush=True)
    ck.write_text(json.dumps({"step": step + 1, "eigenvalue": lam}))
    time.sleep(pause)

Path("results").mkdir(exist_ok=True)
Path("results/summary.json").write_text(json.dumps({"eigenvalue": lam, "cpus": os.cpu_count()}, indent=2))
print("done", flush=True)
