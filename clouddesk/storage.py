"""Storage profiles: optional persistent storage for the desktop.

A profile is a name, a region, two Cloud Storage buckets and one service account:

    gs://cdesk-<name>-home-<rnd>    synced to /home/desk (restored at boot, every 10 min, at teardown)
    gs://cdesk-<name>-cloud-<rnd>   mounted at ~/Cloud and ~/Downloads, files fetched on open
    cdesk-p-<name>@<project>        the VM's identity, allowed to use only these two buckets

Profiles are created and deleted only on request; a teardown never touches them. No backups:
object versioning and soft delete are off. Bucket labels let any PC find the profiles again.
"""

from __future__ import annotations

import re
import secrets
import time
import urllib.parse
from pathlib import Path

from . import compute, config, gcp, locks, pricing, state, util

KIND = "profile"
NAME_RE = re.compile(r"^[a-z]([a-z0-9-]{0,18}[a-z0-9])?$")
PARTS = ("home", "cloud")
ROLES = ("roles/storage.objectAdmin", "roles/storage.legacyBucketReader")
SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"


def sa_id(name: str) -> str:
    return f"{config.PREFIX}-p-{name}"


def sa_email(project: str, name: str) -> str:
    return f"{sa_id(name)}@{project}.iam.gserviceaccount.com"


def check_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not NAME_RE.match(name) or "--" in name:
        util.die("profile name: 1-20 lowercase letters, digits or '-', starting with a letter (e.g. main, gaming-2)")
    return name


def bucket_names(name: str, suffix: str) -> dict[str, str]:
    return {part: f"{config.PREFIX}-{name}-{part}-{suffix}" for part in PARTS}


def _bucket_name(b: dict) -> str:
    return b.get("name") or (b.get("storage_url") or "").replace("gs://", "").strip("/")


def group_buckets(project: str, buckets: list[dict]) -> list[dict]:
    """Profiles from labelled buckets. One missing a bucket (interrupted create/delete) has ok=False."""
    found: dict[str, dict] = {}
    for b in buckets:
        lab = b.get("labels") or {}
        name = _bucket_name(b)
        if (
            lab.get(config.LABEL_KEY) != config.LABEL_VAL
            or lab.get(config.KIND_KEY) != KIND
            or not name.startswith(f"{config.PREFIX}-")
        ):
            continue
        pn, part = lab.get("cdesk-profile"), lab.get("cdesk-part")
        if not pn or part not in PARTS:
            continue
        p = found.setdefault(
            pn,
            {
                "name": pn,
                "region": (b.get("location") or "").lower(),
                "home": None,
                "cloud": None,
                "created": b.get("creation_time"),
            },
        )
        p[part] = name
    for p in found.values():
        p["sa"] = sa_email(project, p["name"])
        p["ok"] = bool(p["home"] and p["cloud"])
    return sorted(found.values(), key=lambda p: p["name"])


def profiles(project: str) -> list[dict]:
    return group_buckets(project, gcp.gcloud("storage", "buckets", "list", project=project) or [])


def get(project: str, name: str) -> dict:
    name = check_name(name)
    p = next((p for p in profiles(project) if p["name"] == name), None)
    if not p:
        util.die(f"no storage profile named {name!r} (see: cdesk storage ls)")
    return p


def in_use(name: str) -> bool:
    """True if the recorded desktop VM uses this profile and still exists."""
    st = state.load()
    return bool(st and (st.get("profile") or {}).get("name") == name and compute.describe_vm(st))


def bucket_bytes(bucket: str | None) -> int | None:
    """Total size of a bucket's files. Lists sizes only: `gcloud storage du` takes minutes on a big home."""
    if not bucket:
        return None
    total, page = 0, None
    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o?maxResults=1000&fields=items(size),nextPageToken"
    try:
        while True:
            data = gcp.api_get(url + (f"&pageToken={urllib.parse.quote(page, safe='')}" if page else ""))
            total += sum(int(i["size"]) for i in data.get("items", []))
            page = data.get("nextPageToken")
            if not page:
                return total
    except OSError:
        return None


