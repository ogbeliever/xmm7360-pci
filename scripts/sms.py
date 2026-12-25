#!/usr/bin/python3
"""SMS helper for the Intel XMM7360 modem (iosm AT port).

Run as root (the GUI calls it through pkexec). All modem I/O uses PDU mode
(AT+CMGF=0), which is independent of the terminal character set and handles
both GSM-7 and Unicode messages. Output is JSON with --json.
"""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import select
import sys
import termios
import time
import tty

PORT_CANDIDATES = ("/dev/wwan0at1", "/dev/wwan0at0")
MAX_PARTS = 10

INBOX_DIR = os.environ.get("XMM_SMS_INBOX_DIR", "/var/lib/xmm7360-pci")
INBOX_PATH = os.path.join(INBOX_DIR, "sms-inbox.json")
DELETED_PATH = os.path.join(INBOX_DIR, "sms-deleted.json")
INBOX_LOCK = os.path.join(INBOX_DIR, "sms-inbox.lock")


class ModemError(RuntimeError):
    pass


class ModemTimeout(ModemError):
    pass


# ---------------------------------------------------------------------------
# GSM 03.38 default alphabet
# ---------------------------------------------------------------------------

# Septet value -> character. Index 0x1B is the escape to the extension table.
_GSM7_BASIC_CHARS = (
    "@\u00a3$\u00a5\u00e8\u00e9\u00f9\u00ec\u00f2\u00c7\n\u00d8\u00f8\r\u00c5\u00e5"
    "\u0394_\u03a6\u0393\u039b\u03a9\u03a0\u03a8\u03a3\u0398\u039e\x1b\u00c6\u00e6\u00df\u00c9"
    " !\"#\u00a4%&'()*+,-./0123456789:;<=>?"
    "\u00a1ABCDEFGHIJKLMNOPQRSTUVWXYZ\u00c4\u00d6\u00d1\u00dc\u00a7"
    "\u00bfabcdefghijklmnopqrstuvwxyz\u00e4\u00f6\u00f1\u00fc\u00e0"
)
assert len(_GSM7_BASIC_CHARS) == 128

_GSM7_BASIC = {ch: i for i, ch in enumerate(_GSM7_BASIC_CHARS) if i != 0x1B}

_GSM7_EXT_CHARS = {
    0x0A: "\f",
    0x14: "^",
    0x28: "{",
    0x29: "}",
    0x2F: "\\",
    0x3C: "[",
    0x3D: "~",
    0x3E: "]",
    0x40: "|",
    0x65: "\u20ac",
}
_GSM7_EXT = {ch: code for code, ch in _GSM7_EXT_CHARS.items()}


def pack_gsm7(septets):
    """Pack septets (LSB first) into octets."""
    bits = []
    for value in septets:
        for bit in range(7):
            bits.append((value >> bit) & 1)
    out = bytearray()
    for i in range(0, len(bits), 8):
        byte = 0
        for j, bit in enumerate(bits[i:i + 8]):
            byte |= bit << j
        out.append(byte)
    return bytes(out)


def pack_gsm7_with_udh(udh, septets):
    """Pack a 6-octet UDH followed by septets (with fill bits)."""
    bits = []
    for byte in udh:
        for bit in range(8):
            bits.append((byte >> bit) & 1)
    while len(bits) % 7 != 0:
        bits.append(0)
    for value in septets:
        for bit in range(7):
            bits.append((value >> bit) & 1)
    out = bytearray()
    for i in range(0, len(bits), 8):
        byte = 0
        for j, bit in enumerate(bits[i:i + 8]):
            byte |= bit << j
        out.append(byte)
    return bytes(out)


def unpack_gsm7(data, bit_offset, count):
    septets = []
    for i in range(count):
        start = bit_offset + i * 7
        value = 0
        for j in range(7):
            pos = start + j
            byte_index = pos // 8
            if byte_index < len(data) and ((data[byte_index] >> (pos % 8)) & 1):
                value |= 1 << j
        septets.append(value)
    return septets


def decode_gsm7_septets(septets):
    out = []
    escaped = False
    for value in septets:
        if escaped:
            out.append(_GSM7_EXT_CHARS.get(value, " "))
            escaped = False
        elif value == 0x1B:
            escaped = True
        else:
            out.append(_GSM7_BASIC_CHARS[value])
    return "".join(out)


def encode_gsm7_groups(text):
    """Return a list of per-character septet groups, or None if not GSM-7."""
    groups = []
    for ch in text:
        if ch in _GSM7_BASIC:
            groups.append([_GSM7_BASIC[ch]])
        elif ch in _GSM7_EXT:
            groups.append([0x1B, _GSM7_EXT[ch]])
        else:
            return None
    return groups


