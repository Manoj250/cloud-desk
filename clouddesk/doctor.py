"""Checks that everything cloud-desk needs is in place, each with a fix."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass

from . import config, gcp, image, moonlight, util

APIS = {
    "compute.googleapis.com": (True, "VMs, disks, networks"),
    "monitoring.googleapis.com": (False, "traffic numbers for cost estimates"),
    "cloudbilling.googleapis.com": (False, "billing checks and live prices"),
}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    fix: str = ""
    required: bool = True


def _run(name: str, fn: Callable[[], Check], required: bool = True) -> Check:
    try:
        return fn()
    except (util.CdeskError, OSError, KeyError, ValueError) as e:
        return Check(name, False, str(e).splitlines()[0][:200], required=required)


def _python() -> Check:
    v = sys.version_info
    return Check("python", v >= (3, 11), f"{v.major}.{v.minor}", "install Python 3.11 or newer")


def _gcloud() -> Check:
    return Check(
        "gcloud",
        bool(gcp.GCLOUD),
        gcp.GCLOUD or "not on PATH",
        "install the Google Cloud CLI: https://cloud.google.com/sdk/docs/install",
    )


def _account() -> Check:
    acc = gcp.gcloud("auth", "list", "--filter=status:ACTIVE") or []
    return Check("gcloud login", bool(acc), acc[0]["account"] if acc else "no active account", "gcloud auth login")


def _project() -> Check:
    p = gcp.active_project()
    src = "CDESK_PROJECT" if config.env("CDESK_PROJECT") else "gcloud default (set CDESK_PROJECT in .env)"
    gcp.gcloud("projects", "describe", p)
    return Check("project", True, f"{p} ({src})")


def _billing() -> Check:
    b = gcp.gcloud("billing", "projects", "describe", gcp.active_project()) or {}
    return Check(
        "billing",
        bool(b.get("billingEnabled")),
        "enabled" if b.get("billingEnabled") else "not linked",
        "link a billing account: https://console.cloud.google.com/billing",
    )


def _apis() -> list[Check]:
    p = gcp.active_project()
    on = {s["config"]["name"] for s in gcp.gcloud("services", "list", "--enabled", project=p) or []}
    return [
        Check(f"api {api}", api in on, why, f"gcloud services enable {api} --project {p}", required=req)
        for api, (req, why) in APIS.items()
    ]


def _gpu_quota() -> Check:
    q = gcp.gcloud("compute", "project-info", "describe", project=gcp.active_project()) or {}
    limit = next((x["limit"] for x in q.get("quotas", []) if x["metric"] == "GPUS_ALL_REGIONS"), 0)
    return Check(
        "gpu quota",
        limit >= 1,
        f"GPUS_ALL_REGIONS = {limit:g}",
        "request GPUS_ALL_REGIONS >= 1 in Cloud Console > IAM & Admin > Quotas (only for GPU launches)",
        required=False,
    )


def _image() -> Check:
    new = image.newest(gcp.active_project())
    if not new:
        return Check(
            "desktop image",
            False,
            "none: launches install everything at boot (5-8 min)",
            "cdesk image build",
            required=False,
        )
    i = image.info(new)
    return Check(
        "desktop image",
        not i["stale"],
        f"{i['name']}" + (f" (stale: {'; '.join(i['stale'])})" if i["stale"] else ""),
        "cdesk image build",
        required=False,
    )


def _billing_now() -> Check:
    vms = (
        gcp.gcloud(
            "compute",
            "instances",
            "list",
            f"--filter=labels.{config.LABEL_KEY}={config.LABEL_VAL}",
            project=gcp.active_project(),
        )
        or []
    )
    names = ", ".join(f"{v['name']} ({v['status'].lower()})" for v in vms)
    return Check(
        "running VMs", not vms, names or "none", "cdesk down (desktop) / cdesk exp prune (experiments)", required=False
    )


def _moonlight() -> Check:
    path = moonlight.exe()
    return Check(
        "moonlight", bool(path), path or "not found", "install Moonlight: https://moonlight-stream.org", required=False
    )


def _ssh() -> Check:
    from .exp import ssh

    return Check("ssh (experiments)", True, ssh.ssh_exe(), required=False)


def run_all() -> list[Check]:
    checks = [_python(), _gcloud()]
    if not checks[-1].ok:
        return checks
    checks.append(_run("gcloud login", _account))
    if not checks[-1].ok:
        return checks
    checks.append(_run("project", _project))
    if not checks[-1].ok:
        checks[-1].fix = "set CDESK_PROJECT in .env to a project you can access"
        return checks
    checks += [
        _run("billing", _billing),
        *_apis(),
        _run("gpu quota", _gpu_quota, False),
        _run("desktop image", _image, False),
        _run("running VMs", _billing_now, False),
        _moonlight(),
        _run("ssh (experiments)", _ssh, False),
    ]
    return checks


def as_dicts(checks: list[Check]) -> list[dict]:
    return [asdict(c) for c in checks]
