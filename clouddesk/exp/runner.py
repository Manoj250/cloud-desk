"""Running an experiment: create the VM, upload, start, follow, collect, delete.

The VM is never left billing by accident: it deletes itself at max_hours; after a normal end this PC
collects the outputs and deletes it; if this PC goes away, the VM waits linger_minutes for a collector,
then powers itself off. A reclaimed spot VM is recreated (up to `retries`) with the outputs synced so far.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import tarfile
import threading
import time
from dataclasses import asdict
from pathlib import Path

from .. import compute, config, costs, desktop, gcp, pricing, state, util
from . import bundle, common, jobspec, records, ssh, stream


def create_vm(rec: dict, spec: pricing.Spec, r: dict) -> None:
    j = rec["job"]
    project, region = rec["project"], rec["region"]
    compute.ensure_network(project, region)
    d = common.EXP_DIR / rec["id"]
    pubfile = d / "ssh-keys.txt"
    pubfile.write_text(f"{common.USER}:{rec['pubkey']}\n", encoding="ascii", newline="\n")
    rec["vm"] = f"{config.PREFIX}-exp-{rec['id']}" + (f"-a{rec['attempt']}" if rec["attempt"] > 1 else "")
    g = config.GPUS.get(spec.gpu)
    zones = [j["zone"]] if j["zone"] else compute.zones_for(project, region, spec.gpu)
    if not zones:
        util.die(f"no zone in {region} offers {spec.gpu}")

    def args(_zone: str) -> list[str]:
        return [
            f"--machine-type={spec.machine}",
            f"--image-family={j['image']}",
            f"--image-project={j['image_project']}",
            f"--boot-disk-size={j['disk_gb']}GB",
            "--boot-disk-type=pd-balanced",
            "--boot-disk-auto-delete",
            f"--network={config.NETWORK}",
            f"--subnet={compute.subnet_name(region)}",
            f"--labels={config.LABEL_KEY}={config.LABEL_VAL},{config.KIND_KEY}={config.KIND_EXP}",
            "--no-service-account",
            "--no-scopes",
            compute.metadata_arg(
                {"enable-guest-attributes": "TRUE", "enable-oslogin": "FALSE", "block-project-ssh-keys": "TRUE"}
            ),
            f"--metadata-from-file=ssh-keys={pubfile}",
            f"--max-run-duration={max(30, int(j['max_hours'] * 60))}m",
            "--instance-termination-action=DELETE",
            *compute.gpu_args(spec.gpu, spec.gpu_count),
            *(["--provisioning-model=SPOT"] if spec.spot else []),
        ]

    what = (
        f"{spec.machine}{', ' + str(spec.gpu_count) + 'x ' + g['label'] if g else ''}, "
        f"{'spot' if spec.spot else 'on-demand'}"
    )
    vm = compute.create_in_zones(project, rec["vm"], zones, args, what)
    created = util.now()
    rec.update(
        zone=vm["zone"].rsplit("/", 1)[-1],
        instance_id=vm["id"],
        created=created.isoformat(),
        deadline=(created + dt.timedelta(hours=j["max_hours"])).isoformat(),
        spec=asdict(spec),
        rates=r,
        state="booting",
        status="booting",
        uploaded=False,
    )
    rec["instances"].append(vm["id"])
    records.save(rec)
    costs.record_launch(rec)
    common.say(
        f"VM up, billing started (${r['fixed_hr']:.4f}/hr). Hard cap: auto-deletes at "
        f"{dt.datetime.fromisoformat(rec['deadline']).astimezone():%H:%M}."
    )


def launch_attempt(rec: dict, skus, dest_region_price: str | None) -> None:
    j = rec["job"]
    spot = rec.get("spot_now", j["spot"])
    spec, r = jobspec.resolve_machine(j, rec["project"], skus, dest_region_price, spot=spot)
    try:
        create_vm(rec, spec, r)
    except compute.NoCapacity:
        if spot and j["fallback_on_demand"]:
            common.say("no spot capacity anywhere in the region: falling back to on-demand (fallback_on_demand)")
            rec["spot_now"] = False
            spec, r = jobspec.resolve_machine(j, rec["project"], skus, dest_region_price, spot=False)
            create_vm(rec, spec, r)
        else:
            raise


class Streamer(threading.Thread):
    """Follows run.log on the VM from where the local copy ends (so reattaching never repeats lines)."""

    def __init__(self, conn: ssh.Conn, rec: dict, hub: stream.Hub):
        super().__init__(daemon=True)
        self.conn, self.rec, self.hub = conn, rec, hub
        self.local = Path(rec["dest"]) / "stdout.log"
        self.stop = threading.Event()
        self.p: subprocess.Popen | None = None
        self.wlock = threading.Lock()

    def offset(self) -> int:
        return self.local.stat().st_size if self.local.exists() else 0

    def feed(self, data: bytes) -> None:
        with self.wlock, open(self.local, "ab") as f:
            f.write(data)
        for line in data.decode("utf-8", errors="replace").splitlines():
            print(line, flush=True)
            self.hub.emit("line", line=line)

    def run(self):
        while not self.stop.is_set():
            try:
                self.p = self.conn.popen(f"tail -c +{self.offset() + 1} -F {common.RLOG}/run.log 2>/dev/null")
                for line in iter(self.p.stdout.readline, b""):
                    if self.stop.is_set():
                        break
                    if line.endswith(b"\n"):
                        self.feed(line)
                    else:  # partial last line when tail dies: finish() fetches it whole
                        break
                self.p.kill()
            except Exception:  # noqa: BLE001  (tunnel hiccup: retry)
                pass
            self.stop.wait(3)

    def finish(self) -> None:
        """Stop following, then fetch whatever is left (non-follow tail) so nothing is lost."""
        self.stop.set()
        if self.p:
            self.p.kill()
        self.join(timeout=5)
        r = self.conn.run(f"tail -c +{self.offset() + 1} {common.RLOG}/run.log", timeout=120)
        if r.returncode == 0 and r.stdout:
            self.feed(r.stdout)


def pull_outputs(rec: dict, conn: ssh.Conn, final: bool) -> int:
    j = rec["job"]
    if not j["outputs"]:
        return 0
    dest = Path(rec["dest"])
    tmp = dest / ".pull.tgz"
    # Globs -> a de-duplicated list of files (a matched folder is expanded, so nothing is packed twice);
    # a plain name that doesn't exist is skipped by the -f/-d tests.
    cmd = (
        f"cd {common.WORKDIR} && shopt -s globstar nullglob dotglob && f=({' '.join(j['outputs'])}) && "
        f'L=$(mktemp) && {{ for x in "${{f[@]}}"; do if [ -d "$x" ]; then find "$x" -type f -print0; '
        f'elif [ -f "$x" ]; then printf \'%s\\0\' "$x"; fi; done; }} | sort -zu > "$L"; '
        f'[ -s "$L" ] && tar czf - --ignore-failed-read --null --no-recursion -T "$L" 2>/dev/null; '
        f'rc=$?; rm -f "$L"; exit $rc'
    )
    with open(tmp, "w+b") as fh:
        r = conn.run(cmd, stdout=fh, timeout=None)
    try:
        if r.returncode not in (0, 1) or tmp.stat().st_size == 0:
            if final:
                common.say("no output files matched " + ", ".join(j["outputs"]))
            return 0
        with tarfile.open(tmp, "r:gz") as tf:
            members = [m for m in tf.getmembers() if m.isfile()]
            if not members:
                if final:
                    common.say("no output files matched " + ", ".join(j["outputs"]))
                return 0
            tf.extractall(dest / "outputs", filter="data")
        total = sum(m.size for m in members)
        common.say(
            f"{'collected' if final else 'synced'} {len(members)} output file(s), {common.human(total)} -> "
            f"{dest / 'outputs'}"
        )
        return len(members)
    except (tarfile.TarError, EOFError, OSError) as e:
        common.say(f"output {'collect' if final else 'sync'} failed: {e}")
        return 0
    finally:
        tmp.unlink(missing_ok=True)


def upload_and_start(rec: dict, conn: ssh.Conn) -> None:
    d = common.EXP_DIR / rec["id"]
    r = conn.run(f"test -f {common.WORKDIR}/.cdesk/started", timeout=60)
    if r.returncode == 0:
        rec["uploaded"] = True
        return  # reattach: already running
    rec["state"] = "uploading"
    records.save(rec)
    n, size = bundle.build_bundle(rec, d / "bundle.tgz")
    common.say(f"uploading {n} files ({common.human(size)}) ...")
    with open(d / "bundle.tgz", "rb") as fh:
        r = conn.run(
            f"sudo install -d -o {common.USER} -g {common.USER} {common.WORKDIR} && "
            f"tar xzf - -C {common.WORKDIR} --no-same-owner",
            stdin=fh,
            timeout=None,
        )
    if r.returncode != 0:
        util.die(f"upload failed: {r.stderr.decode(errors='replace').strip()[-400:]}")
    (d / "bundle.tgz").unlink(missing_ok=True)
    r = conn.run(
        f"sudo touch {common.WORKDIR}/.cdesk/started && sudo systemd-run --unit=cdesk-exp --collect "
        f"--description='cloud-desk experiment' /bin/bash {common.WORKDIR}/.cdesk/runner.sh",
        timeout=60,
    )
    if r.returncode != 0:
        util.die(f"could not start the runner: {r.stderr.decode(errors='replace').strip()[-400:]}")
    rec.update(uploaded=True, state="running")
    records.save(rec)
    common.say("started.")


def _terminal(status: str | None) -> bool:
    return bool(status) and (status == "done" or status.startswith("failed"))


def follow(rec: dict, conn: ssh.Conn, hub: stream.Hub) -> str:
    """Stream until the job ends ("done"/"failed: ...") or the VM disappears ("gone")."""
    j = rec["job"]
    s = Streamer(conn, rec, hub)
    s.start()
    last_sync = last_cost = time.time()
    try:
        while True:
            time.sleep(10)
            vm = records.describe(rec)
            if not vm or vm.get("status") in ("STOPPING", "TERMINATED", "SUSPENDED"):
                ga = records.guest(rec) if vm else {}
                if _terminal(ga.get("exp")):
                    return ga["exp"]
                return "gone"
            st = records.guest(rec).get("exp") or "booting"
            if st != rec.get("status"):
                rec["status"] = st
                records.save(rec)
                hub.emit("status", status=st)
            if _terminal(st):
                return st
            if j["sync_minutes"] and st == "running" and time.time() - last_sync > j["sync_minutes"] * 60:
                pull_outputs(rec, conn, final=False)
                last_sync = time.time()
            if time.time() - last_cost > 300:
                try:
                    c = costs.cost_now(rec)
                    common.say(f"{rec['status']} | {c['line']}")
                except Exception:  # noqa: BLE001
                    pass
                last_cost = time.time()
    finally:
        s.finish()


def fetch_output(rec: dict, conn: ssh.Conn) -> None:
    """Append the part of the VM's run.log not yet in stdout.log (all of it if the run was never attached)."""
    local = Path(rec["dest"]) / "stdout.log"
    offset = local.stat().st_size if local.exists() else 0
    r = conn.run(f"tail -c +{offset + 1} {common.RLOG}/run.log", timeout=120)
    if r.returncode == 0 and r.stdout:
        with open(local, "ab") as f:
            f.write(r.stdout)


