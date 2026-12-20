#!/bin/bash
# cloud-desk desktop VM, run as root at boot: KDE Plasma (X11) on a virtual display or the NVIDIA GPU,
# streamed by Sunshine to Moonlight. Installs come from provision.sh unless the VM was made from the
# cdesk image (/etc/cdesk-image). With a storage profile, /home/desk is restored from the home bucket
# and synced back, and the cloud bucket is mounted at ~/Cloud.
set -uo pipefail

MDURL="http://metadata.google.internal/computeMetadata/v1/instance"
md()     { curl -sf -H "Metadata-Flavor: Google" "$MDURL/attributes/$1"; }
status() { curl -s -X PUT --data "$1" -H "Metadata-Flavor: Google" \
             "$MDURL/guest-attributes/cdesk/status" >/dev/null || true; echo "cdesk: $1"; }
fail()   { status "failed: $1"; exit 1; }
extra()  { curl -s -X PUT --data "$2" -H "Metadata-Flavor: Google" \
             "$MDURL/guest-attributes/cdesk/$1" >/dev/null || true; echo "cdesk $1: $2"; }

if [ -f /var/lib/cdesk-done ]; then status ready; exit 0; fi

install -d /usr/local/lib/cdesk
md cdesk-provision > /usr/local/lib/cdesk/provision.sh || fail "no cdesk-provision metadata"
# shellcheck source=provision.sh
. /usr/local/lib/cdesk/provision.sh

GPU="$(md cdesk-gpu || echo none)"
if [ "$(md cdesk-mode || echo desktop)" = image ]; then   # `cdesk image build`
  prov_image
  prov_image_finish
  status image-ready
  exit 0
fi

RES="$(md cdesk-res || echo 1280x720)"
SUN_USER="$(md sunshine-user)" || fail "no sunshine-user metadata"
SUN_PASS="$(md sunshine-pass)" || fail "no sunshine-pass metadata"
W="${RES%x*}"; H="${RES#*x}"
HOME_BUCKET="$(md cdesk-home-bucket || true)"
CLOUD_BUCKET="$(md cdesk-cloud-bucket || true)"

IMAGE=0
if [ -f /etc/cdesk-image ]; then
  IMAGE=1
  status "starting from the cdesk image"
  extra image "$(sed -n 's/^built=//p' /etc/cdesk-image)"
  prov_user || fail "desk user"
else
  prov_base
fi
DUID="$(id -u desk)"; DGID="$(id -g desk)"
loginctl enable-linger desk   # gives desk a /run/user/UID and a user session bus

