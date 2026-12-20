"""`cdesk exp ...`: run experiments from experiment.toml files."""

from __future__ import annotations

import argparse
import datetime as dt
import socket
import sys
from pathlib import Path

from .. import compute, config, costs, desktop, gcp, pricing, state, util
from ..exp import bundle, common, jobspec, records, runner, ssh, stream
from .term import ask, confirm, emit


def _interactive_drive(rec: dict) -> int | None:
    hub = stream.Hub(rec["job"], rec["id"])
    common.say("Ctrl+C to detach (it keeps running) or abort.")
    try:
        while True:
            try:
                return runner.drive(rec, hub)
            except KeyboardInterrupt:
                a = ask(
                    f"\n[d]etach (keeps running, `cdesk exp attach {rec['id']}` later), "
                    "[a]bort (stop the job, collect what exists, delete the VM), [c]ontinue? [d] ",
                    "d",
                ).lower()
                if a.startswith("c"):
                    continue
                if a.startswith("a"):
                    runner.abort(rec)
                    return None
                rec["state"] = "detached"
                records.save(rec)
                common.say(
                    f"detached. The job keeps running; after it ends the VM waits "
                    f"{rec['job']['linger_minutes']} min, then powers off. Reattach: cdesk exp attach {rec['id']}"
                )
                return None
    finally:
        hub.close()


def cmd_init(a) -> None:
    d = Path(a.dir or ".").resolve()
    d.mkdir(parents=True, exist_ok=True)
    p = d / "experiment.toml"
    if p.exists():
        util.die(f"{p} already exists")
    p.write_text(jobspec.EXAMPLE, encoding="utf-8")
    print(f"wrote {p}\nedit it, then:  cdesk exp run {p} --dry-run")


def _print_plan(j: dict, spec, r: dict, files: list, size: int, project: str) -> None:
    g = config.GPUS.get(spec.gpu)
    print(f"\nexperiment  {j['name']}   ({j['spec_file']})")
    print(
        f"machine     {spec.machine}: {spec.vcpu} vCPU, {spec.ram_gb:g} GB"
        + (f", {spec.gpu_count}x {g['label']}" if g else "")
        + f", {j['disk_gb']} GB disk, "
        + ("SPOT" + (f" (retries {j['retries']})" if j["retries"] else "") if spec.spot else "on-demand")
        + f"  in {compute.region_label(j['region'])}"
    )
    print(
        f"price       ${r['fixed_hr']:.4f}/hr  ->  at most ${r['fixed_hr'] * j['max_hours']:.2f} "
        f"for the {j['max_hours']:g} h hard cap (+ small egress)"
    )
    print(f"image       {j['image_project']}/{j['image']}")
    print(
        f"deps        apt: {' '.join(j['apt']) or '-'} | pip: {' '.join(j['pip']) or '-'}"
        + (f" | -r {j['requirements']}" if j["requirements"] else "")
        + (" | custom setup" if j["setup"] else "")
    )
    print(f"upload      {len(files)} files, {common.human(size)}  -> {common.WORKDIR}")
    if j["build"]:
        print(f"build       {j['build']}")
    print(f"run         {j['run']}")
    print(
        f"outputs     {', '.join(j['outputs']) or '(stdout only)'}  -> {Path(j['base']) / j['dest']}"
        + (f"  (synced every {j['sync_minutes']:g} min)" if j["sync_minutes"] and j["outputs"] else "")
    )
    if j["ws_url"] or j["ws_serve"]:
        print(
            "stream      "
            + " + ".join(
                x for x in (j["ws_url"] and f"push {j['ws_url']}", j["ws_serve"] and f"serve :{j['ws_serve']}") if x
            )
        )
    for w in compute.quota_warnings(project, j["region"], spec):
        print("WARNING:", w)
    if j["ws_serve"]:
        try:
            socket.create_server((j["ws_serve_host"], int(j["ws_serve"]))).close()
        except OSError as e:
            util.die(f"stream.serve: can't listen on {j['ws_serve_host']}:{j['ws_serve']} ({e})")
    if size > 2 * 2**30:
        print("WARNING: the upload is over 2 GB; consider excluding data you can download on the VM")


