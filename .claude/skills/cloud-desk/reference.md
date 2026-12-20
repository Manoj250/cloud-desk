# cloud-desk reference

## Commands

| Command | Does | Useful flags |
|---|---|---|
| `doctor` | checks the setup | `--json` |
| `prices` | cheapest regions for a machine | `--machine`, `--gpu`, `--limit`, `--json` |
| `up` | creates the desktop, waits for setup | `--machine --gpu --spot --hours --region --zone --profile --image --disk --res --mbps`, `--dry-run`, `--json`, `--no-watch`, `-y`, `--timeout` |
| `wait` | waits for setup of the running desktop | `--timeout`, `--json` |
| `status` | the running desktop and its cost | `--json` |
| `watch` | cost ticker (runs until Ctrl+C) | `--every` |
| `connect` | opens the stream in Moonlight | `--mbps`, `--no-stream` |
| `pin PIN` | pairs Moonlight with its PIN | |
| `allow-ip [IP]` | points the stream firewall at an IP | |
| `logs` | the VM's setup log | |
| `history` | past sessions and estimated costs | `--json` |
| `down` | final sync, deletes everything cloud-desk made, verifies | `--dry-run`, `--json`, `-y`, `--all`, `--skip-sync` |
| `storage ls / create / rm / pull` | storage profiles | `--json` (ls), `--region`, `--part`, `--to`, `-y` |
| `storage lock / unlock NAME` | sets, changes or removes a profile password | asks for it (hidden); `create --lock` sets one |
| `image ls / build / rm` | the desktop image | `--json` (ls), `--region`, `-y` |
| `exp init [DIR]` | writes a commented experiment.toml | |
| `exp run SPEC` | plans, creates, runs, streams, collects, deletes | `--dry-run`, `--detach`, `-y`, `--json` (with `--dry-run` or `--detach`), `-v` |
| `exp status ID` | live phase, exit code, cost (from the VM, no SSH) | `--json` |
| `exp attach ID` | streams until done, then collects and deletes | |
| `exp ls / logs ID / stop ID / prune [ID]` | list, local output, stop now, delete leftover VMs | `--json` (ls), `--setup` (logs), `--all`, `-y` |
| `gui` | the desktop app | |

Without `--machine`, an automated `up` (`-y`, `--json`, `--dry-run`) uses `e2-standard-4`, `n1-standard-4` (T4)
or `g2-standard-4` (L4), and the region from `CDESK_REGION`. `--json` on `up` implies `-y` and `--no-watch`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | done |
| 1 | error (message on stderr) |
| 2 | desktop setup failed or didn't finish (`cdesk logs`) |
| 3 | final home sync failed during `down`; the VM was kept |
| 4 | the storage profile is locked: password missing or wrong |

## JSON shapes

`status --json`:

```json
{"running": true, "vm": "cdesk-vm", "status": "RUNNING", "zone": "asia-south1-a", "region": "asia-south1",
 "ip": "198.51.100.24", "setup": "ready", "sync": "ok", "sync-last": "2026-12-20T20:53:57Z", "home-bytes": "1395864371",
 "apps": "ready (in the image)", "gpu_driver": null, "machine": "e2-standard-4", "gpu": "none", "spot": true,
 "profile": "main", "image_name": "cdesk-desktop-20261219-2003", "deadline": "2026-12-21T00:41:39+00:00",
 "cost": {"hours": 0.35, "fixed": 0.037, "egress": 0.073, "egress_gib": 0.61, "ingress_gib": 0.08,
          "total": 0.11, "left_min": 218}}
```

`{"running": false}` when nothing runs.

`up --dry-run --json`: `project, region, machine, vcpu, ram_gb, gpu, gpu_count, spot, profile, image, disk_gb,
hours, fixed_hr, egress_gib, stream_hr, max_fixed_usd, warnings`. `fixed_hr` covers VM, GPU, disk and IP;
streaming adds about `stream_hr` per hour of busy screen.

