# Intel XMM7360 Modem Setup on Kali/Debian

Step-by-step setup for an Intel XMM7360 / Fibocom L850-GL modem using the
in-kernel `iosm` driver, with:

- automatic modem connection at boot
- `wwan0` data connection with a configurable APN
- a GTK desktop app for Connection, SMS, and USSD
- incoming SMS capture over the modem's RPC port
- passwordless privileged helper scripts through polkit

**Tested on:** Kali GNU/Linux Rolling (2026.4), kernel `7.2.15+kali-amd64`,
Intel XMM7360 (`8086:7360`). Other Debian-based systems with `iosm`, systemd,
and GTK 3 should work, but package names and device node names may differ.

> The instructions below use `~/xmm7360-pci` as the project directory. Replace
> paths and usernames if yours are different.

---

## Quick setup (one command)

From the project directory, run as your **normal desktop user** (not with
`sudo`):

```bash
cd ~/xmm7360-pci
./setup.sh --apn internet
```

`setup.sh` performs the complete setup:

- installs missing packages with `apt` (skip with `--skip-packages`)
- disables `ModemManager` so it does not compete for the modem
- switches the modem from the out-of-tree `xmm7360` driver to in-kernel `iosm`
- writes the APN to `xmm7360.ini`
- adapts the polkit rule and desktop launcher to your username and repo path
- installs the runtime, systemd services/timer, and polkit rule
- installs the desktop launcher
- resets the modem, connects `wwan0`, and starts the SMS listener
  (skip with `--no-start`)

The APN defaults to the value already in `xmm7360.ini`, or asks interactively
when no APN is configured. Use `--apn <APN>` for unattended setup, and see
`./setup.sh --help` for all options.

The script calls `sudo` only for privileged steps. If anything fails, the
manual steps below explain each stage and how to troubleshoot it.

---

## 1. Prerequisites

### 1.1 Check the modem and driver

```bash
lspci -nnk | grep -A3 '8086:7360'
```

You want to see:

```text
Kernel driver in use: iosm
Kernel modules: iosm
```

Also check:

```bash
lsmod | grep iosm
ls -l /dev/wwan0at* /dev/wwan0xmmrpc0
ls /sys/class/net/wwan0
```

Expected device nodes are usually:

- `/dev/wwan0at1` (scripts also fall back to `/dev/wwan0at0`)
- `/dev/wwan0xmmrpc0` (RPC control port)

If `iosm` is not loaded:

```bash
sudo modprobe iosm
```

**Do not load the out-of-tree `xmm7360.ko` module.** This setup requires the
in-kernel `iosm` driver. If you previously built or installed the out-of-tree
module, remove or blacklist it:

```bash
sudo rmmod xmm7360 2>/dev/null || true
printf 'blacklist xmm7360\n' | sudo tee /etc/modprobe.d/blacklist-xmm7360.conf
sudo rm -f /etc/modules-load.d/xmm7360.conf
sudo depmod -a
sudo modprobe iosm
```

If the device is still bound to the wrong driver, a reboot is the simplest fix.

### 1.2 Install system packages

```bash
sudo apt update
sudo apt install -y \
  git \
  python3 \
  python3-dbus \
  python3-pyroute2 \
  python3-configargparse \
  python3-gi \
  gir1.2-gtk-3.0 \
  gir1.2-pango-1.0 \
  polkitd \
  pkexec \
  curl \
  iproute2
```

If your desktop uses a minimal polkit agent and `pkexec` has no agent to talk
to, install a polkit authentication agent appropriate for your desktop. On the
tested Kali desktop, `pkexec` and `polkitd` were sufficient.

It is also a good idea to keep ModemManager from competing for the modem ports:

```bash
sudo systemctl disable --now ModemManager 2>/dev/null || true
```

---

## 2. Get the Project and Configure the APN

Place this project in your home directory:

```bash
git clone <YOUR-REPOSITORY-URL> ~/xmm7360-pci
cd ~/xmm7360-pci
```

If you received the project as an archive or folder, just copy it to
`~/xmm7360-pci` instead.

Create the local configuration file:

```bash
cp xmm7360.ini.sample xmm7360.ini
nano xmm7360.ini
```

Set at least the APN:

```ini
apn=internet
```

- `internet` is the **MTN Ghana** APN used during testing.
- Use your own carrier's APN for another mobile network.

Other optional settings are documented in `xmm7360.ini.sample`
(`metric=1000`, `nodefaultroute=True`, `noresolv=True`, etc.).

> `xmm7360.ini` is gitignored. Keep it local if you publish the project.

---

## 3. Adapt the Username and Paths for Another User

Two files in this project contain the original test user's name/path:

- `polkit/50-xmm7360.rules` — allows passwordless `pkexec` for the app helpers
- `app/io.github.xmm7360modem.Modem.desktop` — launches the app from your repo

