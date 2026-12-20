"""`cdesk storage ...`: storage profiles."""

from __future__ import annotations

from .. import config, gcp, pricing, state, storage, util
from .term import ask, confirm, emit, fmt_bytes


def cmd_ls(a) -> None:
    rows = storage.describe_all(gcp.active_project())
    if a.json:
        return emit(rows)
    if not rows:
        print(f"no storage profiles. Create one: cdesk storage create NAME --region {config.DEFAULT_REGION}")
        return
    print(f"{'profile':20} {'region':14} {'home':>10} {'cloud':>10} {'$/month':>8}  state")
    for p in rows:
        st = "IN USE" if p["in_use"] else ("ok" if p["ok"] else "broken (delete and recreate)")
        print(
            f"{p['name']:20} {p['region']:14} {fmt_bytes(p['home_bytes']):>10} "
            f"{fmt_bytes(p['cloud_bytes']):>10} {p['month_usd']:8.3f}  {st}"
        )
    print(f"\nStandard storage, list price; downloads to this PC cost ~${rows[0]['egress_gib']:.3f}/GiB.")


def cmd_create(a) -> None:
    project = gcp.active_project()
    region = a.region or state.prefs().get("region") or config.DEFAULT_REGION
    price = pricing.gcs_price(region) or 0
    print(
        f"create profile {a.name!r} in {region}: 2 buckets + 1 service account. "
        f"Storage ${price:.4f}/GiB-month; empty costs nothing. No backups."
    )
    if confirm("Create it?", a.yes):
        storage.create(project, a.name, region)


def cmd_rm(a) -> None:
    project = gcp.active_project()
    p = storage.get(project, a.name)
    print(
        f"DELETE profile {p['name']!r} ({p['region']}): gs://{p['home']}, gs://{p['cloud']}, {p['sa']}.\n"
        "Every file in both buckets is deleted for good; there are no backups."
    )
    if ask(f"Type the profile name ({p['name']}) to confirm: ") != p["name"]:
        print("not deleted.")
        return
    storage.delete(project, p["name"])


def cmd_pull(a) -> None:
    project = gcp.active_project()
    name = storage.check_name(a.name)
    p = next((x for x in storage.describe_all(project) if x["name"] == name), None) or util.die(f"no profile {name!r}")
    parts = storage.PARTS if a.part == "both" else (a.part,)
    gib = sum(p[f"{x}_bytes"] or 0 for x in parts) / 2**30
    print(
        f"copy {gib:.2f} GiB of {p['name']} ({', '.join(parts)}) to {a.to or storage.default_pull_dir(name)}: "
        f"≈ ${gib * p['egress_gib']:.2f} internet egress"
    )
    if confirm("Go?", a.yes):
        storage.pull(project, name, a.part, a.to)


def add(sub) -> None:
    s = sub.add_parser("storage", help="storage profiles: persistent home + cloud folder")
    ss = s.add_subparsers(dest="scmd", required=True)
    x = ss.add_parser("ls", help="profiles with sizes and monthly cost")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ls)
    x = ss.add_parser("create", help="create a profile (2 buckets + a service account) in a region")
    x.add_argument("name")
    x.add_argument("--region")
    x.add_argument("-y", "--yes", action="store_true")
    x.set_defaults(fn=cmd_create)
    x = ss.add_parser("rm", help="delete a profile and ALL its files (type the name to confirm)")
    x.add_argument("name")
    x.set_defaults(fn=cmd_rm)
    x = ss.add_parser("pull", help="copy a profile's files to this PC (costs egress)")
    x.add_argument("name")
    x.add_argument("--part", choices=["home", "cloud", "both"], default="both")
    x.add_argument("--to", help="folder (default: ~/Downloads/cdesk-NAME)")
    x.add_argument("-y", "--yes", action="store_true")
    x.set_defaults(fn=cmd_pull)
