---
name: cloud-desk
description: Operate cloud-desk, the `cdesk` CLI in this repo, for the user. Launch, connect to and tear down Google Cloud desktops (CPU, T4, L4); manage storage profiles and the desktop image; run scripts as experiments on throwaway VMs; report what is running and what it costs; diagnose setup problems. Use when the user asks to start or stop a cloud desktop or GPU VM, run something in the cloud, check costs or running VMs, or set up cloud-desk.
---

# cloud-desk

`cdesk` creates Google Cloud VMs that bill by the minute. Everything it creates is named `cdesk-*`, labelled
`managed-by=cloud-desk`, and lives on its own network. Command and JSON details: [reference.md](reference.md).

## Rules

- **Ask before spending or deleting.** Show the price from a dry run and get a yes for: `up`, `image build`,
  `storage create`, `exp run`, `down`, `storage rm` (deletes every file, no backups), `image rm`,
  `exp stop`, `exp prune`. Read-only commands need no confirmation.
- **Never pass `--skip-sync`** unless the user agrees to lose changes since the last sync.
- **Read with `--json`.** Stdout is one JSON document; progress goes to stderr.
- **Always pass `-y` or `--json` when acting**, so nothing waits on a prompt.
- **Use `cdesk`, not raw `gcloud`**, to create or delete anything; it never touches resources it didn't create.
- **Finish clean.** After a session, `cdesk down --dry-run --json` must list no `items`, unless the user
  wants the desktop kept.
- **Locked profiles:** never ask for a profile password in chat, guess it or work around the lock. Have the user
  run the command themselves, or set `CDESK_PROFILE_PASSWORD` in their own shell.
- **Keep `.env` and `.state/` private**: don't print, upload or commit them.

## Start

```bash
cdesk doctor --json
```

`ok: false` means a required check failed; each failed check has a `fix`. Warnings (`required: false`) only
limit features: no GPU quota, no image, Moonlight missing.

## Desktop

```bash
cdesk up --machine e2-standard-4 --spot --hours 2 --dry-run --json   # price and warnings; creates nothing
cdesk up --machine e2-standard-4 --spot --hours 2 --json             # after the user says yes
cdesk connect                                                         # opens Moonlight on the user's PC
cdesk status --json                                                   # running?, setup, sync, cost so far
cdesk down --dry-run --json                                           # what would be deleted
cdesk down -y --json                                                  # after the user says yes
```

| Need | Flags |
|---|---|
| Everyday desktop | `--machine e2-standard-4 --spot` |
| GPU, games | `--gpu t4 --machine n1-standard-4 --spot --res 1920x1080 --mbps 20 --disk 150` |
| Faster GPU | `--gpu l4 --machine g2-standard-4 --spot` |
| Keep files between sessions | `--profile NAME` (VM runs in the profile's region) |
| Can't be interrupted | leave out `--spot` |

- `up --json` waits for setup (about 1-2 min with the image) and prints the status.
- **First connection:** Moonlight shows a 4-digit PIN on the user's screen. Ask for it, then run `cdesk pin 1234`.
  Later VMs need no PIN.
- **Stream blocked after the user's IP changed:** run `cdesk allow-ip`.
- The VM deletes itself after `--hours`. A spot VM can disappear at any time; `status` then shows
  `running: false`, and `cdesk down -y` removes the leftover network.

## Storage profiles

```bash
cdesk storage ls --json
cdesk storage create NAME --region asia-south1 -y
cdesk storage pull NAME --part cloud -y      # copies to this PC; internet egress is billed
cdesk storage rm NAME                        # asks the user to type the name; leave it to them
```

On the desktop: `~` is synced (at boot, every 10 min, at teardown); `~/Cloud` and `~/Downloads` live in the
cloud bucket. `~/.cdesk/packages.txt` lists apt packages installed at every boot.

## Desktop image

`cdesk image ls --json` shows the image and any `stale` reasons. A rebuild (`cdesk image build -y`) takes about
25 minutes on a spot T4, ≈ $0.10. Launches use the newest image; `--image none` means plain Ubuntu.

## Experiments

Write an `experiment.toml` next to the user's code (fields: [reference.md](reference.md#experimentoml)):

```toml
name = "crunch"
[vm]
vcpu = 16                       # or machine = "n1-standard-8" with gpu = "t4"
family = ["e2", "n2d", "c2d"]   # cheapest fit wins
spot = true
max_hours = 1                   # hard cap: the VM deletes itself
[deps]
pip = ["numpy"]
[run]
cmd = "python crunch.py"
[output]
files = ["results/**"]
```

```bash
cdesk exp run experiment.toml --dry-run --json      # machine, price, upload size; creates nothing
cdesk exp run experiment.toml -y --detach --json    # after the user says yes; prints {"id", "results"}
cdesk exp status ID --json                          # live phase ("setup: ...", "running", "done",
                                                    # "failed: ..."), exit code, cost so far; no SSH
cdesk exp attach ID                                 # streams until done, then collects and deletes the VM
```

- Poll `exp status` (every minute or two) while it runs; when `phase` is `done` or starts with `failed`,
  run `cdesk exp attach ID` to collect the outputs and delete the VM. Run `attach` in the background.
- Results: `<results>/outputs/` (the `[output] files`), `stdout.log`, `setup.log` (installs) and `result.json`
  (exit code, status, wall time, estimated cost).
- `exp logs ID` shows only the local copy, which grows while attached.
- Live output for the user: `[stream] serve = 8765` gives them a page at `http://127.0.0.1:8765` during an
  attached run; `[stream] websocket` pushes each line to their endpoint.
- The job must checkpoint to survive spot reclaims: when `CDESK_RESUMED=1`, read the files it saved earlier.

## When something fails

| Symptom | Do |
|---|---|
| Exit code 2 (setup failed) | `cdesk logs`; then `cdesk down -y` (with consent) and retry |
| Exit code 3 (final sync failed; VM kept) | retry `cdesk down -y`; tell the user before any `--skip-sync` |
| `no zone ... could create` | spot capacity is out: try another region (`cdesk prices --json`) or on-demand |
| Quota warning in a dry run | tell the user which quota to raise (IAM & Admin → Quotas) |
| Moonlight remembers an older PC | the user deletes that PC in Moonlight, then `cdesk connect` again |
| Exit code 4 (profile locked or wrong password) | the user runs it themselves (see Rules) |
| `profile ... lives in REGION` | launch in that region, or drop `--profile` |
