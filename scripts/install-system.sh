#!/bin/bash
# Install a root-owned runtime copy and enable automatic modem bring-up at boot.
# Run as root: sudo /home/ogbeliever/xmm7360-pci/scripts/install-system.sh
set -euo pipefail

REPO=$(dirname "$(dirname "$(readlink -f "$0")")")
INSTALL_DIR=/usr/local/lib/xmm7360-pci
UNIT_DIR=/etc/systemd/system

if [ "$(id -u)" -ne 0 ]; then
  echo "This script must be run as root (sudo)." >&2
  exit 1
fi

install -d -m 755 "$INSTALL_DIR" "$INSTALL_DIR/scripts" "$INSTALL_DIR/rpc"

for script in wwan-connect.sh wwan-disconnect.sh ussd.sh diag-at.sh sms.py sms-listener.py; do
  install -m 755 "$REPO/scripts/$script" "$INSTALL_DIR/scripts/$script"
done

for pyfile in rpc.py rpc_call_ids.py rpc_unsol_table.py init_modem.py open_xdatachannel.py; do
  install -m 644 "$REPO/rpc/$pyfile" "$INSTALL_DIR/rpc/$pyfile"
done
chmod 755 "$INSTALL_DIR/rpc/init_modem.py" "$INSTALL_DIR/rpc/open_xdatachannel.py"

install -m 644 "$REPO/xmm7360.ini" "$INSTALL_DIR/xmm7360.ini"

# Keep the runtime copy root-owned and not writable by regular users.
chown -R root:root "$INSTALL_DIR"
chmod -R go-w "$INSTALL_DIR"

install -m 644 "$REPO/systemd/xmm7360-wwan.service" "$UNIT_DIR/xmm7360-wwan.service"
install -m 644 "$REPO/systemd/xmm7360-wwan.timer" "$UNIT_DIR/xmm7360-wwan.timer"
install -m 644 "$REPO/systemd/xmm7360-sms-listener.service" "$UNIT_DIR/xmm7360-sms-listener.service"
install -d -m 755 /var/lib/xmm7360-pci
systemctl daemon-reload
systemctl enable xmm7360-wwan.timer
# wwan-connect.sh starts the listener after RPC initialization; restart it
# now if it is already running so the updated helper takes effect.
if systemctl is-active --quiet xmm7360-sms-listener.service; then
  systemctl restart --no-block xmm7360-sms-listener.service || true
fi

# Passwordless pkexec for the app's helper scripts (restricted to ogbeliever
# and the exact root-owned paths above). Don't change the existing rules.d
# directory permissions if polkit already created it.
if [ ! -d /etc/polkit-1/rules.d ]; then
  install -d -m 750 /etc/polkit-1/rules.d
  chown root:polkitd /etc/polkit-1/rules.d 2>/dev/null || true
fi
install -m 644 "$REPO/polkit/50-xmm7360.rules" /etc/polkit-1/rules.d/50-xmm7360.rules
chown root:root /etc/polkit-1/rules.d/50-xmm7360.rules
chmod 644 /etc/polkit-1/rules.d/50-xmm7360.rules
systemctl try-reload-or-restart polkit 2>/dev/null || true

echo "Installed runtime: $INSTALL_DIR"
echo "Installed polkit:  /etc/polkit-1/rules.d/50-xmm7360.rules (no password prompts)"
echo "Enabled timer:     xmm7360-wwan.timer (runs 20s after boot)"
echo "Start now:         systemctl start xmm7360-wwan.service"
echo "View logs:         journalctl -u xmm7360-wwan -f"
