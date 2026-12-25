#!/usr/bin/python3
"""Listen on /dev/wwan0xmmrpc0 for incoming SMS indications and store them.

With the in-kernel iosm driver, new SMS-DELIVER PDUs arrive as unsolicited
UtaMsSmsIncomingIndCb (0x32) RPC messages instead of AT+CMTI/CMGL entries.
This daemon keeps the RPC port open, saves each PDU into the root-owned inbox
read by scripts/sms.py, and acknowledges it to the modem.
"""

import importlib.util
import os
import select
import signal
import struct
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
RPC_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, "..", "rpc"))
if RPC_DIR not in sys.path:
    sys.path.insert(0, RPC_DIR)

import rpc  # noqa: E402
import rpc_call_ids  # noqa: E402

DEVICE = os.environ.get("XMM_RPC_DEVICE", "/dev/wwan0xmmrpc0")
SMS_INCOMING_CMD = 0x32
SMS_ACK_CMD = rpc_call_ids.call_ids["UtaMsSmsIncomingSmsAck"]
POLL_SECONDS = 1.0
REOPEN_SECONDS = 2.0

_running = True


def _load_sms_helper():
    path = os.path.join(SCRIPT_DIR, "sms.py")
    spec = importlib.util.spec_from_file_location("xmm_sms_helper", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sms = _load_sms_helper()


def log(message):
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message), flush=True)


def _build_request(command, body):
    total_length = len(body) + 16
    return (
        struct.pack("<L", total_length)
        + rpc.asn_int4(total_length)
        + rpc.asn_int4(command)
        + b"\x11\x00\x01\x00"
        + body
    )


class SMSListener:
    def __init__(self, path):
        self.path = path
        self.fd = None
        self.identity = None
        self.buffer = bytearray()
        self.ack_pending = 0

    def open(self):
        st = os.stat(self.path)
        self.fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        self.identity = (st.st_dev, st.st_ino)
        self.buffer.clear()
        log("listening for incoming SMS on %s" % self.path)

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None

    def _device_changed(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return True
        return (st.st_dev, st.st_ino) != self.identity

    def _write_all(self, data):
        view = memoryview(data)
        deadline = time.monotonic() + 5.0
        while view:
            try:
                written = os.write(self.fd, view)
                view = view[written:]
                continue
            except BlockingIOError:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OSError("timed out writing to %s" % self.path)
            _, writable, _ = select.select([], [self.fd], [], remaining)
            if not writable:
                raise OSError("timed out writing to %s" % self.path)

    def send_ack(self):
        try:
            self._write_all(_build_request(SMS_ACK_CMD, rpc.asn_int4(0)))
            self.ack_pending += 1
        except OSError as exc:
            log("failed to acknowledge incoming SMS: %s" % exc)

    def handle_incoming(self, body):
        try:
            fields = rpc.unpack_unknown(body)
            if len(fields) < 4:
                raise ValueError("short indication")
            buf = fields[2]
            length = int(fields[3])
            if (
                not isinstance(buf, (bytes, bytearray))
                or length <= 0
                or length > len(buf)
            ):
                raise ValueError("invalid PDU length %r" % (length,))
            pdu_hex = bytes(buf[:length]).hex().upper()
            decoded = sms.decode_pdu(pdu_hex)
        except Exception as exc:
            log("could not parse incoming SMS indication: %s" % exc)
            return

        try:
            stored, local_id = sms.store_inbox_message(pdu_hex, decoded)
        except Exception as exc:
            log(
                "could not store incoming SMS from %s: %s"
                % (decoded.get("number") or "?", exc)
            )
            return

        if stored:
            log(
                "stored incoming SMS from %s at %s (%s, %d bytes)"
                % (
                    decoded.get("number") or "?",
                    decoded.get("date") or "?",
                    local_id,
                    len(pdu_hex) // 2,
                )
            )
        else:
            log(
                "ignored duplicate or deleted incoming SMS from %s (%s)"
                % (decoded.get("number") or "?", local_id)
            )
        # Always acknowledge, even for a duplicate, so the modem can release it.
        self.send_ack()

    def handle_frame(self, frame):
        try:
            msg = rpc.XMMRPC.handle_message(None, frame)
        except Exception as exc:
            log("ignoring malformed RPC frame: %s" % exc)
            return

        if msg["type"] == "unsolicited" and msg["code"] == SMS_INCOMING_CMD:
            self.handle_incoming(msg["body"])
        elif msg["type"] == "response" and self.ack_pending:
            self.ack_pending -= 1
            content = msg.get("content") or []
            status = content[0] if content else None
            log(
                "incoming SMS acknowledgement response: %s"
                % ("0x%x" % status if isinstance(status, int) else status)
            )

    def pump(self):
        ready, _, _ = select.select([self.fd], [], [], POLL_SECONDS)
        if not ready:
            if self._device_changed():
                raise OSError("RPC device was removed")
            return
        try:
            chunk = os.read(self.fd, 131072)
        except BlockingIOError:
            return
        if not chunk:
            raise OSError("RPC device returned EOF")
        self.buffer.extend(chunk)
        while len(self.buffer) >= 4:
            length = struct.unpack("<L", self.buffer[:4])[0]
            if length <= 0 or length > 1024 * 1024:
                raise OSError("invalid RPC frame length %d" % length)
            if len(self.buffer) < 4 + length:
                break
            frame = bytes(self.buffer[:4 + length])
            del self.buffer[:4 + length]
            self.handle_frame(frame)

    def serve(self):
        self.open()
        try:
            while _running:
                try:
                    self.pump()
                except OSError as exc:
                    log("RPC listener interrupted: %s" % exc)
                    return
        finally:
            self.close()


def _stop(_signum, _frame):
    global _running
    _running = False


def main():
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    listener = SMSListener(DEVICE)
    while _running:
        if not os.path.exists(DEVICE):
            time.sleep(POLL_SECONDS)
            continue
        try:
            listener.serve()
        except OSError as exc:
            log("cannot open %s: %s" % (DEVICE, exc))
        time.sleep(REOPEN_SECONDS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