`down --dry-run --json`: `project, items` (what would be deleted), `kept_exps` (experiment/builder VMs left
running), `final_sync` (profile name, or null). After `down -y --json`: the same plus `deleted`.

`doctor --json`: `{"ok": bool, "checks": [{"name", "ok", "detail", "fix", "required"}]}`.

`storage ls --json`: per profile `name, region, home, cloud, sa, ok, in_use, locked, home_bytes, cloud_bytes,
month_usd, price_gib_mo, egress_gib`.

`image ls --json`: per image `name, status, created, age_days, disk_gb, archive_gib, location, month_usd,
stale` (list of reasons; empty when current).

`exp ls --json`: per experiment `id, name, state, vm, machine, started, cost_usd, status, results`.

`exp status ID --json`: `id, name, state, vm` (running, terminated, gone...), `phase` (what the VM reports:
`setup: packages`, `setup: nvidia driver ...`, `building`, `running`, `done`, `failed: ...`), `exit`
(null until it ends), `machine, deadline, cost_usd, results`.

`exp run --dry-run --json`: `name, machine, vcpu, ram_gb, gpu, gpu_count, spot, region, disk_gb, max_hours,
fixed_hr, max_fixed_usd, upload_files, upload_bytes, outputs, stream`. `exp run -y --detach --json`:
`id, state, vm, results`.

`<results>/result.json`: `name, id, exit, status, machine, gpu, spot, region, attempts, started, ended,
wall_minutes, est_cost_usd_last_vm, outputs`.
`state` is one of planned, booting, uploading, running, detached, collecting, done, failed, pruned.

`history --json`: per session `id, date, kind (desktop|exp|imgbuild), name, region, machine, spec, gpu, type,
duration, out, in, total, status`.

## experiment.toml

| Section | Key | Meaning |
|---|---|---|
| | `name` | label; default: file name |
| `[vm]` | `machine` | exact type, e.g. `n2d-standard-16` |
| | `vcpu`, `ram_gb`, `family` | instead of `machine`: the cheapest type with at least this much, from these families (`e2 n1 g2 n2 n2d c2d c3 c3d`) |
| | `gpu`, `gpu_count` | `none`, `t4` (needs `n1-*`), `l4` (`g2-*`); the driver is installed for you |
| | `spot` | default false; reclaimed VMs are recreated up to `[spot] retries` |
| | `region`, `zone` | default `CDESK_REGION` |
| | `disk_gb` | 10-4000, default 50 |
| | `max_hours` | 0.5-336; hard cap, the VM deletes itself |
| | `linger_minutes` | after the run, wait for a collector, then power off (default 20) |
| | `image`, `image_project` | default `ubuntu-2404-lts-amd64` / `ubuntu-os-cloud` |
| `[deps]` | `apt`, `pip`, `requirements`, `setup` | packages, a venv at `/opt/exp/.venv`, a requirements file in the upload, extra root shell |
| `[files]` | `upload`, `exclude` | paths relative to the TOML (default `["."]`), glob excludes |
| `[build]` | `cmd` | runs once before `run` |
| `[run]` | `cmd`, `env` | required; env also gets `CDESK_ATTEMPT`, `CDESK_RESUMED`, `CDESK_EXP`, `CDESK_ID`, `CDESK_WORKDIR` |
| `[output]` | `files`, `dest`, `sync_minutes` | globs copied back to `dest` (default `runs/{name}-{ts}`); periodic pulls (default 10 on spot) |
| `[stream]` | `websocket`, `headers`, `serve`, `serve_host` | push output lines to a websocket, and/or serve a live page and websocket on a local port (`serve_host` default `127.0.0.1`); only while attached |
| `[spot]` | `retries`, `fallback_on_demand` | reclaim handling |

Stream messages are JSON with `type` (`line`, `status`, `end`), `exp` (ID) and `t` (UTC), plus `line`,
`status`, or `exit`/`status`/`outputs`.

The job runs in `/opt/exp` as user `exp`. With `CDESK_RESUMED=1`, outputs synced before a reclaim are back in
the workdir, so checkpointing jobs can resume.