# ---------------------------------------------------------------------------
# PDU helpers
# ---------------------------------------------------------------------------

def _bcd_swap(byte):
    return (byte & 0x0F) * 10 + ((byte >> 4) & 0x0F)


def _encode_address(number):
    """Return (toa, bcd_bytes, digit_count) for a normalised number."""
    if number.startswith("+"):
        toa = 0x91
        digits = number[1:]
    else:
        toa = 0x81
        digits = number
    count = len(digits)
    padded = digits + ("F" if count % 2 else "")
    out = bytearray()
    for i in range(0, len(padded), 2):
        low = int(padded[i], 16)
        high = int(padded[i + 1], 16)
        out.append((high << 4) | low)
    return toa, bytes(out), count


def _decode_address(data, offset):
    length = data[offset]
    toa = data[offset + 1]
    nbytes = (length + 1) // 2
    raw = data[offset + 2:offset + 2 + nbytes]
    ton = (toa & 0x70) >> 4
    if ton == 5:
        # Alphanumeric sender ID (7-bit GSM packed into the address bytes).
        count = (len(raw) * 8) // 7
        number = decode_gsm7_septets(unpack_gsm7(raw, 0, count))
        return number, offset + 2 + nbytes
    digits = []
    for byte in raw:
        low = byte & 0x0F
        high = (byte >> 4) & 0x0F
        for nibble in (low, high):
            if nibble <= 9:
                digits.append(str(nibble))
            elif nibble == 0x0A:
                digits.append("*")
            elif nibble == 0x0B:
                digits.append("#")
            elif nibble == 0x0C:
                digits.append("a")
            elif nibble == 0x0D:
                digits.append("b")
            elif nibble == 0x0E:
                digits.append("c")
            elif nibble == 0x0F:
                continue
    number = "".join(digits[:length])
    if ton == 1:
        number = "+" + number
    return number, offset + 2 + nbytes


def _decode_scts(raw):
    if len(raw) < 7:
        return ""
    yy, mo, dd, hh, mi, ss = (_bcd_swap(raw[i]) for i in range(6))
    if not (1 <= mo <= 12 and 1 <= dd <= 31 and hh <= 23 and mi <= 59 and ss <= 59):
        return ""
    tz_quarters = (raw[6] & 0x07) * 10 + ((raw[6] >> 4) & 0x0F)
    if raw[6] & 0x08:
        tz_quarters = -tz_quarters
    tz_minutes = tz_quarters * 15
    tz_text = ""
    if tz_minutes:
        sign = "+" if tz_minutes > 0 else "-"
        hours, minutes = divmod(abs(tz_minutes), 60)
        tz_text = " %s%02d:%02d" % (sign, hours, minutes)
    return "%04d-%02d-%02d %02d:%02d:%02d%s" % (
        2000 + yy, mo, dd, hh, mi, ss, tz_text
    )


def _alphabet_from_dcs(dcs):
    coding = (dcs >> 2) & 0x03
    if coding == 1:
        return "8bit"
    if coding == 2:
        return "ucs2"
    return "gsm7"


def _parse_udh(udh):
    concat = None
    i = 0
    while i + 1 < len(udh):
        iei = udh[i]
        length = udh[i + 1]
        value = udh[i + 2:i + 2 + length]
        i += 2 + length
        if len(value) < length:
            break
        if iei == 0x00 and length == 3:
            concat = (value[0], value[1], value[2])
        elif iei == 0x08 and length == 4:
            concat = ((value[0] << 8) | value[1], value[2], value[3])
    return concat


def _decode_user_data(dcs, udl, ud, udhi):
    alphabet = _alphabet_from_dcs(dcs)
    concat = None

    if alphabet == "gsm7":
        needed = (udl * 7 + 7) // 8
        data = ud[:needed]
        if udhi and len(ud) >= 1:
            header_octets = ud[0] + 1
            udh = ud[1:header_octets]
            concat = _parse_udh(udh)
            header_septets = (header_octets * 8 + 6) // 7
            text_septets = max(0, udl - header_septets)
            septets = unpack_gsm7(data, header_septets * 7, text_septets)
        else:
            septets = unpack_gsm7(data, 0, udl)
        return decode_gsm7_septets(septets), concat

    payload_len = max(0, udl)
    data = ud[:payload_len]
    if udhi and len(ud) >= 1:
        header_octets = ud[0] + 1
        udh = ud[1:header_octets]
        concat = _parse_udh(udh)
        payload = data[header_octets:]
    else:
        payload = data
    if alphabet == "ucs2":
        return payload.decode("utf-16-be", errors="replace"), concat
    return payload.decode("latin-1", errors="replace"), concat


