"""The desktop VM: launch, final home sync, and teardown of everything cloud-desk created."""

from __future__ import annotations

import datetime as dt
import re
import secrets
import time
from dataclasses import asdict
from pathlib import Path

from . import compute, config, costs, gcp, moonlight, pricing, scripts, state, storage, util

FINAL_SYNC_TIMEOUT = 15 * 60
UBUNTU = ["--image-family=ubuntu-2404-lts-amd64", "--image-project=ubuntu-os-cloud"]


class SyncFailed(util.CdeskError):
    """The final home sync did not finish, so the VM was kept."""

    exit_code = 3


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="ascii", newline="\n")
    return path


def _sunshine_files(meta: Path, ident: dict) -> dict[str, Path]:
    """Sunshine's fixed identity, plus this PC's Moonlight certificate so it is trusted without a PIN."""
    files = {
        "sunshine-cert": _write(meta / "cert.pem", ident["cert"]),
        "sunshine-key": _write(meta / "key.pem", ident["key"]),
    }
    client = moonlight.client_cert()
    if client:
        files["sunshine-client-cert"] = _write(meta / "client.pem", client.strip() + "\n")
    return files


def _image_disk(project: str, image: str | None, disk_gb: int) -> int:
    if image:
        img = gcp.gcloud("compute", "images", "describe", image, project=project, check=False)
        if not img or img.get("status") != "READY":
            util.die(f"image {image} is not available (see: cdesk image ls)")
        disk_gb = max(disk_gb, int(img.get("diskSizeGb", 0)))
    if not 20 <= disk_gb <= 2000:
        util.die(f"disk size {disk_gb} GB is out of range (20-2000)")
    return disk_gb


def launch(
    project: str,
    region: str,
    spec: pricing.Spec,
    hours: int,
    res: str,
    ip: str,
    dest: str | None,
    zone: str | None = None,
    wine: bool = True,
    mbps: int = config.STREAM_MBPS,
    profile: dict | None = None,
    image: str | None = None,
    disk_gb: int = config.DISK_GB,
) -> dict:
    """Create the desktop VM and record the session.

    profile: from storage.for_launch, or None for a throwaway desktop.
    image: a cdesk image name, or None for plain Ubuntu (everything installs at boot).
    """
    st = state.load()
    if st and compute.describe_vm(st):
        util.die(f"{config.VM} already exists in {st['zone']}; tear it down first")
    if st:
        costs.finalize_gone(st)
    if profile and profile.get("region") != region:
        util.die(f"profile {profile['name']!r} lives in {profile['region']}; launch the VM there")
    if not re.fullmatch(r"\d{3,4}x\d{3,4}", res):
        util.die(f"bad resolution {res!r}")
    disk_gb = _image_disk(project, image, int(disk_gb))
    r = pricing.rates(pricing.catalog(), region, spec, dest, disk_gb)
    if not r:
        util.die(f"{spec.machine}{' + ' + spec.gpu if spec.gpu != 'none' else ''} has no price in {region}")
    compute.ensure_network(project, region, ip)

    meta = config.STATE_DIR / "meta"
    meta.mkdir(parents=True, exist_ok=True)
    ident = moonlight.identity()
    files = _sunshine_files(meta, ident)
    sun_user, sun_pass = "desk", secrets.token_urlsafe(18)
    values = {
        "enable-guest-attributes": "TRUE",
        "block-project-ssh-keys": "TRUE",
        "cdesk-res": res,
        "cdesk-wine": int(wine),
        "cdesk-gpu": "nvidia" if config.GPUS.get(spec.gpu) else "none",
        "sunshine-uniqueid": ident["uniqueid"],
        "sunshine-user": sun_user,
        "sunshine-pass": sun_pass,
        "sunshine-deb-url": config.SUNSHINE_DEB,
        "sunshine-deb-sha256": config.SUNSHINE_SHA256,
        "cdesk-recipe": scripts.recipe_hash(),
    }
    identity_args = ["--no-service-account", "--no-scopes"]
    if profile:
        files["shutdown-script"] = _write(meta / "shutdown.sh", scripts.SHUTDOWN_SCRIPT)
        values.update(
            {
                "cdesk-profile": profile["name"],
                "cdesk-home-bucket": profile["home"],
                "cdesk-cloud-bucket": profile["cloud"],
            }
        )
        identity_args = [f"--service-account={profile['sa']}", f"--scopes={storage.SCOPE}"]
    meta_files = scripts.metadata_files() + "".join(f",{k}={v}" for k, v in files.items())

    def args(_zone: str) -> list[str]:
        return [
            f"--machine-type={spec.machine}",
            *([f"--image={image}", f"--image-project={project}"] if image else UBUNTU),
            f"--boot-disk-size={disk_gb}GB",
            "--boot-disk-type=pd-balanced",
            "--boot-disk-auto-delete",
            f"--network={config.NETWORK}",
            f"--subnet={compute.subnet_name(region)}",
            f"--labels={config.LABEL_KEY}={config.LABEL_VAL}",
            *identity_args,
            f"--metadata-from-file={meta_files}",
            compute.metadata_arg(values),
            f"--max-run-duration={hours}h",
            "--instance-termination-action=DELETE",
            *compute.gpu_args(spec.gpu, spec.gpu_count),
            *(["--provisioning-model=SPOT"] if spec.spot else []),
        ]

    g = config.GPUS.get(spec.gpu)
    what = f"{spec.machine}{', ' + g['label'] if g else ''}, {'spot' if spec.spot else 'on-demand'}"
    vm = compute.create_in_zones(
        project, config.VM, [zone] if zone else compute.zones_for(project, region, spec.gpu), args, what
    )
    created = util.now()
    st = {
        "project": project,
        "region": region,
        "zone": vm["zone"].rsplit("/", 1)[-1],
        "instance_id": vm["id"],
        "created": created.isoformat(),
        "deadline": (created + dt.timedelta(hours=hours)).isoformat(),
        "spec": asdict(spec),
        "rates": r,
        "res": res,
        "wine": wine,
        "mbps": int(mbps),
        "sunshine_user": sun_user,
        "sunshine_pass": sun_pass,
        "sunshine_uniqueid": ident["uniqueid"],
        "profile": profile,
        "image": image,
        "disk_gb": disk_gb,
    }
    state.save(st)
    costs.record_launch(st)
    util.log(f"VM created; billing has started. Public IP: {compute.external_ip(vm) or '?'}")
    if profile:
        util.log(
            f"storage profile {profile['name']!r}: home restores from gs://{profile['home']}, "
            f"~/Cloud is gs://{profile['cloud']}"
        )
    util.log(
        "starting from the cdesk image (about 1-2 min) ..."
        if image
        else "installing the desktop on the VM (about 5-8 min, longer with a GPU driver) ..."
    )
    return st