If you are not the original user (`ogbeliever`) or did not clone into
`/home/ogbeliever/xmm7360-pci`, update them before installing:

```bash
cd ~/xmm7360-pci
USER_NAME="$(id -un)"
REPO_DIR="$(pwd)"

sed -i "s/ogbeliever/$USER_NAME/g" polkit/50-xmm7360.rules
sed -i "s|/home/ogbeliever/xmm7360-pci|$REPO_DIR|g" \
  app/io.github.xmm7360modem.Modem.desktop
```

Verify the changes:

```bash
grep -n "subject.user" polkit/50-xmm7360.rules
grep -nE '^(Exec|Icon)=' app/io.github.xmm7360modem.Modem.desktop
```

If you skip this step, the app may still run, but its privileged buttons will
not be authorized for your username, and the desktop shortcut will point to the
wrong path.

---

## 4. Install the Runtime and Automatic Bring-Up

From inside the project directory:

```bash
sudo ./scripts/install-system.sh
```

This script:

- installs the root-owned runtime under `/usr/local/lib/xmm7360-pci/`
- installs the systemd units:
  - `xmm7360-wwan.service` — reset/initialize/connect the modem
  - `xmm7360-wwan.timer` — runs the service 20 seconds after boot
  - `xmm7360-sms-listener.service` — captures incoming SMS over RPC
- enables `xmm7360-wwan.timer`
- installs the polkit rule
- creates `/var/lib/xmm7360-pci/` for incoming SMS data

Check that the boot timer is enabled:

```bash
systemctl is-enabled xmm7360-wwan.timer
```

Expected:

```text
enabled
```

---

## 5. First Connection Test

Run the bring-up now:

```bash
sudo systemctl restart xmm7360-wwan.service
```

`restart` is used instead of `start` because the service is a one-shot service
that may already be marked active.

Wait roughly 15–60 seconds. The script will:

1. stop the SMS listener (so it does not consume RPC replies during setup)
2. unbind, reset, and rebind the XMM7360 with `iosm`
3. initialize the modem over RPC and attach the configured APN
4. wait for SIM readiness and network registration over AT
5. activate the PDP context
6. configure the RPC data channel, `wwan0` IP, route, and DNS
7. start the SMS listener again
8. test HTTPS traffic over `wwan0`

Check the result:

```bash
systemctl status xmm7360-wwan.service --no-pager
systemctl status xmm7360-sms-listener.service --no-pager
ip -4 addr show wwan0
ip route | grep wwan0
curl -4 --interface wwan0 -fsS https://ifconfig.me/ip
```

On success you should see:

- an IPv4 `/32` address on `wwan0`
- a default route through `wwan0` (metric `1000` by default)
- an HTTPS response from `ifconfig.me`
- both systemd services active

If the bring-up script exits with code `2`, the carrier is likely redirecting
traffic to a captive portal because the SIM has no active data bundle or data
is not provisioned. If it fails earlier, check the logs:

```bash
sudo journalctl -u xmm7360-wwan.service -b --no-pager
```

### Boot behavior

`xmm7360-wwan.timer` runs once 20 seconds after boot, triggering
`xmm7360-wwan.service`. That service starts the SMS listener at the end of a
successful connection.

To manually reconnect later (this briefly drops the connection and resets the
modem):

```bash
sudo systemctl restart xmm7360-wwan.service
```

---

## 6. Install/Launch the Desktop App

Install the desktop launcher for your user:

```bash
cd ~/xmm7360-pci
install -d -m 755 ~/.local/share/applications
install -m 644 app/io.github.xmm7360modem.Modem.desktop \
  ~/.local/share/applications/
update-desktop-database ~/.local/share/applications 2>/dev/null || true
```

You can also place a copy on your desktop:

```bash
cp app/io.github.xmm7360modem.Modem.desktop ~/Desktop/
chmod +x ~/Desktop/io.github.xmm7360modem.Modem.desktop
```

Some desktops ask you to mark the launcher as trusted the first time.

Alternatively launch it directly from a terminal:

```bash
/usr/bin/python3 ~/xmm7360-pci/app/xmm7360-modem.py
```

**Run the app as your normal desktop user, not as root.** The polkit rule
matches your username, and the app elevates only its helper scripts through
`pkexec` without a password prompt.

The app has three tabs:

- **Connection** — shows `wwan0` status/IP and provides Connect, Disconnect,
  and Diagnostics controls.
- **SMS** — reads AT-stored messages plus RPC-delivered incoming messages;
  supports reading, sending, and deleting. Polls every 10 seconds while the SMS
  tab is open.
- **USSD** — runs USSD codes, displays responses, and supports replies and
  cancelling a session. The Balance shortcut defaults to `*124#` (MTN Ghana);
  enter your own carrier's code in the USSD field for other networks.