def _run_detached(rec: dict, j: dict, skus, dest: str | None) -> None:
    hub = stream.Hub({**j, "ws_url": None, "ws_serve": None}, rec["id"])
    try:
        runner.launch_attempt(rec, skus, dest)
        conn = ssh.Conn(rec)
        try:
            common.say("waiting for SSH ...")
            conn.wait_ready()
            runner.upload_and_start(rec, conn)
        finally:
            conn.close()
        rec["state"] = "detached"
        records.save(rec)
        common.say(f"running detached. Follow/collect with: cdesk exp attach {rec['id']}")
    except BaseException:
        common.say("launch failed: cleaning up ...")
        rec["state"] = "failed"
        records.save(rec)
        runner.prune(rec, "launch failed")
        raise
    finally:
        hub.close()


def _plan_json(j: dict, spec, r: dict, files: list, size: int) -> dict:
    return {
        "name": j["name"],
        "machine": spec.machine,
        "vcpu": spec.vcpu,
        "ram_gb": spec.ram_gb,
        "gpu": spec.gpu,
        "gpu_count": spec.gpu_count if spec.gpu != "none" else 0,
        "spot": spec.spot,
        "region": j["region"],
        "disk_gb": j["disk_gb"],
        "max_hours": j["max_hours"],
        "fixed_hr": r["fixed_hr"],
        "max_fixed_usd": round(r["fixed_hr"] * j["max_hours"], 4),
        "upload_files": len(files),
        "upload_bytes": size,
        "outputs": j["outputs"],
        "stream": {"websocket": j["ws_url"], "serve": j["ws_serve"]},
    }


def cmd_run(a) -> None:
    if a.json and not (a.dry_run or a.detach):
        util.die("--json needs --dry-run or --detach (an attached run streams text)")
    j = jobspec.load_spec(a.spec)
    project = gcp.active_project()
    skus = pricing.catalog()
    dest = config.env("CDESK_EGRESS_DEST") or state.prefs().get("egress_dest")
    spec, r = jobspec.resolve_machine(j, project, skus, dest)
    files = bundle.bundle_files(j)
    size = sum(f.stat().st_size for f, _ in files)
    if a.json and a.dry_run:
        return emit(_plan_json(j, spec, r, files, size))
    if not a.json:
        _print_plan(j, spec, r, files, size, project)
    if a.dry_run:
        if a.verbose:
            for _, rel in files:
                print("   ", rel)
        print("\n(dry run: nothing created)")
        return
    if not confirm("\nCreate the VM and run it?", a.yes or a.json):
        return
    rec = records.new_record(j, project)
    common.say(f"id {rec['id']}  (results -> {rec['dest']})")
    if a.detach:
        _run_detached(rec, j, skus, dest)
        if a.json:
            emit({"id": rec["id"], "state": rec["state"], "vm": rec["vm"], "results": rec["dest"]})
        return
    try:
        code = _interactive_drive(rec)
    except Exception as e:
        common.say("error: cleaning up so nothing is left billing ...")
        rec.update(state="failed", status=f"failed: {e}"[:300])
        records.save(rec)
        try:
            runner.abort(rec) if rec.get("uploaded") else runner.prune(rec, "error")
        except Exception as e:  # noqa: BLE001
            common.say(f"cleanup problem: {e}. Check `cdesk exp ls` / `cdesk exp prune`.")
        raise
    if code not in (0, None):
        sys.exit(code)


def exp_status(rec: dict) -> dict:
    """An experiment's live state: the VM reports its phase and exit code without SSH."""
    vm = records.describe(rec) if rec.get("vm") else None
    ga = records.guest(rec) if vm else {}
    cost = None
    if vm and rec.get("instance_id"):
        cost = round(costs.cost_now(rec, record=False)["total"], 4)
    exit_code = ga.get("exit", rec.get("exit"))
    return {
        "id": rec["id"],
        "name": rec["name"],
        "state": rec["state"],
        "vm": vm["status"].lower() if vm else ("gone" if rec.get("vm") else None),
        "phase": ga.get("exp") or rec.get("status"),
        "exit": int(exit_code) if str(exit_code).lstrip("-").isdigit() else None,
        "machine": (rec.get("spec") or {}).get("machine"),
        "deadline": rec.get("deadline"),
        "cost_usd": cost,
        "results": rec["dest"],
    }


