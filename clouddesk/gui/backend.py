"""App state and actions behind the GUI. Long actions run as background jobs; the page polls state()."""

from __future__ import annotations

import os
import secrets
import threading
import time
import traceback
import webbrowser

from .. import compute, config, costs, desktop, gcp, image, locks, moonlight, pricing, scripts, state, storage, util

RESOLUTIONS = ["1280x720", "1600x900", "1920x1080"]
GPU_LABELS = {"none": "None", "t4": "NVIDIA T4", "l4": "NVIDIA L4"}
VM_ATTRS = ("apps", "packages", "sync", "sync-last", "home-bytes", "image")
LOG_KEEP = 500


class Backend:
    def __init__(self, load: bool = True):
        self.lock = threading.RLock()
        self.logs: list[dict] = []
        self.seq = 0
        self.jobs: dict[str, str] = {}  # job id -> label, while running
        self.ready = False
        self.project: str | None = None
        self.skus = None
        self.regions: list[str] = []
        self.my_ip = ""
        self.prefs = state.prefs()
        self.st: dict | None = None
        self.vm: dict = {"ip": "", "setup": "", "status": ""}
        self.cost: dict | None = None
        self.tunnel: gcp.Tunnel | None = None
        self.sync_failed: str | None = None  # teardown stopped because the final sync failed
        self._stop = threading.Event()
        util.set_log(self.log)
        if load:
            self.run("Loading prices, regions and session", self._load)

    # --------------------------------------------------------------------------- plumbing
    def log(self, msg) -> None:
        with self.lock:
            self.seq += 1
            self.logs.append({"seq": self.seq, "t": time.strftime("%H:%M:%S"), "msg": str(msg)})
            self.logs = self.logs[-LOG_KEEP:]

    def run(self, label: str, fn, *args, on_done=None) -> str:
        """Run fn in a background thread; errors go to the activity log. One job per label at a time."""
        jid = secrets.token_hex(4)
        with self.lock:
            if label in self.jobs.values():
                raise util.CdeskError(f"{label} is already in progress")
            self.jobs[jid] = label

        def work():
            try:
                res = fn(*args)
                if on_done:
                    on_done(res)
            except Exception as e:  # noqa: BLE001  (shown to the user)
                self.log(f"ERROR: {e}")
                if not isinstance(e, util.CdeskError):
                    traceback.print_exc()
            finally:
                with self.lock:
                    self.jobs.pop(jid, None)

        threading.Thread(target=work, daemon=True).start()
        return jid

    def busy(self, *labels: str) -> str | None:
        with self.lock:
            return next((j for j in labels if j in self.jobs.values()), None)

    def _need(self) -> dict:
        if not self.st:
            util.die("no VM running")
        return self.st

    # ------------------------------------------------------------------------------ setup
    def _load(self) -> None:
        self.project = gcp.active_project()
        self.skus = pricing.catalog()
        self.regions = compute.regions(self.project)
        try:
            self.my_ip = compute.my_ip()
        except util.CdeskError:
            self.my_ip = ""
        st = state.load()
        if st and compute.describe_vm(st):
            self.log("Found a running cloud-desk VM; resuming.")
            self._start_session(st)
        elif st:
            costs.finalize_gone(st)
        self.ready = True
        self.log(f"Ready. Project {self.project}; live prices from Google's billing catalog.")

    def init_payload(self) -> dict:
        p = self.prefs
        return {
            "ready": self.ready,
            "project": self.project,
            "regions": [{"name": r, "label": compute.region_label(r)} for r in self.regions],
            "gpus": [{"key": k, "label": v} for k, v in GPU_LABELS.items()],
            "dests": config.EGRESS_DESTS,
            "resolutions": RESOLUTIONS,
            "my_ip": self.my_ip,
            "stream_mbps": config.STREAM_MBPS,
            "bitrates": config.BITRATES,
            "disk_gb": config.DISK_GB,
            "default_disk_gb": config.DISK_GB,
            "defaults": {
                "region": p.get("region", config.DEFAULT_REGION),
                "gpu": "none",
                "profile": p.get("profile", ""),
                "image": p.get("image", "auto"),
                "disk_gb": p.get("disk_gb", config.DISK_GB),
                "machine": p.get("machine", "e2-standard-4"),
                "hours": p.get("hours", 4),
                "res": p.get("res", "1280x720"),
                "dest": p.get("egress_dest", config.env("CDESK_EGRESS_DEST", "India")),
                "every": p.get("every", 10),
                "spot": False,
                "wine": p.get("wine", True),
                "mbps": p.get("mbps", config.STREAM_MBPS),
            },
        }

    def specs(self, region, gpu, spot, dest, disk_gb=None) -> dict:
        out = []
        for s in compute.machine_specs(self.project, region, gpu, spot):
            r = pricing.rates(self.skus, region, s, dest, int(disk_gb or config.DISK_GB))
            if r:
                out.append(
                    {"machine": s.machine, "vcpu": s.vcpu, "ram_gb": s.ram_gb, "gpu_count": s.gpu_count, "rates": r}
                )
        want = self.prefs.get("machine") if gpu == "none" else None
        return {"specs": out, "default": want or config.DEFAULT_MACHINE[gpu]}

    def warnings(self, region, gpu, spot, machine) -> list[str]:
        return compute.quota_warnings(self.project, region, compute.find_spec(self.project, region, machine, gpu, spot))

    # ----------------------------------------------------------------- storage and image
    def launch_choices(self) -> dict:
        """Profile and image pickers (no bucket sizes, so it stays quick)."""
        new = image.newest(self.project)
        locked = locks.locked_names(self.project)
        return {
            "profiles": [
                {"name": p["name"], "region": p["region"], "ok": p["ok"], "locked": p["name"] in locked}
                for p in storage.profiles(self.project)
            ],
            "image": image.info(new) if new else None,
        }

    def storage_view(self) -> dict:
        return {
            "profiles": storage.describe_all(self.project),
            "images": image.describe_all(self.project),
            "regions": [{"name": r, "label": compute.region_label(r)} for r in self.regions],
            "default_region": self.prefs.get("region", config.DEFAULT_REGION),
            "recipe": scripts.recipe_hash(),
        }

    def create_profile(self, name: str, region: str, password: str | None = None) -> None:
        storage.create(self.project, name, region, password)

    def lock_profile(self, name: str, new: str | None, current: str | None) -> None:
        """Set or change a profile's password; an empty new password removes it."""
        name = storage.get(self.project, name)["name"]
        if new:
            locks.set_password(self.project, name, new, current)
            self.log(f"Profile {name!r} is locked with a password.")
        else:
            locks.remove(self.project, name, current)
            self.log(f"Password removed from profile {name!r}.")

    def delete_profile(self, name: str, typed: str, password: str | None = None) -> None:
        if typed != name:
            util.die("type the profile's name exactly to delete it")
        storage.delete(self.project, name, password)

    def pull_profile(self, name: str, part: str | None, password: str | None = None) -> None:
        dest = storage.pull(self.project, name, part or "both", password=password)
        if hasattr(os, "startfile"):
            os.startfile(dest)

    def image_estimate(self, region: str) -> dict:
        e = image.estimate(self.project, region)
        return {"fixed_hr": e["rates"]["fixed_hr"], "est_usd": e["est_usd"], "price_gib_mo": e["price_gib_mo"]}

    def build_image(self, region: str) -> None:
        image.build(self.project, region)

    def delete_image(self, name: str) -> None:
        image.delete(self.project, name)

    # ---------------------------------------------------------------------------- session
    def launch(self, p: dict) -> None:
        if self.st:
            util.die("a VM is already running")
        prof = None
        if p.get("profile"):
            prof = storage.for_launch(self.project, p["profile"], p["region"], p.get("password"))
        img = image.resolve(self.project, p.get("image", "auto"))
        disk = int(p.get("disk_gb") or config.DISK_GB)
        mbps = int(p.get("mbps") or config.STREAM_MBPS)
        spec = compute.find_spec(self.project, p["region"], p["machine"], p["gpu"], bool(p["spot"]))
        self.prefs.update(
            {
                "region": p["region"],
                "res": p["res"],
                "hours": int(p["hours"]),
                "machine": p["machine"] if p["gpu"] == "none" else self.prefs.get("machine"),
                "egress_dest": p["dest"],
                "every": int(p["every"]),
                "wine": bool(p.get("wine", True)),
                "mbps": mbps,
                "profile": p.get("profile") or "",
                "image": p.get("image", "auto"),
                "disk_gb": disk,
            }
        )
        state.save_prefs(self.prefs)
        self.log(
            f"Image: {img or 'plain Ubuntu (everything installs at boot)'}; "
            f"storage: {('profile ' + prof['name']) if prof else 'none (throwaway)'}"
        )
        st = desktop.launch(
            self.project,
            p["region"],
            spec,
            int(p["hours"]),
            p["res"],
            p["ip"].strip(),
            p["dest"],
            wine=bool(p.get("wine", True)),
            mbps=mbps,
            profile=prof,
            image=img,
            disk_gb=disk,
        )
        self._start_session(st)

    def _start_session(self, st: dict) -> None:
        self.st = st
        self.vm = {"ip": "", "setup": "starting", "status": "PROVISIONING"}
        self._stop = threading.Event()
        threading.Thread(target=self._watch_setup, args=(st, self._stop), daemon=True).start()
        threading.Thread(target=self._tick_loop, args=(st, self._stop), daemon=True).start()

    def _watch_setup(self, st: dict, stop: threading.Event) -> None:
        """Follow what the VM reports: setup, then extras; with a profile, keep showing the sync status."""
        seen: dict[str, str] = {}
        told = False
        want_wine = st.get("wine", False) or bool(st.get("image"))
        while not stop.is_set():
            try:
                vm = compute.describe_vm(st)
                if not vm:
                    return self._vm_gone(st)
                ga = compute.guest_attrs(st)
                s, wine = ga.get("status"), ga.get("wine")
                self.vm = {
                    "ip": compute.external_ip(vm) or "",
                    "setup": s or "booting",
                    "status": vm["status"],
                    "wine": wine or ("pending" if want_wine else "off"),
                    **{k: ga.get(k) for k in VM_ATTRS},
                }
                for key, label in (
                    ("status", "Setup"),
                    ("wine", "Wine"),
                    ("gpu", "GPU"),
                    ("apps", "Apps"),
                    ("packages", "Packages"),
                    ("sync", "Sync"),
                ):
                    if ga.get(key) and ga[key] != seen.get(key):
                        seen[key] = ga[key]
                        self.log(f"{label}: {ga[key]}")
                if s == "ready" and not told:
                    self.log(moonlight.connect_help(st))
                    told = True
                if s and s.startswith("failed"):
                    return
                apps, pkgs = ga.get("apps") or "", ga.get("packages") or ""
                settled = (
                    (not want_wine or (wine and wine != "installing"))
                    and apps
                    and not apps.startswith("installing")
                    and not pkgs.startswith("installing")
                )
                if s == "ready" and settled and not st.get("profile"):
                    return
            except Exception as e:  # noqa: BLE001
                self.log(f"(status poll error: {e})")
            stop.wait(10 if seen.get("status") != "ready" else 30)

    def _tick_loop(self, st: dict, stop: threading.Event) -> None:
        while not stop.is_set():
            self.tick(st)
            stop.wait(max(1, int(self.prefs.get("every", 10))) * 60)

    def tick(self, st: dict | None = None) -> None:
        st = st or self.st
        if not st:
            return
        try:
            if not compute.describe_vm(st):
                return self._vm_gone(st)
            c = costs.cost_now(st)
            self.cost = {
                k: c[k] for k in ("hours", "fixed", "egress", "egress_gib", "ingress_gib", "total", "left_min")
            }
            self.cost["at"] = time.strftime("%H:%M")
            self.log(c["line"])
        except Exception as e:  # noqa: BLE001
            self.log(f"(cost update error: {e})")

    def _vm_gone(self, st: dict) -> None:
        if self.st is not st:
            return
        costs.finalize_gone(st)
        self.log(
            "The VM no longer exists (auto-deleted, reclaimed or removed). "
            "Tear down to remove the leftover network (it's free)."
        )
        self._end_session()

    def _end_session(self) -> None:
        self._stop.set()
        if self.tunnel:
            self.tunnel.close()
            self.tunnel = None
        self.st, self.cost = None, None
        self.vm = {"ip": "", "setup": "", "status": ""}

    def connect(self, mbps=None) -> str:
        st = self._need()
        if mbps:
            st["mbps"] = self.prefs["mbps"] = int(mbps)
            state.save(st)
            state.save_prefs(self.prefs)
        return moonlight.connect(st, mbps=mbps)

    def pair(self, pin: str) -> str:
        return moonlight.pair(self._need(), pin)

    def webui(self) -> None:
        st = self._need()
        if self.tunnel:
            self.tunnel.close()
            self.tunnel = None
            self.log("Web UI tunnel closed.")
            return
        self.tunnel = gcp.Tunnel(st)
        self.log(
            "Sunshine web UI at https://localhost:47990 (expect a self-signed cert warning). "
            f"Login {st['sunshine_user']} / {st['sunshine_pass']}"
        )
        webbrowser.open("https://localhost:47990")

    def allow_ip(self, ip: str | None = None) -> None:
        st = self._need()
        ip = (ip or "").strip() or compute.my_ip()
        compute.set_stream_ip(st["project"], ip)
        self.my_ip = ip

    def serial(self) -> None:
        self.log("---- VM setup log ----\n" + compute.serial_log(self._need()))

    def plan_down(self) -> dict:
        return desktop.plan_down((self.st or {}).get("project") or self.project)

    def down(self, force: bool = False) -> None:
        plan = self.plan_down()
        self.sync_failed = None
        if not plan["items"]:
            state.clear()
            self._end_session()
            self.log("Nothing to delete: no cloud-desk resources exist.")
            return
        try:
            ok = desktop.execute_down(plan, skip_sync=force)
        except desktop.SyncFailed as e:
            self.sync_failed = str(e)  # the page asks whether to force; the VM keeps running meanwhile
            raise
        self._end_session()
        if not ok:
            self.log("Teardown incomplete; see above.")

    def snapshot(self, since: int) -> dict:
        """Everything the page shows, plus log lines after `since`."""
        with self.lock:
            logs = [ln for ln in self.logs if ln["seq"] > since]
            jobs = list(self.jobs.values())
        st, sess = self.st, None
        if st:
            sp = st["spec"]
            sess = {
                "zone": st["zone"],
                "region": st["region"],
                "machine": sp["machine"],
                "vcpu": sp["vcpu"],
                "ram_gb": sp["ram_gb"],
                "gpu": sp["gpu"],
                "spot": sp["spot"],
                "res": st.get("res"),
                "created": st["created"],
                "deadline": st.get("deadline"),
                "rates": st["rates"],
                "mbps": st.get("mbps", config.STREAM_MBPS),
                "profile": (st.get("profile") or {}).get("name"),
                "image_name": st.get("image"),
                "disk_gb": st.get("disk_gb", config.DISK_GB),
                **self.vm,
                "webui": bool(self.tunnel),
            }
        return {
            "ready": self.ready,
            "jobs": jobs,
            "logs": logs,
            "seq": self.seq,
            "session": sess,
            "cost": self.cost,
            "my_ip": self.my_ip,
            "sync_failed": self.sync_failed,
        }
