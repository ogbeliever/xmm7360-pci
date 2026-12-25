#!/bin/bash
# Cleanly bring down the XMM7360 data connection on wwan0 (run as root).
set -uo pipefail

PORT=/dev/wwan0at1
[ -e "$PORT" ] || PORT=/dev/wwan0at0
IFACE=wwan0

if [ "$(id -u)" -ne 0 ]; then
  echo "This script must be run as root (sudo)." >&2
  exit 1
fi

if [ -e "$PORT" ]; then
  if exec 3<>"$PORT" 2>/dev/null; then
    printf 'AT+CGACT=0,0\r' >&3
    while IFS= read -r -t 5 line <&3; do
      line=${line%$'\r'}
      case "$line" in
        'OK')
          echo "PDP context deactivated."
          break
          ;;
        'ERROR'|'+CME ERROR'*|'+CMS ERROR'*)
          echo "AT+CGACT=0,0: $line"
          break
          ;;
      esac
    done
    exec 3>&-
  fi
fi

# Remove the default route, address and bring the interface down.
ip route del default dev "$IFACE" 2>/dev/null || true
ip addr flush dev "$IFACE" 2>/dev/null || true
ip link set dev "$IFACE" down 2>/dev/null || true

# Remove the DNS entries that open_xdatachannel.py appended to /etc/resolv.conf.
python3 - <<'PY'
import os

path = '/etc/resolv.conf'
if not os.path.exists(path):
    raise SystemExit

with open(path, 'r') as f:
    lines = f.read().splitlines()

out = []
skip = False
for line in lines:
    if line.strip() == '# Added by xmm7360':
        skip = True
        continue
    if skip:
        if line.startswith('nameserver '):
            continue
        skip = False
    out.append(line)

text = '\n'.join(out).rstrip('\n')
with open(path, 'w') as f:
    f.write(text + ('\n' if text else ''))
PY

echo "wwan0 disconnected."