def decode_pdu(hexstr):
    """Decode SMS-DELIVER or SMS-SUBMIT into a dict."""
    data = bytes.fromhex(re.sub(r"\s+", "", hexstr))
    if len(data) < 2:
        raise ValueError("PDU too short")
    smsc_len = data[0]
    offset = 1 + smsc_len
    if offset >= len(data):
        raise ValueError("invalid SMSC length")
    first = data[offset]
    mti = first & 0x03
    if mti == 0:
        return _decode_deliver(data, offset)
    if mti == 1:
        return _decode_submit(data, offset)
    raise ValueError("unsupported SMS type %d" % mti)


def _decode_deliver(data, offset):
    first = data[offset]
    offset += 1
    udhi = bool(first & 0x40)
    number, offset = _decode_address(data, offset)
    if offset + 9 > len(data):
        raise ValueError("truncated SMS-DELIVER")
    offset += 1  # TP-PID
    dcs = data[offset]
    offset += 1
    date = _decode_scts(data[offset:offset + 7])
    offset += 7
    udl = data[offset]
    offset += 1
    text, concat = _decode_user_data(dcs, udl, data[offset:], udhi)
    return {
        "direction": "in",
        "number": number,
        "date": date,
        "text": text,
        "dcs": dcs,
        "concat": concat,
    }


def _decode_submit(data, offset):
    first = data[offset]
    offset += 1
    udhi = bool(first & 0x40)
    vpf = (first >> 3) & 0x03
    offset += 1  # TP-MR
    number, offset = _decode_address(data, offset)
    if offset + 2 > len(data):
        raise ValueError("truncated SMS-SUBMIT")
    offset += 1  # TP-PID
    dcs = data[offset]
    offset += 1
    if vpf == 2:
        offset += 1
    elif vpf in (1, 3):
        offset += 7
    if offset >= len(data):
        raise ValueError("truncated SMS-SUBMIT timestamp")
    udl = data[offset]
    offset += 1
    text, concat = _decode_user_data(dcs, udl, data[offset:], udhi)
    return {
        "direction": "out",
        "number": number,
        "date": "",
        "text": text,
        "dcs": dcs,
        "concat": concat,
    }


def _udh_concat(ref, total, part):
    return bytes([0x05, 0x00, 0x03, ref & 0xFF, total & 0xFF, part & 0xFF])


def _build_submit_tpdu(first_octet, toa, addr, addr_len, dcs, udl, ud):
    tpdu = bytearray()
    tpdu.append(first_octet)
    tpdu.append(0x00)  # TP-MR
    tpdu.append(addr_len)
    tpdu.append(toa)
    tpdu.extend(addr)
    tpdu.append(0x00)  # TP-PID
    tpdu.append(dcs)
    tpdu.append(udl)
    tpdu.extend(ud)
    return bytes(tpdu)


def _chunk_septet_groups(groups, limit):
    chunks = []
    current = []
    count = 0
    for group in groups:
        size = len(group)
        if current and count + size > limit:
            chunks.append(current)
            current = []
            count = 0
        current.extend(group)
        count += size
    if current:
        chunks.append(current)
    return chunks


def _chunk_ucs2(text, max_bytes):
    chunks = []
    current = []
    size = 0
    for ch in text:
        ch_size = len(ch.encode("utf-16-be"))
        if current and size + ch_size > max_bytes:
            chunks.append("".join(current))
            current = []
            size = 0
        current.append(ch)
        size += ch_size
    if current:
        chunks.append("".join(current))
    return chunks


def normalize_number(raw):
    number = re.sub(r"[\s\-()]", "", raw or "")
    if not re.fullmatch(r"\+?[0-9]{3,20}", number):
        raise ValueError(
            "Invalid phone number. Use digits, optionally starting with + "
            "(for example +233241234567)."
        )
    return number