# ---------------------------------------------------------------------------- teardown
def plan_down(project: str, include_exps: bool = False) -> dict:
    """Everything cloud-desk created (by label, name prefix and its own network).

    Experiment and image-builder VMs are kept unless include_exps; while any remain, so does the network.
    Storage profiles and images are never part of a teardown.
    """
    allvms = [
        v
        for v in gcp.gcloud(
            "compute", "instances", "list", f"--filter=labels.{config.LABEL_KEY}={config.LABEL_VAL}", project=project
        )
        or []
        if v["name"].startswith(f"{config.PREFIX}-")
    ]
    kept = [] if include_exps else [v for v in allvms if compute.is_exp_vm(v) or compute.is_builder_vm(v)]
    vms = [v for v in allvms if v not in kept]
    fws, subs, net = [], [], None
    if not kept:
        fws = [
            f
            for f in gcp.gcloud("compute", "firewall-rules", "list", project=project) or []
            if f["name"].startswith(f"{config.PREFIX}-") and f["network"].endswith(f"/networks/{config.NETWORK}")
        ]
        subs = [
            s
            for s in gcp.gcloud(
                "compute", "networks", "subnets", "list", f"--network={config.NETWORK}", project=project, check=False
            )
            or []
            if s["name"].startswith(f"{config.PREFIX}-subnet-")
        ]
        net = gcp.gcloud("compute", "networks", "describe", config.NETWORK, project=project, check=False)
        if net and net.get("description") != config.NET_DESC:
            net = None
    disks = [
        d
        for d in gcp.gcloud("compute", "disks", "list", f"--filter=name~^{config.PREFIX}-", project=project) or []
        if not d.get("users") and (d["name"] == config.VM or include_exps)
    ]
    items = (
        [f"VM {v['name']} ({v['zone'].rsplit('/', 1)[-1]})" for v in vms]
        + [f"orphan disk {d['name']}" for d in disks]
        + [f"firewall rule {f['name']}" for f in fws]
        + [f"subnet {s['name']}" for s in subs]
        + ([f"network {config.NETWORK}"] if net else [])
    )
    st = state.load()
    syncs = bool(st and st.get("profile") and any(v.get("id") == st.get("instance_id") for v in vms))
    return {
        "project": project,
        "vms": vms,
        "disks": disks,
        "fws": fws,
        "subs": subs,
        "net": bool(net),
        "items": items,
        "include_exps": include_exps,
        "kept_exps": [v["name"] for v in kept],
        "final_sync": st["profile"]["name"] if syncs else None,
    }


