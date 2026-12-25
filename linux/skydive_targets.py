#!/usr/bin/env python3
"""Enumerate interactive Linux desktop targets through AT-SPI (accessibility tree).

Run with the system Python that ships PyGObject/Atspi (`/usr/bin/python3`), not the
project venv.  Output is a single JSON object so the agent's executor can consume it
without parsing UI text.

Limitations:
  * AT-SPI only exposes applications that opt into accessibility.  Most native GTK/Qt
    apps do, while Chromium/Chrome needs `--force-renderer-accessibility` (or the
    chrome://accessibility toggle) and Wayland coordinate reporting can be relative to
    the window depending on the toolkit.
  * Calls into other processes can block or raise; every property read is guarded and
    the whole walk is bounded by a deadline/node budget.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any

try:
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
except Exception as exc:  # pragma: no cover - depends on host packages
    print(json.dumps({"ok": False, "error": f"AT-SPI unavailable: {exc}", "targets": []}))
    raise SystemExit(0)


# Roles that are useful to click or type into.  Containers/text labels are skipped to
# keep the model-facing list compact; buttons/links/inputs are kept.
INTERACTIVE_ROLES = {
    "push button",
    "button",
    "toggle button",
    "link",
    "check box",
    "check menu item",
    "radio button",
    "radio menu item",
    "menu item",
    "combo box",
    "entry",
    "password text",
    "text",
    "spin button",
    "slider",
    "tab",
    "list item",
    "tree item",
}
EDITABLE_ROLES = {"entry", "password text", "text", "combo box", "spin button"}
WINDOW_CONTROL_NAMES = {
    "关闭",
    "最小化",
    "最大化",
    "还原",
    "close",
    "minimize",
    "maximize",
    "restore",
    "退出",
    "quit",
}


def _call(obj: Any, name: str, *args: Any, default: Any = None) -> Any:
    try:
        fn = getattr(obj, name)
        return fn(*args)
    except Exception:
        return default


def _name(node: Any) -> str:
    return str(_call(node, "get_name", default="") or "").strip()


def _role(node: Any) -> str:
    return str(_call(node, "get_role_name", default="") or "").strip()


def _children(node: Any, limit: int = 64) -> list[Any]:
    count = _call(node, "get_child_count", default=0) or 0
    out: list[Any] = []
    for i in range(min(int(count), limit)):
        child = _call(node, "get_child_at_index", i)
        if child is not None:
            out.append(child)
    return out


def _extents(node: Any) -> tuple[int, int, int, int] | None:
    try:
        rect = node.get_extents(Atspi.CoordType.SCREEN)
    except Exception:
        return None
    if rect is None:
        return None
    x, y, w, h = int(rect.x), int(rect.y), int(rect.width), int(rect.height)
    if w <= 0 or h <= 0:
        return None
    return (x, y, w, h)


def _showing(node: Any) -> bool | None:
    try:
        states = node.get_state_set()
    except Exception:
        return None
    if states is None:
        return None
    try:
        return bool(states.contains(Atspi.StateType.SHOWING))
    except Exception:
        return None


def _action_info(node: Any) -> tuple[bool, str]:
    try:
        iface = node.get_action_iface()
    except Exception:
        return (False, "")
    if iface is None:
        return (False, "")
    try:
        count = int(iface.get_n_actions())
    except Exception:
        return (False, "")
    if count <= 0:
        return (False, "")
    preferred = ""
    for idx in range(min(count, 4)):
        label = str(_call(iface, "get_action_name", idx, default="") or "")
        if label and not preferred:
            preferred = label
    return (True, preferred or "activate")


def _niri_context() -> dict[str, Any]:
    """Read focused window titles and logical screen size from niri (best effort)."""
    ctx: dict[str, Any] = {"focused_titles": [], "focused_app": "", "screen": None}
    try:
        proc = subprocess.run(
            ["niri", "msg", "--json", "windows"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.2,
        )
        windows = json.loads(proc.stdout or "[]")
        for win in windows:
            if win.get("is_focused"):
                title = str(win.get("title") or "").strip()
                if title:
                    ctx["focused_titles"].append(title)
                ctx["focused_app"] = str(win.get("app_id") or "")
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["niri", "msg", "--json", "outputs"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.2,
        )
        outputs = json.loads(proc.stdout or "{}")
        for out in outputs.values():
            logical = out.get("logical") or {}
            if logical.get("width") and logical.get("height"):
                ctx["screen"] = {
                    "x": int(logical.get("x", 0)),
                    "y": int(logical.get("y", 0)),
                    "width": int(logical["width"]),
                    "height": int(logical["height"]),
                }
                break
    except Exception:
        pass
    return ctx


def _walk_window(
    frame: Any,
    *,
    app_name: str,
    window_name: str,
    deadline: float,
    max_depth: int,
    max_nodes: int,
    targets: list[dict[str, Any]],
    seen: set[tuple[str, str, int, int]],
) -> None:
    stack: list[tuple[Any, int]] = [(frame, 0)]
    visited = 0
    while stack and visited < max_nodes and time.monotonic() < deadline:
        node, depth = stack.pop()
        visited += 1
        if node is None:
            continue
        if depth > 0:
            showing = _showing(node)
            if showing is False:
                continue
            role = _role(node).lower()
            name = _name(node)
            actionable, action_name = _action_info(node)
            is_editable_role = role in EDITABLE_ROLES
            if role in INTERACTIVE_ROLES and (actionable or is_editable_role):
                if name.lower() not in WINDOW_CONTROL_NAMES:
                    ext = _extents(node)
                    if ext is not None:
                        x, y, w, h = ext
                        # Keep sane on-screen rectangles; off-screen entries cannot be
                        # clicked through the coordinate fallback.
                        if 4 <= w <= 4000 and 4 <= h <= 3000 and x > -w and y > -h:
                            key = (role, name.lower(), x // 4, y // 4)
                            if key not in seen:
                                seen.add(key)
                                targets.append(
                                    {
                                        "source": "atspi",
                                        "app": app_name,
                                        "window": window_name,
                                        "role": role,
                                        "name": name[:120],
                                        "action": action_name,
                                        "bounds": [x, y, w, h],
                                    }
                                )
        if depth >= max_depth:
            continue
        kids = _children(node)
        for child in reversed(kids):
            stack.append((child, depth + 1))


def collect_targets(*, max_targets: int = 80, max_depth: int = 9, timeout_s: float = 1.6) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    Atspi.set_timeout(180, 180)
    desktop = Atspi.get_desktop(0)
    ctx = _niri_context()
    focused_titles = {t.casefold() for t in ctx["focused_titles"]}
    screen = ctx.get("screen") or {"x": 0, "y": 0, "width": 2560, "height": 1600}

    # Pass 1: focused window only.  Pass 2 (if nothing was found) walks every visible
    # window so portals/dialogs that don't match the niri title are still reachable.
    for focused_only in (True, False):
        targets: list[dict[str, Any]] = []
        seen: set[tuple[str, str, int, int]] = set()
        truncated = False
        app_count = _call(desktop, "get_child_count", default=0) or 0
        for ai in range(min(int(app_count), 64)):
            if time.monotonic() >= deadline or len(targets) >= max_targets:
                truncated = len(targets) >= max_targets
                break
            app = _call(desktop, "get_child_at_index", ai)
            if app is None:
                continue
            app_name = _name(app) or "application"
            if app_name == "skydive_targets":
                continue
            for frame in _children(app, limit=12):
                if time.monotonic() >= deadline:
                    break
                window_name = _name(frame)
                if focused_only and focused_titles and window_name.casefold() not in focused_titles:
                    continue
                if not focused_only and _showing(frame) is False:
                    continue
                _walk_window(
                    frame,
                    app_name=app_name,
                    window_name=window_name,
                    deadline=deadline,
                    max_depth=max_depth,
                    max_nodes=450,
                    targets=targets,
                    seen=seen,
                )
                if len(targets) >= max_targets:
                    truncated = True
                    break
        if targets or focused_only is False or not focused_titles:
            # Prefer elements from the focused window; sort top-to-bottom, left-to-right
            # makes the compact list easier for the model to scan.
            targets = targets[:max_targets]
            targets.sort(key=lambda t: (t["bounds"][1] // 60, t["bounds"][0]))
            for idx, target in enumerate(targets, 1):
                x, y, w, h = target["bounds"]
                cx, cy = x + w / 2.0, y + h / 2.0
                target["center"] = [int(round(cx)), int(round(cy))]
                target["center_norm"] = [
                    int(round((cx - screen["x"]) / max(1, screen["width"]) * 1000)),
                    int(round((cy - screen["y"]) / max(1, screen["height"]) * 1000)),
                ]
            return {
                "ok": True,
                "targets": targets,
                "focused_titles": ctx["focused_titles"],
                "focused_app": ctx["focused_app"],
                "screen": screen,
                "truncated": truncated,
            }
    return {"ok": True, "targets": [], "focused_titles": ctx["focused_titles"], "focused_app": ctx["focused_app"], "screen": screen, "truncated": False}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-targets", type=int, default=80)
    parser.add_argument("--max-depth", type=int, default=9)
    parser.add_argument("--timeout", type=float, default=1.6)
    args = parser.parse_args()
    try:
        result = collect_targets(max_targets=args.max_targets, max_depth=args.max_depth, timeout_s=args.timeout)
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "targets": []}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
