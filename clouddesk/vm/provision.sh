# Everything installed on the desktop VM; sourced by startup.sh (which defines md/status/fail/extra).
#   image build:        prov_image, then prov_image_finish
#   plain Ubuntu boot:  prov_base (+ prov_nvidia, prov_storage), then prov_wine and prov_apps after "ready"
# Changing a command here changes the image recipe hash, so older images show as stale.

export DEBIAN_FRONTEND=noninteractive
APT="apt-get -y -q -o DPkg::Lock::Timeout=300"

# Packages Ubuntu can't find in the base archive come from multiverse (steam-installer).
prov_sources() {
  local f=/etc/apt/sources.list.d/ubuntu.sources
  if [ -f "$f" ] && ! grep -q '^Components:.*multiverse' "$f"; then
    sed -i '/^Components:/ s/$/ multiverse/' "$f"
  fi
}

# Checked key import: $1 url, $2 keyring path (.gpg, binary), $3 expected fingerprint ("" = https only).
prov_key() {
  local tmp; tmp="$(mktemp)"
  curl -sfL "$1" -o "$tmp" || return 1
  if [ -n "$3" ]; then
    local fpr
    fpr="$(gpg -n -q --import --import-options import-show "$tmp" 2>/dev/null \
           | awk '/^pub/{getline; gsub(/^ +| +$/,""); print}' | tr '\n' ' ')"
    case " $fpr " in *" $3 "*) ;; *) echo "key fingerprint mismatch for $1: $fpr"; rm -f "$tmp"; return 1;; esac
  fi
  install -d -m 0755 /etc/apt/keyrings
  if head -c 5 "$tmp" | grep -q -- '-----'; then gpg --dearmor < "$tmp" > "$2"; else cp "$tmp" "$2"; fi
  chmod 644 "$2"; rm -f "$tmp"
}

prov_user() {
  id desk >/dev/null 2>&1 || useradd -m -s /bin/bash -G input,video,audio desk
  # desk has no password; passwordless sudo is fine on a single-user VM reachable only from your IP.
  echo "desk ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-cdesk-desk
  chmod 440 /etc/sudoers.d/90-cdesk-desk
  visudo -cf /etc/sudoers.d/90-cdesk-desk || { rm -f /etc/sudoers.d/90-cdesk-desk; return 1; }
}

# ---------------------------------------------------------------- base desktop
prov_base() {
  status "installing packages (takes a few minutes)"
  $APT update || fail "apt update"
  # KDE Plasma 5.27 (Ubuntu 24.04), started as an X11 session so Sunshine can capture it.
  $APT install --no-install-recommends \
    kde-plasma-desktop plasma-workspace kwin-x11 konsole dolphin breeze fonts-noto-core \
    dbus-x11 xserver-xorg-core xserver-xorg-video-dummy \
    xserver-xorg-input-libinput x11-xserver-utils pulseaudio \
    ca-certificates curl gnupg || fail "apt install desktop"
  command -v startplasma-x11 >/dev/null || fail "startplasma-x11 missing (no Plasma X11 session)"
  # startup.sh runs Xorg on :0 itself, so no display manager; no suspend on a streamed VM.
  for u in sddm lightdm gdm3 sleep.target suspend.target hibernate.target hybrid-sleep.target; do
    systemctl disable --now "$u" 2>/dev/null; systemctl mask "$u" 2>/dev/null
  done; true

  status "installing firefox (Mozilla's apt repo, not the snap)"
  # Steps from https://support.mozilla.org/en-US/kb/install-firefox-linux ; key fingerprint is checked.
  prov_key https://packages.mozilla.org/apt/repo-signing-key.gpg /etc/apt/keyrings/packages.mozilla.org.gpg \
    35BAA0B33E9EB396F59CA838C0BA5CE6DC6315A3 || fail "mozilla key (download or fingerprint)"
  echo "deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.gpg] https://packages.mozilla.org/apt mozilla main" \
    > /etc/apt/sources.list.d/mozilla.list
  cat > /etc/apt/preferences.d/mozilla <<'EOF'
Package: *
Pin: origin packages.mozilla.org
Pin-Priority: 1000

Package: firefox*
Pin: release o=Ubuntu
Pin-Priority: -1
EOF
  $APT update || fail "apt update (mozilla)"
  $APT install firefox || fail "install firefox"

  status "installing sunshine"
  local url sha
  url="$(md sunshine-deb-url)" || fail "no sunshine-deb-url metadata"
  sha="$(md sunshine-deb-sha256)" || fail "no sunshine-deb-sha256 metadata"
  curl -sfL -o /tmp/sunshine.deb "$url" || fail "download sunshine"
  echo "$sha  /tmp/sunshine.deb" | sha256sum -c - || fail "sunshine checksum mismatch"
  $APT install /tmp/sunshine.deb || fail "install sunshine"
  rm -f /tmp/sunshine.deb
  prov_user || fail "create desk user"
}

# ---------------------------------------------------------------- NVIDIA (needs a GPU present)
prov_nvidia() {
  status "installing nvidia driver (several minutes)"
  $APT install ubuntu-drivers-common || fail "install ubuntu-drivers"
  ubuntu-drivers install || fail "nvidia driver install"
  # ubuntu-drivers may pick a -server/-open flavour that skips the Xorg driver or the NVENC library;
  # install both explicitly for the same driver branch (e.g. nvidia-driver-570-server-open -> 570-server).
  local pkg branch
  pkg="$(dpkg-query -W -f='${Package}\n' 'nvidia-driver-*' 2>/dev/null | grep -E '^nvidia-driver-[0-9]' | head -1)"
  [ -n "$pkg" ] || fail "no nvidia-driver package after ubuntu-drivers install"
  branch="${pkg#nvidia-driver-}"; branch="${branch%-open}"
  extra gpu "driver $pkg"
  $APT install "xserver-xorg-video-nvidia-$branch" "libnvidia-encode-$branch" \
    || fail "install Xorg driver / NVENC for $branch"
  echo "$branch" > /etc/cdesk-nvidia-branch
}

