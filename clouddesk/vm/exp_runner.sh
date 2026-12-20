#!/bin/bash
# cloud-desk experiment runner. cdesk uploads it with the bundle to /opt/exp/.cdesk/ and starts it
# as a transient systemd unit (root), so the run survives your PC disconnecting.
#
# Phases: packages (+ NVIDIA driver) -> python venv -> custom setup -> build -> run -> linger.
# Progress goes to guest attributes cdesk/exp + cdesk/exit (readable without SSH) and to
# .cdesk/status. run.log is what you see streamed: phase markers + build/run output.
# setup.log holds the noisy package installs (its tail is copied into run.log on failure).
#
# After the run: wait LINGER_MIN for the PC to collect outputs (it touches .cdesk/collected, then
# deletes the VM). If nobody collects, power off: compute billing stops, the disk is kept so
# `cdesk exp attach` can still start the VM and fetch results, `cdesk exp prune` deletes it.
set -uo pipefail

W=/opt/exp; C=$W/.cdesk; L=/var/log/cdesk-exp
mkdir -p "$L"; touch "$L/run.log" "$L/setup.log"; chmod 644 "$L"/*.log
exec >>"$L/run.log" 2>&1
MD=http://metadata.google.internal/computeMetadata/v1/instance
ga()     { curl -s -X PUT --data "$2" -H "Metadata-Flavor: Google" "$MD/guest-attributes/cdesk/$1" >/dev/null || true; }
status() { echo "$1" > "$C/status"; ga exp "$1"; echo "==> [cdesk] $(date -u +%H:%M:%S) $1"; }
quiet()  { "$@" >>"$L/setup.log" 2>&1; }

# shellcheck source=/dev/null
. "$C/job.env"   # APT=(...) PIP=(...) REQS GPU LINGER_MIN (shell-quoted by exp.py)

linger() {
  for ((i = 0; i < LINGER_MIN * 6; i++)); do
    [ -f "$C/collected" ] && return
    sleep 10
  done
  echo "==> [cdesk] outputs not collected after ${LINGER_MIN} min: powering off (disk kept; 'cdesk exp attach' can still fetch them)"
  systemctl poweroff
}
finish() {  # finish <exit code> <status text>
  echo "$1" > "$C/exit"; ga exit "$1"; status "$2"; linger; exit 0
}
fail() {
  echo "---- last lines of setup.log ----"; tail -n 40 "$L/setup.log"; echo "----"
  finish 100 "failed: $1"
}

status "setup: packages"
export DEBIAN_FRONTEND=noninteractive
APTX=(-y -q -o DPkg::Lock::Timeout=600)   # fresh images run unattended-upgrades at boot
quiet apt-get -o DPkg::Lock::Timeout=600 update -q || fail "apt update"
quiet apt-get install "${APTX[@]}" --no-install-recommends ca-certificates curl python3-venv python3-pip "${APT[@]}" \
  || fail "apt install"

if [ "$GPU" = nvidia ]; then
  status "setup: nvidia driver (several minutes)"
  quiet apt-get install "${APTX[@]}" ubuntu-drivers-common || fail "install ubuntu-drivers"
  quiet ubuntu-drivers install --gpgpu || quiet ubuntu-drivers install || fail "nvidia driver install"
  if ! command -v nvidia-smi >/dev/null; then   # --gpgpu leaves out the utils (nvidia-smi)
    # Branch from whatever got installed, e.g. nvidia-headless-no-dkms-595-server-open -> 595-server
    # (utils packages have no -open flavour: nvidia-utils-595-server).
    BR="$(dpkg-query -W -f='${Package}\n' 'nvidia-*' 2>/dev/null \
          | grep -oE '^nvidia-(driver|headless|headless-no-dkms)-[0-9]+(-server)?' | head -1 \
          | grep -oE '[0-9]+(-server)?$')"
    echo "nvidia driver branch: ${BR:-?}"
    [ -n "$BR" ] || fail "could not tell which nvidia driver branch was installed"
    quiet apt-get install "${APTX[@]}" "nvidia-utils-$BR" || fail "install nvidia-utils-$BR"
  fi
  modprobe nvidia || fail "nvidia kernel module did not load"
  command -v nvidia-smi >/dev/null || fail "nvidia-smi is missing"
  nvidia-smi -L || fail "nvidia-smi sees no GPU"
  ga gpu "$(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader | head -1)"
fi

chown -R exp:exp "$W"
as_exp() { runuser -u exp -- "$@"; }

if [ ${#PIP[@]} -gt 0 ] || [ -n "$REQS" ]; then
  status "setup: python venv"
  quiet as_exp python3 -m venv "$W/.venv" || fail "python venv"
  quiet as_exp "$W/.venv/bin/pip" install -q --upgrade pip || fail "pip upgrade"
  if [ ${#PIP[@]} -gt 0 ]; then quiet as_exp "$W/.venv/bin/pip" install "${PIP[@]}" || fail "pip install"; fi
  if [ -n "$REQS" ]; then quiet as_exp "$W/.venv/bin/pip" install -r "$W/$REQS" || fail "pip install -r $REQS"; fi
fi

if [ -s "$C/setup.sh" ]; then
  status "setup: custom (root)"
  (cd "$W" && bash -e "$C/setup.sh") >>"$L/setup.log" 2>&1 || fail "custom setup"
  chown -R exp:exp "$W"
fi

# Build and run as user exp, in the workdir, with the venv first on PATH and the spec's env vars.
user_step() {
  as_exp env -C "$W" HOME=/home/exp PATH="$W/.venv/bin:/usr/local/bin:/usr/bin:/bin" \
    bash -c 'set -a; . "$1"; set +a; exec bash -e "$2"' _ "$C/user.env" "$1"
}
if [ -s "$C/build.sh" ]; then
  status "building"
  user_step "$C/build.sh"; rc=$?
  [ $rc -eq 0 ] || finish $rc "failed: build exited $rc"
fi

status "running"
user_step "$C/run.sh"; code=$?
if [ $code -eq 0 ]; then finish 0 "done"; else finish $code "failed: run exited $code"; fi
