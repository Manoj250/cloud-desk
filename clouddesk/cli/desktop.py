"""Desktop commands: prices, up, watch, status, connect, pin, allow-ip, logs, history, down."""

from __future__ import annotations

import time

from .. import compute, config, costs, desktop, gcp, image, moonlight, pricing, state, storage, util
from .prompt import confirm, egress_dest, pick

SETUP_TIMEOUT = 25 * 60


def _profile(project: str, name: str | None, region: str | None) -> dict | None:
    if not name or name == "none":
        return None
    p = storage.get(project, name)
    if region and region != p["region"]:
        util.die(f"profile {p['name']!r} lives in {p['region']}; drop --region or pick that region")
    return storage.for_launch(project, p["name"], p["region"])


def _pick_spec(project: str, region: str, a, skus, dest) -> pricing.Spec:
    specs = [s for s in compute.machine_specs(project, region, a.gpu, a.spot) if pricing.rates(skus, region, s, dest)]
    if not specs:
        util.die(f"no {a.gpu if a.gpu != 'none' else 'E2'} machines priced in {region}")
    if a.machine:
        return next((s for s in specs if s.machine == a.machine), None) or util.die(f"{a.machine} not offered")
    labels = [
        f"{s.machine:18} {s.vcpu:3} vCPU {s.ram_gb:6g} GB   ${pricing.rates(skus, region, s, dest)['fixed_hr']:.4f}/hr"
        for s in specs
    ]
    default = next((i for i, s in enumerate(specs, 1) if s.machine == "e2-standard-4"), 1)
    return specs[pick("Machine:", labels, default)]


def _wait_ready(st: dict) -> str | None:
    t0, last = time.time(), None
    while time.time() - t0 < SETUP_TIMEOUT:
        s = compute.guest_status(st)
        if s and s != last:
            util.log(f"  setup: {s}")
            last = s
        if s == "ready" or (s or "").startswith("failed"):
            break
        time.sleep(15)
    return last


def cmd_up(a) -> None:
    project = gcp.active_project()
    skus = pricing.catalog()
    dest = egress_dest()
    profile = _profile(project, a.profile, a.region)
    img = image.resolve(project, a.image)
    util.log(f"image: {img or 'plain Ubuntu (everything installs at boot)'}")
    rgs = compute.regions(project)
    region = (
        (profile or {}).get("region")
        or a.region
        or rgs[
            pick(
                "Region:",
                [compute.region_label(r) for r in rgs],
                rgs.index(config.DEFAULT_REGION) + 1 if config.DEFAULT_REGION in rgs else 1,
            )
        ]
    )
    spec = _pick_spec(project, region, a, skus, dest)
    r = pricing.rates(skus, region, spec, dest, a.disk)
    for w in compute.quota_warnings(project, region, spec):
        print("WARNING:", w)
    print(
        f"\n{spec.machine} in {region}, {'SPOT' if spec.spot else 'on-demand'}: ${r['fixed_hr']:.4f}/hr "
        f"+ egress ${r['egress_gib']:.3f}/GiB (~${pricing.egress_gib_per_hr(a.mbps) * r['egress_gib']:.2f}/hr "
        f"at {a.mbps} Mbps); auto-deletes after {a.hours}h"
    )
    if not confirm("Create it?", a.yes):
        return
    st = desktop.launch(
        project,
        region,
        spec,
        a.hours,
        a.res,
        a.my_ip or compute.my_ip(),
        dest,
        a.zone,
        wine=not a.no_wine,
        mbps=a.mbps,
        profile=profile,
        image=img,
        disk_gb=a.disk,
    )
    if _wait_ready(st) == "ready":
        util.log(moonlight.connect_help(st))
    cmd_watch(a)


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
            _down(desktop.plan_down(st["project"]), skip_sync=False)


def _down(plan: dict, skip_sync: bool) -> None:
    try:
        desktop.execute_down(plan, skip_sync=skip_sync)
    except desktop.SyncFailed as e:
        util.die(f"{e}\n  force: cdesk down --skip-sync")


def cmd_down(a) -> None:
    st = state.load()
    plan = desktop.plan_down((st or {}).get("project") or gcp.active_project(), include_exps=a.all)
    if plan["kept_exps"]:
        print(
            f"keeping {len(plan['kept_exps'])} experiment/image-build VM(s) and the network they use: "
            f"{', '.join(plan['kept_exps'])}  (--all deletes them too)"
        )
    if not plan["items"]:
        print("nothing to delete." if not plan["kept_exps"] else "no desktop resources to delete.")
        state.clear()
        return
    print(f"project {plan['project']}: will delete ONLY:")
    for i in plan["items"]:
        print("  -", i)
    if plan["final_sync"] and not a.skip_sync:
        print(f"  (first: final sync of your home to profile {plan['final_sync']!r})")
    if confirm("Delete them?", a.yes):
        _down(plan, a.skip_sync)


def cmd_prices(a) -> None:
    project = gcp.active_project()
    skus = pricing.catalog(a.refresh)
    dest = egress_dest()
    for spot in (False, True):
        spec = compute.find_spec(project, "us-central1", a.machine, a.gpu, spot)
        rows = sorted((r["fixed_hr"], rg) for rg in config.REGION_NAMES if (r := pricing.rates(skus, rg, spec, dest)))
        print(f"\n{a.machine} ({spec.vcpu} vCPU/{spec.ram_gb:g} GB) {'Spot' if spot else 'on-demand'}:")
        for hr, rg in rows[:10]:
            print(f"  {compute.region_label(rg):34} ${hr:.4f}/hr")


def cmd_history(a) -> None:
    rows = costs.history_rows()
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
    st = state.need()
    vm = compute.describe_vm(st)
    if not vm:
        print("no VM running.")
        return
    print(
        f"{config.VM} {vm['status']} in {st['zone']}, IP {compute.external_ip(vm)}, setup: {compute.guest_status(st)}"
    )
    print(costs.cost_now(st)["line"])


def add(sub) -> None:
    s = sub.add_parser("prices", help="cheapest regions for a machine (creates nothing)")
    s.add_argument("--machine", default="e2-standard-4")
    s.add_argument("--gpu", choices=list(config.GPUS), default="none")
    s.add_argument("--refresh", action="store_true")
    s.set_defaults(fn=cmd_prices)

    s = sub.add_parser("up", help="pick region and machine, create the desktop VM, then tick costs")
    s.add_argument("--region")
    s.add_argument("--zone")
    s.add_argument("--machine", help="e.g. e2-standard-4 (menu if omitted)")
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
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser("watch", help="cost ticker for the running desktop")
    s.add_argument("--every", type=float, default=10)
    s.set_defaults(fn=cmd_watch)
    sub.add_parser("status", help="the running desktop and its cost so far").set_defaults(fn=cmd_status)
    sub.add_parser("history", help="past sessions: specs, time, traffic, estimated cost").set_defaults(fn=cmd_history)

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
    s.set_defaults(fn=cmd_down)
