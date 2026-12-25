#!/bin/bash
# Run as root (sudo) to diagnose why wwan0 gets no IP: SIM/PIN/registration state.
set -u

port=/dev/wwan0at1
[ -e "$port" ] || port=/dev/wwan0at0
echo "Using AT port: $port"

at() {
  exec 3<>"$port" 2>/dev/null || { echo "(cannot open $port)"; return 1; }
  printf '%s\r' "$1" >&3
  local line reply=""
  while IFS= read -r -t 3 line <&3; do
    line=${line%$'\r'}
    case "$line" in
      OK|ERROR*|"+CME ERROR"*|"+CMS ERROR"*) reply+="$line"; break ;;
      "") ;;
      "$1") ;;
      *) reply+="$line"$'\n' ;;
    esac
  done
  exec 3>&-
  if [ -n "$reply" ]; then printf '%s\n' "${reply%$'\n'}"; else echo "(no reply / timeout)"; fi
}

if [ "$#" -gt 0 ]; then
  cmds=("$@")
else
  cmds=(
    'ATI'
    'AT+CFUN?'
    'AT+CPIN?'
    'AT+COPS?'
    'AT+CREG?'
    'AT+CGREG?'
    'AT+CEREG?'
    'AT+CGDCONT?'
    'AT+CGACT?'
    'AT+CGPADDR'
    'AT+XMCI=1'
    'AT+CSQ'
  )
fi

for cmd in "${cmds[@]}"
do
  echo "> $cmd"
  at "$cmd"
  echo
done

echo "--- interface ---"
ip -4 addr show dev wwan0 2>&1
ip link show dev wwan0 2>&1
echo
echo "--- recent kernel log ---"
dmesg 2>/dev/null | grep -iE 'iosm|wwan|xmm' | tail -25