def collect(rec: dict, conn: ssh.Conn, status: str) -> dict:
    dest = Path(rec["dest"])
    pull_outputs(rec, conn, final=True)
    fetch_output(rec, conn)
    r = conn.run(f"cat {common.RLOG}/setup.log", timeout=120)
    if r.returncode == 0:
        (dest / "setup.log").write_bytes(r.stdout)
    r = conn.run(f"cat {common.WORKDIR}/.cdesk/exit", timeout=60)
    code = int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().lstrip(b"-").isdigit() else None
    conn.run(f"touch {common.WORKDIR}/.cdesk/collected", timeout=60)  # tells the VM's linger loop we're done
    return {"exit": code, "status": status}


def write_result(rec: dict, extra: dict) -> None:
    dest = Path(rec["dest"])
    started = dt.datetime.fromisoformat(rec["started"])
    end = util.now()
    try:
        c = costs.cost_now(rec, end, record=False) if rec.get("instance_id") else {"total": 0}
    except Exception:  # noqa: BLE001
        c = {"total": None}
    files = (
        sorted(p.relative_to(dest / "outputs").as_posix() for p in (dest / "outputs").rglob("*") if p.is_file())
        if (dest / "outputs").exists()
        else []
    )
    res = {
        "name": rec["name"],
        "id": rec["id"],
        **extra,
        "machine": rec["spec"]["machine"],
        "gpu": rec["spec"]["gpu"],
        "spot": rec["spec"]["spot"],
        "region": rec["region"],
        "attempts": rec["attempt"],
        "started": rec["started"],
        "ended": end.isoformat(),
        "wall_minutes": round((end - started).total_seconds() / 60, 1),
        "est_cost_usd_last_vm": round(c["total"], 4) if c.get("total") is not None else None,
        "outputs": files,
    }
    (dest / "result.json").write_text(json.dumps(res, indent=2), encoding="utf-8")


