"""Desktop commands: prices, up, wait, watch, status, connect, pin, allow-ip, logs, history, down."""

from __future__ import annotations

import time
from dataclasses import asdict

from .. import compute, config, costs, desktop, gcp, image, moonlight, pricing, state, storage, util
from .term import confirm, egress_dest, emit, pick, profile_password

SETUP_TIMEOUT_MIN = 25
VM_ATTRS = ("wine", "apps", "packages", "sync", "sync-last", "home-bytes", "image")
COST_KEYS = ("hours", "fixed", "egress", "egress_gib", "ingress_gib", "total", "left_min")


def _profile(project: str, name: str | None, region: str | None, interactive: bool, dry_run: bool) -> dict | None:
    if not name or name == "none":
        return None
    p = storage.get(project, name)
    if region and region != p["region"]:
        util.die(f"profile {p['name']!r} lives in {p['region']}; drop --region or pick that region")
    if dry_run:
        return storage.resolve(project, p["name"], p["region"])
    password = profile_password(project, p["name"], interactive)
    return storage.for_launch(project, p["name"], p["region"], password)


def _region(project: str, wanted: str | None, profile: dict | None, interactive: bool) -> str:
    if profile:
        return profile["region"]
    if wanted or not interactive:
        return wanted or config.DEFAULT_REGION
    rgs = compute.regions(project)
    default = rgs.index(config.DEFAULT_REGION) + 1 if config.DEFAULT_REGION in rgs else 1
    return rgs[pick("Region:", [compute.region_label(r) for r in rgs], default)]


def _spec(project: str, region: str, a, skus, dest, interactive: bool) -> pricing.Spec:
    specs = [s for s in compute.machine_specs(project, region, a.gpu, a.spot) if pricing.rates(skus, region, s, dest)]
    if not specs:
        util.die(f"no {a.gpu if a.gpu != 'none' else 'E2'} machines priced in {region}")
    machine = a.machine or (None if interactive else config.DEFAULT_MACHINE[a.gpu])
    if machine:
        found = next((s for s in specs if s.machine == machine), None)
        return found or util.die(f"{machine} is not offered in {region}")
    labels = [
        f"{s.machine:18} {s.vcpu:3} vCPU {s.ram_gb:6g} GB   ${pricing.rates(skus, region, s, dest)['fixed_hr']:.4f}/hr"
        for s in specs
    ]
    default = next((i for i, s in enumerate(specs, 1) if s.machine == config.DEFAULT_MACHINE[a.gpu]), 1)
    return specs[pick("Machine:", labels, default)]


def plan_up(a) -> dict:
    """What `up` would create and its price; prompts only in an interactive run."""
    interactive = not (a.yes or a.dry_run or a.json)
    project = gcp.active_project()
    skus = pricing.catalog()
    dest = egress_dest(interactive)
    profile = _profile(project, a.profile, a.region, interactive, a.dry_run)
    region = _region(project, a.region, profile, interactive)
    spec = _spec(project, region, a, skus, dest, interactive)
    rates = pricing.rates(skus, region, spec, dest, a.disk)
    return {
        "project": project,
        "region": region,
        "spec": spec,
        "rates": rates,
        "dest": dest,
        "profile": profile,
        "image": image.resolve(project, a.image),
        "warnings": compute.quota_warnings(project, region, spec),
        "stream_hr": pricing.egress_gib_per_hr(a.mbps) * rates["egress_gib"],
    }


def plan_json(p: dict, a) -> dict:
    return {
        "project": p["project"],
        "region": p["region"],
        **asdict(p["spec"]),
        "profile": (p["profile"] or {}).get("name"),
        "image": p["image"],
        "disk_gb": a.disk,
        "hours": a.hours,
        "fixed_hr": p["rates"]["fixed_hr"],
        "egress_gib": p["rates"]["egress_gib"],
        "stream_hr": p["stream_hr"],
        "max_fixed_usd": round(p["rates"]["fixed_hr"] * a.hours, 4),
        "warnings": p["warnings"],
    }


