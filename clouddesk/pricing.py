"""Live list prices from Google's Cloud Billing Catalog, cached locally for a week."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from . import config, gcp, util

CACHE_DAYS = 7
GCS_SERVICE = "95FF-2EF5-5EA1"  # Cloud Storage in the billing catalog
GCS_CACHE = config.STATE_DIR / "gcs-prices.json"


@dataclass
class Spec:
    machine: str = "e2-standard-4"
    vcpu: int = 4
    ram_gb: float = 16.0
    gpu: str = "none"  # key of config.GPUS
    gpu_count: int = 0
    spot: bool = False

    @property
    def family(self) -> str:
        return self.machine.split("-", 1)[0]


def egress_gib_per_hr(mbps: float) -> float:
    return mbps * 3600 / 8 / 1024


def _unit_price(p: dict) -> float:
    return int(p.get("units", 0)) + p.get("nanos", 0) / 1e9


def fetch_skus(service: str):
    """Every SKU of a billing service, in USD."""
    page = None
    while True:
        data = gcp.api_get(
            f"https://cloudbilling.googleapis.com/v1/services/{service}/skus"
            f"?pageSize=5000&currencyCode=USD" + (f"&pageToken={page}" if page else "")
        )
        yield from data.get("skus", [])
        page = data.get("nextPageToken")
        if not page:
            return


def _fresh(cached: dict | None) -> bool:
    return bool(cached) and time.time() - cached.get("fetched", 0) < CACHE_DAYS * 86400


def catalog(refresh: bool = False) -> list[dict]:
    """Compute Engine SKUs as {desc, regions, unit, tiers=[[start, price], ...]}."""
    cached = util.load_json(config.SKU_CACHE)
    if _fresh(cached) and not refresh:
        return cached["skus"]
    util.log("fetching live prices from Google's billing catalog (cached for 7 days)...")
    skus = []
    for s in fetch_skus(config.COMPUTE_SERVICE):
        pe = s["pricingInfo"][0]["pricingExpression"]
        skus.append(
            {
                "id": s["skuId"],
                "desc": s["description"],
                "regions": s.get("serviceRegions", []),
                "unit": pe["usageUnit"],
                "tiers": [[t["startUsageAmount"], _unit_price(t["unitPrice"])] for t in pe["tieredRates"]],
            }
        )
    util.save_json(config.SKU_CACHE, {"fetched": time.time(), "skus": skus})
    return skus


def sku_price(skus, region: str, prefix: str, exclude: str | None = None) -> float | None:
    """Price of the first SKU in `region` whose description starts with `prefix` (first non-zero tier)."""
    for s in skus:
        if s["desc"].startswith(prefix) and (region in s["regions"] or "global" in s["regions"]):
            if exclude and exclude in s["desc"]:
                continue
            nz = [p for _, p in s["tiers"] if p > 0]
            return nz[0] if nz else 0.0
    return None


def egress_destinations(skus, region: str) -> dict[str, float]:
    """$/GiB of internet egress from `region`, by destination name."""
    out = {}
    for s in skus:
        if s["desc"].startswith("Network Internet Data Transfer Out from") and region in s["regions"]:
            nz = [p for _, p in s["tiers"] if p > 0]
            if nz:
                out[s["desc"].split(" to ", 1)[-1]] = nz[0]
    return out


def egress_price(skus, region: str, dest: str | None) -> float:
    """$/GiB to `dest`; unknown destinations get the highest ordinary rate."""
    dests = egress_destinations(skus, region)
    if dest in dests:
        return dests[dest]
    normal = [v for k, v in dests.items() if k not in ("China", "Australia")]
    return max(normal or dests.values() or [0.12])


def rates(skus, region: str, spec: Spec, dest: str | None, disk_gb: int = config.DISK_GB) -> dict | None:
    """Hourly price breakdown for `spec` in `region`, or None if it isn't sold there."""
    fam = config.FAMILIES.get(spec.family)
    if not fam:
        return None
    sp = "Spot Preemptible " if spec.spot else ""
    core = sku_price(skus, region, f"{sp}{fam['sku']} Core running in")
    ram = sku_price(skus, region, f"{sp}{fam['sku']} Ram running in")
    if core is None or ram is None:
        return None
    gpu_hr = 0.0
    g = config.GPUS.get(spec.gpu)
    if g:
        gp = sku_price(
            skus,
            region,
            f"{g['sku']} attached to Spot Preemptible VMs running in" if spec.spot else f"{g['sku']} running in",
        )
        if gp is None:
            return None
        gpu_hr = gp * max(1, spec.gpu_count)
    disk_mo = sku_price(skus, region, "Balanced PD Capacity", exclude="Regional")
    ip = sku_price(
        skus,
        region,
        "External IP Charge on a Spot Preemptible VM" if spec.spot else "External IP Charge on a Standard VM",
    )
    egress = egress_price(skus, region, dest)
    r = {
        "compute_hr": spec.vcpu * core + spec.ram_gb * ram,
        "gpu_hr": gpu_hr,
        "ip_hr": ip or 0.0,
        "disk_hr": disk_gb * (disk_mo if disk_mo is not None else 0.1) / 730.0,
        "egress_gib": egress,
        "egress_dest": dest or "unknown (highest normal rate)",
    }
    r["fixed_hr"] = r["compute_hr"] + r["gpu_hr"] + r["ip_hr"] + r["disk_hr"]
    r["egress_hr_est"] = egress_gib_per_hr(config.STREAM_MBPS) * egress
    return r


def gcs_price(region: str) -> float | None:
    """$/GiB-month of Standard Cloud Storage in `region`."""
    cached = util.load_json(GCS_CACHE)
    if not _fresh(cached):
        prices = {}
        for s in fetch_skus(GCS_SERVICE):
            d, regs = s["description"], s.get("serviceRegions", [])
            if d.startswith("Standard Storage ") and len(regs) == 1 and not re.search(r"Dual|Multi|Autoclass|Early", d):
                nz = [
                    x
                    for x in (
                        _unit_price(t["unitPrice"]) for t in s["pricingInfo"][0]["pricingExpression"]["tieredRates"]
                    )
                    if x > 0
                ]
                if nz:
                    prices[regs[0]] = nz[0]
        cached = {"fetched": time.time(), "prices": prices}
        util.save_json(GCS_CACHE, cached)
    return cached["prices"].get(region)


def image_price(region: str) -> float:
    """$/GiB-month to store a disk image in `region`."""
    return sku_price(catalog(), region, "Storage Image") or 0.05