# ------------------------------------------------------------------ storage profile
setup_profile() {
  install -d -m 755 /etc/cdesk /var/lib/cdesk
  rm -f /var/lib/cdesk/restored
  cat > /etc/cdesk/sync.env <<EOF
HOME_BUCKET=$HOME_BUCKET
CLOUD_BUCKET=$CLOUD_BUCKET
INTERVAL_MIN=$(md cdesk-sync-minutes || echo 10)
EOF
  # Never synced: the cloud mount and its Downloads link, caches, Sunshine's per-boot config, and
  # Steam's game files (re-downloaded each session; Proton saves in steamapps/compatdata ARE synced).
  cat > /etc/cdesk/sync-excludes <<'EOF'
/Cloud/**
/Downloads
/Downloads/**
/NoSync/**
/.cache/**
/.local/share/Trash/**
/.thumbnails/**
/.config/sunshine/**
/.local/share/Steam/steamapps/common/**
/.local/share/Steam/steamapps/downloading/**
/.local/share/Steam/steamapps/shadercache/**
/.local/share/Steam/steamapps/temp/**
/.local/share/Steam/logs/**
/.local/share/Steam/appcache/httpcache/**
EOF
  cat > /usr/local/bin/cdesk-rclone <<'EOF'
#!/bin/bash
# rclone on the profile's buckets with the VM's own service account (metadata server, root only).
# --links keeps symlinks (Wine, Steam) as small link files instead of following them.
export RCLONE_GCS_ENV_AUTH=true RCLONE_GCS_BUCKET_POLICY_ONLY=true RCLONE_GCS_NO_CHECK_BUCKET=true
exec rclone --links --metadata --fast-list --transfers 16 --checkers 32 --log-level NOTICE "$@"
EOF
  chmod 755 /usr/local/bin/cdesk-rclone

  # Only root (sync, mount) may use the metadata server's credentials. desk has passwordless sudo, so
  # this is defence in depth; the service account can only reach this profile's two buckets anyway.
  iptables -C OUTPUT -d 169.254.169.254 -m owner --uid-owner "$DUID" -j REJECT 2>/dev/null \
    || iptables -I OUTPUT -d 169.254.169.254 -m owner --uid-owner "$DUID" -j REJECT \
    || fail "metadata block for desk"
  # Count bytes root sends off the VM (rclone and gcsfuse to Cloud Storage, free in-region) so the
  # egress estimate leaves them out; the stream and your apps run as desk and still count.
  iptables -N CDESK_GAPI 2>/dev/null || true
  iptables -C OUTPUT -m owner --uid-owner 0 ! -d 10.0.0.0/8 -j CDESK_GAPI 2>/dev/null \
    || iptables -A OUTPUT -m owner --uid-owner 0 ! -d 10.0.0.0/8 -j CDESK_GAPI

  status "restoring home from gs://$HOME_BUCKET"
  if cdesk-rclone copy ":gcs:$HOME_BUCKET" /home/desk --exclude-from /etc/cdesk/sync-excludes \
       > /var/log/cdesk-restore.log 2>&1; then
    touch /var/lib/cdesk/restored   # syncing is locked until this exists
  else
    fail "restoring home failed: $(tail -n 1 /var/log/cdesk-restore.log)"
  fi
  chown -R desk:desk /home/desk
  # Cloud Storage keeps no file permissions: put back the ones cdesk-sync recorded (executables,
  # private files like ~/.ssh keys). Format: "<octal mode> <path relative to home>", NUL-separated.
  if [ -f /home/desk/.cdesk/modes ]; then
    while IFS= read -r -d '' e; do
      chmod "${e%% *}" "/home/desk/${e#* }" 2>/dev/null || true
    done < /home/desk/.cdesk/modes
  fi
  extra home-bytes "$(du -sbx /home/desk | cut -f1)"

  status "mounting ~/Cloud"
  install -d -o desk -g desk -m 755 /home/desk/Cloud
  local sw=""
  gcsfuse --help 2>&1 | grep -q -- '--enable-streaming-writes' && sw="--enable-streaming-writes"
  cat > /etc/systemd/system/cdesk-cloud.service <<EOF
[Unit]
Description=cloud-desk ~/Cloud (gcsfuse mount of gs://$CLOUD_BUCKET)
After=network-online.target
Wants=network-online.target
Before=cdesk-session.service
[Service]
ExecStart=/usr/bin/gcsfuse --foreground --implicit-dirs $sw --uid $DUID --gid $DGID --file-mode 775 --dir-mode 775 -o allow_other $CLOUD_BUCKET /home/desk/Cloud
ExecStop=/bin/fusermount3 -u /home/desk/Cloud
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now cdesk-cloud.service || fail "start ~/Cloud mount"
  local i
  for i in $(seq 1 30); do mountpoint -q /home/desk/Cloud && break; sleep 1; done
  mountpoint -q /home/desk/Cloud || fail "~/Cloud did not mount (see: journalctl -u cdesk-cloud)"
  runuser -u desk -- mkdir -p /home/desk/Cloud/Downloads || fail "create ~/Cloud/Downloads"
  # Browser (and any app's) downloads land in the cloud bucket.
  if [ -d /home/desk/Downloads ] && [ ! -L /home/desk/Downloads ]; then
    runuser -u desk -- cp -a /home/desk/Downloads/. /home/desk/Cloud/Downloads/ 2>/dev/null || true
    rm -rf /home/desk/Downloads
  fi
  ln -sfn /home/desk/Cloud/Downloads /home/desk/Downloads
  chown -h desk:desk /home/desk/Downloads

  # Sync daemon: every INTERVAL_MIN minutes, and once more when cdesk asks for the final sync at
  # teardown (metadata cdesk-final-sync=<nonce>; it answers in guest attribute cdesk/final).
  cat > /usr/local/bin/cdesk-sync <<'EOF'
#!/bin/bash
# One sync of /home/desk -> home bucket. Refuses until the boot restore succeeded, so a failed
# restore can never upload an empty home over your files (there are no backups).
. /etc/cdesk/sync.env
MDURL="http://metadata.google.internal/computeMetadata/v1/instance"
extra() { curl -s -X PUT --data "$2" -H "Metadata-Flavor: Google" \
            "$MDURL/guest-attributes/cdesk/$1" >/dev/null || true; }
[ -f /var/lib/cdesk/restored ] || { extra sync "off: home was not restored"; exit 1; }
exec 9>/run/cdesk-sync.lock
flock -w "${LOCK_WAIT:-600}" 9 || exit 1
# Record every non-default permission (files not 644, folders not 755) so the restore can put
# executables and private files back exactly; Cloud Storage itself keeps no permissions.
install -d -o desk -g desk /home/desk/.cdesk
find /home/desk -xdev \( -path /home/desk/Cloud -o -path /home/desk/.cache -o -path /home/desk/NoSync \
     -o -path /home/desk/.local/share/Steam/steamapps/common \) -prune -o \
     \( -type f ! -perm 644 -o -type d ! -perm 755 \) -printf '%m %P\0' > /home/desk/.cdesk/modes.tmp 2>/dev/null
mv /home/desk/.cdesk/modes.tmp /home/desk/.cdesk/modes; chown desk:desk /home/desk/.cdesk/modes
if ${SYNC_TIMEOUT:+timeout "$SYNC_TIMEOUT"} cdesk-rclone sync /home/desk ":gcs:$HOME_BUCKET" \
     --exclude-from /etc/cdesk/sync-excludes > /var/log/cdesk-sync.log 2>&1; then
  extra sync ok; extra sync-last "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  extra home-bytes "$(du -sbx /home/desk 2>/dev/null | cut -f1)"
else
  extra sync "failed: $(tail -n 1 /var/log/cdesk-sync.log | cut -c1-200)"; exit 1
fi
EOF
  cat > /usr/local/bin/cdesk-syncd <<'EOF'
#!/bin/bash
. /etc/cdesk/sync.env
MDURL="http://metadata.google.internal/computeMetadata/v1/instance"
md()    { curl -sf -H "Metadata-Flavor: Google" "$MDURL/attributes/$1"; }
extra() { curl -s -X PUT --data "$2" -H "Metadata-Flavor: Google" \
            "$MDURL/guest-attributes/cdesk/$1" >/dev/null || true; }
last=$(date +%s); final=""; acct=0
gapi() { iptables -nvx -L OUTPUT 2>/dev/null | awk '$3=="CDESK_GAPI"{b+=$2} END{print b+0}'; }
while true; do
  if [ $(( $(date +%s) - acct )) -ge 60 ]; then extra gapi-bytes "$(gapi)"; acct=$(date +%s); fi
  req="$(md cdesk-final-sync || true)"
  if [ -n "$req" ] && [ "$req" != "$final" ]; then
    extra sync "final: closing the desktop so apps finish writing"
    systemctl stop cdesk-sunshine.service cdesk-session.service
    sleep 3
    extra sync "final: uploading"
    if cdesk-sync; then extra gapi-bytes "$(gapi)"; extra final "done $req"; else extra final "failed $req"; fi
    final="$req"
  elif [ -z "$final" ] && [ $(( $(date +%s) - last )) -ge $(( INTERVAL_MIN * 60 )) ]; then
    cdesk-sync; last=$(date +%s)
  fi
  sleep 5
done
EOF
  # Spot reclaim / time limit / delete: Google allows ~30 s, so one short, best-effort sync.
  cat > /usr/local/bin/cdesk-shutdown-sync <<'EOF'
#!/bin/bash
[ -f /etc/cdesk/sync.env ] || exit 0
LOCK_WAIT=2 SYNC_TIMEOUT=25 /usr/local/bin/cdesk-sync || true
EOF
  chmod 755 /usr/local/bin/cdesk-sync /usr/local/bin/cdesk-syncd /usr/local/bin/cdesk-shutdown-sync
  cat > /etc/systemd/system/cdesk-syncd.service <<'EOF'
[Unit]
Description=cloud-desk home sync (to the profile's home bucket)
After=network-online.target
[Service]
ExecStart=/usr/local/bin/cdesk-syncd
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF
  extra sync "waiting for the desktop"
}

if [ -n "$HOME_BUCKET" ]; then
  [ -n "$CLOUD_BUCKET" ] || fail "profile metadata incomplete (no cloud bucket)"
  if ! command -v rclone >/dev/null || ! command -v gcsfuse >/dev/null; then
    status "installing storage tools"; prov_storage || fail "install storage tools"
  fi
  setup_profile
fi

status "configuring desktop"
# Virtual input devices for Sunshine (keyboard/mouse/gamepad from Moonlight).
modprobe uinput
echo uinput > /etc/modules-load.d/uinput.conf
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' \
  > /etc/udev/rules.d/85-cdesk-uinput.rules
udevadm control --reload-rules && udevadm trigger --name-match=uinput || true

ENCODER=software
# One display mode (WxH @60) for both paths; the session forces it again with xrandr.
MODELINE="$(cvt "$W" "$H" 60 2>/dev/null | sed -n 's/^Modeline //p')"
[ -n "$MODELINE" ] || MODELINE="\"${W}x${H}_60.00\" 74.50 1280 1344 1472 1664 720 723 728 748 -hsync +vsync"
MODENAME="$(echo "$MODELINE" | awk '{print $1}' | tr -d '"')"
printf 'CDESK_W=%s\nCDESK_H=%s\nCDESK_MODENAME=%s\n' "$W" "$H" "$MODENAME" > /etc/cdesk-display.env

if [ "$GPU" = "nvidia" ]; then
  # NVIDIA driver (already in the cdesk image), Xorg on the real GPU, NVENC encoding.
  [ -n "$(nv_branch)" ] || prov_nvidia
  modprobe nvidia || fail "nvidia kernel module did not load (may need a reboot)"
  nvidia-smi -L || fail "nvidia-smi sees no GPU"
  extra gpu "$(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader | head -1)"
  BUS="$(nvidia-smi --query-gpu=pci.bus_id --format=csv,noheader | head -1)"   # 00000000:00:04.0
  IFS=':.' read -r _ B D F <<<"$BUS"
  BUSID="PCI:$((16#$B)):$((16#$D)):$((16#$F))"
  # A T4/L4 has no display outputs: declare a connected monitor with our mode, or Plasma would lay
  # the desktop out in a corner of the framebuffer.
  cat > /etc/X11/cdesk-display.conf <<EOF
Section "Monitor"
  Identifier "mon"
  HorizSync 5.0-1000.0
  VertRefresh 5.0-200.0
  Modeline $MODELINE
  Option "DPMS" "false"
EndSection
Section "Device"
  Identifier "nv"
  Driver "nvidia"
  BusID "$BUSID"
  Option "AllowEmptyInitialConfiguration" "True"
  Option "ConnectedMonitor" "DFP-0"
  Option "ModeValidation" "NoEdidModes, NoMaxPClkCheck, NoEdidMaxPClkCheck, NoVertRefreshCheck, NoHorizSyncCheck, NoDFPNativeResolutionCheck"
  Option "HardDPMS" "false"
EndSection
Section "Screen"
  Identifier "screen"
  Device "nv"
  Monitor "mon"
  DefaultDepth 24
  Option "AllowEmptyInitialConfiguration" "True"
  Option "MetaModes" "DFP-0: $MODENAME +0+0"
  SubSection "Display"
    Depth 24
    Modes "$MODENAME"
    Virtual $W $H
  EndSubSection
EndSection
EOF
  ENCODER=nvenc
else
# The cdesk image carries the NVIDIA driver. Without a GPU its EGL/Vulkan vendor files must go:
# Mesa's software GLX starts through EGL, picks NVIDIA's EGL first and crashes Xorg.
if [ -n "$(nv_branch)" ]; then
  install -d /usr/share/cdesk-nvidia-off
  mv /usr/share/glvnd/egl_vendor.d/*nvidia* /usr/share/vulkan/icd.d/nvidia* /usr/share/cdesk-nvidia-off/ 2>/dev/null || true
fi
# Dummy display at the requested resolution.
cat > /etc/X11/cdesk-display.conf <<EOF
Section "Device"
  Identifier "dummy"
  Driver "dummy"
  VideoRam 256000
EndSection
Section "Monitor"
  Identifier "mon"
  HorizSync 5.0-1000.0
  VertRefresh 5.0-200.0
  Modeline $MODELINE
EndSection
Section "Screen"
  Identifier "screen"
  Device "dummy"
  Monitor "mon"
  DefaultDepth 24
  SubSection "Display"
    Depth 24
    Modes "$MODENAME"
    Virtual $W $H
  EndSubSection
EndSection
EOF
fi

# Plasma settings for a headless, password-less, single-user VM:
#  - no screen locker (desk has no password, a lock screen would lock you out)
#  - no file indexer (baloo eats CPU), legacy (non-systemd) Plasma startup for our custom session
#  - desktop effects (compositing) off without a GPU: CPU-rendered effects add lag
# Only these keys are set, so the rest of a restored (synced) KDE setup is kept.
KCFG=/home/desk/.config
install -d -o desk -g desk -m 755 "$KCFG"
kset() {  # file group key value
  if command -v kwriteconfig5 >/dev/null; then
    runuser -u desk -- env HOME=/home/desk kwriteconfig5 --file "$KCFG/$1" --group "$2" --key "$3" "$4"
  else
    printf '[%s]\n%s=%s\n' "$2" "$3" "$4" >> "$KCFG/$1"; chown desk:desk "$KCFG/$1"
  fi
}
kset kscreenlockerrc Daemon Autolock false
kset kscreenlockerrc Daemon LockOnResume false
kset kscreenlockerrc Daemon Timeout 0
kset baloofilerc "Basic Settings" Indexing-Enabled false
kset startkderc General systemdBoot false
# The session sets the display mode itself; KScreen would override it on login.
kset kded5rc Module-kscreen autoload false
kset kwinrc Compositing Enabled "$([ "$GPU" = nvidia ] && echo true || echo false)"

cat > /usr/local/bin/cdesk-session <<'EOF'
#!/bin/bash
xset s off; xset s noblank; xset -dpms 2>/dev/null || true   # dummy driver has no DPMS
# Force the chosen resolution on the first connected output before Plasma starts.
. /etc/cdesk-display.env
OUT="$(xrandr --query | awk '/ connected/{print $1; exit}')"
if [ -n "$OUT" ]; then
  xrandr --output "$OUT" --mode "$CDESK_MODENAME" 2>/dev/null \
    || xrandr --output "$OUT" --mode "${CDESK_W}x${CDESK_H}" 2>/dev/null \
    || xrandr --output "$OUT" --auto
  xrandr --output "$OUT" --primary --pos 0x0 2>/dev/null
fi
xrandr --fb "${CDESK_W}x${CDESK_H}" 2>/dev/null || true
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=KDE KDE_FULL_SESSION=true DESKTOP_SESSION=plasma
# First login only: switch to the Breeze Dark look once Plasma is up.
if [ ! -f "$HOME/.config/cdesk-theme-done" ]; then
  ( sleep 20; lookandfeeltool -a org.kde.breezedark.desktop && touch "$HOME/.config/cdesk-theme-done" ) &
fi
exec dbus-launch --exit-with-session startplasma-x11
EOF
chmod +x /usr/local/bin/cdesk-session

# Xorg listens only on a local unix socket (-nolisten tcp); -ac lets the desk user attach.
cat > /etc/systemd/system/cdesk-x.service <<EOF
[Unit]
Description=cloud-desk dummy X server
After=network.target
[Service]
ExecStart=/usr/bin/Xorg :0 -config /etc/X11/cdesk-display.conf -noreset -nolisten tcp -ac
Restart=always
[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/cdesk-session.service <<EOF
[Unit]
Description=cloud-desk KDE Plasma session
After=cdesk-x.service cdesk-cloud.service
Requires=cdesk-x.service
[Service]
User=desk
Environment=DISPLAY=:0 HOME=/home/desk XDG_RUNTIME_DIR=/run/user/$DUID
ExecStartPre=/bin/sleep 3
ExecStart=/usr/local/bin/cdesk-session
Restart=always
[Install]
WantedBy=multi-user.target
EOF

# Sunshine: X11 capture. Its web UI (47990) is reachable only through the IAP tunnel, so allowing
# non-LAN origins is safe. ~/.config is created as desk first: a root-owned one breaks the session.
install -d -o desk -g desk -m 755 /home/desk/.config
install -d -o desk -g desk /home/desk/.config/sunshine
cat > /home/desk/.config/sunshine/sunshine.conf <<EOF
capture = x11
encoder = $ENCODER
sw_preset = superfast
sw_tune = zerolatency
origin_web_ui_allowed = wan
file_apps = /home/desk/.config/sunshine/apps.json
EOF
chown desk:desk /home/desk/.config/sunshine/sunshine.conf

# The same Sunshine identity on every VM, with this PC's Moonlight cert pre-trusted: pair once.
SUNDIR=/home/desk/.config/sunshine
install -d -m 700 -o desk -g desk "$SUNDIR/credentials"
md sunshine-cert > "$SUNDIR/credentials/cacert.pem" || fail "no sunshine-cert metadata"
md sunshine-key  > "$SUNDIR/credentials/cakey.pem"  || fail "no sunshine-key metadata"
chmod 600 "$SUNDIR/credentials/cakey.pem"
SUN_UID="$(md sunshine-uniqueid)" || fail "no sunshine-uniqueid metadata"
md sunshine-client-cert > /tmp/client.pem 2>/dev/null || : > /tmp/client.pem
SUN_UID="$SUN_UID" python3 - "$SUNDIR/sunshine_state.json" <<'PY'
import json, os, sys, uuid
cert = open("/tmp/client.pem").read().strip()
root = {"uniqueid": os.environ["SUN_UID"], "named_devices": []}
if "BEGIN CERTIFICATE" in cert:
    root["named_devices"].append({"name": "cloud-desk-pc", "cert": cert + "\n",
                                  "uuid": str(uuid.uuid4()).upper(), "enabled": "true"})
json.dump({"root": root}, open(sys.argv[1], "w"), indent=4)
PY
rm -f /tmp/client.pem
# Only the "Desktop" app (Sunshine's other defaults expect a physical display).
cat > "$SUNDIR/apps.json" <<'EOF'
{"env": {"PATH": "$(PATH):$(HOME)/.local/bin"}, "apps": [{"name": "Desktop", "image-path": "desktop.png"}]}
EOF
chown -R desk:desk "$SUNDIR"
runuser -u desk -- env HOME=/home/desk sunshine /home/desk/.config/sunshine/sunshine.conf \
  --creds "$SUN_USER" "$SUN_PASS" || fail "set sunshine credentials"

cat > /etc/systemd/system/cdesk-sunshine.service <<EOF
[Unit]
Description=cloud-desk Sunshine stream server
After=cdesk-session.service
Requires=cdesk-x.service
[Service]
User=desk
Environment=DISPLAY=:0 HOME=/home/desk XDG_RUNTIME_DIR=/run/user/$DUID
ExecStartPre=/bin/sleep 5
ExecStart=/usr/bin/sunshine /home/desk/.config/sunshine/sunshine.conf
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF

# Everything in the desk home belongs to desk; -xdev stays off the ~/Cloud mount.
find /home/desk -xdev -exec chown -h desk:desk {} +
systemctl daemon-reload
systemctl enable --now cdesk-x.service cdesk-session.service cdesk-sunshine.service \
  || fail "start services"

status "waiting for sunshine"
up=0
for i in $(seq 1 60); do
  if curl -sk -o /dev/null https://localhost:47990; then up=1; break; fi
  sleep 2
done
[ "$up" = 1 ] || fail "sunshine did not come up (see: journalctl -u cdesk-sunshine)"
if [ -n "$HOME_BUCKET" ]; then
  systemctl enable --now cdesk-syncd.service || fail "start home sync"
  extra sync "on (every $(sed -n 's/^INTERVAL_MIN=//p' /etc/cdesk/sync.env) min)"
fi
touch /var/lib/cdesk-done
status ready

# Plain Ubuntu: extras install after "ready", so you can connect meanwhile.
if [ "$IMAGE" = 1 ]; then
  extra wine "ready (in the image)"
  extra apps "ready (in the image)"
else
  if [ "$(md cdesk-wine || echo 0)" = "1" ]; then
    extra wine "installing"
    if prov_wine; then extra wine "ready"; else extra wine "failed (see: cdesk logs / VM log)"; fi
  else
    extra wine "off"
  fi
  extra apps "installing (VS Code, Steam, tools)"
  if prov_apps; then extra apps "ready"; else extra apps "failed: $APPS_ERR (see: cdesk logs / VM log)"; fi
fi

# Your own extra packages: one apt package name per line in ~/.cdesk/packages.txt (kept by a profile).
PKGS=/home/desk/.cdesk/packages.txt
if [ -f "$PKGS" ]; then
  mapfile -t P < <(sed 's/#.*//' "$PKGS" | tr -s ' \t' '\n' | grep -E '^[a-z0-9][a-z0-9+.:-]*$' | sort -u)
  if [ "${#P[@]}" -gt 0 ]; then
    extra packages "installing ${#P[@]}"
    if $APT update && $APT install "${P[@]}"; then extra packages "ready (${#P[@]})"
    else extra packages "failed (check the names in ~/.cdesk/packages.txt)"; fi
  fi
fi
exit 0
