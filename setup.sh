#!/bin/bash
# One-shot installer for the Intel XMM7360 modem setup on Kali/Debian.
#
# Run as your normal desktop user (do NOT use sudo for this script itself):
#
#   ./setup.sh
#   ./setup.sh --apn internet
#   ./setup.sh --skip-packages --no-start
#
# The script installs packages if needed, selects the in-kernel iosm driver,
# writes the APN config, installs the runtime/systemd/polkit files, installs
# the desktop launcher, starts the modem, and starts the SMS listener.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
CONFIG="$REPO/xmm7360.ini"
APN_ARG=""
SKIP_PACKAGES=0
NO_START=0

usage() {
  cat <<'EOF'
Usage: ./setup.sh [options]

Options:
  --apn APN         Mobile data APN (default: existing xmm7360.ini value,
                    or "internet" if asked interactively)
  --skip-packages   Do not install/check system packages with apt
  --no-start        Install files but do not restart the modem service
  -h, --help        Show this help

Run this script as your normal desktop user, not with sudo. It calls sudo
itself for the steps that need root privileges.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --apn)
      [ "$#" -ge 2 ] || { echo "--apn requires a value" >&2; exit 2; }
      APN_ARG="$2"
      shift 2
      ;;
    --apn=*)
      APN_ARG="${1#--apn=}"
      shift
      ;;
    --skip-packages)
      SKIP_PACKAGES=1
      shift
      ;;
    --no-start)
      NO_START=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

step() {
  printf '\n==> %s\n' "$*"
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this script as your normal desktop user, not with sudo." >&2
  echo "The script calls sudo itself when root privileges are needed." >&2
  exit 1
fi

TARGET_USER="$(id -un)"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
[ -n "$TARGET_HOME" ] && [ -d "$TARGET_HOME" ] ||
  die "Could not determine the home directory for user $TARGET_USER."

step "Checking sudo access"
# Prefer cached/passwordless sudo so NOPASSWD users are not prompted for a
# password. Fall back to the normal prompt for users who need one.
if ! sudo -n true 2>/dev/null; then
  sudo -v || die "This setup needs sudo privileges."
fi

# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------
if [ "$SKIP_PACKAGES" -eq 0 ]; then
  step "Checking required packages"
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "apt-get not found; skipping package installation."
    echo "Make sure the packages listed in install.md are installed manually."
  else
    missing=()
    installed() {
      dpkg-query -W -f='${Status}' "$1" 2>/dev/null |
        grep -q '^install ok installed$'
    }
    for pkg in \
      python3 python3-dbus python3-pyroute2 python3-configargparse \
      python3-gi gir1.2-gtk-3.0 gir1.2-pango-1.0 curl iproute2; do
      installed "$pkg" || missing+=("$pkg")
    done

    need_update=0
    if ! command -v pkexec >/dev/null 2>&1; then
      need_update=1
    fi
    if [ "${#missing[@]}" -gt 0 ]; then
      need_update=1
    fi

    if [ "$need_update" -eq 1 ]; then
      echo "Updating apt package lists..."
      sudo env DEBIAN_FRONTEND=noninteractive apt-get update -qq
    fi

    if ! command -v pkexec >/dev/null 2>&1; then
      if apt-cache show pkexec >/dev/null 2>&1; then
        missing+=("pkexec")
      else
        missing+=("policykit-1")
      fi
    fi
    if [ ! -x /usr/lib/polkit-1/polkitd ] && ! dpkg-query -W polkitd >/dev/null 2>&1; then
      if apt-cache show polkitd >/dev/null 2>&1; then
        missing+=("polkitd")
      else
        missing+=("policykit-1")
      fi
    fi

    if [ "${#missing[@]}" -gt 0 ]; then
      mapfile -t missing < <(printf '%s\n' "${missing[@]}" | awk '!seen[$0]++')
      echo "Installing missing packages: ${missing[*]}"
      sudo env DEBIAN_FRONTEND=noninteractive \
        apt-get install -y "${missing[@]}"
    else
      echo "Required packages are already installed."
    fi
  fi

  if command -v python3 >/dev/null 2>&1; then
    python3 - <<'PY' || die "Python dependencies are missing. Install them and re-run ./setup.sh"
import configargparse
import dbus
import gi
from pyroute2 import IPRoute
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: F401
PY
  fi
fi

# ---------------------------------------------------------------------------
# ModemManager
# ---------------------------------------------------------------------------
step "Disabling ModemManager if present"
if systemctl cat ModemManager.service >/dev/null 2>&1; then
  sudo systemctl disable --now ModemManager >/dev/null 2>&1 || true
fi

# ---------------------------------------------------------------------------
# Driver and hardware
# ---------------------------------------------------------------------------
step "Checking Intel XMM7360 hardware and iosm driver"
pci_paths=()
for pci in /sys/bus/pci/devices/*; do
  [ -r "$pci/vendor" ] && [ -r "$pci/device" ] || continue
  if [ "$(cat "$pci/vendor")" = "0x8086" ] &&
     [ "$(cat "$pci/device")" = "0x7360" ]; then
    pci_paths+=("$pci")
  fi
done

if [ "${#pci_paths[@]}" -eq 0 ]; then
  die "No Intel XMM7360 (PCI ID 8086:7360) found. Check that the modem is installed and visible in lspci."
fi

pci_driver() {
  local link="$1/driver" drv
  if [ -e "$link" ]; then
    drv="$(basename "$(readlink -f "$link")" 2>/dev/null || true)"
    printf '%s\n' "${drv:-none}"
  else
    printf 'none\n'
  fi
}

for pci in "${pci_paths[@]}"; do
  dev="${pci##*/}"
  driver="$(pci_driver "$pci")"
  echo "Found XMM7360 at $dev (current driver: $driver)"
  if [ "$driver" = "xmm7360" ] &&
     [ -e /sys/bus/pci/drivers/xmm7360/unbind ]; then
    echo "Unbinding out-of-tree xmm7360 driver from $dev..."
    echo "$dev" | sudo tee /sys/bus/pci/drivers/xmm7360/unbind >/dev/null || true
  fi
