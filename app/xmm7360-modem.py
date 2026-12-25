#!/usr/bin/env python3
"""Desktop control panel for the Intel XMM7360 modem on wwan0."""

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

APP_ID = "io.github.xmm7360modem.Modem"
APP_NAME = "XMM7360 Modem"
WWAN_IFACE = "wwan0"
SERVICE = "xmm7360-wwan.service"
TIMER = "xmm7360-wwan.timer"
SMS_PAGE_INDEX = 1
SMS_POLL_SECONDS = 10
SMS_HISTORY_LIMIT = 200

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_DIR = "/usr/local/lib/xmm7360-pci"
INSTALLED_SCRIPTS = os.path.join(INSTALL_DIR, "scripts")
if os.path.isdir(INSTALLED_SCRIPTS):
    SCRIPT_DIR = INSTALLED_SCRIPTS
else:
    SCRIPT_DIR = os.path.join(REPO, "scripts")

CONNECT_SCRIPT = os.path.join(SCRIPT_DIR, "wwan-connect.sh")
DISCONNECT_SCRIPT = os.path.join(SCRIPT_DIR, "wwan-disconnect.sh")
USSD_SCRIPT = os.path.join(SCRIPT_DIR, "ussd.sh")
DIAG_SCRIPT = os.path.join(SCRIPT_DIR, "diag-at.sh")
SMS_SCRIPT = os.path.join(SCRIPT_DIR, "sms.py")

CSS = b"""
.card {
    background-color: alpha(@theme_base_color, 0.96);
    border: 1px solid @borders;
    border-radius: 12px;
    padding: 16px;
}
.status-title {
    font-size: 21px;
    font-weight: 700;
}
.status-connected { color: #2ec27e; }
.status-disconnected { color: #9a9996; }
.status-busy { color: #e5a50a; }
.dim-label { color: alpha(@theme_fg_color, 0.65); }
textview.logview {
    font-family: monospace;
    font-size: 10pt;
}
textview.detailview, textview.ussdview {
    font-size: 10.5pt;
}
.notice { font-size: 9.5pt; }
.notice-ok { color: #26a269; }
.notice-error { color: #e01b24; }
.notice-info { color: #3584e4; }
.section-title { font-weight: 700; font-size: 12pt; }
"""


def read_apn():
    for base in (INSTALL_DIR, REPO):
        path = os.path.join(base, "xmm7360.ini")
        try:
            with open(path, "r") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("apn="):
                        return line.split("=", 1)[1].strip() or "internet"
        except OSError:
            pass
    return "internet"


def run_capture(args, timeout=2.0):
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def read_wwan_status():
    status = {
        "exists": os.path.exists("/sys/class/net/%s" % WWAN_IFACE),
        "up": False,
        "ip": None,
        "mtu": None,
        "route": None,
        "metric": None,
    }
    if not status["exists"]:
        return status

    res = run_capture(["ip", "-j", "-4", "addr", "show", "dev", WWAN_IFACE])
    if res is not None and res.returncode == 0:
        try:
            devices = json.loads(res.stdout) or []
            if devices:
                dev = devices[0]
                flags = dev.get("flags", [])
                status["up"] = "UP" in flags
                status["mtu"] = dev.get("mtu")
                for addr in dev.get("addr_info", []):
                    if addr.get("family") == "inet" and addr.get("local"):
                        status["ip"] = addr["local"]
                        break
        except (ValueError, KeyError, TypeError):
            pass

    res = run_capture(
        ["ip", "-4", "route", "show", "default", "dev", WWAN_IFACE]
    )
    if res is not None and res.returncode == 0 and res.stdout.strip():
        route = res.stdout.strip().splitlines()[0]
        status["route"] = route
        match = re.search(r"\bmetric\s+(\d+)", route)
        if match:
            status["metric"] = match.group(1)
    return status


def read_timer_status():
    if not os.path.exists("/etc/systemd/system/" + TIMER):
        return "not installed"
    res = run_capture(["systemctl", "is-enabled", TIMER], timeout=1.5)
    enabled_text = res.stdout.strip() if res is not None else ""
    if enabled_text in ("enabled", "enabled-runtime"):
        return "enabled"
    return enabled_text or "disabled"


def result_json(result):
    """Return parsed JSON from a captured helper result, or None."""
    if not result:
        return None
    stdout = (result.get("stdout") or "").strip()
    if not stdout:
        return None
    try:
        return json.loads(stdout)
    except ValueError:
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
    return None


# ---------------------------------------------------------------------------
# Local sent-SMS history (the modem does not store messages sent with CMGS)
# ---------------------------------------------------------------------------

def sms_history_path():
    return os.path.join(GLib.get_user_data_dir(), "xmm7360-modem", "sent.json")


def load_sent_sms():
    path = sms_history_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    entries = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        local_id = item.get("local_id")
        number = item.get("number")
        text = item.get("text")
        if not (
            isinstance(local_id, str)
            and local_id
            and isinstance(number, str)
            and number.strip()
            and isinstance(text, str)
            and text != ""
        ):
            continue
        date = item.get("date")
        if not isinstance(date, str):
            date = ""
        parts_raw = item.get("parts")
        try:
            total = int(parts_raw.get("total", 1)) if isinstance(parts_raw, dict) else 1
        except (TypeError, ValueError):
            total = 1
        total = max(1, total)
        entries.append({
            "local_id": local_id,
            "local": True,
            "direction": "out",
            "number": number.strip(),
            "date": date,
            "status": "sent",
            "status_code": 3,
            "text": text,
            "unread": False,
            "parts": {"received": total, "total": total},
            "indices": [],
        })
    return entries[-SMS_HISTORY_LIMIT:]