def wait_ready(st: dict, timeout_min: float = SETUP_TIMEOUT_MIN) -> str | None:
    """Follow the VM's setup until ready or failed; returns the last status ("gone" if the VM disappeared)."""
    t0, last = time.time(), None
    while time.time() - t0 < timeout_min * 60:
        s = compute.guest_status(st)
        if s and s != last:
            util.log(f"  setup: {s}")
            last = s
        if s == "ready" or (s or "").startswith("failed"):
            break
        if not compute.describe_vm(st):
            return "gone"
        time.sleep(15)
    return last


def session_status(st: dict | None) -> dict:
    """The running desktop as data."""
    vm = compute.describe_vm(st) if st else None
    if not vm:
        return {"running": False}
    ga = compute.guest_attrs(st)
    c = costs.cost_now(st)
    return {
        "running": True,
        "vm": config.VM,
        "status": vm["status"],
        "zone": st["zone"],
        "region": st["region"],
        "ip": compute.external_ip(vm),
        "setup": ga.get("status"),
        **{k: ga.get(k) for k in VM_ATTRS},
        "gpu_driver": ga.get("gpu"),
        "machine": st["spec"]["machine"],
        "gpu": st["spec"]["gpu"],
        "spot": st["spec"]["spot"],
        "profile": (st.get("profile") or {}).get("name"),
        "image_name": st.get("image"),
        "created": st["created"],
        "deadline": st.get("deadline"),
        "cost": {k: c[k] for k in COST_KEYS},
    }


def _finish_setup(st: dict, a) -> None:
    last = wait_ready(st, a.timeout)
    if a.json:
        emit(session_status(st))
    elif last == "ready":
        util.log(moonlight.connect_help(st))
    if last != "ready":
        raise util.SetupFailed(f"desktop setup did not finish: {last or 'no status yet'} (see: cdesk logs)")


def cmd_up(a) -> None:
    p = plan_up(a)
    spec, r = p["spec"], p["rates"]
    if a.json and a.dry_run:
        return emit(plan_json(p, a))
    for w in p["warnings"]:
        util.log(f"WARNING: {w}")
    util.log(f"image: {p['image'] or 'plain Ubuntu (everything installs at boot)'}")
    util.log(
        f"{spec.machine} in {p['region']}, {'SPOT' if spec.spot else 'on-demand'}: ${r['fixed_hr']:.4f}/hr "
        f"+ egress ${r['egress_gib']:.3f}/GiB (~${p['stream_hr']:.2f}/hr at {a.mbps} Mbps); "
        f"auto-deletes after {a.hours}h"
    )
    if a.dry_run or not confirm("Create it?", a.yes or a.json):
        return
    st = desktop.launch(
        p["project"],
        p["region"],
        spec,
        a.hours,
        a.res,
        a.my_ip or compute.my_ip(),
        p["dest"],
        a.zone,
        wine=not a.no_wine,
        mbps=a.mbps,
        profile=p["profile"],
        image=p["image"],
        disk_gb=a.disk,
    )
    _finish_setup(st, a)
    if not (a.no_watch or a.json):
        cmd_watch(a)


def cmd_wait(a) -> None:
    _finish_setup(state.need(), a)


def cmd_watch(a) -> None:
    st = state.need()
    util.log(f"cost ticker every {a.every:g} min (Ctrl+C to stop)")
    try:
        while True:
            if not compute.describe_vm(st):
                costs.finalize_gone(st)
                util.log("VM no longer exists. Run `cdesk down` to remove the leftover (free) network.")
                return
            util.log(costs.cost_now(st)["line"])
            time.sleep(a.every * 60)
    except KeyboardInterrupt:
        if confirm("\nTear everything down now?"):
            desktop.execute_down(desktop.plan_down(st["project"]))


