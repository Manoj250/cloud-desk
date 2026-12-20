"""Compute Engine: regions, machine types, quotas, the isolated network and VM helpers."""

from __future__ import annotations

import re
import urllib.request
from collections.abc import Callable

from . import config, gcp, pricing, util

_cache: dict = {}
IPV4 = re.compile(r"\d+\.\d+\.\d+\.\d+")
STREAM_PORTS = "tcp:47984,tcp:47989,tcp:48010,udp:47998-48010"


def _region_info(project: str, refresh: bool = False) -> dict:
    """Every UP region with its zones and quotas (one API call, cached)."""
    if "rinfo" not in _cache or refresh:
        _cache["rinfo"] = {
            r["name"]: r for r in gcp.gcloud("compute", "regions", "list", project=project) if r.get("status") == "UP"
        }
    return _cache["rinfo"]


def regions(project: str) -> list[str]:
    return sorted(_region_info(project))


def region_label(r: str) -> str:
    return f"{r} ({config.REGION_NAMES[r]})" if r in config.REGION_NAMES else r


def zones_for(project: str, region: str, gpu: str = "none") -> list[str]:
    """Zones of `region`, limited to those that offer the GPU."""
    zones = sorted(z.rsplit("/", 1)[-1] for z in _region_info(project).get(region, {}).get("zones", []))
    g = config.GPUS.get(gpu)
    if g:
        key = ("accel", g["accel"])
        if key not in _cache:
            ats = gcp.gcloud("compute", "accelerator-types", "list", f"--filter=name={g['accel']}", project=project)
            _cache[key] = {a["zone"].rsplit("/", 1)[-1] for a in ats or []}
        zones = [z for z in zones if z in _cache[key]]
    return zones


def machine_specs(
    project: str, region: str, gpu: str = "none", spot: bool = False, family: str | None = None, max_vcpu: int = 48
) -> list[pricing.Spec]:
    """Machine types offered in any zone of the region (in the GPU's family), smallest first."""
    zones = zones_for(project, region, gpu)
    if not zones:
        return []
    fam = config.GPUS[gpu]["family"] if config.GPUS.get(gpu) else (family or "e2")
    if fam not in config.FAMILIES:
        util.die(f"machine family {fam!r} is not supported (known: {', '.join(config.FAMILIES)})")
    key = ("mt", region, fam, max_vcpu)
    if key not in _cache:
        mts = gcp.gcloud("compute", "machine-types", "list", f"--zones={','.join(zones)}", project=project)
        pat = re.compile(config.FAMILIES[fam]["types"])
        seen: dict[str, dict] = {}
        for m in mts or []:
            if pat.match(m["name"]) and m["guestCpus"] <= max_vcpu:
                seen.setdefault(m["name"], m)
        _cache[key] = list(seen.values())
    out = []
    for m in _cache[key]:
        acc = m.get("accelerators") or []
        count = acc[0]["guestAcceleratorCount"] if acc else (1 if config.GPUS.get(gpu) else 0)
        out.append(
            pricing.Spec(
                machine=m["name"], vcpu=m["guestCpus"], ram_gb=m["memoryMb"] / 1024, gpu=gpu, gpu_count=count, spot=spot
            )
        )
    return sorted(out, key=lambda s: (s.vcpu, s.ram_gb))


def find_spec(project: str, region: str, machine: str, gpu: str = "none", spot: bool = False) -> pricing.Spec:
    for s in machine_specs(project, region, gpu, spot):
        if s.machine == machine:
            return s
    util.die(f"{machine} is not offered in {region}")