def prune(rec: dict, reason: str) -> None:
    """Delete this experiment's VM (if any), then the cdesk network if nothing else of ours uses it."""
    project = rec["project"]
    vm = records.describe(rec) if rec.get("vm") else None
    if vm:
        records.close_history(rec, reason)
        common.say(f"deleting {rec['vm']} ...")
        gcp.gcloud(
            "compute", "instances", "delete", rec["vm"], f"--zone={rec['zone']}", project=project, fmt_json=False
        )
    if rec.get("vm") and records.describe(rec):
        common.say(f"WARNING: {rec['vm']} still exists; run `cdesk exp prune {rec['id']}`")
        return
    plan = desktop.plan_down(project, include_exps=True)
    if plan["vms"]:
        common.say(f"VM deleted; the cdesk network stays for: {', '.join(v['name'] for v in plan['vms'])}")
    elif plan["items"]:
        desktop.execute_down(plan)  # network, subnets, firewall rules; verifies nothing is left
    else:
        common.say("verified: nothing created by cloud-desk remains.")


def drive(rec: dict, hub: stream.Hub) -> int | None:
    """Create/resume the VM, run, follow, collect, prune. Handles spot reclaims and stopped VMs."""
    j = rec["job"]
    skus = pricing.catalog()
    price_dest = (state.prefs()).get("egress_dest")
    while True:
        if not rec.get("instance_id"):
            launch_attempt(rec, skus, price_dest)
        vm = records.describe(rec)
        if vm and vm.get("status") in ("TERMINATED", "STOPPED", "SUSPENDED"):
            common.say("VM is powered off (run finished, nobody collected): starting it to fetch the results ...")
            gcp.gcloud(
                "compute",
                "instances",
                "start",
                rec["vm"],
                f"--zone={rec['zone']}",
                project=rec["project"],
                fmt_json=False,
            )
            vm = records.describe(rec)
            restarted = True
        else:
            restarted = False
        conn = ssh.Conn(rec)
        try:
            if vm:
                common.say("waiting for SSH ..." if not rec.get("uploaded") else "connecting ...")
                conn.wait_ready()
                if restarted:  # its linger loop is gone: power off again in 30 min if this attach dies
                    conn.run("sudo systemd-run --on-active=30min /bin/systemctl poweroff", timeout=60)
                upload_and_start(rec, conn)
                done_file = conn.run(f"cat {common.WORKDIR}/.cdesk/status", timeout=60)
                status = done_file.stdout.decode(errors="replace").strip() if done_file.returncode == 0 else ""
                if not _terminal(status):
                    active = conn.run("systemctl is-active --quiet cdesk-exp", timeout=60).returncode == 0
                    if not active and rec.get("state") == "running" and status not in ("", "booting"):
                        status = f"failed: interrupted (VM stopped during '{status}')"
                    else:
                        status = follow(rec, conn, hub)
            else:
                status = "gone"
            if status != "gone":
                rec["state"] = "collecting"
                records.save(rec)
                res = collect(rec, conn, status)
                rec.update(state="done" if status == "done" else "failed", status=status, exit=res["exit"])
                write_result(rec, res)
                records.save(rec)
                hub.emit("end", exit=res["exit"], status=status, outputs=str(Path(rec["dest"])))
                prune(rec, f"experiment {status}")
                common.say(f"{status} (exit {res['exit']}). Results: {rec['dest']}")
                return res["exit"]
        finally:
            conn.close()
        # ---- the VM vanished before the job ended
        past_cap = util.now() >= dt.datetime.fromisoformat(rec["deadline"]) - dt.timedelta(minutes=1)
        spot_now = rec["spec"]["spot"]
        if past_cap:
            reason = f"hit max_hours={j['max_hours']} (VM auto-deleted)"
        elif spot_now:
            reason = "spot VM reclaimed by Google"
        else:
            reason = "VM disappeared (deleted elsewhere?)"
        records.close_history(rec, reason)
        hub.emit("status", status=reason)
        if spot_now and not past_cap and rec["attempt"] <= j["retries"]:
            rec["attempt"] += 1
            rec.update(instance_id=None, uploaded=False, status="relaunching")
            records.save(rec)
            common.say(
                f"{reason}: relaunching (attempt {rec['attempt']}/{j['retries'] + 1}); outputs synced so far are "
                "restored into the workdir, CDESK_ATTEMPT/CDESK_RESUMED tell your job."
            )
            continue
        rec.update(state="failed", status=f"failed: {reason}", exit=None)
        write_result(rec, {"exit": None, "status": f"failed: {reason}"})
        records.save(rec)
        hub.emit("end", exit=None, status=rec["status"], outputs=rec["dest"])
        prune(rec, reason)
        common.say(f"failed: {reason}. Whatever was synced is in {rec['dest']}")
        return None


def abort(rec: dict) -> None:
    vm = records.describe(rec) if rec.get("instance_id") else None
    if vm and vm.get("status") == "RUNNING":
        conn = ssh.Conn(rec)
        try:
            common.say("stopping the job ...")
            conn.run("sudo systemctl stop cdesk-exp", timeout=90, tries=1)
            res = collect(rec, conn, "aborted")
        except util.CdeskError as e:
            common.say(f"(could not collect: {e})")
            res = {"exit": None, "status": "aborted"}
        finally:
            conn.close()
        write_result(rec, res)
    rec.update(state="failed", status="aborted")
    records.save(rec)
    prune(rec, "aborted")
