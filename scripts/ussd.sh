#!/bin/bash
# Send a USSD code through the modem and print the response (run as root).
# Usage:
#   ussd.sh [--json] '*124#'         open a USSD session with the given code
#   ussd.sh [--json] --reply 1       send a reply in an active USSD session
#   ussd.sh [--json] --reply=1       same, using --reply=<text>
#   ussd.sh [--json] --cancel        cancel the active USSD session
set -uo pipefail

PORT=/dev/wwan0at1
[ -e "$PORT" ] || PORT=/dev/wwan0at0

usage() {
  cat <<'EOF'
usage:
  ussd.sh [--json] '<code>'           open a USSD session (e.g. '*124#')
  ussd.sh [--json] --reply '<text>'   reply in the active USSD session
  ussd.sh [--json] --cancel           cancel the active USSD session
EOF
}

json=0
action=""
arg=""

json_error() {
  local msg=$1
  if [ "$json" -eq 1 ]; then
    python3 -c 'import json,sys; print(json.dumps({"ok": False, "error": sys.argv[1]}))' "$msg"
  else
    echo "$msg" >&2
  fi
}

if [ "$(id -u)" -ne 0 ]; then
  for a in "$@"; do [ "$a" = "--json" ] && json=1; done
  json_error "This script must be run as root (sudo)."
  exit 1
fi

while [ "$#" -gt 0 ]; do
  case "$1" in
    --json) json=1; shift ;;
    --cancel)
      [ -z "$action" ] || { json_error "Multiple actions specified."; exit 1; }
      action=cancel; shift
      ;;
    --reply)
      [ -z "$action" ] || { json_error "Multiple actions specified."; exit 1; }
      action=reply
      if [ "$#" -lt 2 ]; then json_error "usage: --reply <text>"; exit 1; fi
      arg=$2; shift 2
      ;;
    --reply=*)
      [ -z "$action" ] || { json_error "Multiple actions specified."; exit 1; }
      action=reply; arg=${1#--reply=}; shift
      ;;
    -h|--help) usage; exit 0 ;;
    --)
      shift
      if [ "$#" -lt 1 ] || [ -n "$action" ]; then
        json_error "usage: $0 [--json] <ussd-code | --reply <text> | --cancel>"
        exit 1
      fi
      action=code; arg=$1; shift
      ;;
    -*) json_error "Unknown option: $1"; exit 1 ;;
    *)
      if [ -n "$action" ]; then json_error "Unexpected argument: $1"; exit 1; fi
      action=code; arg=$1; shift
      ;;
  esac
done

if [ -z "$action" ]; then
  usage >&2
  if [ "$json" -eq 1 ]; then
    json_error "No USSD action specified."
  fi
  exit 1
fi

if [ "$action" != "cancel" ]; then
  if [ -z "$arg" ]; then
    json_error "USSD code/reply must not be empty."
    exit 1
  fi
  if [ "${#arg}" -gt 182 ]; then
    json_error "USSD code/reply is too long (maximum 182 characters)."
    exit 1
  fi
  if [[ "$arg" == *'"'* || "$arg" == *'\'* || "$arg" == *$'\r'* || "$arg" == *$'\n'* || "$arg" == *$'\t'* || "$arg" == *[[:cntrl:]]* ]]; then
    json_error "USSD code/reply contains unsupported characters."
    exit 1
  fi
fi

case "$action" in
  cancel) cmd='AT+CUSD=2' ;;
  reply|code) cmd="AT+CUSD=1,\"$arg\",15" ;;
esac

if [ ! -e "$PORT" ]; then
  json_error "AT port $PORT not found."
  exit 1
fi
if ! exec 3<>"$PORT" 2>/dev/null; then
  json_error "Cannot open $PORT"
  exit 1
fi

# Drain anything pending, then send the command.
printf 'AT\r' >&3
while IFS= read -r -t 0.3 _ <&3; do :; done
printf '%s\r' "$cmd" >&3

cusd=""
other=""
final=""

if [ "$action" = "cancel" ]; then
  deadline=$((SECONDS + 10))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if IFS= read -r -t 1 line <&3; then
      line=${line%$'\r'}
      case "$line" in
        ''|"$cmd") ;;
        OK) final=OK; break ;;
        ERROR|'+CME ERROR'*|'+CMS ERROR'*) final=$line; break ;;
        *) other+="$line"$'\n' ;;
      esac
    fi
  done