def quota_warnings(project: str, region: str, spec: pricing.Spec) -> list[str]:
    warn = []
    rq = {q["metric"]: q for q in _region_info(project).get(region, {}).get("quotas", [])}
    cpus = rq.get("CPUS")
    if cpus and cpus["limit"] - cpus["usage"] < spec.vcpu:
        warn.append(f"CPU quota in {region}: {cpus['usage']:g}/{cpus['limit']:g} used, need {spec.vcpu}")
    g = config.GPUS.get(spec.gpu)
    if g:
        if "pquota" not in _cache:
            _cache["pquota"] = (gcp.gcloud("compute", "project-info", "describe", project=project) or {}).get(
                "quotas", []
            )
        allr = {q["metric"]: q for q in _cache["pquota"]}.get("GPUS_ALL_REGIONS")
        if allr and allr["limit"] - allr["usage"] < spec.gpu_count:
            warn.append(
                f"project GPU quota GPUS_ALL_REGIONS is {allr['limit']:g}: request an increase "
                "in Cloud Console > IAM & Admin > Quotas before a GPU launch can work"
            )
        m = ("PREEMPTIBLE_" if spec.spot else "") + g["quota"]
        rg = rq.get(m)
        if rg and rg["limit"] - rg["usage"] < spec.gpu_count:
            warn.append(f"{m} in {region} is {rg['usage']:g}/{rg['limit']:g}")
    return warn


def my_ip() -> str:
    """This PC's public IPv4 (CDESK_MY_IP overrides the lookup)."""
    if config.env("CDESK_MY_IP"):
        return config.env("CDESK_MY_IP")
    for url in ("https://api.ipify.org", "https://checkip.amazonaws.com"):
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                ip = r.read().decode().strip()
                if IPV4.fullmatch(ip):
                    return ip
        except OSError:
            continue
    util.die("could not detect your public IPv4; enter it manually")


# ----------------------------------------------------------------------------- network
def subnet_name(region: str) -> str:
    return f"{config.PREFIX}-subnet-{region}"


def ensure_network(project: str, region: str, ip: str | None = None) -> None:
    """cloud-desk's own VPC, a subnet in `region` and IAP-only SSH; with `ip`, Moonlight's ports for it."""
    net = gcp.gcloud("compute", "networks", "describe", config.NETWORK, project=project, check=False)
    if net and net.get("description") != config.NET_DESC:
        util.die(f"a network named {config.NETWORK} exists but was not created by cloud-desk; refusing to use it")
    if not net:
        util.log(f"creating isolated network {config.NETWORK} ...")
        gcp.gcloud(
            "compute",
            "networks",
            "create",
            config.NETWORK,
            "--subnet-mode=custom",
            f"--description={config.NET_DESC}",
            project=project,
        )
    subnet = subnet_name(region)
    if not gcp.gcloud(
        "compute", "networks", "subnets", "describe", subnet, f"--region={region}", project=project, check=False
    ):
        used = {
            s.get("ipCidrRange")
            for s in gcp.gcloud(
                "compute", "networks", "subnets", "list", f"--network={config.NETWORK}", project=project
            )
            or []
        }
        rng = next(f"10.201.{i}.0/24" for i in range(256) if f"10.201.{i}.0/24" not in used)
        util.log(f"creating subnet {subnet} ({rng}) ...")
        gcp.gcloud(
            "compute",
            "networks",
            "subnets",
            "create",
            subnet,
            f"--network={config.NETWORK}",
            f"--region={region}",
            f"--range={rng}",
            project=project,
        )
    if not gcp.gcloud("compute", "firewall-rules", "describe", config.FW_IAP, project=project, check=False):
        gcp.gcloud(
            "compute",
            "firewall-rules",
            "create",
            config.FW_IAP,
            f"--network={config.NETWORK}",
            "--direction=INGRESS",
            "--allow=tcp:22,tcp:47990",
            f"--source-ranges={config.IAP_RANGE}",
            f"--description={config.NET_DESC}",
            project=project,
        )
    if ip:
        set_stream_ip(project, ip)


