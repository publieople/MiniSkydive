"""Structured desktop targets for grounded clicks (Linux AT-SPI backend).

The heavy lifting happens in ``linux/skydive_targets.py`` under the system Python
(PyGObject/Atspi).  This module only runs that helper with a timeout and validates its
JSON, so a hung/stale accessibility bus can never stall the realtime loop for long.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _helper_path() -> Path:
    override = os.environ.get("SKYDIVE_TARGETS_HELPER", "").strip()
    if override:
        return Path(override).expanduser()
    # src/skydive_agent/llm/desktop_targets.py -> project root
    return Path(__file__).resolve().parents[3] / "linux" / "skydive_targets.py"


def _system_python() -> str:
    override = os.environ.get("SKYDIVE_SYSTEM_PYTHON", "").strip()
    if override:
        return override
    for candidate in ("/usr/bin/python3", shutil.which("python3") or ""):
        if candidate and Path(candidate).exists():
            return candidate
    return sys.executable


def collect_desktop_targets(*, max_targets: int = 60, timeout: float = 2.2) -> dict[str, Any]:
    """Return ``{"ok": bool, "targets": [...], "error"?: str, ...}``.

    Never raises: callers turn failures into a tool error string so the model can fall
    back to coordinate clicks.
    """
    helper = _helper_path()
    if not helper.exists():
        return {"ok": False, "targets": [], "error": f"targets helper not found: {helper}"}
    limit = max(1, min(int(max_targets), 120))
    try:
        proc = subprocess.run(
            [_system_python(), str(helper), "--max-targets", str(limit)],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "targets": [], "error": "AT-SPI target scan timed out"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "targets": [], "error": f"AT-SPI target scan failed: {exc}"}
    raw = (proc.stdout or "").strip()
    if not raw:
        err = (proc.stderr or "").strip().splitlines()[-1:] or ["no output"]
        return {"ok": False, "targets": [], "error": f"targets helper: {err[0]}"}
    try:
        # Helper prints exactly one JSON document; tolerate stray warnings by taking the
        # last non-empty line.
        data = json.loads(raw.splitlines()[-1])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "targets": [], "error": f"targets helper JSON error: {exc}"}
    if not isinstance(data, dict):
        return {"ok": False, "targets": [], "error": "targets helper returned non-object"}
    targets = data.get("targets")
    if not isinstance(targets, list):
        data["targets"] = []
    data.setdefault("ok", True)
    return data


def format_targets_for_model(data: dict[str, Any], registry: dict[str, dict[str, Any]]) -> str:
    """Render targets compactly and populate ``registry`` with t1, t2, ... refs."""
    registry.clear()
    if not data.get("ok", False):
        return f"error: {data.get('error') or 'target scan failed'}; 可以用截图坐标 computer_click(x,y) 操作，小目标先 computer_zoom。"
    raw_targets = data.get("targets") or []
    screen = data.get("screen") if isinstance(data.get("screen"), dict) else {}
    try:
        screen_size = [int(screen.get("width") or 0), int(screen.get("height") or 0)]
    except (TypeError, ValueError):
        screen_size = [0, 0]
    lines: list[str] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            continue
        bounds = item.get("bounds")
        center_norm = item.get("center_norm")
        if not (isinstance(bounds, list) and len(bounds) == 4 and isinstance(center_norm, list) and len(center_norm) == 2):
            continue
        ref = f"t{len(registry) + 1}"
        info = {
            "ref": ref,
            "source": str(item.get("source") or "atspi"),
            "app": str(item.get("app") or ""),
            "window": str(item.get("window") or ""),
            "role": str(item.get("role") or ""),
            "name": str(item.get("name") or ""),
            "action": str(item.get("action") or ""),
            "bounds": [int(v) for v in bounds],
            "center_norm": [int(center_norm[0]), int(center_norm[1])],
            "screen_size": screen_size,
        }
        registry[ref] = info
        label = info["name"] or "(无文字)"
        lines.append(
            f'{ref} [{info["role"]}] "{label}" action={info["action"] or "-"} '
            f'center_norm=({info["center_norm"][0]},{info["center_norm"][1]}) '
            f'bounds={info["bounds"]} app="{info["app"]}" window="{info["window"][:60]}"'
        )
    if not lines:
        focused = ", ".join(data.get("focused_titles") or []) or "当前窗口"
        return (
            "targets: 0 — 当前聚焦窗口（"
            + focused
            + "）没有暴露可访问性元素（例如终端/Chrome 未开启无障碍）。"
            "请直接用最近截图坐标 computer_click(x,y)，小目标先 computer_zoom；不要反复调用 computer_targets。"
        )
    header = (
        f"targets: {len(lines)} — 点击请优先 computer_click(ref=\"tN\")；"
        "ref 只在下一次动作前有效，任何动作/缩放后需重新 computer_targets。"
    )
    if data.get("truncated"):
        header += " (列表已截断，可改用坐标操作更偏后的元素)"
    return header + "\n" + "\n".join(lines)
