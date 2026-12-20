# cloud-desk

Throwaway Ubuntu desktops and experiment VMs on Google Cloud, streamed to your PC with
[Moonlight](https://moonlight-stream.org), with live cost tracking and a clean teardown.

- **Desktop in about a minute**: KDE Plasma, Firefox, VS Code, Steam, Wine and everyday tools, pre-baked into
  your own Compute Engine image. CPU, NVIDIA T4 or L4; spot or on-demand.
- **Optional persistent storage**: a *storage profile* keeps your home folder (settings, saves, apps you
  unzipped) and a cloud folder for big files. Without one, every desktop is a throwaway.
- **Live costs**: list prices from Google's billing catalog, uptime, and measured egress, plus a history of
  every session.
- **Experiments**: run a script on a throwaway VM from a small TOML file; outputs come back, the VM goes away.
- **Only touches what it created**: everything is named `cdesk-*`, labelled `managed-by=cloud-desk` and lives
  on its own VPC; `cdesk down` deletes it all and verifies nothing is left billing.

| Desktop | Storage |
|---|---|
| ![Desktop tab](docs/screenshots/desktop.jpg) | ![Storage tab](docs/screenshots/storage.jpg) |

![History tab](docs/screenshots/history.png)

*Screenshots show sample data.*

## Contents

- [Setup](#setup)
- [The app (GUI)](#the-app-gui)
- [The command line](#the-command-line)
- [Storage profiles](#storage-profiles)
- [The desktop image](#the-desktop-image)
- [Experiments](#experiments)
- [Costs](#costs)
- [Safety](#safety)
- [Project layout](#project-layout)
- [AI assistants](#ai-assistants)
- [Development](#development)
- [License](#license)

## Setup

cloud-desk runs on your PC (developed and tested on Windows 11) and drives Google Cloud through the `gcloud` CLI.

### 1. Install the tools

| Tool | Why | Get it |
|---|---|---|
| Python 3.11+ | runs cloud-desk | [python.org](https://www.python.org/downloads/) |
| Google Cloud CLI (`gcloud`) | creates and deletes everything | [cloud.google.com/sdk](https://cloud.google.com/sdk/docs/install) |
| Moonlight | streams the desktop | [moonlight-stream.org](https://moonlight-stream.org) |
| OpenSSH client | experiments only (built into Windows 10/11) | Windows: *Optional features → OpenSSH Client* |

### 2. Prepare a Google Cloud project

```powershell
gcloud auth login
gcloud projects create my-cloud-desk          # or use an existing project
```

Link a billing account to the project in the [Cloud Console](https://console.cloud.google.com/billing), then
enable the APIs cloud-desk uses:

```powershell
gcloud services enable compute.googleapis.com monitoring.googleapis.com cloudbilling.googleapis.com --project my-cloud-desk
```

- **IAM API**: switched on automatically when you create your first storage profile.
- **IAP**: the desktop's Sunshine web UI and the experiment SSH go through Google's IAP TCP forwarding.
  Your account needs `roles/iap.tunnelResourceAccessor` (project owners have it).
- **GPU quota**: new projects can't create GPUs. In *IAM & Admin → Quotas*, request
  `GPUS_ALL_REGIONS` ≥ 1, plus `NVIDIA_T4_GPUS` / `NVIDIA_L4_GPUS` (or the `PREEMPTIBLE_` variants for spot)
  in your region. cloud-desk shows a warning before launch when quota is missing.

### 3. Install cloud-desk

```powershell
git clone https://github.com/Manoj250/cloud-desk.git
cd cloud-desk
python -m venv .venv
.venv\Scripts\activate
pip install -e .[gui]          # or: pip install -r requirements.txt
copy .env.example .env         # then set CDESK_PROJECT
```

### 4. Configure `.env`

| Variable | Meaning |
|---|---|
| `CDESK_PROJECT` | your Google Cloud project ID (**required**) |
| `CDESK_REGION` | default region for launches, profiles and image builds (default `asia-south1`) |
| `CDESK_EGRESS_DEST` | where your PC is, for pricing internet egress (e.g. `India`, `Americas`, `Western Europe`) |
| `CDESK_MY_IP` | optional: the IPv4 allowed to stream (detected when empty) |
| `CDESK_STATE_DIR` | optional: local state folder (default `./.state`) |

Local state (session, history, the fixed Sunshine identity and its key) stays in `.state/`, which is git-ignored.

### 5. Check the setup

```powershell
cdesk doctor
```

Each failed check comes with its fix.

### 6. Optional: build the desktop image once

```powershell
cdesk image build
```

About 25 minutes on a spot T4 (≈ $0.10). Without an image every launch installs everything at boot (5–8 min).

## The app (GUI)

```powershell
cdesk gui
```

- **Desktop**: pick a storage profile (or *None · throwaway*), image, region, GPU, machine, spot, hours, resolution
  and bitrate; the estimate updates live. **Launch**, then **Connect** opens Moonlight. The first time, Moonlight
  shows a PIN: type it into the PIN box and click **Pair**; every later VM reuses that pairing. **Tear down** runs
  the final home sync (with a profile) and deletes everything.
- **Storage**: create, download and delete storage profiles; build or delete the desktop image.
- **History**: every session with its time, traffic and estimated cost.

The app is a local page served on `127.0.0.1` with a per-launch token, shown in a native window
(pywebview) or your browser.

## The command line

```text
cdesk doctor              check gcloud, login, project, billing, APIs, quota, image, Moonlight
cdesk prices              cheapest regions for a machine (creates nothing)
cdesk up                  create the desktop, wait until ready, then tick costs (--dry-run: price only)
cdesk wait                wait for the running desktop's setup
cdesk status | watch      the running desktop and its cost
cdesk connect | pin PIN   open the desktop in Moonlight / pair with the PIN it shows
cdesk allow-ip            point the stream firewall at your current IP
cdesk logs                the VM's setup log
cdesk history             past sessions with estimated costs
cdesk down                final sync, then delete everything cloud-desk created, and verify
cdesk storage ls | create | rm | pull | lock | unlock
cdesk image ls | build | rm
cdesk exp init | run | ls | attach | logs | stop | prune
cdesk gui
```

`cdesk` is installed by `pip install -e .`; `python -m clouddesk` works too. Every command has `-h`.
Read commands take `--json`; `up --dry-run` and `down --dry-run` show what would happen without doing it.

Cheapest regions for a machine:

```text
> cdesk prices --machine e2-standard-4
e2-standard-4 (4 vCPU/16 GB) Spot:
  us-west4 (Las Vegas)               $0.0278/hr
  northamerica-northeast2 (Toronto)  $0.0407/hr
  asia-southeast2 (Jakarta)          $0.0486/hr
  ...
```

A spot desktop from the image, with a storage profile:

```text
> cdesk up --profile main --machine e2-standard-4 --spot --hours 3 --res 1920x1080 -y
image: cdesk-desktop-20261219-2003
e2-standard-4 in asia-south1, SPOT: $0.1040/hr + egress $0.120/GiB (~$0.42/hr at 8 Mbps); auto-deletes after 3h
creating cdesk-vm (e2-standard-4, spot) in asia-south1-a ...
VM created; billing has started. Public IP: 198.51.100.24
storage profile 'main': home restores from gs://cdesk-main-home-3d985e, ~/Cloud is gs://cdesk-main-cloud-3d985e
  setup: restoring home from gs://cdesk-main-home-3d985e
  setup: configuring desktop
  setup: ready
READY (198.51.100.24). Click Connect: it pairs Moonlight the first time and opens the desktop.
[21:03] up 0h21m | VM $0.037 | out 0.61 GiB = $0.073 | in 0.08 GiB (free) | TOTAL ~$0.110 | auto-delete in 2h38m

> cdesk connect
> cdesk down -y
final sync: closing the desktop and uploading your home folder ...
final sync done: your home folder is saved in the profile.
deleting VM cdesk-vm (its boot disk goes with it) ...
verified: nothing created by cloud-desk remains. Nothing of ours is billing.
```

`cdesk up` without flags asks for the region and machine with a menu.

### Machines and their lifecycle

| Use | Command | Spot $/hr (Mumbai) |
|---|---|---|
| Throwaway CPU desktop | `cdesk up --machine e2-standard-4 --spot --hours 2 -y` | 0.104 |
| More CPU | `cdesk up --machine e2-standard-8 --spot -y` | ~0.20 |
| Gaming / GPU apps (T4) | `cdesk up --gpu t4 --machine n1-standard-4 --spot --res 1920x1080 --mbps 20 --disk 150 --profile main -y` | 0.239 |
| Faster GPU (L4) | `cdesk up --gpu l4 --machine g2-standard-4 --spot --mbps 20 -y` | 0.399 |
| No reclaims | leave out `--spot` (about 1.6-3x the price) | |
| Plain Ubuntu, no image | add `--image none` (installs at boot, 5-8 min) | |

```text
cdesk up ...         create  ->  boot  ->  restore home (profile)  ->  ready        (~1-2 min from the image)
cdesk connect        stream it; cdesk status / watch for the running cost
cdesk down           final sync (profile)  ->  delete VM and network  ->  verify
```

A desktop also ends by itself: at `--hours` it is deleted, and a spot VM can be reclaimed by Google at any
time (a profile gets a last ~30 s sync). The next `cdesk up` or `cdesk down` closes its cost record.

## Storage profiles

A profile is a name, a region and two Cloud Storage buckets, plus a service account that may only use them:

| | `home` bucket | `cloud` bucket |
|---|---|---|
| On the desktop | your home folder `~` | `~/Cloud`, and `~/Downloads` points into it |
| How | copied back at boot, synced every 10 min and at teardown | mounted with gcsfuse; files are fetched when opened |
| For | settings, saves, Wine/Steam data, apps you unzip and run | big files you keep but rarely open |

```powershell
cdesk storage create main --region asia-south1
cdesk up --profile main
cdesk storage ls
cdesk storage pull main --part cloud     # copy to this PC (internet egress is billed)
cdesk storage rm main                    # type the name to confirm; deletes every file
```

- **No backups**: object versioning and soft delete are off; a deleted file is gone after the next sync.
  The only guard: nothing is uploaded until the boot restore has succeeded, so a failed restore can't wipe the bucket.
- **Teardown waits for the final sync.** If it fails, the VM is kept; retry, or force with `cdesk down --skip-sync`.
- **Spot reclaim**: Google gives ~30 s; a shutdown script uploads what changed since the last sync.
- **Not synced**: `~/NoSync`, caches, Trash, and Steam's game files (`steamapps/common`), which are
  re-downloaded each session. Proton saves in `steamapps/compatdata` are synced.
- **Keep the synced home small** (the GUI warns past 10 GiB): it is copied back at every boot.
  Put large files in `~/Cloud`.
- A profile's VM must run in the profile's region (same-region traffic to the buckets is free).

### Password lock (optional)

```powershell
cdesk storage lock main        # set or change the password (typed, never shown)
cdesk storage unlock main      # remove it
```

Or use **Password** in the Storage tab, or set one while creating a profile. A locked profile needs its password
to launch with, download or delete. Teardown never asks, so a VM can always be shut down. Scripts can pass it in
the `CDESK_PROFILE_PASSWORD` environment variable.

Only a salted scrypt hash is kept, in the local `.state/history.db`. That makes it a lock on cloud-desk on this
PC, not encryption: anyone with access to the Google Cloud project, or to that file, can get around it.

### Your own packages: `~/.cdesk/packages.txt`

```text
# one apt package per line, comments allowed
gimp
obs-studio
```

Put this file in the desktop's home folder. It is synced with the profile, and at every boot the packages are
installed after the desktop is ready (the session shows `packages.txt: ready (2)` or the error). Needs a
profile, and adds install time to each boot; for tools you always want, add them to `clouddesk/vm/provision.sh`
and rebuild the image.

## The desktop image

`cdesk image build` installs everything once on a spot `n1-standard-4` + T4 (so the NVIDIA driver is installed
and checked on a real GPU), saves the disk as `cdesk-desktop-<date>`, deletes the builder, and deletes the
previous image. Launches use the newest image automatically (`--image none` for plain Ubuntu).

### What's in it

| Layer | Where | Contents |
|---|---|---|
| Base | Google's `ubuntu-2404-lts-amd64` | Ubuntu 24.04 LTS, Google guest agent, cloud-init, OpenSSH, Python 3 |
| Desktop | `provision.sh` | KDE Plasma 5.27 (X11), Konsole, Dolphin, Xorg virtual display, PulseAudio, Firefox (Mozilla repo), Sunshine (pinned, checksum) |
| GPU | `provision.sh` | NVIDIA driver, Xorg driver, NVENC, 32-bit GL (unused on CPU VMs) |
| Apps | `provision.sh` | Wine 9 + winetricks, VS Code, Steam, Okular, Gwenview, VLC, Kate, Ark, 7-Zip, unar, Spectacle, Filelight, htop, git |
| Storage | `provision.sh` | rclone, gcsfuse, fuse3 |
| Per launch | `startup.sh` | resolution, Sunshine identity and password, profile restore/sync/mount, `packages.txt` |

Nothing personal is baked in; the last row is applied at each launch. Installing Steam accepts Valve's
license; you sign in on the desktop.

`cdesk image ls` flags an image as stale after 30 days, when `clouddesk/vm/provision.sh` changes, or when the
pinned Sunshine version changes.

## Experiments

Run a script on a throwaway VM from a small `experiment.toml`; outputs come back, the VM goes away.

```powershell
cdesk exp init my-exp                                   # writes my-exp/experiment.toml (commented template)
cdesk exp run examples/hello/experiment.toml --dry-run  # machine and price; creates nothing
cdesk exp run examples/hello/experiment.toml            # runs and streams; Ctrl+C to detach or abort
```

```text
experiment  hello-exp
machine     e2-standard-2: 2 vCPU, 8 GB, 20 GB disk, SPOT (retries 1)  in asia-south1 (Mumbai)
price       $0.0541/hr  ->  at most $0.05 for the 1 h hard cap (+ small egress)
deps        apt: jq | pip: numpy
run         python train.py
outputs     results/**, checkpoint.json  -> examples/hello/runs/{name}-{ts}  (synced every 1 min)
stream      serve :8765
```

### What happens

1. **Plan**: the machine is picked (exact, or the cheapest fit for `vcpu`/`ram_gb`) and priced.
2. **VM**: plain Ubuntu (not the desktop image), no service account, SSH only through IAP with a throwaway key.
3. **Upload**: your files (minus `exclude`) go to `/opt/exp`.
4. **Setup**, logged to `setup.log`: apt packages, the NVIDIA driver for a `gpu`, a venv with `pip` /
   `requirements`, then your `setup` shell as root.
5. **Build and run** as user `exp` in `/opt/exp`, with the venv on `PATH`, your `env`, and `CDESK_EXP`,
   `CDESK_ID`, `CDESK_WORKDIR`, `CDESK_ATTEMPT`, `CDESK_RESUMED`.
6. **Collect**: files matching `[output] files` are copied to `runs/<name>-<time>/outputs/`, also every
   `sync_minutes` while running. Next to them: `stdout.log`, `setup.log` and `result.json` (exit code, status,
   machine, attempts, wall time, estimated cost, output list).
7. **Delete**: the VM goes, and the network too if nothing else uses it.

Safety nets: the VM deletes itself at `max_hours` no matter what. If your PC goes away, the job keeps running,
then the VM waits `linger_minutes` for a collector and powers off (only its disk bills). A reclaimed spot VM is
recreated (`[spot] retries`) with the outputs synced so far put back, so a checkpointing job resumes
(`CDESK_RESUMED=1`); `fallback_on_demand` switches to on-demand when spot is unavailable.

### Quick calculations on any machine

Ask for a size instead of a machine and the cheapest fit is picked from live prices:

```toml
# 32+ vCPUs for half an hour, cheapest of four families
[vm]
vcpu = 32
family = ["e2", "n2d", "c2d", "c3d"]
spot = true
max_hours = 0.5

[run]
cmd = "python crunch.py"

[output]
files = ["results/**"]
```

In Mumbai this picks `c2d-highcpu-32` at $0.28/hr spot: at most $0.14 for the half-hour cap.

| Job | `[vm]` |
|---|---|
| Lots of memory | `ram_gb = 256`, `family = ["n2", "n2d"]` |
| GPU (driver installed for you) | `machine = "n1-standard-8"`, `gpu = "t4"` |
| Bigger GPU | `machine = "g2-standard-8"`, `gpu = "l4"` |
| Must not be interrupted | `spot = false` |

### Watching the output

While a run is attached (`exp run` without `--detach`, or `exp attach`), each output line goes to the terminal,
to `stdout.log`, and to `[stream]`:

```toml
[stream]
serve = 8765                                  # live page at http://127.0.0.1:8765 (late viewers get the backlog)
# serve_host = "0.0.0.0"                      # to watch from another device on your network
# websocket = "wss://example.com/ingest"      # push each line to your own endpoint
# headers = { Authorization = "Bearer ..." }
```

Messages are JSON: `{"type": "line", "line": ...}`, `{"type": "status", "status": ...}` and
`{"type": "end", "exit": ..., "status": ..., "outputs": ...}`, each with `exp` (the ID) and `t` (UTC time).
The push reconnects with backoff. A detached run streams nothing until you attach.

### Commands

```text
cdesk exp run spec.toml --dry-run [--json]   plan and price
cdesk exp run spec.toml -y --detach [--json] start it and return (prints the ID)
cdesk exp status ID [--json]                 live phase and exit code from the VM, cost so far (no SSH)
cdesk exp attach ID                          stream until it ends, then collect and delete
cdesk exp ls [--json]                        all experiments: state, VM, cost, results folder
cdesk exp logs ID [--setup]                  the local copy of its output
cdesk exp stop ID                            stop now, collect what exists, delete the VM
cdesk exp prune [ID | --all]                 delete finished or forgotten experiment VMs
```

## Costs

Prices are live list prices from Google's billing catalog (cached for a week). The running estimate is
uptime × hourly rate + measured internet egress; traffic between the VM and its profile buckets is free and
left out. Estimates were within ~4% of the real bill in testing; the bill itself, with credits and taxes, is
in Cloud Billing.

Typical figures in Mumbai (`asia-south1`), spot, 30 GB disk:

| Desktop | VM per hour | Stream data |
|---|---|---|
| e2-standard-4 (CPU) | $0.104 | |
| n1-standard-4 + T4 | $0.219 | $0.12/GiB to India; about 1–3 GiB/hour, up to ~3.5 GiB/hour at 8 Mbps |
| g2-standard-4 + L4 | $0.399 | |

Storage: $0.023/GiB-month for profile buckets, about $0.24/month for the image.

## Safety

- Only resources named `cdesk-*` and labelled `managed-by=cloud-desk` are ever deleted; a network named
  `cdesk-net` that cloud-desk didn't create is refused.
- The stream ports are open to your IP only; SSH and the Sunshine web UI are reachable only through IAP.
- Every VM has a hard `--max-run-duration`, so a forgotten VM deletes itself.
- Desktop VMs without a profile have no service account. A profile VM's account can use only that profile's
  two buckets, and the desktop user is blocked from the metadata server.
- The local GUI API listens on `127.0.0.1`, checks the Host header and requires a random per-launch token.

## Project layout

```text
clouddesk/
  cli/            command line: desktop, storage, image and exp commands
  gui/            the app: backend (state, jobs), server (local API), web/index.html
  exp/            experiments: jobspec, bundle, ssh, stream, records, runner
  vm/             scripts sent to VMs: startup.sh, provision.sh, exp_runner.sh
  config.py       settings (.env), paths, names, machine families and GPUs
  gcp.py          gcloud wrapper, REST token, IAP tunnels
  pricing.py      billing catalog prices and hourly rates
  compute.py      regions, machine types, quotas, network, VM helpers
  desktop.py      desktop launch, final sync, teardown
  doctor.py       setup checks
  storage.py      storage profiles
  locks.py        optional profile passwords
  image.py        the desktop image
  moonlight.py    Sunshine identity, Moonlight pairing and streaming
  costs.py        cost estimates and the history database
  state.py        the running session and saved preferences
.claude/skills/  the cloud-desk skill for AI assistants (AGENTS.md points to it)
examples/         experiment examples (hello, gpu)
tests/            pytest suite (no cloud access needed)
```

## AI assistants

The repo ships a skill for AI coding assistants: [.claude/skills/cloud-desk](.claude/skills/cloud-desk/SKILL.md).
Claude Code picks it up automatically; other tools read [AGENTS.md](AGENTS.md), which points to it. With it, an
assistant checks the setup, prices a launch, asks before anything that costs money or deletes data, runs
desktops and experiments, and confirms nothing is left billing.

What makes the CLI easy to automate:

- `--json` on every read command (`doctor`, `status`, `prices`, `history`, `storage ls`, `image ls`, `exp ls`,
  `exp status`);
  progress goes to stderr, so stdout is one JSON document.
- `up --dry-run`, `down --dry-run` and `exp run --dry-run` show the plan; `-y` / `--json` never prompt.
- `exp run -y --detach --json` starts an experiment and prints its ID; `exp status ID --json` follows it.
- `up --json` returns once the desktop is ready; `cdesk wait` does the same for a desktop that's already launching.
- Exit codes: `0` done, `1` error, `2` desktop setup failed, `3` final sync failed (the VM was kept),
  `4` a profile password is missing or wrong.

## Development

```powershell
pip install -r requirements-dev.txt
pytest
ruff check . && ruff format --check .
```

The tests use a fake `gcloud`, so they never touch Google Cloud.

## License

[MIT](LICENSE)