def set_stream_ip(project: str, ip: str) -> None:
    """Open Moonlight's ports to this one IP only."""
    if not IPV4.fullmatch(ip or ""):
        util.die(f"not an IPv4 address: {ip!r}")
    if gcp.gcloud("compute", "firewall-rules", "describe", config.FW_STREAM, project=project, check=False):
        gcp.gcloud("compute", "firewall-rules", "update", config.FW_STREAM, f"--source-ranges={ip}/32", project=project)
    else:
        gcp.gcloud(
            "compute",
            "firewall-rules",
            "create",
            config.FW_STREAM,
            f"--network={config.NETWORK}",
            "--direction=INGRESS",
            f"--allow={STREAM_PORTS}",
            f"--source-ranges={ip}/32",
            f"--description={config.NET_DESC}",
            project=project,
        )
    util.log(f"Moonlight ports open only to your IP {ip}")


# ---------------------------------------------------------------------------------- VMs
def metadata_arg(values: dict) -> str:
    """--metadata=k=v,... (gcloud splits on commas, so values must not contain any)."""
    bad = [k for k, v in values.items() if "," in str(v)]
    if bad:
        util.die(f"metadata values may not contain commas: {', '.join(bad)}")
    return "--metadata=" + ",".join(f"{k}={v}" for k, v in values.items())


def gpu_args(gpu: str, count: int = 1) -> list[str]:
    """Flags for a GPU VM: no live migration, and the accelerator itself for N1 (G2 includes its L4)."""
    g = config.GPUS.get(gpu)
    if not g:
        return []
    args = ["--maintenance-policy=TERMINATE"]
    if g["family"] == "n1":
        args.append(f"--accelerator=type={g['accel']},count={max(1, count)}")
    return args


class NoCapacity(util.CdeskError):
    """No zone could create the VM right now."""


def create_in_zones(
    project: str, name: str, zones: list[str], make_args: Callable[[str], list[str]], what: str
) -> dict:
    """Create VM `name` in the first zone with capacity; make_args(zone) gives the create flags."""
    for z in zones:
        util.log(f"creating {name} ({what}) in {z} ...")
        try:
            vm = gcp.gcloud("compute", "instances", "create", name, f"--zone={z}", *make_args(z), project=project)
        except gcp.GcloudError as e:
            if any(k in str(e) for k in config.ZONE_RETRY_ERRORS):
                util.log(f"  {z} has no capacity right now, trying the next zone ...")
                continue
            raise
        return vm[0] if isinstance(vm, list) else vm
    raise NoCapacity(f"no zone ({', '.join(zones) or 'none'}) could create {name} right now; try another region")


def describe_vm(st: dict, name: str = config.VM) -> dict | None:
    return gcp.gcloud(
        "compute", "instances", "describe", name, f"--zone={st['zone']}", project=st["project"], check=False
    )


def guest_attrs(st: dict, name: str = config.VM) -> dict:
    """What the VM reports about itself under cdesk/ (status, sync, gpu, ...)."""
    ga = gcp.gcloud(
        "compute",
        "instances",
        "get-guest-attributes",
        name,
        f"--zone={st['zone']}",
        "--query-path=cdesk/",
        project=st["project"],
        check=False,
    )
    return {a.get("key"): a.get("value") for a in ga or []}


def guest_status(st: dict) -> str | None:
    return guest_attrs(st).get("status")


def external_ip(vm: dict | None) -> str | None:
    for ni in (vm or {}).get("networkInterfaces", []):
        for ac in ni.get("accessConfigs", []):
            if ac.get("natIP"):
                return ac["natIP"]
    return None


def serial_log(st: dict, name: str = config.VM, n: int = 40) -> str:
    out = (
        gcp.gcloud(
            "compute",
            "instances",
            "get-serial-port-output",
            name,
            f"--zone={st['zone']}",
            project=st["project"],
            fmt_json=False,
            check=False,
        )
        or ""
    )
    lines = [ln for ln in out.splitlines() if "startup-script" in ln or "cdesk" in ln]
    return "\n".join(lines[-n:]) or "(no startup output yet)"


def kind(v: dict) -> str | None:
    return (v.get("labels") or {}).get(config.KIND_KEY)


def is_exp_vm(v: dict) -> bool:
    return kind(v) == config.KIND_EXP


def is_builder_vm(v: dict) -> bool:
    return kind(v) == config.KIND_BUILDER