def cmd_status(a) -> None:
    s = exp_status(records.load(a.id))
    if a.json:
        return emit(s)
    for k, v in s.items():
        print(f"{k:9} {v}")


def cmd_attach(a) -> None:
    rec = records.load(a.id)
    if rec["state"] in ("done", "pruned") or (rec["state"] == "failed" and not records.describe(rec)):
        print(f"{rec['id']} already finished ({rec['status']}); results in {rec['dest']}")
        return
    log = Path(rec["dest"]) / "stdout.log"
    if log.exists():
        tail = log.read_bytes()[-4000:].decode("utf-8", errors="replace").splitlines()[1:]
        print("\n".join(tail[-30:]))
    rec["state"] = "running" if rec.get("uploaded") else rec["state"]
    records.save(rec)
    code = _interactive_drive(rec)
    if code not in (0, None):
        sys.exit(code)


def _rows(recs: list[dict], live: dict, limit: int) -> list[dict]:
    live = dict(live)
    rows = []
    for rec in recs[:limit]:
        v = live.pop(rec.get("vm"), None) if rec.get("vm") else None
        vm = (v or {}).get("status", "-").lower()
        if rec["state"] in ("running", "detached", "booting", "uploading") and not v:
            vm = "gone"
        cost = None
        if v and rec.get("instance_id"):
            hours = (util.now() - dt.datetime.fromisoformat(rec["created"])).total_seconds() / 3600
            cost = round(hours * rec["rates"]["fixed_hr"], 4)
        rows.append(
            {
                "id": rec["id"],
                "name": rec["name"],
                "state": rec["state"],
                "vm": vm,
                "machine": (rec.get("spec") or {}).get("machine"),
                "started": rec["started"],
                "cost_usd": cost,
                "status": rec.get("status", ""),
                "results": rec.get("dest"),
            }
        )
    for name, v in live.items():
        rows.append(
            {
                "id": None,
                "name": name,
                "state": "unknown",
                "vm": v["status"].lower(),
                "machine": v["machineType"].rsplit("/", 1)[-1],
                "started": None,
                "cost_usd": None,
                "status": "no local record: `cdesk exp prune --all` removes it",
                "results": None,
            }
        )
    return rows


def cmd_ls(a) -> None:
    project = gcp.active_project()
    live = {
        v["name"]: v
        for v in gcp.gcloud(
            "compute", "instances", "list", f"--filter=labels.{config.KIND_KEY}={config.KIND_EXP}", project=project
        )
        or []
    }
    rows = _rows(records.records(), live, a.limit)
    if a.json:
        return emit(rows)
    if not rows:
        print("no experiments yet. Start with:  cdesk exp init")
        return
    print(f"{'id':26} {'state':10} {'vm':11} {'machine':16} {'started':16} {'cost~':>7}  status")
    for r in rows:
        start = dt.datetime.fromisoformat(r["started"]).astimezone().strftime("%Y-%m-%d %H:%M") if r["started"] else ""
        cost = f"{r['cost_usd']:.3f}" if r["cost_usd"] is not None else ""
        print(
            f"{r['id'] or '(unknown)':26} {r['state']:10} {r['vm']:11} {r['machine'] or '-':16} {start:16} "
            f"{cost:>7}  {r['status']}"
        )
    if any(r["state"] == "detached" for r in rows):
        print("\nreattach with: cdesk exp attach <id>")


def cmd_logs(a) -> None:
    rec = records.load(a.id)
    log = Path(rec["dest"]) / ("setup.log" if a.setup else "stdout.log")
    if not log.exists():
        util.die(f"no {log.name} yet ({log})")
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    print("\n".join(lines[-a.n :]))