done

if lsmod | awk 'NR > 1 {print $1}' | grep -qx xmm7360; then
  echo "Unloading out-of-tree xmm7360 module..."
  sudo modprobe -r xmm7360 ||
    die "Could not unload the xmm7360 module. Reboot after blacklisting it, then re-run ./setup.sh."
fi

if [ ! -f /etc/modprobe.d/blacklist-xmm7360.conf ]; then
  echo "Blacklisting the out-of-tree xmm7360 module..."
  printf 'blacklist xmm7360\n' |
    sudo tee /etc/modprobe.d/blacklist-xmm7360.conf >/dev/null
fi
sudo rm -f /etc/modules-load.d/xmm7360.conf

if ! modinfo iosm >/dev/null 2>&1; then
  die "This kernel does not provide the iosm driver. Install a kernel with iosm support and reboot."
fi
if ! lsmod | awk 'NR > 1 {print $1}' | grep -qx iosm; then
  echo "Loading in-kernel iosm driver..."
  sudo modprobe iosm || die "Could not load the iosm driver."
fi

# Make sure the device is actually bound to iosm (after an xmm7360 unbind, the
# kernel may need an explicit bind).
for pci in "${pci_paths[@]}"; do
  dev="${pci##*/}"
  driver="$(pci_driver "$pci")"
  if [ "$driver" != "iosm" ] && [ -e /sys/bus/pci/drivers/iosm/bind ]; then
    echo "Binding $dev to iosm..."
    echo "$dev" | sudo tee /sys/bus/pci/drivers/iosm/bind >/dev/null || true
  fi
done

bound_to_iosm=0
for pci in "${pci_paths[@]}"; do
  if [ "$(pci_driver "$pci")" = "iosm" ]; then
    bound_to_iosm=1
  fi
done

for _ in $(seq 1 20); do
  if [ -e /dev/wwan0xmmrpc0 ] && [ -e /sys/class/net/wwan0 ]; then
    break
  fi
  sleep 0.5
done

if [ "$bound_to_iosm" -ne 1 ] ||
   [ ! -e /dev/wwan0xmmrpc0 ] ||
   [ ! -e /sys/class/net/wwan0 ]; then
  die "The XMM7360 is not ready under iosm. Try rebooting with xmm7360 blacklisted, then re-run ./setup.sh."
fi
echo "iosm driver is ready (wwan0 and /dev/wwan0xmmrpc0 present)."

# ---------------------------------------------------------------------------
# APN configuration
# ---------------------------------------------------------------------------
step "Configuring APN"
if [ -n "$APN_ARG" ]; then
  APN="$APN_ARG"
else
  APN=""
  if [ -f "$CONFIG" ]; then
    APN="$(sed -n 's/^apn=//p' "$CONFIG" | head -1)"
  fi
  if [ -z "$APN" ] || [ "$APN" = "your.apn.here" ]; then
    if [ -t 0 ]; then
      read -r -p "Enter your mobile data APN [internet]: " answer || true
      APN="${answer:-internet}"
    else
      APN="internet"
    fi
  fi
fi

[ -n "$APN" ] || die "APN cannot be empty."
case "$APN" in
  *$'\n'*|*$'\r'*) die "APN must be a single line." ;;
esac

if [ ! -f "$CONFIG" ]; then
  cp "$REPO/xmm7360.ini.sample" "$CONFIG"
fi

python3 - "$CONFIG" "$APN" <<'PY'
import sys

path, apn = sys.argv[1], sys.argv[2]
with open(path, "r", encoding="utf-8") as f:
    lines = f.read().splitlines()

