# Intel XMM7360 Modem Setup for Kali/Debian

Complete setup for the Fibocom L850-GL / Intel XMM7360 LTE modem
(`8086:7360`) using the **in-kernel `iosm` driver**, with automatic connection
at boot and a GTK 3 desktop app for connection control, SMS, and USSD.

Based on [xmm7360/xmm7360-pci](https://github.com/xmm7360/xmm7360-pci).
Unlike the upstream out-of-tree module setup, this setup uses `iosm` and does
not load `xmm7360.ko`.

**Tested on:** Kali GNU/Linux Rolling 2026.4, kernel `7.2.15+kali-amd64`,
MTN Ghana SIM with APN `internet`. Other Debian-based systems with `iosm`,
systemd, polkit, and GTK 3 should work.

## Quick setup

Run from the project directory as your **normal desktop user** — do not run
`setup.sh` with `sudo`:

```bash
cd ~/xmm7360-pci
./setup.sh --apn internet
```

`setup.sh` automatically:

- installs missing packages with `apt`
- disables `ModemManager`
- switches from the out-of-tree `xmm7360` driver to `iosm` and blacklists it
- writes the APN to `xmm7360.ini`
- updates the polkit rule and desktop launcher for your username and repo path
- installs the root-owned runtime, systemd units, timer, and polkit rule
- installs the desktop launcher
- resets and connects the modem, then starts the incoming-SMS listener

Options:

```text
./setup.sh --apn <APN>      Set the mobile data APN
./setup.sh --skip-packages  Skip package installation
./setup.sh --no-start       Install files without resetting/connecting the modem
./setup.sh --help           Show usage
```

Use your own carrier's APN instead of `internet`. See
[install.md](install.md) for the step-by-step manual procedure, helper
commands, troubleshooting, and uninstall instructions.

## Features

- **Automatic bring-up at boot** via `xmm7360-wwan.timer` (runs 20 seconds
  after boot) and `xmm7360-wwan.service`
- **Native IP data** on `wwan0` with an IPv4 address, default route, and DNS
- **Incoming SMS over RPC** — captures modem indications on
  `/dev/wwan0xmmrpc0`, which are not delivered via `+CMTI` or `AT+CMGL`
- **SMS send/read/delete** for both AT-storage messages and RPC-delivered
  incoming messages
- **USSD support** — open a session, reply to menus, and cancel
- **GTK 3 desktop app** with Connection, SMS, and USSD tabs
- **Passwordless polkit helpers** restricted to the current user and exact
  installed helper paths
- **Systemd integration** with a persistent SMS listener and automatic modem
  reconnect on service restart

## Requirements

- Intel XMM7360 / Fibocom L850-GL modem (`8086:7360`)
- Linux kernel with the `iosm` driver
- systemd, polkit (`pkexec` and `polkitd`), GTK 3, Python 3
- Python modules: `pyroute2`, `configargparse`, `dbus`, `gi`
- `curl`, `iproute2`

On Kali/Debian, `setup.sh` installs anything missing with `apt`. The runtime
packages are:

```bash
sudo apt install -y \
  python3 python3-dbus python3-pyroute2 python3-configargparse \
  python3-gi gir1.2-gtk-3.0 gir1.2-pango-1.0 \
  pkexec polkitd curl iproute2
```

## How it works

1. `xmm7360-wwan.timer` triggers `xmm7360-wwan.service` shortly after boot.
2. `scripts/wwan-connect.sh` stops the SMS listener, unbinds/resets/rebinds the
   PCI device with `iosm`, initializes the modem through
   `rpc/init_modem.py`, waits for SIM and network registration, activates the
   PDP context over AT, and runs `rpc/open_xdatachannel.py` to configure
   `wwan0`, routing, and DNS.
3. The script starts `xmm7360-sms-listener.service`, which owns
   `/dev/wwan0xmmrpc0` and receives unsolicited SMS indications
   (`UtaMsSmsIncomingIndCb`, RPC `0x32`).
4. Incoming messages are decoded and stored in
   `/var/lib/xmm7360-pci/sms-inbox.json`; the listener acknowledges each
   delivery with `UtaMsSmsIncomingSmsAck` (RPC `0x36`).
5. The desktop app polls the SMS helper while the SMS tab is open and displays
   AT-stored and RPC-delivered messages together.
6. Deleted RPC messages are recorded in
   `/var/lib/xmm7360-pci/sms-deleted.json`. Deduplication and tombstones keep a
   carrier retry from making a deleted message reappear.

Because `/dev/wwan0xmmrpc0` has a single shared receive queue, the listener
must not run while RPC initialization is in progress. `wwan-connect.sh`
handles this by stopping the listener before RPC init and restarting it after
the data channel is configured.

## Desktop app

After running `setup.sh`, launch **XMM7360 Modem** from the desktop menu, or:

```bash
/usr/bin/python3 ~/xmm7360-pci/app/xmm7360-modem.py
```

Run the app as your normal desktop user, not as root. It elevates only its
helper scripts through `pkexec` using the installed polkit rule.

Tabs:

- **Connection** — `wwan0` status and IP, connect/reconnect, disconnect, and
  diagnostics
- **SMS** — view, send, and delete messages; polls for new incoming SMS every
  10 seconds while open
- **USSD** — run codes, reply to prompts, and cancel an active session

## Helper commands

Helpers are installed under `/usr/local/lib/xmm7360-pci/scripts/`:

```bash
# AT diagnostics: signal, PIN, registration, PDP context, interface
sudo /usr/local/lib/xmm7360-pci/scripts/diag-at.sh

# Custom AT commands
sudo /usr/local/lib/xmm7360-pci/scripts/diag-at.sh 'AT+CSQ' 'AT+CPMS?'

# List messages (AT storage + RPC inbox)
sudo python3 /usr/local/lib/xmm7360-pci/scripts/sms.py --json list

# Send an SMS
sudo python3 /usr/local/lib/xmm7360-pci/scripts/sms.py --json \
  send --to +233XXXXXXXXX --text "Hello from the modem"

# Delete an AT-storage message by index, or an RPC message by local ID
sudo python3 /usr/local/lib/xmm7360-pci/scripts/sms.py --json delete 4
sudo python3 /usr/local/lib/xmm7360-pci/scripts/sms.py --json delete rpc-0123456789abcdef

# USSD: open a session, reply, or cancel
sudo /usr/local/lib/xmm7360-pci/scripts/ussd.sh --json '*124#'
sudo /usr/local/lib/xmm7360-pci/scripts/ussd.sh --json --reply 1
sudo /usr/local/lib/xmm7360-pci/scripts/ussd.sh --json --cancel

# Disconnect data (deactivates PDP context, removes wwan0 route/DNS)
sudo /usr/local/lib/xmm7360-pci/scripts/wwan-disconnect.sh

# Reconnect with a full modem reset
sudo systemctl restart xmm7360-wwan.service

# Check status and logs
systemctl status xmm7360-wwan.service xmm7360-sms-listener.service
sudo journalctl -u xmm7360-wwan.service -b --no-pager
sudo journalctl -u xmm7360-sms-listener.service -f
```

## Files and data

| Path | Purpose |
| --- | --- |
| `setup.sh` | One-shot installer |
| `install.md` | Detailed setup, troubleshooting, and uninstall guide |
| `app/xmm7360-modem.py` | GTK 3 desktop app |
| `scripts/wwan-connect.sh` | Modem reset, registration, PDP, data-channel bring-up |
| `scripts/sms-listener.py` | Persistent RPC listener for incoming SMS |
| `scripts/sms.py` | SMS send/list/delete helper |
| `scripts/ussd.sh` | USSD helper |
| `systemd/` | `xmm7360-wwan.service`, `.timer`, and SMS listener unit |
| `polkit/50-xmm7360.rules` | Passwordless `pkexec` rule for helper scripts |
| `xmm7360.ini` | Local APN and driver configuration (gitignored) |
| `/usr/local/lib/xmm7360-pci/` | Root-owned installed runtime |
| `/var/lib/xmm7360-pci/sms-inbox.json` | Received RPC SMS messages |
| `/var/lib/xmm7360-pci/sms-deleted.json` | Deleted-message tombstones |
| `~/.local/share/xmm7360-modem/sent.json` | Local sent-SMS history |

## Notes and limitations

- Use the in-kernel `iosm` driver. Do not load the out-of-tree `xmm7360.ko`
  module; `setup.sh` blacklists it.
- The carrier may retry SMS delivery even after an ACK. The listener
  deduplicates retries, and deleted messages are suppressed by tombstones.
- Modem reconfiguration across suspend/resume is not implemented. After a
  resume, click **Reconnect** or run
  `sudo systemctl restart xmm7360-wwan.service`.
- `xmm7360.ini` is machine-local and gitignored. Keep your APN out of shared
  copies if needed.
- The upstream driver code (`xmm7360.c`, out-of-tree module) remains in the
  repository for reference. See [DEVICES.md](DEVICES.md) and
  [INSTALLING.md](INSTALLING.md) for upstream driver information.
