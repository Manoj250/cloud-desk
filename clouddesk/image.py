"""The desktop image: everything provision.sh installs, baked into a Compute Engine image.

A launch from it is ready in about a minute instead of installing for several. The image is built
on a spot T4 VM so the NVIDIA driver is installed and checked on a real GPU; only the newest
image is kept. It holds nothing personal: identity, passwords and profile credentials are per launch.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from dataclasses import asdict

from . import compute, config, costs, gcp, pricing, scripts, util

FAMILY = f"{config.PREFIX}-desktop"
BUILDER = f"{config.PREFIX}-imgbuild"
BUILD_MACHINE, BUILD_GPU = "n1-standard-4", "t4"
BUILD_DISK_GB = 24
BUILD_TIMEOUT = 75 * 60
BUILD_MAX_HOURS = 2
STALE_DAYS = 30
FAIL_LOG = config.STATE_DIR / "image-build-failed.log"


def sunshine_tag(url: str = config.SUNSHINE_DEB) -> str:
    """The pinned Sunshine version as a label value."""
    m = re.search(r"/download/v([^/]+)/", url)
    return re.sub(r"[^a-z0-9_-]", "-", (m.group(1) if m else "unknown").lower())[:63]


def stale_reasons(labels: dict, age_days: float, recipe: str, sunshine: str) -> list[str]:
    out = []
    if age_days > STALE_DAYS:
        out.append(f"{age_days:.0f} days old (security updates, Firefox)")
    if labels.get("cdesk-recipe") != recipe:
        out.append("provision.sh changed since it was built")
    if labels.get("cdesk-sunshine") != sunshine:
        out.append("cloud-desk now pins another Sunshine version")
    return out


def images(project: str) -> list[dict]:
    """cloud-desk's images, newest first."""
    out = [
        i
        for i in gcp.gcloud(
            "compute", "images", "list", f"--filter=family={FAMILY}", "--no-standard-images", project=project
        )
        or []
        if (i.get("labels") or {}).get(config.LABEL_KEY) == config.LABEL_VAL
    ]
    return sorted(out, key=lambda i: i.get("creationTimestamp", ""), reverse=True)


def newest(project: str) -> dict | None:
    return next((i for i in images(project) if i.get("status") == "READY"), None)


def resolve(project: str, choice: str | None) -> str | None:
    """Launch choice -> image name: "auto" is the newest cdesk image (or plain Ubuntu if none), "none" is plain."""
    if not choice or choice == "auto":
        return (newest(project) or {}).get("name")
    return None if choice == "none" else choice


def info(i: dict) -> dict:
    created = dt.datetime.fromisoformat(i["creationTimestamp"])
    age = (util.now() - created).total_seconds() / 86400
    loc = (i.get("storageLocations") or ["?"])[0]
    gib = int(i.get("archiveSizeBytes") or 0) / 2**30
    price = pricing.image_price(loc)
    return {
        "name": i["name"],
        "status": i.get("status"),
        "created": created.astimezone().strftime("%Y-%m-%d %H:%M"),
        "age_days": round(age, 1),
        "disk_gb": int(i.get("diskSizeGb") or 0),
        "archive_gib": round(gib, 2),
        "location": loc,
        "month_usd": gib * price,
        "price_gib_mo": price,
        "stale": stale_reasons(i.get("labels") or {}, age, scripts.recipe_hash(), sunshine_tag()),
    }


def describe_all(project: str) -> list[dict]:
    return [info(i) for i in images(project)]


def delete(project: str, name: str) -> None:
    if not any(i["name"] == name for i in images(project)):
        util.die(f"{name} is not a cloud-desk image (see: cdesk image ls)")
    util.log(f"deleting image {name} ...")
    gcp.gcloud("compute", "images", "delete", name, project=project, fmt_json=False)
    util.log(f"deleted {name}. (VMs already made from it are not affected.)")


def estimate(project: str, region: str) -> dict:
    """The builder's spec and hourly rate, for confirmation prompts."""
    spec = compute.find_spec(project, region, BUILD_MACHINE, BUILD_GPU, spot=True)
    r = pricing.rates(pricing.catalog(), region, spec, None, BUILD_DISK_GB) or util.die(f"no T4 price in {region}")
    return {"spec": spec, "rates": r, "est_usd": r["fixed_hr"] * 0.5, "price_gib_mo": pricing.image_price(region)}


# ------------------------------------------------------------------------------- build
def _delete_builder(project: str, zone: str) -> None:
    util.log(f"deleting the builder VM {BUILDER} (its disk goes with it) ...")
    gcp.gcloud(
        "compute", "instances", "delete", BUILDER, f"--zone={zone}", project=project, fmt_json=False, check=False
    )


def _remove_leftover_builder(project: str) -> None:
    for v in gcp.gcloud("compute", "instances", "list", f"--filter=name={BUILDER}", project=project) or []:
        util.log("removing a leftover builder VM first")
        _delete_builder(project, v["zone"].rsplit("/", 1)[-1])