found = False
out = []
for line in lines:
    if line.startswith("apn="):
        out.append("apn=" + apn)
        found = True
    else:
        out.append(line)
if not found:
    out.insert(0, "apn=" + apn)

with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
PY
echo "APN set to: $APN"

# ---------------------------------------------------------------------------
# User-specific paths in repo files
# ---------------------------------------------------------------------------
step "Configuring launcher and polkit rule for user $TARGET_USER"
POLKIT_SRC="$REPO/polkit/50-xmm7360.rules"
DESKTOP_SRC="$REPO/app/io.github.xmm7360modem.Modem.desktop"

python3 - "$POLKIT_SRC" "$TARGET_USER" <<'PY' || die "Could not update the polkit rule in $POLKIT_SRC."
import re
import sys

path, user = sys.argv[1], sys.argv[2]
with open(path, "r", encoding="utf-8") as f:
    text = f.read()
text, count = re.subn(
    r'(subject\.user !== ")[^"]*(")',
    lambda m: m.group(1) + user + m.group(2),
    text,
    count=1,
)
if count != 1:
    raise SystemExit("Expected a subject.user check in the polkit rule")
with open(path, "w", encoding="utf-8") as f:
    f.write(text)
PY

python3 - "$DESKTOP_SRC" "$REPO" <<'PY' || die "Could not update the desktop launcher in $DESKTOP_SRC."
import re
import sys

path, repo = sys.argv[1], sys.argv[2]


def quote_exec_arg(value):
    value = value.replace("%", "%%")
    value = re.sub(r'(["`$\\])', r"\\\1", value)
    return '"%s"' % value


script = "%s/app/xmm7360-modem.py" % repo
with open(path, "r", encoding="utf-8") as f:
    lines = f.read().splitlines()

out = []
for line in lines:
    if line.startswith("Exec="):
        line = "Exec=/usr/bin/python3 " + quote_exec_arg(script)
    elif line.startswith("Icon="):
        line = "Icon=%s/app/xmm7360-modem.svg" % repo
    out.append(line)

with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
PY

# ---------------------------------------------------------------------------
# Runtime, systemd units, polkit rule
# ---------------------------------------------------------------------------
step "Installing runtime, systemd services, and polkit rule"
sudo "$REPO/scripts/install-system.sh"

# ---------------------------------------------------------------------------
# Desktop launcher
# ---------------------------------------------------------------------------
step "Installing desktop launcher"
APP_DIR="$TARGET_HOME/.local/share/applications"
install -d -m 755 "$APP_DIR"
install -m 644 "$DESKTOP_SRC" \
  "$APP_DIR/io.github.xmm7360modem.Modem.desktop"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
fi
if [ -d "$TARGET_HOME/Desktop" ]; then
  install -m 755 "$DESKTOP_SRC" \
    "$TARGET_HOME/Desktop/io.github.xmm7360modem.Modem.desktop"
fi

# ---------------------------------------------------------------------------
# Bring up modem and SMS listener
# ---------------------------------------------------------------------------
if [ "$NO_START" -eq 0 ]; then
  step "Bringing up the modem and starting the SMS listener"
  echo "This resets the modem; the connection may take 15-60 seconds."
  set +e
  sudo systemctl restart xmm7360-wwan.service
  rc=$?
  set -e
  if [ "$rc" -ne 0 ]; then
    echo "Modem bring-up failed (exit $rc). Recent logs:" >&2
    sudo journalctl -u xmm7360-wwan.service -n 30 --no-pager >&2 || true
    die "See 'journalctl -u xmm7360-wwan.service -b' for details."
  fi

  listener_ready=0
  for _ in $(seq 1 20); do
    if systemctl is-active --quiet xmm7360-sms-listener.service; then
      listener_ready=1
      break
    fi
    sleep 0.5
  done
  if [ "$listener_ready" -ne 1 ]; then
    sudo journalctl -u xmm7360-sms-listener.service -n 20 --no-pager >&2 || true
    die "The SMS listener did not start."
  fi
  echo "Modem and SMS listener are active."
else
  step "Skipping modem start (--no-start)"
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
cat <<EOF

Setup complete.

  User:            $TARGET_USER
  APN:             $APN
  Desktop launcher: $APP_DIR/io.github.xmm7360modem.Modem.desktop
  Incoming SMS:    /var/lib/xmm7360-pci/sms-inbox.json

Launch the app from your desktop menu ("XMM7360 Modem") or with:

  /usr/bin/python3 "$REPO/app/xmm7360-modem.py"

Useful checks:

  systemctl status xmm7360-wwan.service
  systemctl status xmm7360-sms-listener.service
  ip -4 addr show wwan0
  sudo journalctl -u xmm7360-wwan.service -b --no-pager
  sudo journalctl -u xmm7360-sms-listener.service -f

EOF