---

## 7. How Incoming SMS Works

With the in-kernel `iosm` driver, incoming SMS messages are **not** delivered
as `+CMTI` or stored in `AT+CMGL` memory. Instead, the modem sends unsolicited
RPC indications (`UtaMsSmsIncomingIndCb`, command `0x32`) on
`/dev/wwan0xmmrpc0`.

Therefore, this setup runs `xmm7360-sms-listener.service` all the time. The
listener:

- holds `/dev/wwan0xmmrpc0` open
- receives incoming SMS PDU indications
- decodes and stores them in `/var/lib/xmm7360-pci/sms-inbox.json`
- sends `UtaMsSmsIncomingSmsAck` (`0x36`) back to the modem

Because the kernel `wwan` port has a single shared receive queue, other RPC
programs must not read `/dev/wwan0xmmrpc0` while the listener is running.
`wwan-connect.sh` handles this automatically by stopping the listener before
RPC initialization and restarting it afterward.

The app reads the local inbox and merges those messages with AT storage. AT
messages are deleted with `AT+CMGD`; RPC messages are deleted from the local
inbox and recorded in `/var/lib/xmm7360-pci/sms-deleted.json` so a later carrier
retry does not make a deleted message reappear.

### Incoming SMS test

1. Ensure the listener is active:

   ```bash
   systemctl is-active xmm7360-sms-listener.service
   ```

2. Send an SMS from another phone to the SIM's phone number.

3. Watch the listener journal:

   ```bash
   sudo journalctl -u xmm7360-sms-listener.service -f
   ```

   You should see a line like:

   ```text
   stored incoming SMS from +233... at ... (rpc-...)
   ```

4. Open the **SMS** tab in the desktop app; the new message should appear
   within about 10 seconds.

### Useful SMS helper commands

Run these with `sudo`:

```bash
SMS=/usr/local/lib/xmm7360-pci/scripts/sms.py

# List messages (AT storage + local RPC inbox; sent history is shown in the app)
sudo python3 "$SMS" --json list

# Send an SMS
sudo python3 "$SMS" --json send --to +233XXXXXXXXX --text "Hello from the modem"

# Delete an AT-storage message by numeric index (for example index 4)
sudo python3 "$SMS" --json delete 4

# Delete a received RPC message by its local ID
sudo python3 "$SMS" --json delete rpc-0123456789abcdef
```

Data locations:

- `/var/lib/xmm7360-pci/sms-inbox.json` — received RPC messages
- `/var/lib/xmm7360-pci/sms-deleted.json` — deleted-message tombstones
- `~/.local/share/xmm7360-modem/sent.json` — local history of sent messages

---

## 8. Other Helper Commands

All installed helpers are under `/usr/local/lib/xmm7360-pci/scripts/`.

```bash
# AT diagnostics: signal, PIN, registration, PDP context, interface, dmesg
sudo /usr/local/lib/xmm7360-pci/scripts/diag-at.sh

# Send a custom AT command
sudo /usr/local/lib/xmm7360-pci/scripts/diag-at.sh 'AT+CSQ' 'AT+CPMS?'

# USSD: open a session
sudo /usr/local/lib/xmm7360-pci/scripts/ussd.sh --json '*124#'

# USSD: reply in an active multi-step session
sudo /usr/local/lib/xmm7360-pci/scripts/ussd.sh --json --reply 1

# USSD: cancel an active session
sudo /usr/local/lib/xmm7360-pci/scripts/ussd.sh --json --cancel

# Disconnect data only (deactivates PDP and removes wwan0 route/DNS)
sudo /usr/local/lib/xmm7360-pci/scripts/wwan-disconnect.sh

# Reconnect with a full modem reset
sudo systemctl restart xmm7360-wwan.service
```

---

## 9. Troubleshooting

### `wwan0` or `/dev/wwan0xmmrpc0` does not exist

```bash
lspci -nnk | grep -A3 '8086:7360'
lsmod | grep -E 'iosm|xmm'
dmesg | grep -iE 'iosm|wwan|xmm' | tail -40
```

- Make sure `Kernel driver in use: iosm`.
- Make sure `xmm7360` is not loaded (see section 1.1).
- Try reloading the driver:

  ```bash
  sudo modprobe -r iosm
  sudo modprobe iosm
  ```

- Check that your kernel has `iosm` support: `modinfo iosm`.

### Bring-up service fails

```bash
sudo journalctl -u xmm7360-wwan.service -b --no-pager
sudo /usr/local/lib/xmm7360-pci/scripts/diag-at.sh
```

Common causes:

