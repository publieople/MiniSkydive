#!/usr/bin/python3
"""Skydive top-panel text input.

A small GTK4 layer-shell window opened from the Noctalia bar widget. It sends text
instructions to the local MiniSkydive app session and listens to its SSE event
stream for live status and streamed assistant text.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

import gi

# GTK4 Layer Shell must be loaded before libwayland-client.  When launched by
# the bar plugin or a plain `python3 skydive_input.py`, re-exec with preload.
_LAYER_SHELL_LIB = "/usr/lib/libgtk4-layer-shell.so"
if "libgtk4-layer-shell" not in os.environ.get("LD_PRELOAD", "") and os.path.exists(_LAYER_SHELL_LIB):
    _env = dict(os.environ)
    _preload = _env.get("LD_PRELOAD", "")
    _env["LD_PRELOAD"] = _LAYER_SHELL_LIB + ((" " + _preload) if _preload else "")
    os.execve(sys.executable, [sys.executable, *sys.argv], _env)

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402
from gi.repository import Gtk4LayerShell as LayerShell  # noqa: E402

APP_ID = "po.skydive.Input"
PANEL_WIDTH = 720

CSS = """
window.skydive-input { background: transparent; }
#skydive-panel {
  background-color: rgba(9, 19, 33, 0.97);
  border: 1px solid rgba(45, 212, 191, 0.6);
  border-radius: 18px;
  padding: 14px 16px 12px 16px;
  color: #e6f4f1;
}
#skydive-top { margin-bottom: 10px; }
#skydive-title { font-size: 15px; font-weight: 700; color: #5eead4; }
#skydive-state { font-size: 12px; color: #93c5fd; }
#skydive-dot { font-size: 14px; color: #22c55e; }
#skydive-dot.busy { color: #38bdf8; }
#skydive-dot.paused { color: #f59e0b; }
#skydive-dot.offline { color: #94a3b8; }
entry#skydive-entry {
  background-color: rgba(255, 255, 255, 0.08);
  color: #f8fafc;
  border: 1px solid rgba(255, 255, 255, 0.16);
  border-radius: 11px;
  padding: 9px 13px;
  font-size: 15px;
  min-height: 24px;
}
entry#skydive-entry:focus {
  border-color: rgba(45, 212, 191, 0.85);
}
button.skydive-btn {
  background-color: rgba(255, 255, 255, 0.07);
  color: #e2e8f0;
  border: 1px solid rgba(255, 255, 255, 0.12);
  border-radius: 10px;
  padding: 7px 11px;
  font-size: 12px;
  box-shadow: none;
  min-height: 0;
}
button.skydive-btn:hover { background-color: rgba(45, 212, 191, 0.18); }
button#skydive-send {
  background-color: rgba(20, 184, 166, 0.85);
  color: #06222b;
  font-weight: 700;
  padding: 9px 16px;
  font-size: 14px;
}
button#skydive-send:hover { background-color: #2dd4bf; }
#skydive-recent { font-size: 12px; color: #94a3b8; margin-top: 8px; }
"""


class SkydiveInputApp(Gtk.Application):
    def __init__(self, base: str) -> None:
        super().__init__(application_id=APP_ID, flags=0)
        self.base = base.rstrip("/")
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.window: Gtk.ApplicationWindow | None = None
        self.entry: Gtk.Entry | None = None
        self.state_label: Gtk.Label | None = None
        self.dot: Gtk.Label | None = None
        self.mic_button: Gtk.Button | None = None
        self.recent_label: Gtk.Label | None = None
        self.connected = False
        self.live = False
        self.busy = False
        self._stop = threading.Event()
        self._sse_started = False

    # -------------------------------------------------------------- networking
    def _request(self, method: str, path: str, payload: dict | None = None, timeout: float = 4.0) -> dict:
        data = json.dumps(payload or {}).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with self._opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {}

    def _bg(self, fn) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _sse_loop(self) -> None:
        while not self._stop.is_set():
            try:
                req = urllib.request.Request(
                    self.base + "/v1/input/stream",
                    headers={"Accept": "text/event-stream"},
                )
                with self._opener.open(req, timeout=75) as resp:
                    GLib.idle_add(self._thread_event, {"type": "input.connected"})
                    for raw in resp:
                        if self._stop.is_set():
                            return
                        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line.startswith("data: "):
                            continue
                        try:
                            obj = json.loads(line[6:])
                        except Exception:
                            continue
                        if isinstance(obj, dict):
                            GLib.idle_add(self._thread_event, obj)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._thread_event, {"type": "input.disconnected", "error": str(exc)})
                time.sleep(1.5)

    # -------------------------------------------------------------- UI helpers
    @staticmethod
    def _label_text(label: str, detail: str | None) -> str:
        mapping = {
            "Listening": "正在听",
            "Working": "处理中",
            "Paused": "已暂停",
            "Idle": "待机",
            "Offline": "离线",
        }
        text = mapping.get(label, label or "未知")
        if detail:
            text += f" · {detail}"
        return text

    def _apply_snapshot(self, data: dict) -> None:
        self.connected = bool(data.get("connected", self.connected))
        self.live = bool(data.get("live", False))
        self.busy = bool(data.get("busy", False))
        label = str(data.get("label") or "")
        detail = data.get("detail")
        self._refresh_state(label, detail)
        transcript = data.get("transcript")
        if isinstance(transcript, dict) and transcript.get("text"):
            role = "助手" if transcript.get("role") == "assistant" else "你"
            self._set_recent(f"{role}：{transcript['text']}")

    def _refresh_state(self, label: str | None = None, detail: str | None = None) -> None:
        if self.window is None or self.state_label is None or self.dot is None:
            return
        if not self.connected:
            self.state_label.set_text("未连接 MiniSkydive 脑服务")
            self.dot.set_text("●")
            for cls in ("busy", "paused", "offline"):
                self.dot.remove_css_class(cls)
            self.dot.add_css_class("offline")
        else:
            if label is None:
                label = "Working" if self.busy else ("Listening" if self.live else "Paused")
            self.state_label.set_text(self._label_text(label, detail))
            self.dot.set_text("●")
            for cls in ("busy", "paused", "offline"):
                self.dot.remove_css_class(cls)
            if self.busy or label == "Working":
                self.dot.add_css_class("busy")
            elif not self.live or label == "Paused":
                self.dot.add_css_class("paused")
        if self.mic_button is not None:
            self.mic_button.set_label("麦克风：开" if self.live else "麦克风：关")

    def _set_recent(self, text: str) -> None:
        if self.recent_label is None:
            return
        clean = " ".join(str(text or "").split())
        if len(clean) > 96:
            clean = clean[:95] + "…"
        self.recent_label.set_text(clean or "说点什么，或直接打字…")

    def _thread_event(self, obj: dict) -> bool:
        self._on_event(obj)
        return False

    def _on_event(self, obj: dict) -> None:
        etype = str(obj.get("type") or "")
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        if etype == "input.snapshot":
            self.connected = True
            self._apply_snapshot(data)
        elif etype == "input.connected":
            self.connected = True
            self._refresh_state()
        elif etype == "input.disconnected":
            self.connected = False
            self._refresh_state()
            self._set_recent("等待 MiniSkydive 连接…")
        elif etype == "live.state":
            self.connected = True
            self.live = bool(data.get("on"))
            self._refresh_state()
        elif etype == "computer.label.updated":
            self.connected = True
            self._refresh_state(str(data.get("label") or ""), data.get("detail"))
        elif etype == "task.updated":
            state = str(data.get("state") or "")
            self.busy = state in ("active", "early_acting")
            self._refresh_state()
        elif etype == "task.outcome":
            self.busy = False
            self._refresh_state()
        elif etype == "live.activity":
            if data.get("who") == "user" and data.get("active"):
                self._set_recent("正在听你说话…")
        elif etype == "live.transcript":
            role = "助手" if data.get("role") == "assistant" else "你"
            text = str(data.get("text") or "")
            if text:
                self._set_recent(f"{role}：{text}")
        elif etype == "error":
            msg = str(data.get("message") or data.get("code") or "未知错误")
            self._set_recent(f"错误：{msg}")

    # -------------------------------------------------------------- actions
    def _submit(self) -> None:
        if self.entry is None:
            return
        text = self.entry.get_text().strip()
        if not text:
            return
        self.entry.set_text("")
        self._set_recent(f"你：{text}")
        self.busy = True
        self._refresh_state("Working", None)

        def run() -> None:
            try:
                res = self._request("POST", "/v1/input/submit", {"text": text})
                if not res.get("ok"):
                    raise RuntimeError(str(res.get("error") or "提交失败"))
                GLib.idle_add(self._thread_event, {"type": "computer.label.updated", "data": {"label": "Working"}})
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._thread_event, {"type": "error", "data": {"message": f"发送失败：{exc}"}})
                GLib.idle_add(self._thread_event, {"type": "task.outcome", "data": {}})

        self._bg(run)

    def _toggle_live(self) -> None:
        target = not self.live

        def run() -> None:
            try:
                res = self._request("POST", "/v1/live", {"on": target})
                res.setdefault("connected", True)
                GLib.idle_add(self._thread_event, {"type": "input.snapshot", "data": res})
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._thread_event, {"type": "input.disconnected", "error": str(exc)})

        self._bg(run)

    def _stop_task(self) -> None:
        self._set_recent("已请求停止当前任务")

        def run() -> None:
            try:
                self._request("POST", "/v1/input/stop", {})
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._thread_event, {"type": "error", "data": {"message": f"停止失败：{exc}"}})
            GLib.idle_add(self._thread_event, {"type": "task.outcome", "data": {}})

        self._bg(run)

    def _close(self) -> None:
        self._stop.set()
        self.quit()

    # -------------------------------------------------------------- window
    def do_activate(self) -> None:  # noqa: N802
        if self.window is not None:
            self.window.present()
            if self.entry is not None:
                self.entry.grab_focus()
            return

        win = Gtk.ApplicationWindow(application=self)
        win.set_title("MiniSkydive 输入")
        win.add_css_class("skydive-input")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_default_size(PANEL_WIDTH, -1)

        LayerShell.init_for_window(win)
        LayerShell.set_namespace(win, "skydive-input")
        LayerShell.set_layer(win, LayerShell.Layer.OVERLAY)
        LayerShell.set_exclusive_zone(win, 0)
        LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.ON_DEMAND)
        LayerShell.set_anchor(win, LayerShell.Edge.TOP, True)
        LayerShell.set_anchor(win, LayerShell.Edge.LEFT, True)
        LayerShell.set_margin(win, LayerShell.Edge.TOP, 48)
        left = 0
        try:
            display = Gdk.Display.get_default()
            monitors = display.get_monitors() if display is not None else None
            if monitors is not None and monitors.get_n_items() > 0:
                geom = monitors.get_item(0).get_geometry()
                left = max(0, (geom.width - PANEL_WIDTH) // 2)
        except Exception:
            left = 0
        LayerShell.set_margin(win, LayerShell.Edge.LEFT, left)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        panel.add_css_class("skydive-panel")
        panel.set_name("skydive-panel")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top.set_name("skydive-top")
        self.dot = Gtk.Label(label="●")
        self.dot.set_name("skydive-dot")
        title = Gtk.Label(label="Skydive")
        title.set_name("skydive-title")
        self.state_label = Gtk.Label(label="连接中…")
        self.state_label.set_name("skydive-state")
        self.state_label.set_hexpand(True)
        self.state_label.set_halign(Gtk.Align.START)
        self.mic_button = Gtk.Button(label="麦克风：关")
        self.mic_button.add_css_class("skydive-btn")
        self.mic_button.connect("clicked", lambda *_: self._toggle_live())
        stop_btn = Gtk.Button(label="停止")
        stop_btn.add_css_class("skydive-btn")
        stop_btn.connect("clicked", lambda *_: self._stop_task())
        close_btn = Gtk.Button(label="×")
        close_btn.add_css_class("skydive-btn")
        close_btn.connect("clicked", lambda *_: self._close())
        top.append(self.dot)
        top.append(title)
        top.append(self.state_label)
        top.append(self.mic_button)
        top.append(stop_btn)
        top.append(close_btn)
        panel.append(top)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        entry = Gtk.Entry()
        entry.set_name("skydive-entry")
        entry.set_placeholder_text("告诉 Skydive 要做什么…  Enter 发送 · Esc 关闭")
        entry.set_hexpand(True)
        entry.connect("activate", lambda *_: self._submit())
        send_btn = Gtk.Button(label="发送")
        send_btn.set_name("skydive-send")
        send_btn.connect("clicked", lambda *_: self._submit())
        row.append(entry)
        row.append(send_btn)
        panel.append(row)
        self.entry = entry

        recent = Gtk.Label(label="说点什么，或直接打字…")
        recent.set_name("skydive-recent")
        recent.set_halign(Gtk.Align.START)
        recent.set_ellipsize(Pango.EllipsizeMode.END)
        recent.set_hexpand(True)
        panel.append(recent)
        self.recent_label = recent

        key = Gtk.EventControllerKey()
        key.connect("key-pressed", self._on_key_pressed)
        win.add_controller(key)

        win.set_child(panel)
        self.window = win
        win.present()
        self._refresh_state()

        if not self._sse_started:
            self._sse_started = True
            self._bg(self._sse_loop)

        def focus_entry() -> bool:
            if self.entry is not None:
                self.entry.grab_focus()
            return False

        GLib.timeout_add(120, focus_entry)

    def _on_key_pressed(self, _controller, keyval, _keycode, _state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self._close()
            return True
        return False


def load_css() -> None:
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS.encode("utf-8"))
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def main() -> int:
    parser = argparse.ArgumentParser(description="MiniSkydive top-panel text input")
    parser.add_argument("--url", default="http://127.0.0.1:8790", help="MiniSkydive HTTP base URL")
    args = parser.parse_args()
    app = SkydiveInputApp(args.url)
    app.connect("startup", lambda *_: load_css())
    return int(app.run(sys.argv[:1]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