def egress_price(region: str) -> float:
    """$/GiB to copy data from the region to this PC."""
    return pricing.egress_price(pricing.catalog(), region, state.prefs().get("egress_dest"))


def describe_all(project: str, sizes: bool = True) -> list[dict]:
    """Profiles with sizes, monthly cost and whether the desktop is using them."""
    st = state.load()
    live = bool(st and st.get("profile") and compute.describe_vm(st))
    locked = locks.locked_names(project)
    out = []
    for p in profiles(project):
        price = pricing.gcs_price(p["region"]) or 0.0
        p = dict(
            p,
            price_gib_mo=price,
            egress_gib=egress_price(p["region"]),
            in_use=live and st["profile"]["name"] == p["name"],
            locked=p["name"] in locked,
        )
        if sizes:
            p["home_bytes"] = bucket_bytes(p["home"])
            p["cloud_bytes"] = bucket_bytes(p["cloud"])
            p["month_usd"] = ((p["home_bytes"] or 0) + (p["cloud_bytes"] or 0)) / 2**30 * price
        out.append(p)
    return out


# ------------------------------------------------------------------------------ create
def _ensure_iam_api(project: str) -> None:
    if not gcp.gcloud("services", "list", "--enabled", "--filter=config.name=iam.googleapis.com", project=project):
        util.log("enabling the IAM API (free; needed for the profile's service account) ...")
        gcp.gcloud("services", "enable", "iam.googleapis.com", project=project, fmt_json=False)


def _retry(fn, what: str, tries: int = 12, wait: float = 5):
    """New service accounts take a few seconds before IAM bindings accept them."""
    for i in range(tries):
        try:
            return fn()
        except gcp.GcloudError as e:
            if i == tries - 1 or not re.search(r"does not exist|not found|NOT_FOUND|400", str(e)):
                raise
            util.log(f"  {what}: waiting for the new service account ...")
            time.sleep(wait)


def _create_bucket(project: str, bucket: str, region: str, name: str, part: str, email: str) -> None:
    util.log(f"creating bucket gs://{bucket} in {region} (no versioning, no soft delete) ...")
    gcp.gcloud(
        "storage",
        "buckets",
        "create",
        f"gs://{bucket}",
        f"--location={region}",
        "--default-storage-class=STANDARD",
        "--uniform-bucket-level-access",
        "--public-access-prevention",
        "--soft-delete-duration=0",
        project=project,
        fmt_json=False,
    )
    gcp.gcloud(
        "storage",
        "buckets",
        "update",
        f"gs://{bucket}",
        "--no-versioning",
        f"--update-labels={config.LABEL_KEY}={config.LABEL_VAL},{config.KIND_KEY}={KIND},"
        f"cdesk-profile={name},cdesk-part={part}",
        project=project,
        fmt_json=False,
    )
    for role in ROLES:
        _retry(
            lambda role=role: gcp.gcloud(
                "storage",
                "buckets",
                "add-iam-policy-binding",
                f"gs://{bucket}",
                f"--member=serviceAccount:{email}",
                f"--role={role}",
                project=project,
            ),
            f"granting {role} on {bucket}",
        )


def create(project: str, name: str, region: str, password: str | None = None) -> dict:
    """Create both buckets and the service account; on failure, remove whatever was made."""
    name = check_name(name)
    if password:
        locks.check_new(password)
    if region not in compute.regions(project):
        util.die(f"unknown region {region!r}")
    if any(p["name"] == name for p in profiles(project)):
        util.die(f"a profile named {name!r} already exists")
    locks.forget(project, name)  # left by an earlier profile of this name deleted elsewhere
    buckets = bucket_names(name, secrets.token_hex(3))
    email = sa_email(project, name)
    made: list[tuple[str, str]] = []
    try:
        _ensure_iam_api(project)
        if not gcp.gcloud("iam", "service-accounts", "describe", email, project=project, check=False):
            util.log(f"creating service account {email} (no project roles) ...")
            gcp.gcloud(
                "iam",
                "service-accounts",
                "create",
                sa_id(name),
                f"--display-name=cloud-desk profile {name}",
                f"--description=managed-by cloud-desk: storage profile {name}",
                project=project,
            )
            made.append(("sa", email))
        for part, b in buckets.items():
            made.append(("bucket", b))
            _create_bucket(project, b, region, name, part, email)
    except Exception:
        util.log("profile creation failed; removing what was created ...")
        _undo(project, made)
        raise
    if password:
        locks.set_password(project, name, password)
    util.log(
        f"storage profile {name!r} ready in {region}: gs://{buckets['home']} (home), "
        f"gs://{buckets['cloud']} (cloud). Empty buckets cost nothing."
    )
    return {"name": name, "region": region, **buckets, "sa": email, "ok": True}