- wrong APN in `xmm7360.ini` or `/usr/local/lib/xmm7360-pci/xmm7360.ini`
- SIM not inserted, PIN-locked, or not registered on the network
- no data bundle/credit (the connect script exits `2` if it detects the
  carrier's captive-portal redirect)
- another process holding a modem port

After changing `xmm7360.ini`, re-run the installer so the updated config is
copied into `/usr/local/lib/xmm7360-pci/`:

```bash
sudo ./scripts/install-system.sh
sudo systemctl restart xmm7360-wwan.service
```

### The service did not run automatically after boot

```bash
systemctl is-enabled xmm7360-wwan.timer
systemctl list-timers --all | grep xmm7360
```

The timer is a one-shot `OnBootSec=20s` timer, so it may show no next run after
it has fired. If needed, run the service manually:

```bash
sudo systemctl restart xmm7360-wwan.service
```

### The desktop app buttons prompt for a password or fail with permission errors

- Make sure you ran section 3 before installing.
- Confirm the installed rule contains your username:

  ```bash
  grep -n "subject.user" /etc/polkit-1/rules.d/50-xmm7360.rules
  ```

- Re-run `sudo ./scripts/install-system.sh` after editing the rule.
- Reload polkit:

  ```bash
  sudo systemctl try-reload-or-restart polkit
  ```

- Launch the app as your normal user, not with `sudo`.

### Incoming SMS does not appear

```bash
systemctl status xmm7360-sms-listener.service --no-pager
sudo journalctl -u xmm7360-sms-listener.service -n 50 --no-pager
sudo python3 /usr/local/lib/xmm7360-pci/scripts/sms.py --json list
```

- Make sure the listener is active.
- Do not run another RPC program concurrently against
  `/dev/wwan0xmmrpc0`; stop the listener first if you need to debug RPC
  manually.
- Reconnect the modem so the listener is restarted cleanly:

  ```bash
  sudo systemctl restart xmm7360-wwan.service
  ```

- Carrier SMS retries can deliver the same PDU more than once. The listener
  deduplicates by PDU hash, and deleted messages are blocked by tombstones.

To clear the local incoming SMS cache (AT/SIM storage is unaffected):

```bash
sudo systemctl stop xmm7360-sms-listener.service
sudo rm -f /var/lib/xmm7360-pci/sms-inbox.json \
            /var/lib/xmm7360-pci/sms-deleted.json
sudo systemctl start xmm7360-sms-listener.service
```

### Outgoing SMS fails

- Confirm the SIM has SMS service and credit.
- Confirm the network is registered (`AT+CREG?` / `AT+CEREG?` in
  `diag-at.sh`).
- Check the SMS service center configuration on the SIM; some carriers require
  a valid SMSC number.

### USSD does not work

- Ensure the modem is registered and the data connection is up.
- Some carriers only support one active USSD session; cancel a stuck session
  with:

  ```bash
  sudo /usr/local/lib/xmm7360-pci/scripts/ussd.sh --json --cancel
  ```

- Try a full reconnect with `sudo systemctl restart xmm7360-wwan.service`.

### Connection drops after suspend/resume

Power-management handling is not implemented by this setup. After resume,
click **Reconnect** in the app or run:

```bash
sudo systemctl restart xmm7360-wwan.service
```

---

## 10. Uninstall / Cleanup

Stop and disable the services:

```bash
sudo systemctl disable --now xmm7360-wwan.timer
sudo systemctl stop xmm7360-wwan.service xmm7360-sms-listener.service
sudo rm -f /etc/systemd/system/xmm7360-wwan.service \
           /etc/systemd/system/xmm7360-wwan.timer \
           /etc/systemd/system/xmm7360-sms-listener.service
sudo rm -f /etc/polkit-1/rules.d/50-xmm7360.rules
sudo systemctl daemon-reload
sudo systemctl try-reload-or-restart polkit
```

Remove the runtime and desktop launcher:

```bash
sudo rm -rf /usr/local/lib/xmm7360-pci
rm -f ~/.local/share/applications/io.github.xmm7360modem.Modem.desktop
```

Remove SMS data only if you no longer need it:

```bash
sudo rm -rf /var/lib/xmm7360-pci
rm -rf ~/.local/share/xmm7360-modem
```

If you added a blacklist for the old out-of-tree driver and want to remove it:

```bash
sudo rm -f /etc/modprobe.d/blacklist-xmm7360.conf
```

---

## 11. Security Notes

- The installed polkit rule grants passwordless `pkexec` **only** to the
  specified desktop user and **only** for the installed XMM7360 helper scripts.
  Do not add arbitrary scripts to that rule.
- Helper scripts and the runtime directory
  (`/usr/local/lib/xmm7360-pci/`) are root-owned and not writable by regular
  users.
- Incoming SMS storage in `/var/lib/xmm7360-pci/` is root-owned; the app reads
  and modifies it through its privileged helper.
- Sent-message history lives in the user's home directory:
  `~/.local/share/xmm7360-modem/sent.json`.