def cmd_down(a) -> None:
    st = state.load()
    plan = desktop.plan_down((st or {}).get("project") or gcp.active_project(), include_exps=a.all)
    summary = {k: plan[k] for k in ("project", "items", "kept_exps", "final_sync")}
    if a.dry_run:
        if a.json:
            return emit(summary)
        print("\n".join(["would delete:", *plan["items"]]) if plan["items"] else "nothing to delete.")
        return
    if plan["kept_exps"]:
        util.log(
            f"keeping {len(plan['kept_exps'])} experiment/image-build VM(s) and the network they use: "
            f"{', '.join(plan['kept_exps'])}  (--all deletes them too)"
        )
    if not plan["items"]:
        util.log("nothing to delete." if not plan["kept_exps"] else "no desktop resources to delete.")
        state.clear()
        if a.json:
            emit({**summary, "deleted": True})
        return
    util.log(f"project {plan['project']}: will delete ONLY:\n" + "\n".join(f"  - {i}" for i in plan["items"]))
    if plan["final_sync"] and not a.skip_sync:
        util.log(f"  (first: final sync of your home to profile {plan['final_sync']!r})")
    if not confirm("Delete them?", a.yes):
        return
    try:
        ok = desktop.execute_down(plan, skip_sync=a.skip_sync)
    except desktop.SyncFailed as e:
        e.args = (f"{e}\n  force (loses changes since the last sync): cdesk down --skip-sync -y",)
        raise
    if a.json:
        emit({**summary, "deleted": ok})
    if not ok:
        util.die("teardown incomplete: something is still present (see above)")


def cmd_prices(a) -> None:
    project = gcp.active_project()
    skus = pricing.catalog(a.refresh)
    dest = egress_dest(not a.json)
    out = {"machine": a.machine, "gpu": a.gpu}
    for spot in (False, True):
        spec = compute.find_spec(project, "us-central1", a.machine, a.gpu, spot)
        rows = sorted((r["fixed_hr"], rg) for rg in config.REGION_NAMES if (r := pricing.rates(skus, rg, spec, dest)))
        out["spot" if spot else "on_demand"] = [{"region": rg, "fixed_hr": hr} for hr, rg in rows[: a.limit]]
        if not a.json:
            print(f"\n{a.machine} ({spec.vcpu} vCPU/{spec.ram_gb:g} GB) {'Spot' if spot else 'on-demand'}:")
            for hr, rg in rows[: a.limit]:
                print(f"  {compute.region_label(rg):34} ${hr:.4f}/hr")
    if a.json:
        emit(out)


def cmd_history(a) -> None:
    rows = costs.history_rows()
    if a.json:
        return emit(rows)
    if not rows:
        print("no sessions recorded yet.")
        return
    print(
        f"{'#':>3} {'started':16} {'what':18} {'region':12} {'machine':15} {'gpu':6} {'type':9} {'time':>6} "
        f"{'out GiB':>7} {'in GiB':>7} {'est $':>7}  status"
    )
    for r in rows:
        what = "desktop" if r["kind"] == "desktop" else f"{r['kind']} {r['name']}"
        print(
            f"{r['id']:>3} {r['date']:16} {what[:18]:18} {r['region']:12} {r['machine']:15} {r['gpu']:6} "
            f"{r['type']:9} {r['duration']:>6} {r['out']:>7} {r['in']:>7} {r['total']:7.3f}  {r['status']}"
        )
    print(
        f"\n{len(rows)} sessions, estimated total ${sum(r['total'] for r in rows):.2f} "
        "(list-price estimate; your real bill is in Cloud Billing)"
    )


def cmd_status(a) -> None:
    s = session_status(state.load())
    if a.json:
        return emit(s)
    if not s["running"]:
        print("no desktop running.")
        return
    sync = f", sync: {s['sync']}" if s.get("sync") else ""
    print(f"{s['vm']} {s['status']} in {s['zone']}, IP {s['ip']}, setup: {s['setup']}{sync}")
    c = s["cost"]
    print(f"up {c['hours']:.2f} h, ~${c['total']:.3f} so far")