def build_submit_pdus(number, text):
    """Build one or more SMS-SUBMIT PDUs (hex) for the given number/text."""
    if text is None or text == "":
        raise ValueError("Message text is empty.")
    toa, addr, addr_len = _encode_address(number)
    groups = encode_gsm7_groups(text)

    if groups is not None:
        total_septets = sum(len(group) for group in groups)
        if total_septets <= 160:
            septets = [value for group in groups for value in group]
            tpdu = _build_submit_tpdu(
                0x01, toa, addr, addr_len, 0x00, len(septets),
                pack_gsm7(septets)
            )
            return [(bytes([0x00]) + tpdu).hex().upper()]

        chunks = _chunk_septet_groups(groups, 153)
        if len(chunks) > MAX_PARTS:
            raise ValueError(
                "Message is too long: it needs %d SMS parts (maximum %d)."
                % (len(chunks), MAX_PARTS)
            )
        ref = os.urandom(1)[0]
        total = len(chunks)
        pdus = []
        for part, septets in enumerate(chunks, 1):
            udh = _udh_concat(ref, total, part)
            ud = pack_gsm7_with_udh(udh, septets)
            udl = (len(udh) * 8 + 6) // 7 + len(septets)
            tpdu = _build_submit_tpdu(
                0x41, toa, addr, addr_len, 0x00, udl, ud
            )
            pdus.append((bytes([0x00]) + tpdu).hex().upper())
        return pdus

    encoded = text.encode("utf-16-be")
    if len(encoded) <= 140:
        tpdu = _build_submit_tpdu(
            0x01, toa, addr, addr_len, 0x08, len(encoded), encoded
        )
        return [(bytes([0x00]) + tpdu).hex().upper()]

    chunks = _chunk_ucs2(text, 134)
    if len(chunks) > MAX_PARTS:
        raise ValueError(
            "Message is too long: it needs %d SMS parts (maximum %d)."
            % (len(chunks), MAX_PARTS)
        )
    ref = os.urandom(1)[0]
    total = len(chunks)
    pdus = []
    for part, chunk in enumerate(chunks, 1):
        payload = chunk.encode("utf-16-be")
        udh = _udh_concat(ref, total, part)
        ud = udh + payload
        tpdu = _build_submit_tpdu(
            0x41, toa, addr, addr_len, 0x08, len(ud), ud
        )
        pdus.append((bytes([0x00]) + tpdu).hex().upper())
    return pdus


# ---------------------------------------------------------------------------
# AT port handling
# ---------------------------------------------------------------------------

def find_port():
    override = os.environ.get("XMM_AT_PORT")
    if override:
        return override
    for path in PORT_CANDIDATES:
        if os.path.exists(path):
            return path
    raise ModemError(
        "AT port not found (looked for %s)." % ", ".join(PORT_CANDIDATES)
    )


class AT:
    def __init__(self, path):
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as exc:
            raise ModemError("Cannot open %s: %s" % (path, exc.strerror or exc))
        self.path = path
        self._buf = bytearray()
        self._saved_termios = None
        try:
            self._saved_termios = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
        except (termios.error, OSError):
            self._saved_termios = None

    def close(self):
        if self._saved_termios is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self._saved_termios)
            except (termios.error, OSError):
                pass
        try:
            os.close(self.fd)
        except OSError:
            pass

    def _fill(self, timeout):
        if timeout < 0:
            timeout = 0
        try:
            ready, _, _ = select.select([self.fd], [], [], timeout)
        except (OSError, ValueError):
            return False
        if not ready:
            return False
        try:
            chunk = os.read(self.fd, 4096)
        except BlockingIOError:
            return False
        except OSError as exc:
            raise ModemError("Error reading %s: %s" % (self.path, exc))
        if chunk:
            self._buf.extend(chunk)
            return True
        return False

    def drain(self, idle=0.06, maximum=0.3):
        self._buf.clear()
        deadline = time.monotonic() + maximum
        while time.monotonic() < deadline:
            if not self._fill(idle):
                break

    def write(self, data):
        raw = data.encode("latin-1") if isinstance(data, str) else data
        view = memoryview(raw)
        deadline = time.monotonic() + 5
        while view:
            try:
                written = os.write(self.fd, view)
                view = view[written:]
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise ModemTimeout("Timed out writing to modem")
                select.select([], [self.fd], [], 0.2)
            except OSError as exc:
                raise ModemError("Error writing %s: %s" % (self.path, exc))

    def read_line(self, timeout):
        deadline = time.monotonic() + max(0, timeout)
        while True:
            positions = [p for p in (self._buf.find(b"\r"), self._buf.find(b"\n")) if p >= 0]
            if positions:
                idx = min(positions)
                line = bytes(self._buf[:idx])
                terminator = self._buf[idx]
                del self._buf[:idx + 1]
                if terminator == 0x0D and self._buf[:1] == b"\n":
                    del self._buf[:1]
                return line.decode("utf-8", errors="replace")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._fill(min(remaining, 0.5))

    def command(self, cmd, timeout=10.0):
        self.drain()
        self.write(cmd + "\r")
        lines = []
        deadline = time.monotonic() + timeout
        while True:
            line = self.read_line(deadline - time.monotonic())
            if line is None:
                raise ModemTimeout("Timed out waiting for response to %s" % cmd)
            text = line.strip()
            if not text or text == cmd:
                continue
            if text == "OK":
                return lines, text
            if text == "ERROR" or text.startswith("+CME ERROR") or text.startswith("+CMS ERROR"):
                return lines, text
            lines.append(text)

    def send_cmgs(self, pdu_hex, timeout=60.0):
        """Send one SMS-SUBMIT PDU; return (response_lines, final_status)."""
        self.drain()
        tpdu_len = len(pdu_hex) // 2 - 1  # exclude leading SMSC length octet
        cmd = "AT+CMGS=%d" % tpdu_len
        self.write(cmd + "\r")

        deadline = time.monotonic() + 10
        got_prompt = False
        while time.monotonic() < deadline:
            if b">" in self._buf:
                idx = self._buf.index(b">")
                del self._buf[:idx + 1]
                got_prompt = True
                break
            if re.search(rb"ERROR|\+CME ERROR|\+CMS ERROR", bytes(self._buf)):
                break
            self._fill(min(0.5, max(0.0, deadline - time.monotonic())))
        if not got_prompt:
            raw = bytes(self._buf).decode("utf-8", errors="replace").strip()
            self._buf.clear()
            raise ModemError("Modem did not accept SMS prompt: %s" % (raw or "timeout"))

        self.write(pdu_hex + "\x1a")
        lines = []
        deadline = time.monotonic() + timeout
        while True:
            line = self.read_line(deadline - time.monotonic())
            if line is None:
                raise ModemTimeout("Timed out waiting for SMS send result")
            text = line.strip()
            if not text:
                continue
            if text.upper() == pdu_hex.upper():
                continue
            if text == "OK":
                return lines, text
            if text == "ERROR" or text.startswith("+CME ERROR") or text.startswith("+CMS ERROR"):
                return lines, text
            lines.append(text)


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def ensure_pdu_mode(at):
    _, final = at.command("AT+CMGF=0")
    if final != "OK":
        raise ModemError("Modem rejected PDU mode: %s" % final)


