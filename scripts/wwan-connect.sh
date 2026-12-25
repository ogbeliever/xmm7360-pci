#!/bin/bash
# Bring up the XMM7360 on wwan0 with the in-kernel iosm driver (run as root).
# Does a fresh PCI reset, waits for PS registration, activates the PDP context
# over AT, then runs rpc/open_xdatachannel.py to set up the data channel.
set -uo pipefail

REPO=$(dirname "$(dirname "$(readlink -f "$0")")")
PORT=/dev/wwan0at1
APN=$(sed -n 's/^apn=//p' "$REPO/xmm7360.ini" | head -1)
APN=${APN:-internet}

# Find the XMM7360 regardless of which PCI slot it is installed in.
DEV=""
for pci in /sys/bus/pci/devices/*; do
  [ -r "$pci/vendor" ] && [ -r "$pci/device" ] || continue
  if [ "$(cat "$pci/vendor")" = "0x8086" ] && [ "$(cat "$pci/device")" = "0x7360" ]; then
    DEV=${pci##*/}
    break
  fi
done

if [ "$(id -u)" -ne 0 ]; then
  echo "This script must be run as root (sudo)." >&2
  exit 1
fi
if [ -z "$DEV" ] || [ ! -e "/sys/bus/pci/devices/$DEV" ]; then
  echo "Intel XMM7360 (8086:7360) PCI device not found." >&2
  exit 1
fi
echo "Using XMM7360 PCI device $DEV"

# The RPC SMS listener shares /dev/wwan0xmmrpc0 with RPC initialization.
# Stop it while the modem is reset and RPC initialized.
SMS_LISTENER_UNIT=xmm7360-sms-listener.service
if [ -f "/etc/systemd/system/$SMS_LISTENER_UNIT" ]; then
  systemctl stop "$SMS_LISTENER_UNIT" 2>/dev/null || true
fi

at() {
  local cmd=$1 reply_timeout=${2:-3}
  exec 3<>"$PORT" 2>/dev/null || return 1
  printf '%s\r' "$cmd" >&3
  local line reply=""
  while IFS= read -r -t "$reply_timeout" line <&3; do
    line=${line%$'\r'}
    case "$line" in
      OK|ERROR*|"+CME ERROR"*|"+CMS ERROR"*) reply+="$line"$'\n'; break ;;
      "") ;;
      "$cmd") ;;
      *) reply+="$line"$'\n' ;;
    esac
  done
  exec 3>&-
  printf '%s' "$reply"
}

echo "Resetting modem ($DEV)..."
echo "$DEV" > /sys/bus/pci/drivers/iosm/unbind || exit 1
sleep 1
echo 1 > "/sys/bus/pci/devices/$DEV/reset" || exit 1
sleep 5
echo "$DEV" > /sys/bus/pci/drivers/iosm/bind || exit 1

echo "Waiting for modem ports..."
for _ in $(seq 1 40); do
  [ -e "$PORT" ] && [ -e /dev/wwan0xmmrpc0 ] && break
  sleep 1
done
if [ ! -e "$PORT" ] || [ ! -e /dev/wwan0xmmrpc0 ]; then
  echo "Modem ports did not appear." >&2
  exit 1
fi

echo "Initializing modem over RPC (SIM/radio)..."
timeout 90 python3 "$REPO/rpc/init_modem.py" --apn "$APN" >/dev/null
init_rc=$?
if [ "$init_rc" -ne 0 ]; then
  echo "RPC init failed (rc=$init_rc)." >&2
  exit 1
fi

echo "Waiting for SIM and packet-switched registration..."
registered=0
for _ in $(seq 1 60); do
  pin=$(at 'AT+CPIN?')
  if ! echo "$pin" | grep -q 'READY'; then
    sleep 2
    continue
  fi
  status=$(at 'AT+CGREG?'; at 'AT+CEREG?')
  if echo "$status" | grep -qE '^\+C(G|E)REG: [0-9]+,[15]'; then
    registered=1
    break
  fi
  sleep 2
done
if [ "$registered" -ne 1 ]; then
  echo "Modem did not register; last status:" >&2
  at 'AT+CPIN?' >&2
  at 'AT+CGREG?' >&2
  at 'AT+CEREG?' >&2
  exit 1
fi

# Prefer SIM storage for incoming SMS and keep new-message indications queued
# for the AT helper (even while no process has the AT port open).
at 'AT+CPMS="SM","SM","SM"' >/dev/null
at 'AT+CNMI=2,1,0,0,0' >/dev/null

echo "Activating PDP context (APN: $APN)..."
at "AT+CGDCONT=0,\"IP\",\"$APN\"" >/dev/null
at 'AT+CGACT=0,0' >/dev/null
out=""
for attempt in 1 2 3 4; do
  out=$(at 'AT+CGACT=1,0' 15)
  if echo "$out" | grep -q '^OK'; then
    break
  fi
  echo "Activation attempt $attempt failed: ${out:-no response}" >&2
  sleep 3
done
echo "$out"
if ! echo "$out" | grep -q '^OK'; then
  echo "PDP context activation failed." >&2
  exit 1
fi

echo "Waiting for IP address..."
ip=""
for _ in $(seq 1 30); do
  out=$(at 'AT+CGPADDR=0')
  ip=$(echo "$out" | sed -n 's/.*"\([0-9]\+\.[0-9]\+\.[0-9]\+\.[0-9]\+\)".*/\1/p' | head -1)
  [ -n "$ip" ] && [ "$ip" != "0.0.0.0" ] && break
  sleep 1
done
if [ -z "$ip" ] || [ "$ip" = "0.0.0.0" ]; then
  echo "Network did not assign an IP address." >&2
  exit 1
fi
echo "Network assigned IP: $ip"

echo "Setting up RPC data channel..."
timeout 45 python3 "$REPO/rpc/open_xdatachannel.py"
rc=$?
if [ "$rc" -eq 124 ]; then
  echo "open_xdatachannel.py timed out." >&2
  exit 1
elif [ "$rc" -ne 0 ]; then
  echo "open_xdatachannel.py failed (rc=$rc)." >&2
  exit 1
fi

# Keep the RPC port open so incoming SMS indications are captured in the
# local inbox (the modem delivers SMS over RPC, not AT storage).
if [ -f "/etc/systemd/system/$SMS_LISTENER_UNIT" ]; then
  systemctl start --no-block "$SMS_LISTENER_UNIT" 2>/dev/null || true
fi

echo "Testing connectivity over wwan0..."
# Mobile networks often filter ICMP, so prefer an HTTPS request first.
if timeout 25 curl -4 --interface wwan0 -fsS -m 15 -o /dev/null https://ifconfig.me/ip; then
  echo "Success: wwan0 is passing traffic."
  exit 0
fi
# Detect the carrier's captive-portal redirect (no active data bundle/balance).
hdr=$(timeout 10 curl -4 --interface wwan0 -sS -m 6 -D - -o /dev/null http://example.com/ 2>/dev/null | tr -d '\r')
if echo "$hdr" | grep -qiE '^location: http://34\.217\.198\.225'; then
  echo "wwan0 has an IP, but the carrier is redirecting traffic to its portal (http://34.217.198.225/)." >&2
  echo "This usually means the SIM has no active data bundle/balance or data is not provisioned." >&2
  exit 2
fi
if ping -I wwan0 -c 3 -W 3 8.8.8.8; then
  echo "Success: wwan0 is passing traffic."
else
  echo "wwan0 got an IP but traffic is not passing; a reset + retry may be needed." >&2
  exit 1
fi
