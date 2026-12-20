"""Experiment records on this PC (.state/exps/<id>/record.json) and their history rows."""

from __future__ import annotations

import datetime as dt
import json
import secrets
from pathlib import Path

from .. import costs, gcp, util
from . import common, ssh


def rec_path(exp_id: str) -> Path:
    return common.EXP_DIR / exp_id / "record.json"


def save(rec: dict) -> None:
    (common.EXP_DIR / rec["id"]).mkdir(parents=True, exist_ok=True)
    tmp = rec_path(rec["id"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    tmp.replace(rec_path(rec["id"]))


def load(exp_id: str) -> dict:
    p = rec_path(exp_id)
    if not p.exists():
        ids = [r["id"] for r in records() if r["id"].startswith(exp_id) or r["name"] == exp_id]
        if len(ids) == 1:
            p = rec_path(ids[0])
        else:
            util.die(
                f"no experiment {exp_id!r}" + (f" (matches: {', '.join(ids)})" if ids else " (see `cdesk exp ls`)")
            )
    return json.loads(p.read_text(encoding="utf-8"))


def records() -> list[dict]:
    out = []
    for p in sorted(common.EXP_DIR.glob("*/record.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
    return sorted(out, key=lambda r: r.get("started", ""), reverse=True)


def describe(rec: dict) -> dict | None:
    return gcp.gcloud(
        "compute", "instances", "describe", rec["vm"], f"--zone={rec['zone']}", project=rec["project"], check=False
    )


def guest(rec: dict) -> dict:
    ga = gcp.gcloud(
        "compute",
        "instances",
        "get-guest-attributes",
        rec["vm"],
        f"--zone={rec['zone']}",
        "--query-path=cdesk/",
        project=rec["project"],
        check=False,
    )
    return {a.get("key"): a.get("value") for a in ga or []}


def close_history(rec: dict, reason: str) -> None:
    if not rec.get("instance_id"):
        return
    try:
        end = util.now()
        dl = dt.datetime.fromisoformat(rec["deadline"])
        costs.record_cost(rec, costs.cost_now(rec, min(end, dl), record=False), min(end, dl), reason)
    except Exception as e:  # noqa: BLE001
        common.say(f"(history not updated: {e})")


def on_vm_deleted_elsewhere(v: dict) -> None:
    """`cdesk down --all` removed this experiment's VM: close its record and history row."""
    for rec in records():
        if rec.get("vm") == v.get("name") and rec.get("state") not in ("done", "failed", "pruned"):
            close_history(rec, "teardown (cdesk down --all)")
            rec["state"] = "pruned"
            save(rec)


def new_record(j: dict, project: str) -> dict:
    exp_id = f"{j['slug']}-{secrets.token_hex(2)}"
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = (Path(j["base"]) / j["dest"].format(name=j["slug"], ts=ts, id=exp_id)).resolve()
    rec = {
        "id": exp_id,
        "name": j["name"],
        "kind": "exp",
        "job": j,
        "project": project,
        "region": j["region"],
        "zone": None,
        "vm": None,
        "instance_id": None,
        "instances": [],
        "attempt": 1,
        "started": util.now().isoformat(),
        "dest": str(dest),
        "state": "planned",
        "status": "",
        "res": None,
        "spot_now": j["spot"],
    }
    (common.EXP_DIR / exp_id).mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    rec["pubkey"] = ssh.make_key(common.EXP_DIR / exp_id)
    save(rec)
    return rec