def add(sub) -> None:
    s = sub.add_parser("prices", help="cheapest regions for a machine (creates nothing)")
    s.add_argument("--machine", default="e2-standard-4")
    s.add_argument("--gpu", choices=list(config.GPUS), default="none")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--refresh", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_prices)

    s = sub.add_parser("up", help="create the desktop VM, wait until ready, then tick costs")
    s.add_argument("--region", help=f"default {config.DEFAULT_REGION} (menu when interactive)")
    s.add_argument("--zone")
    s.add_argument("--machine", help="e.g. e2-standard-4 (menu when interactive)")
    s.add_argument("--gpu", choices=list(config.GPUS), default="none")
    s.add_argument("--spot", action="store_true", help="cheaper; Google can reclaim it any time")
    s.add_argument("--hours", type=int, default=4, help="auto-delete after N hours")
    s.add_argument("--res", default="1280x720")
    s.add_argument("--no-wine", action="store_true", help="plain Ubuntu only: skip installing Wine")
    s.add_argument("--my-ip", help="the IP allowed to stream (default: detected)")
    s.add_argument("--every", type=float, default=10, help="cost ticker minutes")
    s.add_argument("--mbps", type=int, default=config.STREAM_MBPS, help="stream bitrate")
    s.add_argument("--profile", help="storage profile (default: none, a throwaway desktop)")
    s.add_argument("--image", default="auto", help="auto (newest cdesk image), none (plain Ubuntu), or a name")
    s.add_argument("--disk", type=int, default=config.DISK_GB, help="boot disk GB")
    s.add_argument("--timeout", type=float, default=SETUP_TIMEOUT_MIN, help="minutes to wait for setup")
    s.add_argument("--dry-run", action="store_true", help="show machine, price and warnings; create nothing")
    s.add_argument("--no-watch", action="store_true", help="return once ready instead of ticking costs")
    s.add_argument("--json", action="store_true", help="no prompts, no ticker; prints the result as JSON")
    s.add_argument("-y", "--yes", action="store_true", help="no prompts: defaults for region and machine")
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser("wait", help="wait until the desktop's setup is ready (exit 2 if it failed)")
    s.add_argument("--timeout", type=float, default=SETUP_TIMEOUT_MIN, help="minutes")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_wait)
    s = sub.add_parser("watch", help="cost ticker for the running desktop")
    s.add_argument("--every", type=float, default=10)
    s.set_defaults(fn=cmd_watch)
    s = sub.add_parser("status", help="the running desktop and its cost so far")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("history", help="past sessions: specs, time, traffic, estimated cost")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_history)

    s = sub.add_parser("connect", help="open the desktop in Moonlight (pairs once, then no PIN)")
    s.add_argument("--no-stream", action="store_true", help="only check pairing")
    s.add_argument("--mbps", type=int, help="bitrate for this stream")
    s.set_defaults(fn=lambda a: print(moonlight.connect(state.need(), stream=not a.no_stream, mbps=a.mbps)))
    s = sub.add_parser("pin", help="pair Moonlight with the 4-digit PIN it shows")
    s.add_argument("pin")
    s.set_defaults(fn=lambda a: print(moonlight.pair(state.need(), a.pin)))
    s = sub.add_parser("allow-ip", help="point the stream firewall at your current IP")
    s.add_argument("ip", nargs="?")
    s.set_defaults(fn=lambda a: compute.set_stream_ip(state.need()["project"], a.ip or compute.my_ip()))
    sub.add_parser("logs", help="the VM's setup log").set_defaults(fn=lambda a: print(compute.serial_log(state.need())))

    s = sub.add_parser("down", help="delete everything cloud-desk created (not profiles or images), then verify")
    s.add_argument("-y", "--yes", action="store_true")
    s.add_argument("--all", action="store_true", help="also delete experiment and image-build VMs")
    s.add_argument("--skip-sync", action="store_true", help="don't wait for the final home sync (loses changes)")
    s.add_argument("--dry-run", action="store_true", help="list what would be deleted")
    s.add_argument("--json", action="store_true", help="JSON result; still needs -y to delete")
    s.set_defaults(fn=cmd_down)