def configure_reception(at):
    """Prefer SIM storage and buffer new-message indications while no port is open."""
    for cmd in ('AT+CPMS="SM","SM","SM"', "AT+CNMI=2,1,0,0,0"):
        try:
            at.command(cmd, timeout=5.0)
        except ModemError:
            pass


def query_storage(at):
    try:
        lines, final = at.command("AT+CPMS?")
    except ModemError:
        return {}
    if final != "OK":
        return {}
    for line in lines:
        if not line.startswith("+CPMS:"):
            continue
        body = line.split(":", 1)[1]
        tokens = [t.strip().strip('"') for t in body.split(",")]
        result = {"raw": line}
        try:
            if tokens and tokens[0] and not tokens[0].lstrip("-").isdigit():
                result["name"] = tokens[0]
                result["used"] = int(tokens[1])
                result["total"] = int(tokens[2])
            else:
                result["name"] = "default"
                result["used"] = int(tokens[0])
                result["total"] = int(tokens[1])
        except (IndexError, ValueError):
            pass
        return result
    return {}


_STATUS_NAMES = {0: "unread", 1: "read", 2: "unsent", 3: "sent"}


def parse_cmgl(lines):
    messages = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.startswith("+CMGL:"):
            i += 1
            continue
        header = line[len("+CMGL:"):].strip()
        parts = [p.strip() for p in header.split(",")]
        try:
            index = int(parts[0])
            status_code = int(parts[1])
        except (IndexError, ValueError):
            i += 1
            continue
        # The PDU is on following line(s) until the next +CMGL header.
        i += 1
        pdu_hex = ""
        while i < len(lines) and not lines[i].startswith("+CMGL:"):
            candidate = re.sub(r"\s+", "", lines[i])
            if re.fullmatch(r"[0-9A-Fa-f]+", candidate):
                pdu_hex += candidate
            i += 1
        status = _STATUS_NAMES.get(status_code, "status %d" % status_code)
        base = {
            "index": index,
            "indices": [index],
            "status_code": status_code,
            "status": status,
            "direction": "in",
            "number": "",
            "date": "",
            "text": "",
            "unread": status_code == 0,
            "parts": {"received": 1, "total": 1},
        }
        if not pdu_hex:
            base["text"] = "(empty PDU)"
            messages.append(base)
            continue
        try:
            decoded = decode_pdu(pdu_hex)
        except Exception as exc:
            base["text"] = "(unable to decode SMS: %s)" % exc
            base["raw_pdu"] = pdu_hex
            messages.append(base)
            continue
        base.update({
            "direction": decoded["direction"],
            "number": decoded["number"],
            "date": decoded["date"],
            "text": decoded["text"],
            "unread": decoded["direction"] == "in" and status_code == 0,
        })
        if decoded.get("concat"):
            ref, total, part = decoded["concat"]
            if total > 1:
                base["_concat"] = (ref, total, part)
        messages.append(base)
    return messages


