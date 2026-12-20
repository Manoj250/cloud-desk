"""Settings, paths and fixed names. Per-user values come from the environment or a `.env` file."""

from __future__ import annotations

import os
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
ROOT = PKG_DIR.parent
VM_DIR = PKG_DIR / "vm"
WEB_DIR = PKG_DIR / "gui" / "web"


def load_env(path: Path) -> None:
    """Read KEY=VALUE lines into os.environ without overriding variables that are already set."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = (s.strip() for s in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        os.environ.setdefault(key.removeprefix("export ").strip(), val)


load_env(Path(os.environ.get("CDESK_ENV_FILE") or ROOT / ".env"))


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name) or default


STATE_DIR = Path(env("CDESK_STATE_DIR") or ROOT / ".state")
STATE_FILE = STATE_DIR / "state.json"  # the running desktop session
PREFS_FILE = STATE_DIR / "config.json"  # last choices in the CLI/GUI
SKU_CACHE = STATE_DIR / "skus.json"
DB_FILE = STATE_DIR / "history.db"
IDENTITY_FILE = STATE_DIR / "sunshine-identity.json"

DEFAULT_REGION = env("CDESK_REGION", "asia-south1")

# Everything cloud-desk creates is named cdesk-* and labelled managed-by=cloud-desk.
PREFIX = "cdesk"
NETWORK = f"{PREFIX}-net"
VM = f"{PREFIX}-vm"
FW_IAP = f"{PREFIX}-allow-iap"
FW_STREAM = f"{PREFIX}-allow-moonlight"
LABEL_KEY, LABEL_VAL = "managed-by", "cloud-desk"
KIND_KEY, KIND_EXP, KIND_BUILDER = "cdesk-kind", "exp", "imgbuild"
NET_DESC = "managed-by cloud-desk (safe to delete with: cdesk down)"

COMPUTE_SERVICE = "6F81-5844-456A"  # Compute Engine in the billing catalog
IAP_RANGE = "35.235.240.0/20"  # source range of Google's IAP TCP forwarding

SUNSHINE_DEB = env(
    "CDESK_SUNSHINE_DEB",
    "https://github.com/SunshineStream/Sunshine/releases/download/v2026.914.233613/"
    "sunshine_2026.914.233613-1%2Bubuntu24.04_amd64.deb",
)
SUNSHINE_SHA256 = env("CDESK_SUNSHINE_SHA256", "c38e9c705f650f8705f61702717e99bec34044c5028fcb8f23a08fe041292c21")

DISK_GB = 30
DEFAULT_MACHINE = {"none": "e2-standard-4", "t4": "n1-standard-4", "l4": "g2-standard-4"}
STREAM_MBPS = 8
BITRATES = [5, 8, 12, 15, 20, 30]

# Machine families: billing-catalog SKU prefix and the machine types offered.
# The desktop uses e2 or the GPU's family; the rest are for experiments (all take pd-balanced disks).
FAMILIES = {
    "e2": {"sku": "E2 Instance", "types": r"^e2-(standard|highmem|highcpu)-\d+$"},
    "n1": {"sku": "N1 Predefined Instance", "types": r"^n1-(standard|highmem|highcpu)-\d+$"},
    "g2": {"sku": "G2 Instance", "types": r"^g2-standard-\d+$"},
    "n2": {"sku": "N2 Instance", "types": r"^n2-(standard|highmem|highcpu)-\d+$"},
    "n2d": {"sku": "N2D AMD Instance", "types": r"^n2d-(standard|highmem|highcpu)-\d+$"},
    "c2d": {"sku": "C2D AMD Instance", "types": r"^c2d-(standard|highmem|highcpu)-\d+$"},
    "c3": {"sku": "C3 Instance", "types": r"^c3-(standard|highmem|highcpu)-\d+$"},
    "c3d": {"sku": "C3D Instance", "types": r"^c3d-(standard|highmem|highcpu)-\d+$"},
}

# gcloud errors that mean "try the next zone".
ZONE_RETRY_ERRORS = (
    "ZONE_RESOURCE_POOL_EXHAUSTED",
    "does not have enough resources",
    "not available in zone",
    "unsupported",
    "not found in zone",
)

# T4 attaches to N1 machines; L4 comes with G2.
GPUS = {
    "none": None,
    "t4": {
        "label": "NVIDIA T4",
        "accel": "nvidia-tesla-t4",
        "family": "n1",
        "sku": "Nvidia Tesla T4 GPU",
        "quota": "NVIDIA_T4_GPUS",
    },
    "l4": {
        "label": "NVIDIA L4",
        "accel": "nvidia-l4",
        "family": "g2",
        "sku": "Nvidia L4 GPU",
        "quota": "NVIDIA_L4_GPUS",
    },
}

EGRESS_DESTS = [
    "India",
    "Apac(Excluding Korea and Indonesia)",
    "Americas",
    "Western Europe",
    "Eastern Europe",
    "Middle East",
    "Africa",
    "South America",
    "Australia",
    "China",
]

REGION_NAMES = {
    "asia-south1": "Mumbai",
    "asia-south2": "Delhi",
    "asia-southeast1": "Singapore",
    "asia-southeast2": "Jakarta",
    "asia-east1": "Taiwan",
    "asia-east2": "Hong Kong",
    "asia-northeast1": "Tokyo",
    "asia-northeast2": "Osaka",
    "asia-northeast3": "Seoul",
    "australia-southeast1": "Sydney",
    "australia-southeast2": "Melbourne",
    "me-central1": "Doha",
    "me-central2": "Dammam",
    "me-west1": "Tel Aviv",
    "europe-west1": "Belgium",
    "europe-west2": "London",
    "europe-west3": "Frankfurt",
    "europe-west4": "Netherlands",
    "europe-west6": "Zurich",
    "europe-west8": "Milan",
    "europe-west9": "Paris",
    "europe-north1": "Finland",
    "europe-central2": "Warsaw",
    "europe-southwest1": "Madrid",
    "us-central1": "Iowa",
    "us-east1": "S. Carolina",
    "us-east4": "N. Virginia",
    "us-east5": "Columbus",
    "us-south1": "Dallas",
    "us-west1": "Oregon",
    "us-west2": "Los Angeles",
    "us-west3": "Salt Lake City",
    "us-west4": "Las Vegas",
    "northamerica-northeast1": "Montreal",
    "northamerica-northeast2": "Toronto",
    "southamerica-east1": "Sao Paulo",
    "southamerica-west1": "Santiago",
    "africa-south1": "Johannesburg",
}