def cmd_stop(a) -> None:
    rec = records.load(a.id)
    if not confirm(f"Stop {rec['id']} now, collect what exists and delete its VM?", a.yes):
        return
    runner.abort(rec)


def cmd_prune(a) -> None:
    project = gcp.active_project()
    live = {
        v["name"]: v
        for v in gcp.gcloud(
            "compute", "instances", "list", f"--filter=labels.{config.KIND_KEY}={config.KIND_EXP}", project=project
        )
        or []
    }
    by_vm = {r.get("vm"): r for r in records.records() if r.get("vm")}
    if a.id:
        rec = records.load(a.id)
        targets = [rec.get("vm")] if rec.get("vm") in live else []
        if not targets:
            print(f"{rec['id']}: its VM is already gone.")
    elif a.all:
        targets = list(live)
    else:  # safe default: VMs that are powered off, finished, or unknown to this PC
        targets = [
            n
            for n, v in live.items()
            if v["status"] in ("TERMINATED", "STOPPED", "SUSPENDED")
            or n not in by_vm
            or by_vm[n].get("state") in ("done", "failed")
        ]
    if not targets:
        print("nothing to prune." + (" (running experiments are kept; --all deletes those too)" if live else ""))
        if not live:
            plan = desktop.plan_down(project, include_exps=True)
            if plan["items"] and not plan["vms"]:
                print("leftover network: " + ", ".join(plan["items"]))
                if confirm("Delete it?", a.yes):
                    desktop.execute_down(plan)
        return
    print("will delete (outputs on those VMs are NOT collected; use `exp attach` for that):")
    for n in targets:
        print(f"  - {n} ({live[n]['status'].lower()})")
    if not confirm("Delete?", a.yes):
        return
    for n in targets:
        rec = by_vm.get(n) or {
            "id": n,
            "vm": n,
            "project": project,
            "zone": live[n]["zone"].rsplit("/", 1)[-1],
            "instance_id": None,
        }
        if rec.get("job"):
            rec.update(state="pruned" if rec.get("state") not in ("done", "failed") else rec["state"])
            records.save(rec)
        runner.prune(rec, "pruned")


def add(sub) -> None:
    p = sub.add_parser(
        "exp",
        help="run an experiment on a throwaway VM from a TOML spec",
        description=runner.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    es = p.add_subparsers(dest="exp_cmd", required=True)
    s = es.add_parser("init", help="write an example experiment.toml")
    s.add_argument("dir", nargs="?")
    s.set_defaults(fn=cmd_init)
    s = es.add_parser("run", help="plan, create, run, stream, collect, prune")
    s.add_argument("spec")
    s.add_argument("--dry-run", action="store_true", help="show the plan and price; create nothing")
    s.add_argument("-v", "--verbose", action="store_true", help="with --dry-run: list the files to upload")
    s.add_argument("--detach", action="store_true", help="start it and return (attach later)")
    s.add_argument("--json", action="store_true", help="with --dry-run or --detach: JSON result, no prompts")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(fn=cmd_run)
    s = es.add_parser("ls", help="experiments, their VMs and state")
    s.add_argument("--limit", type=int, default=30)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_ls)
    s = es.add_parser("status", help="live phase and exit code from the VM (no SSH)")
    s.add_argument("id")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    s = es.add_parser("attach", help="resume streaming; collect + prune when it ends")
    s.add_argument("id")
    s.set_defaults(fn=cmd_attach)
    s = es.add_parser("logs", help="print the local copy of its stdout (or --setup log)")
    s.add_argument("id")
    s.add_argument("-n", type=int, default=200)
    s.add_argument("--setup", action="store_true")
    s.set_defaults(fn=cmd_logs)
    s = es.add_parser("stop", help="stop the job now, collect what exists, delete its VM")
    s.add_argument("id")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(fn=cmd_stop)
    s = es.add_parser("prune", help="delete powered-off/finished/unknown experiment VMs (or one ID, or --all)")
    s.add_argument("id", nargs="?")
    s.add_argument("--all", action="store_true", help="also running experiments")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(fn=cmd_prune)