def assemble_multipart(messages):
    single = []
    groups = {}
    for msg in messages:
        concat = msg.pop("_concat", None)
        if not concat:
            single.append(msg)
            continue
        ref, total, part = concat
        key = (
            msg["direction"],
            msg["number"],
            ref,
            total,
            (msg.get("date") or "")[:10],
        )
        group = groups.get(key)
        if group is None:
            group = {"total": total, "parts": {}, "duplicates": []}
            groups[key] = group
        if part in group["parts"]:
            # Ref collision: keep the later message as a standalone entry.
            single.append(msg)
        else:
            group["parts"][part] = msg
    # Include groups with at least one part, in stable order.
    for group in groups.values():
        if not group["parts"]:
            continue
        ordered = [group["parts"][p] for p in sorted(group["parts"])]
        base = ordered[0]
        if base["direction"] == "in":
            unread = any(p["unread"] for p in ordered)
            status = "unread" if unread else "read"
            status_code = 0 if unread else 1
        else:
            unread = False
            status = base["status"]
            status_code = base["status_code"]
        indices = []
        for p in ordered:
            indices.extend(p["indices"])
        date = next((p["date"] for p in ordered if p.get("date")), "")
        single.append({
            "index": min(p["index"] for p in ordered),
            "indices": sorted(indices),
            "status_code": status_code,
            "status": status,
            "direction": base["direction"],
            "number": base["number"],
            "date": date,
            "text": "".join(p["text"] for p in ordered),
            "unread": unread,
            "parts": {
                "received": len(ordered),
                "total": group["total"],
            },
        })
    single.sort(
        key=lambda m: (m.get("date") or "", m.get("index", 0)),
        reverse=True,
    )
    return single


def _ensure_inbox_dir():
    os.makedirs(INBOX_DIR, mode=0o755, exist_ok=True)