def save_sent_sms(entries):
    path = sms_history_path()
    directory = os.path.dirname(path)
    tmp_path = path + ".tmp"
    serializable = [
        {
            "local_id": entry.get("local_id"),
            "number": entry.get("number"),
            "date": entry.get("date"),
            "text": entry.get("text"),
            "parts": {
                "total": (entry.get("parts") or {}).get("total", 1),
            },
        }
        for entry in entries[-SMS_HISTORY_LIMIT:]
    ]
    try:
        os.makedirs(directory, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(serializable, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        return True
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False


def sms_identity(msg):
    if not msg:
        return None
    if msg.get("local_id"):
        return ("local", msg["local_id"])
    indices = msg.get("indices")
    if not indices and msg.get("index") is not None:
        indices = [msg.get("index")]
    if indices:
        return ("store", tuple(indices))
    return None


def sms_sort_key(msg):
    return (
        msg.get("date") or "",
        msg.get("local_id") is not None,
        msg.get("index") if isinstance(msg.get("index"), int) else -1,
    )


def describe_new_messages(messages):
    if not messages:
        return ""
    if len(messages) == 1:
        return "New message from %s." % (messages[0].get("number") or "unknown")
    return "%d new messages received." % len(messages)


class ModemWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(920, 740)
        self.set_size_request(780, 620)
        self.apn = read_apn()
        self.busy = False
        self.busy_text = ""
        self.busy_timeout = 0
        self.polling = False
        self.dialog_open = False

        # SMS state
        self.sms_loaded = False
        self.sms_modem_messages = []
        self.sms_sent_messages = load_sent_sms()
        self.sms_messages = []
        self.sms_storage = {}
        self.selected_sms = None
        self.sms_poll_error = ""

        # USSD state
        self.ussd_reply_required = False

        self.action_buttons = []
        self._build_ui()
        self._load_css()
        if self.sms_sent_messages:
            self.sms_messages = sorted(
                self.sms_sent_messages, key=sms_sort_key, reverse=True
            )
            self._sms_populate()
        self.refresh_status()
        self._update_conditional_buttons()
        GLib.timeout_add_seconds(3, self._timer_tick)
        GLib.timeout_add_seconds(SMS_POLL_SECONDS, self._sms_poll_tick)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        header = Gtk.HeaderBar()
        header.set_show_close_button(True)
        header.props.title = APP_NAME
        header.props.subtitle = "Intel XMM7360 • APN %s" % self.apn
        self.set_titlebar(header)

        self.spinner = Gtk.Spinner()
        self.spinner.set_tooltip_text("Operation in progress")
        header.pack_end(self.spinner)

        refresh_btn = Gtk.Button.new_from_icon_name(
            "view-refresh-symbolic", Gtk.IconSize.BUTTON
        )
        refresh_btn.set_tooltip_text("Refresh status")
        refresh_btn.connect("clicked", lambda *_: self.refresh_status())
        header.pack_end(refresh_btn)

        self.notebook = Gtk.Notebook()
        self.notebook.set_scrollable(False)
        self.add(self.notebook)

        self.notebook.append_page(self._build_connection_tab(), Gtk.Label(label="Connection"))
        self.notebook.append_page(self._build_sms_tab(), Gtk.Label(label="SMS"))
        self.notebook.append_page(self._build_ussd_tab(), Gtk.Label(label="USSD"))
        self.notebook.connect("switch-page", self.on_notebook_switch_page)

    def _build_connection_tab(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        outer.set_border_width(18)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card.get_style_context().add_class("card")
        outer.pack_start(card, False, False, 0)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        card.pack_start(top, False, False, 0)

        self.status_icon = Gtk.Image.new_from_icon_name(
            "network-offline-symbolic", Gtk.IconSize.DIALOG
        )
        top.pack_start(self.status_icon, False, False, 0)

        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        top.pack_start(title_box, True, True, 0)

        self.status_title = Gtk.Label(label="Disconnected", xalign=0)
        self.status_title.get_style_context().add_class("status-title")
        self.status_title.get_style_context().add_class("status-disconnected")
        title_box.pack_start(self.status_title, False, False, 0)

        self.status_sub = Gtk.Label(label="", xalign=0)
        self.status_sub.get_style_context().add_class("dim-label")
        self.status_sub.set_line_wrap(True)
        title_box.pack_start(self.status_sub, False, False, 0)

        details = Gtk.Grid(column_spacing=18, row_spacing=6)
        card.pack_start(details, False, False, 4)

        self.detail_labels = {}
        rows = [
            ("interface", "Interface"),
            ("ip", "IP address"),
            ("route", "Default route"),
            ("autostart", "Auto-start service"),
        ]
        for row, (key, label) in enumerate(rows):
            lbl = Gtk.Label(label=label, xalign=0)
            lbl.get_style_context().add_class("dim-label")
            val = Gtk.Label(label="—", xalign=0)
            val.set_selectable(True)
            details.attach(lbl, 0, row, 1, 1)
            details.attach(val, 1, row, 1, 1)
            self.detail_labels[key] = val

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(actions, False, False, 0)

        self.connect_btn = self._make_button(
            "Connect", "network-wireless-symbolic", self.on_connect, True
        )
        self.disconnect_btn = self._make_button(
            "Disconnect", "network-offline-symbolic", self.on_disconnect
        )
        self.balance_btn = self._make_button(
            "Check Balance", "dialog-information-symbolic", self.on_balance
        )
        self.diag_btn = self._make_button(
            "AT Diagnostics", "utilities-terminal-symbolic", self.on_diag
        )
        self.action_buttons.extend([
            self.connect_btn,
            self.disconnect_btn,
            self.balance_btn,
            self.diag_btn,
        ])
        for btn in (self.connect_btn, self.disconnect_btn, self.balance_btn, self.diag_btn):
            actions.pack_start(btn, False, False, 0)

        log_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(log_header, False, False, 0)

        log_title = Gtk.Label(label="Output", xalign=0)
        log_title.get_style_context().add_class("section-title")
        log_header.pack_start(log_title, False, False, 0)

        clear_btn = Gtk.Button(label="Clear")
        clear_btn.connect("clicked", self.on_clear_log)
        log_header.pack_end(clear_btn, False, False, 0)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_shadow_type(Gtk.ShadowType.IN)
        scroller.set_vexpand(True)
        scroller.set_hexpand(True)

        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_cursor_visible(False)
        self.log_view.set_monospace(True)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_view.get_style_context().add_class("logview")
        self.log_buffer = self.log_view.get_buffer()
        scroller.add(self.log_view)
        outer.pack_start(scroller, True, True, 0)

        return outer

    def _build_sms_tab(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        outer.set_border_width(16)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(toolbar, False, False, 0)

        self.sms_refresh_btn = self._make_button(
            "Refresh", "view-refresh-symbolic", self.on_sms_refresh
        )
        toolbar.pack_start(self.sms_refresh_btn, False, False, 0)

        self.sms_status_label = Gtk.Label(label="No messages loaded", xalign=0)
        self.sms_status_label.get_style_context().add_class("dim-label")
        self.sms_status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.sms_status_label.set_hexpand(True)
        toolbar.pack_start(self.sms_status_label, True, True, 6)

        self.sms_delete_btn = self._make_button(
            "Delete", "user-trash-symbolic", self.on_sms_delete
        )
        toolbar.pack_end(self.sms_delete_btn, False, False, 0)

        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        paned.set_wide_handle(True)
        outer.pack_start(paned, True, True, 0)

        # Message list
        list_scroller = Gtk.ScrolledWindow()
        list_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        list_scroller.set_shadow_type(Gtk.ShadowType.IN)

        self.sms_store = Gtk.ListStore(str, str, str, int)
        self.sms_tree = Gtk.TreeView(model=self.sms_store)
        self.sms_tree.set_headers_visible(True)
        self.sms_tree.set_enable_search(False)

        who_renderer = Gtk.CellRendererText()
        who_renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
        who_renderer.set_property("width-chars", 20)
        who_col = Gtk.TreeViewColumn("From / To", who_renderer, markup=0)
        who_col.set_resizable(True)
        who_col.set_min_width(150)
        self.sms_tree.append_column(who_col)

        meta_renderer = Gtk.CellRendererText()
        meta_renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
        meta_renderer.set_property("width-chars", 22)
        meta_col = Gtk.TreeViewColumn("Status / Date", meta_renderer, text=1)
        meta_col.set_resizable(True)
        meta_col.set_min_width(160)
        self.sms_tree.append_column(meta_col)

        preview_renderer = Gtk.CellRendererText()
        preview_renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
        preview_col = Gtk.TreeViewColumn("Message", preview_renderer, text=2)
        preview_col.set_expand(True)
        preview_col.set_resizable(True)
        self.sms_tree.append_column(preview_col)

        self.sms_tree.get_selection().set_mode(Gtk.SelectionMode.SINGLE)
        self.sms_tree.get_selection().connect("changed", self.on_sms_selection_changed)
        list_scroller.add(self.sms_tree)
        paned.pack1(list_scroller, True, True)

        # Message detail
        detail_scroller = Gtk.ScrolledWindow()
        detail_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        detail_scroller.set_shadow_type(Gtk.ShadowType.IN)

        self.sms_detail_view = Gtk.TextView()
        self.sms_detail_view.set_editable(False)
        self.sms_detail_view.set_cursor_visible(False)
        self.sms_detail_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.sms_detail_view.set_left_margin(10)
        self.sms_detail_view.set_right_margin(10)
        self.sms_detail_view.set_top_margin(8)
        self.sms_detail_view.set_bottom_margin(8)
        self.sms_detail_view.get_style_context().add_class("detailview")
        self.sms_detail_buffer = self.sms_detail_view.get_buffer()
        self.sms_detail_buffer.set_text("Select a message to view it here.")
        detail_scroller.add(self.sms_detail_view)
        paned.pack2(detail_scroller, True, True)
        paned.set_position(260)

        # Compose
        compose_frame = Gtk.Frame(label="Send SMS")
        outer.pack_start(compose_frame, False, False, 0)
        compose = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        compose.set_border_width(10)
        compose_frame.add(compose)

        to_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        compose.pack_start(to_row, False, False, 0)

        to_label = Gtk.Label(label="To", xalign=0)
        to_row.pack_start(to_label, False, False, 0)

        self.sms_to_entry = Gtk.Entry()
        self.sms_to_entry.set_placeholder_text("Phone number, e.g. +233241234567")
        self.sms_to_entry.set_hexpand(True)
        to_row.pack_start(self.sms_to_entry, True, True, 0)

        self.sms_send_btn = self._make_button(
            "Send", "mail-send-symbolic", self.on_sms_send, True
        )
        to_row.pack_end(self.sms_send_btn, False, False, 0)

        msg_scroller = Gtk.ScrolledWindow()
        msg_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        msg_scroller.set_shadow_type(Gtk.ShadowType.IN)
        msg_scroller.set_size_request(-1, 78)

        self.sms_text_view = Gtk.TextView()
        self.sms_text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.sms_text_view.set_left_margin(8)
        self.sms_text_view.set_right_margin(8)
        self.sms_text_view.set_top_margin(6)
        self.sms_text_view.set_bottom_margin(6)
        self.sms_text_view.get_style_context().add_class("detailview")
        self.sms_text_buffer = self.sms_text_view.get_buffer()
        self.sms_text_buffer.connect("changed", self.on_sms_text_changed)
        msg_scroller.add(self.sms_text_view)
        compose.pack_start(msg_scroller, False, False, 0)

        info_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        compose.pack_start(info_row, False, False, 0)

        self.sms_count_label = Gtk.Label(label="0 characters", xalign=0)
        self.sms_count_label.get_style_context().add_class("dim-label")
        info_row.pack_start(self.sms_count_label, False, False, 0)

        self.sms_notice = Gtk.Label(label="", xalign=1)
        self.sms_notice.set_line_wrap(True)
        self.sms_notice.set_justify(Gtk.Justification.RIGHT)
        self.sms_notice.set_hexpand(True)
        self.sms_notice.get_style_context().add_class("notice")
        info_row.pack_end(self.sms_notice, True, True, 0)

        return outer

    def _build_ussd_tab(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        outer.set_border_width(16)

        code_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(code_row, False, False, 0)

        code_label = Gtk.Label(label="USSD code", xalign=0)
        code_row.pack_start(code_label, False, False, 0)

        self.ussd_code_entry = Gtk.Entry()
        self.ussd_code_entry.set_placeholder_text("e.g. *124#")
        self.ussd_code_entry.set_text("*124#")
        self.ussd_code_entry.set_hexpand(True)
        self.ussd_code_entry.connect("activate", self.on_ussd_send)
        code_row.pack_start(self.ussd_code_entry, True, True, 0)

        self.ussd_send_btn = self._make_button(
            "Send", "document-send-symbolic", self.on_ussd_send, True
        )
        code_row.pack_start(self.ussd_send_btn, False, False, 0)

        self.ussd_balance_btn = self._make_button(
            "Balance (*124#)", "dialog-information-symbolic", self.on_ussd_balance
        )
        code_row.pack_start(self.ussd_balance_btn, False, False, 0)

        self.ussd_status = Gtk.Label(
            label="Enter a USSD code and press Send.", xalign=0
        )
        self.ussd_status.set_line_wrap(True)
        self.ussd_status.get_style_context().add_class("dim-label")
        outer.pack_start(self.ussd_status, False, False, 0)

        out_scroller = Gtk.ScrolledWindow()
        out_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        out_scroller.set_shadow_type(Gtk.ShadowType.IN)
        out_scroller.set_vexpand(True)

        self.ussd_output_view = Gtk.TextView()
        self.ussd_output_view.set_editable(False)
        self.ussd_output_view.set_cursor_visible(False)
        self.ussd_output_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.ussd_output_view.set_left_margin(12)
        self.ussd_output_view.set_right_margin(12)
        self.ussd_output_view.set_top_margin(10)
        self.ussd_output_view.set_bottom_margin(10)
        self.ussd_output_view.get_style_context().add_class("ussdview")
        self.ussd_output_buffer = self.ussd_output_view.get_buffer()
        out_scroller.add(self.ussd_output_view)
        outer.pack_start(out_scroller, True, True, 0)

        reply_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(reply_row, False, False, 0)

        reply_label = Gtk.Label(label="Reply", xalign=0)
        reply_row.pack_start(reply_label, False, False, 0)

        self.ussd_reply_entry = Gtk.Entry()
        self.ussd_reply_entry.set_placeholder_text(
            "Type a reply when the USSD menu asks for input"
        )
        self.ussd_reply_entry.set_hexpand(True)
        self.ussd_reply_entry.connect("activate", self.on_ussd_reply)
        reply_row.pack_start(self.ussd_reply_entry, True, True, 0)

        self.ussd_reply_btn = self._make_button(
            "Send Reply", "mail-send-symbolic", self.on_ussd_reply
        )
        reply_row.pack_start(self.ussd_reply_btn, False, False, 0)

        bottom_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.pack_start(bottom_row, False, False, 0)

        hint = Gtk.Label(
            label="USSD sessions stay active until completed or cancelled.",
            xalign=0,
        )
        hint.get_style_context().add_class("dim-label")
        hint.set_line_wrap(True)
        bottom_row.pack_start(hint, True, True, 0)

        self.ussd_cancel_btn = self._make_button(
            "Cancel Session", "process-stop-symbolic", self.on_ussd_cancel
        )
        bottom_row.pack_end(self.ussd_cancel_btn, False, False, 0)

        self.action_buttons.extend([
            self.sms_refresh_btn,
            self.sms_delete_btn,
            self.sms_send_btn,
            self.ussd_send_btn,
            self.ussd_balance_btn,
            self.ussd_reply_btn,
            self.ussd_cancel_btn,
        ])
        return outer

    @staticmethod
    def _make_button(label, icon_name, callback, suggested=False):
        btn = Gtk.Button(label=label)
        btn.set_image(
            Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.BUTTON)
        )
        btn.set_always_show_image(True)
        if suggested:
            btn.get_style_context().add_class("suggested-action")
        btn.connect("clicked", callback)
        return btn

    def _load_css(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

    # ------------------------------------------------------------------
    # Status and busy state
    # ------------------------------------------------------------------

    def _timer_tick(self):
        self.refresh_status()
        return True

    def on_notebook_switch_page(self, _notebook, _page, page_num):
        if page_num == SMS_PAGE_INDEX:
            if not self.sms_loaded:
                self._start_sms_refresh(clear_notice=True)
            else:
                self._poll_sms()

    def _sms_poll_tick(self):
        if self.notebook.get_current_page() == SMS_PAGE_INDEX:
            self._poll_sms()
        return True

    def _is_busy(self):
        return self.busy or self.polling

    def _set_status(self, title, subtitle, kind, icon_name):
        ctx = self.status_title.get_style_context()
        for cls in ("status-connected", "status-disconnected", "status-busy"):
            ctx.remove_class(cls)
        ctx.add_class("status-" + kind)
        if self.status_title.get_text() != title:
            self.status_title.set_text(title)
        if self.status_sub.get_text() != subtitle:
            self.status_sub.set_text(subtitle)
        self.status_icon.set_from_icon_name(icon_name, Gtk.IconSize.DIALOG)

    def refresh_status(self):
        st = read_wwan_status()

        if not st["exists"]:
            iface_text = "wwan0 not present"
        elif st["up"]:
            iface_text = "wwan0 up"
            if st["mtu"]:
                iface_text += " • MTU %s" % st["mtu"]
        else:
            iface_text = "wwan0 down"
        self.detail_labels["interface"].set_text(iface_text)
        self.detail_labels["ip"].set_text(st["ip"] or "—")

        if st["route"]:
            route_text = "via wwan0"
            if st["metric"]:
                route_text += " (metric %s)" % st["metric"]
        else:
            route_text = "—"
        self.detail_labels["route"].set_text(route_text)
        self.detail_labels["autostart"].set_text(read_timer_status())

        connected = bool(st["ip"] and st["route"])
        self.connect_btn.set_label("Reconnect" if connected else "Connect")

        if self.busy:
            self._set_status(
                self.busy_text,
                "Please wait — this can take a minute or two…",
                "busy",
                "content-loading-symbolic",
            )
        elif connected:
            self._set_status(
                "Connected",
                "%s on %s • APN %s" % (st["ip"], WWAN_IFACE, self.apn),
                "connected",
                "network-wireless-symbolic",
            )
        elif st["exists"] and st["up"]:
            self._set_status(
                "Interface up, no IP",
                "The PDP context is not active — click Connect.",
                "busy",
                "network-wireless-symbolic",
            )
        else:
            self._set_status(
                "Disconnected",
                "Click Connect to start the modem session.",
                "disconnected",
                "network-offline-symbolic",
            )
        return False

    def _set_busy(self, busy, text="", timeout=0):
        self.busy = busy
        self.busy_text = text if busy else ""
        self.busy_timeout = timeout if busy else 0
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()
        for btn in self.action_buttons:
            btn.set_sensitive(not busy)
        if busy:
            self.ussd_reply_entry.set_sensitive(False)
        self._update_conditional_buttons()
        self.refresh_status()

    def _update_conditional_buttons(self):
        if self.busy:
            return
        self.sms_delete_btn.set_sensitive(self.selected_sms is not None)
        self.ussd_reply_entry.set_sensitive(self.ussd_reply_required)
        self.ussd_reply_btn.set_sensitive(self.ussd_reply_required)

    def _set_notice(self, label, text, kind="info"):
        ctx = label.get_style_context()
        for cls in ("notice-ok", "notice-error", "notice-info"):
            ctx.remove_class(cls)
        if text:
            ctx.add_class("notice-" + kind)
        label.set_text(text or "")

    def _set_ussd_status(self, text, kind="info"):
        ctx = self.ussd_status.get_style_context()
        for cls in ("notice-ok", "notice-error", "notice-info", "dim-label"):
            ctx.remove_class(cls)
        if text:
            ctx.add_class("notice-" + kind)
        self.ussd_status.set_text(text)

    # ------------------------------------------------------------------
    # Background command runner
    # ------------------------------------------------------------------

    def _run_script(self, script, args, busy_text, on_result=None,
                    json_mode=False, timeout=120, quiet=False, use_busy=True):
        if self.busy or (self.polling and use_busy):
            return
        argv = ["pkexec", script] + list(args)
        if not os.path.exists(script):
            msg = (
                "Helper script not found: %s. Run "
                "scripts/install-system.sh as root to install the helpers."
                % script
            )
            if not quiet:
                self.append_log("[error] " + msg)
            result = {
                "argv": argv,
                "rc": 127,
                "stdout": "",
                "stderr": msg,
                "timeout": False,
            }
            if on_result is not None:
                on_result(result)
            return

        if use_busy:
            self._set_busy(True, busy_text, timeout)
        if not quiet:
            self.append_log("$ " + shlex.join(argv))
        threading.Thread(
            target=self._worker,
            args=(argv, json_mode, timeout, on_result, quiet, use_busy),
            daemon=True,
        ).start()

    def _worker(self, argv, json_mode, timeout, on_result, quiet, use_busy):
        result = {
            "argv": argv,
            "rc": None,
            "stdout": "",
            "stderr": "",
            "timeout": False,
        }
        try:
            if json_mode:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            else:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
        except Exception as exc:
            result["rc"] = 127
            result["stderr"] = str(exc)
            GLib.idle_add(
                self._worker_done, result, json_mode, on_result, quiet, use_busy
            )
            return

        timed_out = {"flag": False}

        def kill_proc():
            if proc.poll() is not None:
                return
            timed_out["flag"] = True
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(timeout, kill_proc)
        timer.daemon = True
        timer.start()
        try:
            if json_mode:
                try:
                    out, err = proc.communicate()
                except Exception as exc:
                    out, err = "", str(exc)
                result["stdout"] = out or ""
                result["stderr"] = err or ""
                result["rc"] = proc.returncode
            else:
                if proc.stdout is not None:
                    for line in proc.stdout:
                        if not quiet:
                            GLib.idle_add(self.append_log, line.rstrip("\n"))
                result["rc"] = proc.wait()
        finally:
            timer.cancel()
        result["timeout"] = timed_out["flag"]
        GLib.idle_add(
            self._worker_done, result, json_mode, on_result, quiet, use_busy
        )

    def _worker_done(self, result, json_mode, on_result, quiet, use_busy):
        if not quiet:
            if result.get("timeout"):
                self.append_log("[timed out after %ss]" % self.busy_timeout)
            self.append_log("[exit %s]" % result.get("rc"))
            if json_mode:
                stderr = (result.get("stderr") or "").strip()
                if stderr:
                    for line in stderr.splitlines():
                        if line.strip():
                            self.append_log("[stderr] " + line.strip())
        if use_busy:
            self._set_busy(False)
        if on_result is not None:
            on_result(result)
        return False

    def _describe_result_error(self, result):
        if not result:
            return "No response from helper."
        if result.get("timeout"):
            return "Operation timed out."
        parsed = result_json(result)
        if parsed and parsed.get("error"):
            return parsed["error"]
        err = (result.get("stderr") or result.get("stdout") or "").strip()
        if err:
            if (
                "another user" in err
                or "Not authorized" in err
                or "not authorized" in err
            ):
                return (
                    "Authorization failed. Run scripts/install-system.sh as root "
                    "to enable passwordless helpers, then try again."
                )
            lines = [line.strip() for line in err.splitlines() if line.strip()]
            if lines:
                return lines[-1][:600]
        return "Helper failed (exit %s)." % result.get("rc")

    def append_log(self, text):
        if not text:
            return False
        if not text.endswith("\n"):
            text += "\n"
        self.log_buffer.insert(self.log_buffer.get_end_iter(), text)

        # Keep the log view bounded.
        if self.log_buffer.get_char_count() > 250000:
            start = self.log_buffer.get_start_iter()
            cut = self.log_buffer.get_iter_at_offset(50000)
            self.log_buffer.delete(start, cut)

        self.log_view.scroll_to_iter(
            self.log_buffer.get_end_iter(), 0.0, False, 0.0, 0.0
        )
        return False

    # ------------------------------------------------------------------
    # Connection actions
    # ------------------------------------------------------------------

    def on_connect(self, *_):
        if self._is_busy():
            return
        self._run_script(
            CONNECT_SCRIPT, [], "Connecting modem…", timeout=300
        )

    def on_disconnect(self, *_):
        if self._is_busy():
            return
        self._run_script(
            DISCONNECT_SCRIPT, [], "Disconnecting modem…", timeout=60
        )

    def on_balance(self, *_):
        if self._is_busy():
            return
        self._run_script(
            USSD_SCRIPT, ["*124#"], "Checking balance…", timeout=40
        )

    def on_diag(self, *_):
        if self._is_busy():
            return
        self._run_script(
            DIAG_SCRIPT, [], "Running AT diagnostics…", timeout=40
        )

    def on_clear_log(self, *_):
        self.log_buffer.set_text("")

    # ------------------------------------------------------------------
    # SMS actions
    # ------------------------------------------------------------------

    def on_sms_refresh(self, *_):
        if self._is_busy():
            return
        self._start_sms_refresh(clear_notice=True)

    def _start_sms_refresh(self, clear_notice=True):
        if self._is_busy():
            return
        if clear_notice:
            self._set_notice(self.sms_notice, "", "info")
        self._run_script(
            SMS_SCRIPT,
            ["--json", "list"],
            "Loading SMS…",
            on_result=lambda result: self._sms_refresh_done(result, clear_notice),
            json_mode=True,
            timeout=35,
        )

    def _poll_sms(self):
        if self.busy or self.polling or self.dialog_open:
            return
        if self.notebook.get_current_page() != SMS_PAGE_INDEX:
            return
        self.polling = True
        self._run_script(
            SMS_SCRIPT,
            ["--json", "list"],
            "",
            on_result=self._sms_poll_done,
            json_mode=True,
            timeout=20,
            quiet=True,
            use_busy=False,
        )

    def _sms_poll_done(self, result):
        self.polling = False
        data = result_json(result)
        if not data or not data.get("ok"):
            error = (
                (data or {}).get("error")
                or self._describe_result_error(result)
            )
            if error != self.sms_poll_error:
                self.sms_poll_error = error
                self._set_notice(
                    self.sms_notice, "Auto-refresh failed: %s" % error, "error"
                )
            return
        if self.sms_poll_error:
            self.sms_poll_error = ""
            self._set_notice(self.sms_notice, "", "info")
        new_messages = self._sms_apply(
            data.get("messages") or [],
            data.get("storage") or {},
            preserve=True,
        )
        if new_messages:
            self._set_notice(
                self.sms_notice, describe_new_messages(new_messages), "ok"
            )

    def _sms_apply(self, modem_messages, storage, preserve=True):
        old_ids = (
            {sms_identity(m) for m in self.sms_modem_messages}
            if self.sms_loaded
            else None
        )
        new_messages = []
        if old_ids is not None:
            new_messages = [
                m for m in modem_messages
                if sms_identity(m) not in old_ids
            ]
        self.sms_modem_messages = list(modem_messages)
        self.sms_storage = storage or {}
        self.sms_loaded = True
        self.sms_messages = sorted(
            self.sms_sent_messages + self.sms_modem_messages,
            key=sms_sort_key,
            reverse=True,
        )
        select_key = (
            sms_identity(self.selected_sms) if preserve and self.selected_sms else None
        )
        self._sms_populate(select_key)
        return new_messages

    def _sms_refresh_done(self, result, clear_notice):
        data = result_json(result)
        if data is None:
            self._set_notice(
                self.sms_notice, self._describe_result_error(result), "error"
            )
            return
        if not data.get("ok"):
            self._set_notice(
                self.sms_notice,
                data.get("error") or "Could not load messages.",
                "error",
            )
            return
        new_messages = self._sms_apply(
            data.get("messages") or [],
            data.get("storage") or {},
            preserve=True,
        )
        if clear_notice:
            self._set_notice(self.sms_notice, "", "info")
            if new_messages:
                self._set_notice(
                    self.sms_notice, describe_new_messages(new_messages), "ok"
                )

    def _sms_populate(self, select_key=None):
        selection = self.sms_tree.get_selection()
        selection.unselect_all()
        self.sms_store.clear()
        for i, msg in enumerate(self.sms_messages):
            number = msg.get("number") or "?"
            who = ("To: " if msg.get("direction") == "out" else "") + number
            escaped = GLib.markup_escape_text(who)
            if msg.get("unread"):
                who_markup = "<b>● %s</b>" % escaped
            else:
                who_markup = escaped

            meta_parts = []
            status = msg.get("status")
            if status:
                meta_parts.append(status)
            if msg.get("date"):
                meta_parts.append(msg["date"])
            parts = msg.get("parts") or {}
            if parts.get("total", 1) > 1:
                meta_parts.append(
                    "%s/%s parts"
                    % (parts.get("received", 1), parts.get("total", 1))
                )
            meta = " • ".join(meta_parts)

            text = (msg.get("text") or "").replace("\r", " ").replace("\n", " ")
            preview = text[:160] + ("…" if len(text) > 160 else "")
            self.sms_store.append([who_markup, meta, preview, i])

        total = len(self.sms_messages)
        unread = sum(1 for m in self.sms_messages if m.get("unread"))
        status_parts = [
            "%d message%s" % (total, "" if total == 1 else "s"),
            "%d unread" % unread,
        ]
        storage_name = self.sms_storage.get("name")
        if storage_name:
            used = self.sms_storage.get("used")
            cap = self.sms_storage.get("total")
            if used is not None and cap is not None:
                status_parts.append("Storage %s %s/%s" % (storage_name, used, cap))
            else:
                status_parts.append("Storage %s" % storage_name)
        self.sms_status_label.set_text(" • ".join(status_parts))

        self.selected_sms = None
        if total == 0:
            self.sms_detail_buffer.set_text("No messages.")
        else:
            self.sms_detail_buffer.set_text("Select a message to view it here.")

        if select_key is not None:
            for row in self.sms_store:
                msg = self.sms_messages[row[3]]
                if sms_identity(msg) == select_key:
                    selection.select_path(row.path)
                    break
        self._update_conditional_buttons()

    def on_sms_selection_changed(self, selection, *_):
        model, tree_iter = selection.get_selected()
        if tree_iter is None:
            self.selected_sms = None
            if not self.sms_messages:
                self.sms_detail_buffer.set_text("No messages.")
            else:
                self.sms_detail_buffer.set_text("Select a message to view it here.")
            self._update_conditional_buttons()
            return
        list_index = model.get_value(tree_iter, 3)
        if list_index < 0 or list_index >= len(self.sms_messages):
            self.selected_sms = None
            self._update_conditional_buttons()
            return
        msg = self.sms_messages[list_index]
        self.selected_sms = msg

        who_label = "To" if msg.get("direction") == "out" else "From"
        header_lines = [
            "%s: %s" % (who_label, msg.get("number") or "?"),
            "Date: %s" % (msg.get("date") or "—"),
            "Status: %s" % (msg.get("status") or "?"),
        ]
        parts = msg.get("parts") or {}
        if parts.get("total", 1) > 1:
            header_lines.append(
                "Parts: %s of %s"
                % (parts.get("received", 1), parts.get("total", 1))
            )
        indices = msg.get("indices") or []
        if not indices and msg.get("index") is not None:
            indices = [msg.get("index")]
        if msg.get("origin") == "rpc":
            header_lines.append("Received via modem RPC")
        elif indices:
            header_lines.append(
                "Storage index: %s" % ", ".join(str(i) for i in indices)
            )
        else:
            header_lines.append("Saved locally (sent from this app)")
        sep = "─" * 48
        body = "\n".join(header_lines) + "\n" + sep + "\n" + (msg.get("text") or "")
        self.sms_detail_buffer.set_text(body)
        self._update_conditional_buttons()

    def on_sms_text_changed(self, buffer, *_):
        start, end = buffer.get_bounds()
        text = buffer.get_text(start, end, False)
        count = len(text)
        self.sms_count_label.set_text(
            "%d character%s" % (count, "" if count == 1 else "s")
        )

    def on_sms_send(self, *_):
        if self._is_busy():
            return
        to = self.sms_to_entry.get_text().strip()
        start, end = self.sms_text_buffer.get_bounds()
        text = self.sms_text_buffer.get_text(start, end, False)
        if not to:
            self._set_notice(self.sms_notice, "Enter a recipient number.", "error")
            self.sms_to_entry.grab_focus()
            return
        if not text.strip():
            self._set_notice(self.sms_notice, "Type a message to send.", "error")
            self.sms_text_view.grab_focus()
            return

        self._set_notice(self.sms_notice, "Sending SMS…", "info")
        self._run_script(
            SMS_SCRIPT,
            ["--json", "send", "--to=" + to, "--text=" + text],
            "Sending SMS…",
            on_result=lambda result: self._sms_send_done(result, to, text),
            json_mode=True,
            timeout=240,
        )

    def _sms_send_done(self, result, to, text):
        data = result_json(result)
        if data is None:
            self._set_notice(
                self.sms_notice, self._describe_result_error(result), "error"
            )
            return
        if not data.get("ok"):
            self._set_notice(
                self.sms_notice,
                data.get("error") or "Could not send SMS.",
                "error",
            )
            return
        try:
            parts = int(data.get("parts", 1))
        except (TypeError, ValueError):
            parts = 1
        parts = max(1, parts)
        number = data.get("to") or to
        entry = {
            "local_id": uuid.uuid4().hex,
            "local": True,
            "direction": "out",
            "number": number,
            "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "sent",
            "status_code": 3,
            "text": text,
            "unread": False,
            "parts": {"received": parts, "total": parts},
            "indices": [],
        }
        self.sms_sent_messages.append(entry)
        self.sms_sent_messages = self.sms_sent_messages[-SMS_HISTORY_LIMIT:]
        save_sent_sms(self.sms_sent_messages)
        self._sms_apply(self.sms_modem_messages, self.sms_storage, preserve=True)

        message = "Sent to %s%s." % (
            number,
            " (%d parts)" % parts if parts > 1 else "",
        )
        self._set_notice(self.sms_notice, message, "ok")
        self.sms_text_buffer.set_text("")
        self.sms_text_view.grab_focus()
        self._start_sms_refresh(clear_notice=False)

    def on_sms_delete(self, *_):
        msg = self.selected_sms
        if msg is None or self._is_busy():
            return
        who = msg.get("number") or "this message"
        if msg.get("local"):
            local_id = msg.get("local_id")
            dialog = Gtk.MessageDialog(
                transient_for=self,
                modal=True,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.YES_NO,
                text="Delete sent message?",
            )
            dialog.format_secondary_text(
                "Remove the locally saved copy of the message to %s?" % who
            )
            self.dialog_open = True
            try:
                response = dialog.run()
            finally:
                dialog.destroy()
                self.dialog_open = False
            if response != Gtk.ResponseType.YES:
                return
            self.sms_sent_messages = [
                m for m in self.sms_sent_messages
                if m.get("local_id") != local_id
            ]
            save_sent_sms(self.sms_sent_messages)
            self.selected_sms = None
            self._sms_apply(
                self.sms_modem_messages, self.sms_storage, preserve=False
            )
            self._set_notice(
                self.sms_notice, "Deleted sent message to %s." % who, "ok"
            )
            return

        indices = msg.get("indices") or []
        if not indices and msg.get("index") is not None:
            indices = [msg.get("index")]
        indices = [str(i) for i in indices if i is not None]
        if not indices:
            return
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text="Delete message?",
        )
        if msg.get("origin") == "rpc":
            dialog.format_secondary_text(
                "Delete the received message from %s?" % who
            )
        else:
            dialog.format_secondary_text(
                "Delete the stored message from %s (storage index %s)?"
                % (who, ", ".join(indices))
            )
        self.dialog_open = True
        try:
            response = dialog.run()
        finally:
            dialog.destroy()
            self.dialog_open = False
        if response != Gtk.ResponseType.YES:
            return

        self._set_notice(self.sms_notice, "Deleting message…", "info")
        self._run_script(
            SMS_SCRIPT,
            ["--json", "delete"] + [str(i) for i in indices],
            "Deleting message…",
            on_result=lambda result: self._sms_delete_done(result, who),
            json_mode=True,
            timeout=30,
        )

    def _sms_delete_done(self, result, who):
        data = result_json(result)
        if data is None:
            self._set_notice(
                self.sms_notice, self._describe_result_error(result), "error"
            )
            return
        if not data.get("ok"):
            self._set_notice(
                self.sms_notice,
                data.get("error") or "Could not delete message.",
                "error",
            )
            return
        self._set_notice(self.sms_notice, "Deleted message from %s." % who, "ok")
        self._start_sms_refresh(clear_notice=False)

    # ------------------------------------------------------------------
    # USSD actions
    # ------------------------------------------------------------------

    def on_ussd_balance(self, *_):
        if self._is_busy():
            return
        self.ussd_code_entry.set_text("*124#")
        self.on_ussd_send()

    def on_ussd_send(self, *_):
        if self._is_busy():
            return
        code = self.ussd_code_entry.get_text().strip()
        if not code:
            self._set_ussd_status("Enter a USSD code first.", "error")
            self.ussd_code_entry.grab_focus()
            return
        self.ussd_output_buffer.set_text("")
        self.ussd_reply_entry.set_text("")
        self.ussd_reply_required = False
        self._update_conditional_buttons()
        self._set_ussd_status("Sending USSD code and waiting for response…", "info")
        self._run_script(
            USSD_SCRIPT,
            ["--json", code],
            "Running USSD code…",
            on_result=lambda result: self._ussd_done(result, "code"),
            json_mode=True,
            timeout=40,
        )

    def on_ussd_reply(self, *_):
        if self._is_busy() or not self.ussd_reply_required:
            return
        reply = self.ussd_reply_entry.get_text()
        if not reply:
            self._set_ussd_status("Type a reply first.", "error")
            self.ussd_reply_entry.grab_focus()
            return
        self.ussd_reply_entry.set_text("")
        self._set_ussd_status("Sending USSD reply and waiting for response…", "info")
        self._run_script(
            USSD_SCRIPT,
            ["--json", "--reply", reply],
            "Sending USSD reply…",
            on_result=lambda result: self._ussd_done(result, "reply"),
            json_mode=True,
            timeout=40,
        )

    def on_ussd_cancel(self, *_):
        if self._is_busy():
            return
        self._set_ussd_status("Cancelling USSD session…", "info")
        self._run_script(
            USSD_SCRIPT,
            ["--json", "--cancel"],
            "Cancelling USSD session…",
            on_result=lambda result: self._ussd_done(result, "cancel"),
            json_mode=True,
            timeout=20,
        )

    def _ussd_done(self, result, action):
        if action == "cancel":
            self.ussd_reply_required = False
        data = result_json(result)
        if data is None:
            message = self._describe_result_error(result)
            self._set_ussd_status(message, "error")
            if action == "code":
                self.ussd_output_buffer.set_text(message)
            self.append_log("[ussd] error: " + message.replace("\n", " | ")[:400])
            self._update_conditional_buttons()
            return
        if not data.get("ok"):
            message = data.get("error") or "USSD request failed."
            self._set_ussd_status(message, "error")
            if action == "code" or action == "cancel":
                self.ussd_output_buffer.set_text(message)
            self.append_log("[ussd] error: " + message.replace("\n", " | ")[:400])
            self._update_conditional_buttons()
            return

        text = data.get("text") or ""
        state = data.get("state")
        if action == "cancel":
            self.ussd_output_buffer.set_text(text or "USSD session cancelled.")
            self._set_ussd_status("USSD session cancelled.", "ok")
            self.ussd_reply_required = False
            self.append_log("[ussd] session cancelled")
            self._update_conditional_buttons()
            return

        self.ussd_output_buffer.set_text(text if text else "(empty response)")
        self.ussd_reply_required = bool(data.get("reply_required"))
        if self.ussd_reply_required:
            self._set_ussd_status(
                "Reply required — type your response below and click Send Reply.",
                "info",
            )
            self.ussd_reply_entry.grab_focus()
        elif state == 0:
            self._set_ussd_status("USSD session ended.", "ok")
        elif state == 2:
            self._set_ussd_status(
                "USSD session terminated by the network.", "ok"
            )
        elif state == 4:
            self._set_ussd_status("USSD is not supported by the network.", "error")
        elif state == 5:
            self._set_ussd_status(
                "Network timed out waiting for a USSD response.", "error"
            )
        else:
            self._set_ussd_status("USSD response received.", "ok")

        if text:
            self.append_log(
                "[ussd] " + text.replace("\n", " | ")[:400]
            )
        self._update_conditional_buttons()


class ModemApplication(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.window = None

    def do_activate(self):
        if self.window is None:
            self.window = ModemWindow(self)
            self.window.show_all()
        self.window.present()


def main():
    GLib.set_prgname("xmm7360-modem")
    GLib.set_application_name(APP_NAME)
    app = ModemApplication()
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