def _create_builder(project: str, region: str, zone: str | None, recipe: str) -> dict:
    def args(_zone: str) -> list[str]:
        return [
            f"--machine-type={BUILD_MACHINE}",
            "--image-family=ubuntu-2404-lts-amd64",
            "--image-project=ubuntu-os-cloud",
            f"--boot-disk-size={BUILD_DISK_GB}GB",
            "--boot-disk-type=pd-balanced",
            "--boot-disk-auto-delete",
            f"--network={config.NETWORK}",
            f"--subnet={compute.subnet_name(region)}",
            f"--labels={config.LABEL_KEY}={config.LABEL_VAL},{config.KIND_KEY}={config.KIND_BUILDER}",
            "--no-service-account",
            "--no-scopes",
            f"--metadata-from-file={scripts.metadata_files()}",
            compute.metadata_arg(
                {
                    "enable-guest-attributes": "TRUE",
                    "block-project-ssh-keys": "TRUE",
                    "cdesk-mode": "image",
                    "cdesk-gpu": "nvidia",
                    "cdesk-recipe": recipe,
                    "sunshine-deb-url": config.SUNSHINE_DEB,
                    "sunshine-deb-sha256": config.SUNSHINE_SHA256,
                }
            ),
            f"--max-run-duration={BUILD_MAX_HOURS}h",
            "--instance-termination-action=DELETE",
            *compute.gpu_args(BUILD_GPU),
            "--provisioning-model=SPOT",
        ]

    zones = [zone] if zone else compute.zones_for(project, region, BUILD_GPU)
    return compute.create_in_zones(project, BUILDER, zones, args, f"{BUILD_MACHINE} + T4, spot")


def _wait_provisioned(st: dict) -> None:
    t0, last = time.time(), None
    while True:
        if time.time() - t0 > BUILD_TIMEOUT:
            util.die(f"the build took over {BUILD_TIMEOUT // 60} min")
        if not compute.describe_vm(st, BUILDER):
            util.die("the builder VM vanished (spot reclaim?); run the build again")
        s = compute.guest_attrs(st, BUILDER).get("status")
        if s and s != last:
            util.log(f"  build: {s}")
            last = s
        if s == "image-ready":
            return
        if s and s.startswith("failed"):
            util.die(f"image build {s}")
        time.sleep(15)


def _save_serial(st: dict) -> None:
    """Keep the builder's console log, which is deleted with the VM."""
    out = (
        gcp.gcloud(
            "compute",
            "instances",
            "get-serial-port-output",
            BUILDER,
            f"--zone={st['zone']}",
            project=st["project"],
            fmt_json=False,
            check=False,
        )
        or ""
    )
    if out:
        FAIL_LOG.write_text(out, encoding="utf-8")
        tail = [ln for ln in out.splitlines() if "startup-script" in ln][-25:]
        util.log(f"builder log saved to {FAIL_LOG}; last lines:\n" + "\n".join(tail))


def _snapshot(st: dict, name: str, region: str, recipe: str) -> dict:
    project, z = st["project"], st["zone"]
    util.log("stopping the builder to snapshot its disk ...")
    gcp.gcloud("compute", "instances", "stop", BUILDER, f"--zone={z}", project=project, fmt_json=False)
    util.log(f"creating image {name} (stored in {region}; a few minutes) ...")
    gcp.gcloud(
        "compute",
        "images",
        "create",
        name,
        f"--source-disk={BUILDER}",
        f"--source-disk-zone={z}",
        f"--family={FAMILY}",
        f"--storage-location={region}",
        f"--labels={config.LABEL_KEY}={config.LABEL_VAL},{config.KIND_KEY}=image,"
        f"cdesk-recipe={recipe},cdesk-sunshine={sunshine_tag()}",
        "--description=cloud-desk desktop image (rebuild: cdesk image build)",
        project=project,
        fmt_json=False,
    )
    img = gcp.gcloud("compute", "images", "describe", name, project=project, check=False)
    if not img or img.get("status") != "READY":
        util.die(f"image {name} is not READY ({(img or {}).get('status')})")
    return img


def build(project: str, region: str, zone: str | None = None) -> str:
    """Build a new image, delete the builder, then delete older images. Returns the image name."""
    est = estimate(project, region)
    for w in compute.quota_warnings(project, region, est["spec"]):
        util.log(f"WARNING: {w}")
    _remove_leftover_builder(project)
    compute.ensure_network(project, region)
    name = f"{FAMILY}-{util.now().strftime('%Y%m%d-%H%M')}"
    recipe = scripts.recipe_hash()
    vm = _create_builder(project, region, zone, recipe)
    created = util.now()
    st = {
        "project": project,
        "region": region,
        "zone": vm["zone"].rsplit("/", 1)[-1],
        "instance_id": vm["id"],
        "created": created.isoformat(),
        "deadline": (created + dt.timedelta(hours=BUILD_MAX_HOURS)).isoformat(),
        "spec": asdict(est["spec"]),
        "rates": est["rates"],
        "kind": config.KIND_BUILDER,
        "name": name,
    }
    costs.record_launch(st)
    util.log(f"builder running (≈ ${est['rates']['fixed_hr']:.3f}/hr); installing takes about 20-30 min ...")
    reason = "image build failed"
    try:
        _wait_provisioned(st)
        img = _snapshot(st, name, region, recipe)
        reason = "image built"
    finally:
        if reason != "image built":
            _save_serial(st)
        _delete_builder(project, st["zone"])
        try:
            costs.close(st, reason)
        except Exception as e:  # noqa: BLE001  (bookkeeping only)
            util.log(f"(history not saved: {e})")
    for i in images(project):
        if i["name"] != name:
            util.log(f"removing the previous image {i['name']} (only the newest is kept) ...")
            gcp.gcloud("compute", "images", "delete", i["name"], project=project, fmt_json=False, check=False)
    inf = info(img)
    util.log(
        f"image {name} ready: {inf['archive_gib']:.1f} GiB stored ≈ ${inf['month_usd']:.2f}/month. "
        "New desktop launches use it automatically."
    )
    return name