def _undo(project: str, made: list[tuple[str, str]]) -> None:
    for kind, what in reversed(made):
        try:
            if kind == "bucket":
                gcp.gcloud("storage", "rm", "--recursive", f"gs://{what}", project=project, fmt_json=False, check=False)
            else:
                gcp.gcloud("iam", "service-accounts", "delete", what, project=project, fmt_json=False)
        except util.CdeskError as e:
            util.log(f"  could not remove {kind} {what}: {e}")


# ------------------------------------------------------------------------- delete, pull
def delete(project: str, name: str, password: str | None = None) -> None:
    """Delete both buckets with every file in them and the service account, then verify."""
    p = get(project, name)
    locks.require(project, p["name"], password)
    if in_use(p["name"]):
        util.die(f"profile {p['name']!r} is in use by the running desktop VM; tear it down first")
    for b in (p["home"], p["cloud"]):
        if b:
            util.log(f"deleting gs://{b} and everything in it (no backups exist) ...")
            gcp.gcloud("storage", "rm", "--recursive", f"gs://{b}", project=project, fmt_json=False)
    if gcp.gcloud("iam", "service-accounts", "describe", p["sa"], project=project, check=False):
        util.log(f"deleting service account {p['sa']} ...")
        gcp.gcloud("iam", "service-accounts", "delete", p["sa"], project=project, fmt_json=False)
    left = [
        b
        for b in (p["home"], p["cloud"])
        if b and gcp.gcloud("storage", "buckets", "describe", f"gs://{b}", project=project, check=False)
    ]
    if left:
        util.die("still present: " + ", ".join(f"gs://{b}" for b in left))
    locks.forget(project, p["name"])
    util.log(f"verified: profile {p['name']!r} is gone (both buckets and its service account).")


def default_pull_dir(name: str) -> Path:
    return Path.home() / "Downloads" / f"cdesk-{name}"


def pull(project: str, name: str, part: str = "both", to: str | None = None, password: str | None = None) -> Path:
    """Copy a profile's buckets to this PC (internet egress is billed)."""
    p = get(project, name)
    locks.require(project, p["name"], password)
    dest = Path(to) if to else default_pull_dir(p["name"])
    for prt in PARTS if part == "both" else (part,):
        if p[prt]:
            d = dest / prt
            d.mkdir(parents=True, exist_ok=True)
            util.log(f"copying gs://{p[prt]} -> {d} ...")
            gcp.gcloud("storage", "rsync", f"gs://{p[prt]}", str(d), "--recursive", project=project, fmt_json=False)
    util.log(f"done: {dest}")
    return dest


def for_launch(project: str, name: str, region: str, password: str | None = None) -> dict:
    """The profile as a launch needs it, once its lock (if any) is passed."""
    locks.require(project, check_name(name), password)
    return resolve(project, name, region)


def resolve(project: str, name: str, region: str) -> dict:
    """The profile's buckets and account. The VM must be in its region (no cross-region traffic)."""
    p = get(project, name)
    if not p["ok"]:
        util.die(f"profile {p['name']!r} is incomplete (an interrupted create/delete); delete it and recreate")
    if p["region"] != region:
        util.die(f"profile {p['name']!r} lives in {p['region']}; launch the VM there")
    return {"name": p["name"], "region": p["region"], "home": p["home"], "cloud": p["cloud"], "sa": p["sa"]}