def final_sync(st: dict, timeout: float = FINAL_SYNC_TIMEOUT, poll: float = 5) -> None:
    """Ask the VM to close the desktop and upload the home folder; raise SyncFailed rather than lose data.

    The request is metadata cdesk-final-sync=<nonce>; the VM answers in guest attribute cdesk/final.
    """
    nonce = secrets.token_hex(4)
    util.log("final sync: closing the desktop and uploading your home folder ...")
    gcp.gcloud(
        "compute",
        "instances",
        "add-metadata",
        config.VM,
        f"--zone={st['zone']}",
        f"--metadata=cdesk-final-sync={nonce}",
        project=st["project"],
        fmt_json=False,
    )
    t0, last = time.time(), None
    while time.time() - t0 < timeout:
        ga = compute.guest_attrs(st)
        s, fin = ga.get("sync"), ga.get("final") or ""
        if s and s != last:
            util.log(f"  sync: {s}")
            last = s
        if fin == f"done {nonce}":
            util.log("final sync done: your home folder is saved in the profile.")
            return
        if fin == f"failed {nonce}":
            raise SyncFailed(
                f"final sync failed ({last}). The VM is kept so nothing is lost. Retry Tear down, "
                "or force it (changes since the last sync are lost)."
            )
        time.sleep(poll)
    raise SyncFailed(
        f"final sync did not finish in {timeout / 60:.0f} min ({last}). The VM is kept; retry, "
        "or force the teardown (changes since the last sync are lost)."
    )


def _sync_before_delete(st: dict, vm: dict, skip_sync: bool) -> None:
    if skip_sync:
        util.log("skipping the final sync (forced): changes since the last sync are lost.")
    elif vm.get("status") == "RUNNING" and compute.guest_status(st) == "ready":
        final_sync(st)
    else:
        util.log("no final sync: the desktop never became ready, so there is nothing new to save.")


def _delete(plan: dict) -> None:
    project = plan["project"]
    for v in plan["vms"]:
        util.log(f"deleting VM {v['name']} (its boot disk goes with it) ...")
        gcp.gcloud(
            "compute",
            "instances",
            "delete",
            v["name"],
            f"--zone={v['zone'].rsplit('/', 1)[-1]}",
            project=project,
            fmt_json=False,
        )
        if compute.is_exp_vm(v):
            _exp_vm_deleted(v)
    for d in plan["disks"]:
        util.log(f"deleting orphan disk {d['name']} ...")
        gcp.gcloud(
            "compute",
            "disks",
            "delete",
            d["name"],
            f"--zone={d['zone'].rsplit('/', 1)[-1]}",
            project=project,
            fmt_json=False,
        )
    for f in plan["fws"]:
        util.log(f"deleting firewall rule {f['name']} ...")
        gcp.gcloud("compute", "firewall-rules", "delete", f["name"], project=project, fmt_json=False)
    for s in plan["subs"]:
        util.log(f"deleting subnet {s['name']} ...")
        gcp.gcloud(
            "compute",
            "networks",
            "subnets",
            "delete",
            s["name"],
            f"--region={s['region'].rsplit('/', 1)[-1]}",
            project=project,
            fmt_json=False,
        )
    if plan["net"]:
        util.log(f"deleting network {config.NETWORK} ...")
        gcp.gcloud("compute", "networks", "delete", config.NETWORK, project=project, fmt_json=False)


def execute_down(plan: dict, skip_sync: bool = False) -> bool:
    """Final sync (with a profile), close the session's cost, delete the plan's resources, then verify."""
    st = state.load()
    mine = next((v for v in plan["vms"] if st and v.get("id") == st.get("instance_id")), None)
    if mine and st.get("profile"):
        _sync_before_delete(st, mine, skip_sync)
    if mine:
        util.log("final " + costs.close(st, "teardown")["line"])
    elif st:
        costs.finalize_gone(st)
    _delete(plan)
    after = plan_down(plan["project"], plan.get("include_exps", False))
    if after["items"]:
        util.log("WARNING: still present: " + ", ".join(after["items"]))
        return False
    state.clear()
    if after["kept_exps"]:
        util.log(
            f"verified: desktop removed. Kept the network for {len(after['kept_exps'])} running "
            f"experiment/image-build VM(s): {', '.join(after['kept_exps'])} (it goes with the last one)."
        )
    else:
        util.log("verified: nothing created by cloud-desk remains. Nothing of ours is billing.")
    return True


def _exp_vm_deleted(v: dict) -> None:
    """Close an experiment's record when a full teardown removes its VM."""
    try:
        from . import experiments

        experiments.on_vm_deleted_elsewhere(v)
    except Exception as e:  # noqa: BLE001  (bookkeeping only; the teardown goes on)
        util.log(f"(experiment bookkeeping for {v.get('name')}: {e})")