else
  deadline=$((SECONDS + 28))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if IFS= read -r -t 1 line <&3; then
      line=${line%$'\r'}
      # A +CUSD payload can contain real newlines (menus), so keep reading
      # after the first +CUSD line until the quoted text is closed.
      if [ -n "$cusd" ]; then
        case "$line" in
          ERROR|'+CME ERROR'*|'+CMS ERROR'*)
            final=$line; break ;;
        esac
        if [ "$line" = "OK" ] && [[ "$cusd" =~ \"[[:space:]]*$ ]]; then
          final=OK; break
        fi
        cusd+=$'\n'$line
        # Prefer the explicit DCS terminator (e.g. ",15) so quotes embedded
        # in a menu (Press "1") do not end the response early.
        if [[ "$cusd" =~ \",[[:space:]]*[0-9]+[[:space:]]*$ ]]; then
          break
        fi
        continue
      fi
      case "$line" in
        ''|"$cmd") ;;
        +CUSD:*)
          cusd=$line
          if [[ "$cusd" =~ \",[[:space:]]*[0-9]+[[:space:]]*$ ]]; then
            break
          fi
          ;;
        OK) final=OK ;;
        ERROR|'+CME ERROR'*|'+CMS ERROR'*) final=$line; break ;;
        *) other+="$line"$'\n' ;;
      esac
    elif [ -n "$cusd" ] && [[ "$cusd" =~ \"[[:space:]]*$ ]]; then
      # Modems that omit the DCS parameter: once the payload ends in a quote
      # and the line goes idle, treat the response as complete.
      break
    fi
  done
fi
exec 3>&-

export USSD_JSON="$json"
export USSD_ACTION="$action"
export USSD_ARG="$arg"
export USSD_CUSD="$cusd"
export USSD_FINAL="$final"
export USSD_OTHER="$other"

python3 - <<'PY'
import json
import os
import re
import sys

as_json = os.environ.get("USSD_JSON") == "1"
action = os.environ.get("USSD_ACTION", "")
arg = os.environ.get("USSD_ARG", "")
cusd = os.environ.get("USSD_CUSD", "")
final = os.environ.get("USSD_FINAL", "")
other = os.environ.get("USSD_OTHER", "").strip()

state = None
dcs = None
raw_text = ""
text = ""
error = ""


def maybe_decode_ucs2(raw):
    """Decode hex UCS2 payloads (e.g. balance replies), leaving text alone."""
    if not raw:
        return raw
    if len(raw) < 4 or len(raw) % 2 != 0:
        return raw
    if not re.fullmatch(r'[0-9A-Fa-f]+', raw):
        return raw
    try:
        decoded = bytes.fromhex(raw).decode('utf-16-be')
    except Exception:
        return raw
    if not decoded:
        return raw
    if not all(ch.isprintable() or ch in '\r\n\t' for ch in decoded):
        return raw
    ascii_count = sum(1 for ch in decoded if ord(ch) < 128)
    if ascii_count / len(decoded) < 0.7:
        return raw
    return decoded


if cusd:
    state_match = re.match(r'\+CUSD:\s*(\d+)\s*,', cusd, re.S)
    if state_match:
        state = int(state_match.group(1))
        payload = cusd[state_match.end():].lstrip()
        complete = re.match(r'^"(.*)"\s*(?:,\s*(\d+))?\s*$', payload, re.S)
        if complete:
            raw_text = complete.group(1)
            dcs = int(complete.group(2)) if complete.group(2) is not None else None
        else:
            # Missing closing quote (e.g. response was cut short): keep the
            # text we received instead of rejecting the whole response.
            inner = payload
            if inner.startswith('"'):
                inner = inner[1:]
            inner = re.sub(r'"\s*(?:,\s*\d+)?\s*$', '', inner)
            raw_text = inner.rstrip('\r\n')
        text = maybe_decode_ucs2(raw_text)

if action == "cancel":
    if final == "OK":
        ok = True
        text = "USSD session cancelled."
    elif final == "ERROR" or final.startswith("+CME ERROR") or final.startswith("+CMS ERROR"):
        ok = True
        text = "No active USSD session to cancel."
    else:
        ok = False
        error = final or "No response from modem while cancelling USSD session."
        if other:
            error += "\n" + other
elif cusd:
    ok = state is not None
    if not ok:
        error = "Unrecognized USSD response: " + cusd
elif final and final != "OK":
    ok = False
    error = final
    if other:
        error += "\n" + other
else:
    ok = False
    error = "No +CUSD response received (USSD may be unavailable or the network timed out)."
    if other:
        error += "\n" + other

result = {
    "ok": ok,
    "action": action,
    "code": arg if action in ("code", "reply") else "",
    "state": state,
    "reply_required": bool(ok and state == 1),
    "dcs": dcs,
    "raw": cusd,
    "text": text,
    "error": error,
}
if other:
    result["detail"] = other

if as_json:
    print(json.dumps(result, ensure_ascii=False))
else:
    if ok:
        if action == "cancel":
            print(text)
        else:
            print(cusd)
            if text and text != raw_text:
                print(text)
    else:
        print(error, file=sys.stderr)

sys.exit(0 if ok else 1)
PY