@contextmanager
def _inbox_lock(exclusive=True):
    _ensure_inbox_dir()
    fd = os.open(INBOX_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_json_list(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("messages") or data.get("deleted") or []
    return data if isinstance(data, list) else []


def _write_json_list(path, entries, limit):
    entries = entries[-limit:]
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _read_inbox_unlocked():
    return _read_json_list(INBOX_PATH)


def _write_inbox_unlocked(entries):
    _write_json_list(INBOX_PATH, entries, 1000)


def _read_deleted_unlocked():
    return [str(i) for i in _read_json_list(DELETED_PATH)]


def _write_deleted_unlocked(entries):
    _write_json_list(DELETED_PATH, entries, 1000)


def load_inbox_entries():
    if not os.path.exists(INBOX_PATH):
        return []
    with _inbox_lock(exclusive=False):
        return _read_inbox_unlocked()


def store_inbox_message(pdu_hex, decoded=None):
    pdu_hex = re.sub(r"\s+", "", pdu_hex).upper()
    if decoded is None:
        decoded = decode_pdu(pdu_hex)
    local_id = "rpc-" + hashlib.sha256(
        bytes.fromhex(pdu_hex)
    ).hexdigest()[:16]
    concat = decoded.get("concat")
    entry = {
        "local_id": local_id,
        "pdu": pdu_hex,
        "direction": decoded.get("direction", "in"),
        "number": decoded.get("number", ""),
        "date": decoded.get("date", ""),
        "text": decoded.get("text", ""),
        "dcs": decoded.get("dcs", 0),
        "concat": list(concat) if concat else None,
        "received_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _inbox_lock(exclusive=True):
        if local_id in _read_deleted_unlocked():
            return False, local_id
        entries = _read_inbox_unlocked()
        if any(e.get("local_id") == local_id for e in entries):
            return False, local_id
        entries.append(entry)
        _write_inbox_unlocked(entries)
    return True, local_id


def delete_inbox_entries(local_ids):
    wanted = {str(i) for i in local_ids}
    if not wanted:
        return []
    with _inbox_lock(exclusive=True):
        entries = _read_inbox_unlocked()
        removed = [
            e.get("local_id") for e in entries
            if e.get("local_id") in wanted
        ]
        if removed:
            kept = [
                e for e in entries
                if e.get("local_id") not in wanted
            ]
            _write_inbox_unlocked(kept)
            tombstones = _read_deleted_unlocked()
            for local_id in removed:
                if local_id not in tombstones:
                    tombstones.append(local_id)
            _write_deleted_unlocked(tombstones)
    return removed


def inbox_messages():
    entries = load_inbox_entries()
    singles = []
    groups = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        local_id = entry.get("local_id")
        if not local_id:
            continue
        concat = entry.get("concat")
        part = total = ref = None
        if isinstance(concat, (list, tuple)) and len(concat) == 3:
            try:
                ref, total, part = (int(x) for x in concat)
            except (TypeError, ValueError):
                ref = total = part = None
        if ref is not None and total and total > 1 and part is not None:
            key = (
                entry.get("number", ""),
                ref,
                total,
                (entry.get("date") or "")[:10],
            )
            groups.setdefault(key, []).append((part, total, entry))
            continue
        singles.append({
            "local_id": local_id,
            "indices": [local_id],
            "origin": "rpc",
            "direction": entry.get("direction", "in"),
            "number": entry.get("number", ""),
            "date": entry.get("date", ""),
            "status": "unread",
            "status_code": 0,
            "text": entry.get("text", ""),
            "unread": True,
            "parts": {"received": 1, "total": 1},
        })

    messages = list(singles)
    for group in groups.values():
        group.sort(key=lambda item: item[0])
        ordered = [item[2] for item in group]
        total = group[0][1]
        ids = [e["local_id"] for e in ordered]
        messages.append({
            "local_id": ids[0],
            "indices": ids,
            "origin": "rpc",
            "direction": ordered[0].get("direction", "in"),
            "number": ordered[0].get("number", ""),
            "date": next(
                (e.get("date") for e in ordered if e.get("date")), ""
            ),
            "status": "unread",
            "status_code": 0,
            "text": "".join(e.get("text", "") for e in ordered),
            "unread": True,
            "parts": {"received": len(ordered), "total": total},
        })
    return messages


def cmd_list(at):
    ensure_pdu_mode(at)
    configure_reception(at)
    storage = query_storage(at)
    lines, final = at.command("AT+CMGL=4", timeout=20.0)
    if final != "OK":
        raise ModemError("AT+CMGL=4 failed: %s" % final)
    messages = assemble_multipart(parse_cmgl(lines))
    try:
        messages.extend(inbox_messages())
    except OSError:
        pass
    messages.sort(
        key=lambda m: (
            m.get("date") or "",
            m.get("index") if isinstance(m.get("index"), int) else -1,
        ),
        reverse=True,
    )
    return {"storage": storage, "messages": messages}


def cmd_read(at, index):
    ensure_pdu_mode(at)
    lines, final = at.command("AT+CMGR=%d" % index, timeout=10.0)
    if final != "OK":
        raise ModemError("AT+CMGR=%d failed: %s" % (index, final))
    header = None
    pdu_hex = ""
    for line in lines:
        if line.startswith("+CMGR:"):
            header = line
            continue
        candidate = re.sub(r"\s+", "", line)
        if re.fullmatch(r"[0-9A-Fa-f]+", candidate):
            pdu_hex += candidate
    if not pdu_hex:
        raise ModemError("No PDU returned by AT+CMGR=%d" % index)
    decoded = decode_pdu(pdu_hex)
    status_code = 1
    if header:
        fields = [p.strip() for p in header[len("+CMGR:"):].split(",")]
        try:
            status_code = int(fields[0])
        except (IndexError, ValueError):
            pass
    return {
        "index": index,
        "indices": [index],
        "status_code": status_code,
        "status": _STATUS_NAMES.get(status_code, "status %d" % status_code),
        "direction": decoded["direction"],
        "number": decoded["number"],
        "date": decoded["date"],
        "text": decoded["text"],
        "unread": False,
        "parts": {"received": 1, "total": 1},
    }


def cmd_delete(at, indices):
    numbers = []
    local_ids = []
    for token in indices:
        token = str(token)
        if token.isdigit():
            numbers.append(int(token))
        else:
            local_ids.append(token)
    deleted = []
    for index in numbers:
        _, final = at.command("AT+CMGD=%d" % index, timeout=10.0)
        if final != "OK":
            raise ModemError(
                "Could not delete message %d: %s (deleted: %s)"
                % (index, final, deleted or "none")
            )
        deleted.append(index)
    deleted_local = delete_inbox_entries(local_ids)
    return {"deleted": deleted, "deleted_local": deleted_local}


def cmd_send(at, to_raw, text):
    number = normalize_number(to_raw)
    pdus = build_submit_pdus(number, text)
    ensure_pdu_mode(at)
    sent = []
    for part, pdu in enumerate(pdus, 1):
        try:
            lines, final = at.send_cmgs(pdu, timeout=60.0)
        except ModemError as exc:
            raise ModemError(
                "SMS part %d/%d failed: %s" % (part, len(pdus), exc)
            )
        if final != "OK":
            detail = next(
                (line for line in lines if "ERROR" in line), final
            )
            raise ModemError(
                "SMS part %d/%d failed: %s" % (part, len(pdus), detail)
            )
        ref = None
        for line in lines:
            if line.startswith("+CMGS:"):
                try:
                    ref = int(line.split(":", 1)[1].strip())
                except ValueError:
                    ref = line.split(":", 1)[1].strip()
        sent.append({"part": part, "message_reference": ref})
    return {"to": number, "parts": len(pdus), "sent": sent}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def emit(payload, json_mode, human_writer=None):
    if json_mode:
        print(json.dumps(payload))
    elif payload.get("ok"):
        if human_writer is not None:
            human_writer(payload)
        else:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(payload.get("error") or "Failed", file=sys.stderr)


def human_list(payload):
    storage = payload.get("storage") or {}
    if storage.get("name"):
        print("Storage: %s %s/%s" % (
            storage.get("name"),
            storage.get("used", "?"),
            storage.get("total", "?"),
        ))
    messages = payload.get("messages") or []
    if not messages:
        print("No messages.")
        return
    for msg in messages:
        who = "To" if msg.get("direction") == "out" else "From"
        mark = "*" if msg.get("unread") else " "
        print("%s [%s] %s %s  %s (%s)" % (
            mark,
            ", ".join(str(i) for i in msg.get("indices", [])),
            who,
            msg.get("number") or "?",
            msg.get("date") or "",
            msg.get("status") or "",
        ))
        for line in (msg.get("text") or "").splitlines() or [""]:
            print("    " + line)
        print()


def human_read(payload):
    print("From/To: %s" % (payload.get("number") or "?"))
    print("Date:    %s" % (payload.get("date") or "—"))
    print("Status:  %s" % (payload.get("status") or "?"))
    print()
    print(payload.get("text") or "")


def human_send(payload):
    print("Sent SMS to %s (%d part%s)." % (
        payload.get("to"),
        payload.get("parts", 1),
        "" if payload.get("parts", 1) == 1 else "s",
    ))


def human_delete(payload):
    parts = [str(i) for i in payload.get("deleted", [])]
    parts.extend(
        str(i) for i in payload.get("deleted_local", [])
    )
    print("Deleted message(s): %s" % ", ".join(parts or ["none"]))


def build_parser():
    parser = argparse.ArgumentParser(description="XMM7360 SMS helper")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list all stored SMS")

    p = sub.add_parser("read", help="read one SMS")
    p.add_argument("index", type=int)

    p = sub.add_parser("delete", help="delete SMS by storage index or local id")
    p.add_argument("indices", type=str, nargs="+")

    p = sub.add_parser("send", help="send an SMS")
    p.add_argument("--to", required=True)
    p.add_argument("--text", required=True)

    return parser


def main(argv=None):
    raw_args = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in raw_args
    args_without_json = [arg for arg in raw_args if arg != "--json"]
    parser = build_parser()
    args = parser.parse_args(args_without_json)

    try:
        at = AT(find_port())
        try:
            if args.command == "list":
                payload = {"ok": True}
                payload.update(cmd_list(at))
                emit(payload, json_mode, human_list)
            elif args.command == "read":
                payload = {"ok": True}
                payload.update(cmd_read(at, args.index))
                emit(payload, json_mode, human_read)
            elif args.command == "delete":
                payload = {"ok": True}
                payload.update(cmd_delete(at, args.indices))
                emit(payload, json_mode, human_delete)
            elif args.command == "send":
                payload = {"ok": True}
                payload.update(cmd_send(at, args.to, args.text))
                emit(payload, json_mode, human_send)
            else:
                raise ModemError("Unknown command")
        finally:
            at.close()
        return 0
    except (ModemError, ValueError) as exc:
        payload = {"ok": False, "error": str(exc)}
        if json_mode:
            print(json.dumps(payload))
        else:
            print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        payload = {"ok": False, "error": "Unexpected error: %s" % exc}
        if json_mode:
            print(json.dumps(payload))
        else:
            print("Unexpected error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
