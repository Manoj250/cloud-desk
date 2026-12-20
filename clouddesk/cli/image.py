"""`cdesk image ...`: the pre-installed desktop image."""

from __future__ import annotations

from .. import config, gcp, image, state
from .term import confirm, emit


def cmd_ls(a) -> None:
    rows = image.describe_all(gcp.active_project())
    if a.json:
        return emit(rows)
    if not rows:
        print("no cdesk image yet: launches install everything at boot. Build one: cdesk image build")
        return
    for i in rows:
        print(
            f"{i['name']}  {i['status']}  built {i['created']} ({i['age_days']:g} d)  {i['location']}  "
            f"{i['archive_gib']:.1f} GiB ≈ ${i['month_usd']:.2f}/month"
        )
        for s in i["stale"]:
            print(f"    stale: {s}  ->  cdesk image build")


def cmd_build(a) -> None:
    project = gcp.active_project()
    region = a.region or state.prefs().get("region") or config.DEFAULT_REGION
    est = image.estimate(project, region)
    print(
        f"build a cdesk image in {region}: spot {image.BUILD_MACHINE} + T4 at ≈ ${est['rates']['fixed_hr']:.3f}/hr "
        f"for ~20-30 min (≈ ${est['est_usd']:.2f}); storing it ≈ ${est['price_gib_mo']:.3f}/GiB-month "
        "(about 4 GiB). Installing Steam accepts Valve's license."
    )
    if confirm("Build it?", a.yes):
        image.build(project, region, a.zone)


def cmd_rm(a) -> None:
    if confirm(f"Delete image {a.name}?", a.yes):
        image.delete(gcp.active_project(), a.name)


def add(sub) -> None:
    s = sub.add_parser("image", help="the pre-installed desktop image (fast launches)")
    ss = s.add_subparsers(dest="icmd", required=True)
    x = ss.add_parser("ls", help="images with age, size, monthly cost, staleness")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ls)
    x = ss.add_parser("build", help="build a new image on a spot T4 (~25 min); keeps only the newest")
    x.add_argument("--region")
    x.add_argument("--zone")
    x.add_argument("-y", "--yes", action="store_true")
    x.set_defaults(fn=cmd_build)
    x = ss.add_parser("rm", help="delete an image")
    x.add_argument("name")
    x.add_argument("-y", "--yes", action="store_true")
    x.set_defaults(fn=cmd_rm)