nv_branch() { cat /etc/cdesk-nvidia-branch 2>/dev/null; }

# ---------------------------------------------------------------- storage tools (profiles)
prov_storage() {
  # rclone: home sync (keeps symlinks and file modes); gcsfuse: the ~/Cloud mount.
  $APT install --no-install-recommends rclone fuse3 iptables || return 1
  # gcsfuse from Google's apt repo (https://cloud.google.com/storage/docs/cloud-storage-fuse/install).
  prov_key https://packages.cloud.google.com/apt/doc/apt-key.gpg /etc/apt/keyrings/cloud.google.gpg "" || return 1
  echo "deb [signed-by=/etc/apt/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt gcsfuse-noble main" \
    > /etc/apt/sources.list.d/gcsfuse.list
  $APT update && $APT install gcsfuse
}

# ---------------------------------------------------------------- Wine (Windows apps)
# Wine 9.0 from Ubuntu's own archive (universe). 32-bit Windows programs need wine32 (i386).
# Without a GPU, 3D goes through Mesa's software drivers.
prov_wine() {
  dpkg --add-architecture i386 && $APT update && \
  $APT install --no-install-recommends \
    wine wine64 wine32:i386 winetricks fonts-wine cabextract \
    libgl1-mesa-dri libgl1-mesa-dri:i386 mesa-vulkan-drivers mesa-vulkan-drivers:i386
}

# ---------------------------------------------------------------- everyday apps, VS Code, Steam
# APPS_ERR names the part that failed (shown in the status / build log).
prov_apps() {
  APPS_ERR=""
  prov_sources
  dpkg --add-architecture i386
  $APT update || { APPS_ERR="apt update"; return 1; }
  $APT install --no-install-recommends \
    unzip zip p7zip-full unar ark okular gwenview vlc kate kde-spectacle filelight kcalc \
    htop git wget python3-venv fonts-noto-color-emoji xdg-utils || { APPS_ERR="desktop tools"; return 1; }

  # VS Code from Microsoft's repo (https://code.visualstudio.com/docs/setup/linux), key fingerprint
  # checked. Its package would add a second copy of the repo; tell it not to.
  prov_key https://packages.microsoft.com/keys/microsoft.asc /etc/apt/keyrings/packages.microsoft.gpg \
    BC528686B50D79E339D3721CEB3E94ADBE1229CF || { APPS_ERR="microsoft key"; return 1; }
  echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/packages.microsoft.gpg] https://packages.microsoft.com/repos/code stable main" \
    > /etc/apt/sources.list.d/vscode.list
  echo "code code/add-microsoft-repo boolean false" | debconf-set-selections

  # Steam from multiverse; installing it accepts Valve's license. Signing in happens on the desktop.
  for o in steam steam-installer; do
    echo "$o steam/question select I AGREE" | debconf-set-selections
    echo "$o steam/license note ''" | debconf-set-selections
  done
  $APT update || { APPS_ERR="apt update (vscode repo)"; return 1; }
  $APT install code || { APPS_ERR="vscode"; return 1; }
  $APT install steam-installer || { APPS_ERR="steam"; return 1; }
  # Many games are 32-bit: on a GPU they need NVIDIA's 32-bit GL/Vulkan libraries too.
  local b; b="$(nv_branch)"
  if [ -n "$b" ]; then
    $APT install "libnvidia-gl-$b:i386" || echo "cdesk: no 32-bit NVIDIA GL for $b (64-bit games still work)"
  else
    $APT install --no-install-recommends libgl1-mesa-dri:i386 mesa-vulkan-drivers:i386 || true
  fi
}

# ---------------------------------------------------------------- image build
prov_image() {
  prov_base
  if [ "$(md cdesk-gpu || echo none)" = nvidia ]; then
    prov_nvidia
    nvidia-smi -L || fail "nvidia-smi sees no GPU on the image builder"
  fi
  status "installing storage tools"; prov_storage || fail "install storage tools"
  status "installing wine";          prov_wine    || fail "install wine"
  status "installing apps (VS Code, Steam, tools)"; prov_apps || fail "install apps: $APPS_ERR"
}

prov_image_finish() {
  status "cleaning up the image"
  # No background apt runs on short-lived VMs (they'd hold the dpkg lock during setup).
  systemctl disable --now apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service 2>/dev/null || true
  $APT clean   # keeps the package lists, so packages.txt installs at launch need no full update
  rm -rf /tmp/* /var/tmp/*
  journalctl --rotate >/dev/null 2>&1; journalctl --vacuum-time=1s >/dev/null 2>&1 || true
  cat > /etc/cdesk-image <<EOF
recipe=$(md cdesk-recipe || echo unknown)
built=$(date -u +%Y-%m-%dT%H:%M:%SZ)
nvidia=$(nv_branch)
EOF
  # Each VM made from the image must get its own machine id and SSH host keys.
  truncate -s 0 /etc/machine-id; rm -f /var/lib/dbus/machine-id
  rm -f /etc/ssh/ssh_host_*
  sync
}
