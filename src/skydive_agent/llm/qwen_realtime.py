"""Qwen Omni Realtime engine for MiniSkydive.

This mirrors the proven Skydive-Qwen pipeline (DashScope `qwen3.8-omni-flash-realtime`):
full-duplex audio input -> semantic VAD -> model sees live screen frames via
`input_image_buffer.append` -> tool calls -> function_call_output -> response.create.
The model speaks back with PCM24 audio (`response.audio.delta`) which is played locally
through `paplay`, and can be interrupted immediately by user speech (barge-in).

The bridge itself (`realtime_bridge.py`) owns the WebSocket connection; this controller
owns the Qwen protocol session, tool loop, audio playback and screen frame stream.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from PIL import Image, ImageChops, ImageStat

from ..config import LLMConfig, sanitize_ascii_field, sanitize_api_token
from ..types import ActionCommand, ActionResult, ScreenFrame
from .desktop_targets import collect_desktop_targets, format_targets_for_model

QWEN_DEFAULT_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
QWEN_DEFAULT_MODEL = "qwen3.8-omni-flash-realtime"
QWEN_OUTPUT_RATE = 24000
QWEN_INPUT_RATE = 16000
QS_MAX_IMAGE_BYTES = 170_000  # keep base64 payload comfortably under the 256 KB wire cap
QS_MAX_ZOOM_PER_TASK = 3
QS_MIN_ZOOM_SPAN = 40
QS_OBS_MAX_AGE_S = 10.0
QS_STALE_RATIO = 0.002
QS_STALE_MEAN_ABS = 0.6


def _normalize_url_key(raw: str) -> str:
    """Stable key for per-task open_url deduplication (scheme/host case, trailing slash)."""
    text = (raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        parsed = urlparse(text)
    except Exception:  # noqa: BLE001
        return text
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))


_QWEN_DIALECTS = {
    "qwen_realtime",
    "qwen-realtime",
    "qwen_omni_realtime",
    "qwen-omni-realtime",
    "qwen_omni",
    "qwen-omni",
}

_STALE_URLS = {
    "",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8000/v1",
    "http://localhost:8000/v1",
    "https://api.deepseek.com/v1",
}


def is_qwen_realtime(cfg: LLMConfig) -> bool:
    dialect = (cfg.dialect or "").strip().lower()
    if dialect in _QWEN_DIALECTS:
        return True
    model = (cfg.model or "").strip().lower()
    url = (cfg.base_url or "").strip().lower()
    return "realtime" in model and "omni" in model and (
        "qwen" in model or "dashscope" in url or dialect not in ("gemini_live", "gemini-live", "openai_realtime", "openai-realtime")
    )


def build_qwen_endpoint(cfg: LLMConfig) -> tuple[str, dict[str, str]]:
    """Return `(ws_url, headers)` for DashScope's Qwen Omni Realtime WebSocket API."""
    raw_url = sanitize_ascii_field(cfg.base_url).rstrip("/")
    model = sanitize_ascii_field(cfg.model)
    if model in ("", "your-vision-model"):
        model = QWEN_DEFAULT_MODEL
    token = sanitize_api_token(cfg.api_key())

    if raw_url.lower() in _STALE_URLS or not raw_url.startswith(("ws://", "wss://")):
        if "dashscope" in raw_url.lower():
            ws_url = raw_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
            if "/api-ws/" not in ws_url:
                ws_url = ws_url.rstrip("/") + "/api-ws/v1/realtime"
        else:
            ws_url = QWEN_DEFAULT_URL
    else:
        ws_url = raw_url

    parsed = urlparse(ws_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if model and "model" not in query:
        query["model"] = model
    final_url = urlunparse(parsed._replace(query=urlencode(query)))
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return final_url, headers


def build_qwen_system_prompt() -> str:
    return (
        "你是 MiniSkydive-Qwen，一个运行在这台 Linux 电脑（niri 桌面）上的全双工实时语音操控助手。"
        "交流风格像打电话：简短、自然、先给结果，不要使用 Markdown、列表或表情符号，除非用户要求。默认跟随用户语言（通常中文）。\n\n"
        "你能同时听到用户的实时语音并看到用户当前屏幕的连续截图（约每秒 1 帧）。用户开口说话时你才会收到屏幕画面，"
        "任务进行中会持续更新。截图发送前会被缩放，所以所有坐标一律使用 0..1000 归一化网格："
        "X 从左到右（0=最左，1000=最右），Y 从上到下（0=最上，1000=最下），基于你最近看到的截图，不要凭记忆猜布局。\n\n"
        "你可以通过工具真正操作这台电脑：\n"
        "- computer_list_windows：列出桌面窗口（id、应用、标题、是否聚焦、工作区）。\n"
        "- computer_activate_window：按 window_id 激活窗口并切到它所在的工作区。\n"
        "- computer_targets：只读获取当前聚焦窗口里可访问性元素（按钮/输入框/菜单项等）的紧凑列表，"
        "返回 ref（t1、t2…）、role、name、center_norm；比从截图目测更准。\n"
        "- computer_click：点击 ref（如 ref=\"t3\"，来自最近一次 computer_targets），或用 (x, y) 归一化坐标；"
        "button 可选 left/right/middle，double_click=true 为双击。\n"
        "- computer_drag：从 (start_x, start_y) 拖到 (end_x, end_y)。\n"
        "- computer_scroll：在 (x?, y?) 处滚动，direction 为 up/down/left/right，pages 为页数。\n"
        "- computer_type：向当前焦点输入文本。\n"
        "- computer_key：发送按键或组合键，如 Enter、Tab、Escape、Ctrl+L、Alt+Tab、BackSpace。\n"
        "- computer_open_app / computer_open_url：打开应用或网址。\n"
        "- computer_wait：等待 0.1 到 5 秒，让界面刷新。\n\n"
        "操作规则：\n"
        "1. 一步一步来：每次只做一个动作并读取工具结果。每次工具执行后系统会自动补一张最新截图，"
        "你确认效果后再继续；不要一次性连点多个坐标。\n"
        "2. 如果目标窗口不在当前屏幕，先用 computer_list_windows 找到它，computer_activate_window 激活，"
        "再 computer_wait 约 0.8 秒，等新截图后再操作。\n"
        "3. 输入框通常需要先 computer_click 点中输入框再 computer_type；提交可用点击按钮或 computer_key Enter。\n"
        "4. 工具返回失败时，检查窗口和坐标后重试一次；仍失败就如实告诉用户，不要编造成功。\n"
        "5. 用户说话打断你时，立即停止当前回答并听从新指令。\n"
        "6. 闲聊或无需操作时直接用语音回答，不调用工具。\n\n"
        "7. 当用户只是询问屏幕内容、询问有哪些窗口或应用时，只调用一次 computer_list_windows，"
        "然后立刻用语音回答；严禁为了查看或查询而点击、输入文字、按快捷键、按 Enter 或打开应用。\n"
        "8. 只有用户明确要求“输入/打字/发送/搜索/按回车/打开某个应用或网址”等动作时，才可以用 "
        "computer_click/computer_type/computer_key/computer_open_*。输入文字或按 Enter 之前，"
        "必须确认焦点窗口就是用户指定的目标；无法确认就先问用户，绝不能把文字或回车发到聊天窗口。\n"
        "9. 如果用户的话很短、含糊或转写不完整（例如只有一两个词），不要调用任何工具，先用语音请用户重说或确认意图；"
        "绝不要用 computer_type 把用户的话打进任何窗口来“查询”。\n"
        "10. 不要重复执行同一个会改变界面的操作（相同点击、输入或打开网址），同一动作失败最多重试一次；"
        "等页面加载时可以正常使用 computer_wait 和 computer_list_windows 观察状态，但工具结果已经足够回答就立即回答。\n"
        "11. 如果用户的目标包含多个步骤（如“然后/接着/并/找到……再打开……”），每一步工具结果返回后必须继续"
        "调用下一个工具，直到全部完成，不能用“我接着……/下一步……”这类纯文字结束任务。工具结果中的 "
        "active_window_title 是浏览器当前页面标题：如果显示 Page not found、404、找不到或页面与目标不符，"
        "说明地址或操作有误，要根据窗口标题或搜索重新找到正确地址再试，不能当作成功。用户说“我的 GitHub/"
        "个人主页/博客”但你不知道准确用户名或地址时，不要凭空猜用户名，先用浏览器搜索或查看已登录页面找到正确地址。\n\n"
        "11b. 需要找自己的 GitHub 用户名时，先打开 https://github.com/settings/profile 查看页面左上角头像旁的"
        "账号名称（形如 显示名 (username)，括号里的是用户名）；整屏看不清就只放大左上角 x=0..500、y=0..250 "
        "区域确认。如果看不到或无法辨认，就如实告诉用户无法确认，绝不要猜用户名，也不要把其他页面上的名字当用户名。"
        "确认后再访问 https://github.com/<用户名>；如果跳转到登录页，就如实告诉用户需要登录，不要反复打开 "
        "https://github.com/login 或 github.com 首页。同一个 URL 在一个任务里只允许调用一次 "
        "computer_open_url；重复打开会被系统拒绝，此时不要用 Ctrl+L 输入网址绕过，"
        "如果当前是 404/错误页可按 Ctrl+W 关闭当前标签页回到之前的页面，仍无法继续就如实告诉用户。\n"
        "12. 小字、图标或小按钮看不清、点不准时，先用 computer_zoom(x, y, width, height) 放大那一小块："
        "矩形坐标相对你当前看到的截图（0..1000），放大后会给你一张高分辨率局部图；"
        "之后的点击、拖拽、滚动坐标都相对这张放大图（仍是 0..1000），系统会自动换算回真实屏幕。"
        "每次任务最多放大 3 次；任何操作执行后都会自动恢复全屏截图，需要时再重新放大。"
        "不要把放大后的坐标当成全屏坐标直接使用。\n"
        "13. 每个动作的工具结果里都有 observed_change（yes/no/unknown）。如果返回 no，"
        "说明操作后画面和焦点窗口都没有变化：先重新看最新截图或 computer_zoom 检查，不要原样重试。"
        "多步任务还没全部完成时不能结束回答；没有把握时如实说明尚未完成，不要说已经完成。\n"
        "14. 需要点击窗口内的按钮、链接、输入框或菜单项时，优先先调用 computer_targets 获取元素列表，"
        "再用 computer_click(ref=\"tN\") 点击；元素列表里的名字和角色比目测坐标更可靠。"
        "ref 只在下一次动作或缩放前有效，任何动作/缩放后都要重新 computer_targets。"
        "如果返回 targets: 0（终端或未开无障碍的 Chrome 等），退回截图+computer_zoom 的坐标路线，不要反复获取。"
        "若工具返回 stale_observation 或 ref 失效，说明屏幕或观察帧已变化，系统会补发最新截图，请按新图重新规划，不要沿用旧坐标。\n\n"
        "安全：删除文件、发送消息、支付、修改系统设置、关闭有未保存内容的窗口等高风险操作，必须先口头向用户确认；"
        "绝不替用户输入密码、验证码或访问凭据。"
    )


QWEN_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "computer_targets",
            "description": (
                "只读获取当前聚焦窗口的可访问性元素列表（按钮、输入框、菜单项、链接等），"
                "返回 ref、role、name、center_norm；用于 computer_click(ref=...)。"
                "不点击、不改变屏幕；若当前窗口未暴露无障碍元素会明确返回 targets: 0。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "最多返回多少个元素，默认 60，上限 120"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_zoom",
            "description": (
                "只读放大当前截图的一块区域，返回高分辨率局部图；不点击、不改变屏幕。"
                "矩形使用相对当前截图的 0..1000 归一化坐标；放大后下一次工具调用的坐标都相对放大图，"
                "系统会自动换算。每次任务最多 3 次。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "矩形左上角 x，0..1000"},
                    "y": {"type": "integer", "description": "矩形左上角 y，0..1000"},
                    "width": {"type": "integer", "description": "矩形宽度（0..1000），至少 40"},
                    "height": {"type": "integer", "description": "矩形高度（0..1000），至少 40"},
                },
                "required": ["x", "y", "width", "height"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_click",
            "description": (
                "点击鼠标：优先用 computer_targets 返回的 ref（如 ref=\"t3\"）；"
                "也可以用最近一张屏幕截图的 0..1000 归一化坐标 (x, y)。ref 与坐标二选一。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "description": 'computer_targets 返回的元素引用，如 "t3"'},
                    "x": {"type": "integer", "description": "0..1000 横坐标（0=最左，1000=最右）"},
                    "y": {"type": "integer", "description": "0..1000 纵坐标（0=最上，1000=最下）"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "鼠标按键，默认 left"},
                    "double_click": {"type": "boolean", "description": "true 表示双击"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_drag",
            "description": "用 0..1000 归一化坐标拖拽鼠标。",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_x": {"type": "integer"},
                    "start_y": {"type": "integer"},
                    "end_x": {"type": "integer"},
                    "end_y": {"type": "integer"},
                },
                "required": ["start_x", "start_y", "end_x", "end_y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_scroll",
            "description": "在指定位置或屏幕中心滚动鼠标滚轮。",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "pages": {"type": "number", "description": "滚动页数，默认 1"},
                    "x": {"type": "integer", "description": "可选，0..1000 横坐标"},
                    "y": {"type": "integer", "description": "可选，0..1000 纵坐标"},
                },
                "required": ["direction"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_type",
            "description": "向当前获得焦点的输入框输入一段文本。",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "要输入的文本"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_key",
            "description": "向当前焦点窗口发送一个按键或组合键。",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string", "description": '如 "Enter"、"Tab"、"Escape"、"Ctrl+L"、"Alt+Tab"'}},
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_list_windows",
            "description": "列出当前桌面上的窗口（id、应用、标题、是否聚焦、工作区）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_activate_window",
            "description": "激活指定 window_id 的窗口，并切换到它所在的工作区。",
            "parameters": {
                "type": "object",
                "properties": {"window_id": {"type": "integer", "description": "computer_list_windows 返回的窗口 id"}},
                "required": ["window_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_open_app",
            "description": "启动一个本机应用（按应用名或可执行文件名）。",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "应用名称，如 Chrome、Terminal、微信"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_open_url",
            "description": (
                "用默认浏览器打开一个网址。每个任务里同一个 URL 只调用一次；"
                "重复调用不会新开标签页，并会返回错误。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "完整 URL 或域名"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "computer_wait",
            "description": "等待若干秒，让界面刷新。",
            "parameters": {
                "type": "object",
                "properties": {"seconds": {"type": "number", "description": "等待秒数，0.1 到 5"}},
                "required": ["seconds"],
            },
        },
    },
]


def build_qwen_session_update(cfg: LLMConfig) -> dict[str, Any]:
    vad_type = sanitize_ascii_field(getattr(cfg, "turn_detection_type", "") or "") or "server_vad"
    turn_detection: dict[str, Any] = {
        "type": vad_type,
        # Turn-taking is decided by QwenRealtimeController so it can ignore
        # short acknowledgements and short-circuit stop words before cancelling.
        "create_response": False,
        "interrupt_response": False,
        "threshold": float(getattr(cfg, "turn_detection_threshold", 0.5)),
        "silence_duration_ms": int(getattr(cfg, "turn_detection_silence_ms", 1500)),
        "prefix_padding_ms": int(getattr(cfg, "turn_detection_prefix_padding_ms", 500)),
    }
    if vad_type.startswith("semantic_vad"):
        eagerness = sanitize_ascii_field(getattr(cfg, "semantic_vad_eagerness", "") or "") or "low"
        turn_detection["eagerness"] = eagerness
    session: dict[str, Any] = {
        "modalities": ["text", "audio"],
        "input_audio_format": "pcm16",
        "output_audio_format": "pcm24",
        "instructions": build_qwen_system_prompt(),
        "tools": QWEN_TOOL_SPECS,
        "tool_choice": "auto",
        "turn_detection": turn_detection,
        "input_audio_transcription": {"model": "gummy-realtime-v1", "language": "zh"},
    }
    voice = sanitize_ascii_field(getattr(cfg, "voice", "") or "")
    if voice:
        session["voice"] = voice
    return session


class QwenAudioPlayer:
    """Stream PCM16 24 kHz chunks into local `paplay` (falling back to `aplay`)."""

    def __init__(self, rate: int = QWEN_OUTPUT_RATE) -> None:
        self.rate = rate
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[Any] | None = None
        self._stopped = False
        self._finished = False
        self._first_feed_at: float | None = None
        self._total_bytes = 0
        self.done = asyncio.Event()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="qwen-audio-player")

    @staticmethod
    def _command(rate: int) -> list[str] | None:
        if shutil.which("paplay"):
            return ["paplay", "--raw", "--format=s16le", "--rate", str(rate), "--channels=1"]
        if shutil.which("aplay"):
            return ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(rate), "-c", "1"]
        return None

    async def _run(self) -> None:
        cmd = self._command(self.rate)
        if cmd is None:
            print("[QWEN] 未找到 paplay / aplay，无法播放助手语音（文字字幕仍可用）", flush=True)
            self.done.set()
            return
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            while True:
                data = await self._queue.get()
                if data is None:
                    break
                if self._stopped or self._proc.stdin is None:
                    break
                self._proc.stdin.write(data)
                await self._proc.stdin.drain()
            if self._proc.stdin is not None:
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass
            await self._proc.wait()
        except asyncio.CancelledError:
            return
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            print(f"[QWEN] 语音播放异常：{exc}", flush=True)
        finally:
            self.done.set()

    async def feed(self, pcm: bytes) -> None:
        if self._stopped or not pcm:
            return
        if self._first_feed_at is None:
            self._first_feed_at = time.monotonic()
        self._total_bytes += len(pcm)
        self._queue.put_nowait(pcm)

    def is_playing(self) -> bool:
        return not self._stopped and not self.done.is_set()

    def played_estimate(self) -> float:
        if self._first_feed_at is None:
            return 0.0
        generated = self._total_bytes / (self.rate * 2)
        return min(generated, max(0.0, time.monotonic() - self._first_feed_at))

    async def finish(self) -> None:
        if self._stopped or self._finished:
            return
        self._finished = True
        self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(self.done.wait(), timeout=60.0)
        except TimeoutError:
            await self.stop()

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.8)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        self.done.set()


def _list_linux_windows() -> str:
    niri = shutil.which("niri")
    if niri:
        try:
            out = subprocess.check_output(
                [niri, "msg", "--json", "windows"], timeout=2.5, stderr=subprocess.DEVNULL
            )
            wins = json.loads(out)
            rows: list[dict[str, Any]] = []
            for w in wins if isinstance(wins, list) else []:
                if not isinstance(w, dict):
                    continue
                rows.append(
                    {
                        "id": w.get("id"),
                        "app": w.get("app_id") or "",
                        "title": str(w.get("title") or "")[:120],
                        "focused": bool(w.get("is_focused")),
                        "workspace": w.get("workspace_id"),
                    }
                )
            return json.dumps(rows, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return f"error: niri window list failed: {exc}"
    if shutil.which("wmctrl"):
        try:
            out = subprocess.check_output(["wmctrl", "-l"], timeout=2.0, stderr=subprocess.DEVNULL)
            return out.decode("utf-8", errors="replace") or "(no windows)"
        except Exception as exc:  # noqa: BLE001
            return f"error: wmctrl window list failed: {exc}"
    return "error: no supported window manager helper (need niri or wmctrl)"


def _activate_linux_window(window_id: Any) -> str:
    niri = shutil.which("niri")
    if niri:
        try:
            wid = int(window_id)
            subprocess.check_output(
                [niri, "msg", "action", "focus-window", "--id", str(wid)],
                timeout=2.5,
                stderr=subprocess.DEVNULL,
            )
            return f"activated window {wid}"
        except Exception as exc:  # noqa: BLE001
            return f"error: activate window failed: {exc}"
    return "error: activate_window currently requires niri"


def _browser_active_title() -> str:
    """Return the focused browser window title, or the first browser title found."""
    niri = shutil.which("niri")
    if not niri:
        return ""
    try:
        out = subprocess.check_output(
            [niri, "msg", "--json", "windows"], timeout=2.5, stderr=subprocess.DEVNULL
        )
        wins = json.loads(out)
    except Exception:  # noqa: BLE001
        return ""
    browser_titles: list[str] = []
    for w in wins if isinstance(wins, list) else []:
        if not isinstance(w, dict):
            continue
        app = str(w.get("app_id") or "").lower()
        if "chrome" not in app and "chromium" not in app and "firefox" not in app:
            continue
        title = str(w.get("title") or "").strip()
        if not title:
            continue
        if w.get("is_focused"):
            return title[:160]
        browser_titles.append(title[:160])
    return browser_titles[0] if browser_titles else ""


_ACK_WORDS = {
    "嗯", "嗯嗯", "恩", "哦", "噢", "喔", "好", "好的", "好滴", "好嘞", "行", "行吧",
    "可以", "对", "对的", "是", "是的", "继续", "好继续", "没事", "没问题", "行行",
    "ok", "okay", "yes", "yeah", "yep", "sure", "uh", "hmm", "嗯好", "那好", "那就好",
}
def _normalize_short_utterance(text: str) -> str:
    return re.sub(r"[\s，。！？、,.!?~～…:：;；\"'“”‘’()（）]+", "", text or "").lower()


def _is_ack_word(text: str) -> bool:
    cleaned = _normalize_short_utterance(text)
    return bool(cleaned) and (cleaned in _ACK_WORDS or cleaned in {"嗯", "哦", "好", "行", "对", "是"})


def _is_ack_prefix(text: str) -> bool:
    cleaned = _normalize_short_utterance(text)
    if not cleaned:
        return False
    return any(word.startswith(cleaned) for word in _ACK_WORDS)


def _has_stop_word(text: str) -> bool:
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return False
    normalized = _normalize_short_utterance(cleaned)
    tokens = (
        "停止", "停下", "停一下", "暂停", "取消", "住手", "别做了", "不用了", "不要了", "算了",
        "停", "stop", "cancel", "pause",
    )
    return any(token in normalized for token in tokens)


def _window_snapshot() -> dict[str, Any]:
    """Small focused-window snapshot used to verify actions changed something."""
    niri = shutil.which("niri")
    if not niri:
        return {}
    try:
        out = subprocess.check_output(
            [niri, "msg", "--json", "windows"], timeout=1.5, stderr=subprocess.DEVNULL
        )
        wins = json.loads(out)
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(wins, list):
        return {}
    focused = next((w for w in wins if isinstance(w, dict) and w.get("is_focused")), None)
    return {
        "focused_id": focused.get("id") if focused else None,
        "focused_title": str(focused.get("title") or "")[:120] if focused else "",
        "focused_app": str(focused.get("app_id") or "") if focused else "",
        "count": len(wins),
    }


def _decode_frame_thumb(frame: ScreenFrame | None, size: tuple[int, int] = (160, 100)) -> Image.Image | None:
    if frame is None or not frame.jpeg_bytes:
        return None
    try:
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
            rgb = im.convert("RGB")
            resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
            return rgb.resize(size, resample)
    except Exception:  # noqa: BLE001
        return None


def _frame_fingerprint(frame: ScreenFrame | None) -> str:
    """Coarse, JPEG-noise-resistant visual fingerprint for duplicate-action detection."""
    thumb = _decode_frame_thumb(frame, (64, 40))
    if thumb is None:
        return ""
    gray = thumb.convert("L").tobytes()
    quantized = bytes((p >> 3) for p in gray)
    return hashlib.sha1(quantized).hexdigest()[:16]


def _compare_frames(before: ScreenFrame | None, after: ScreenFrame | None) -> tuple[bool | None, dict[str, float]]:
    a = _decode_frame_thumb(before)
    b = _decode_frame_thumb(after)
    if a is None or b is None:
        return None, {}
    diff = ImageChops.difference(a, b)
    r, g, bl = diff.split()
    peak = ImageChops.lighter(ImageChops.lighter(r, g), bl)
    mask = peak.point(lambda p: 255 if p > 12 else 0)
    hist = mask.histogram()
    pixels = max(1, a.width * a.height)
    changed_ratio = hist[255] / pixels
    mean_abs = sum(ImageStat.Stat(diff).mean) / 3.0
    changed = changed_ratio > 0.0004 or mean_abs > 0.25
    return changed, {"changed_ratio": round(changed_ratio, 4), "mean_abs_diff": round(mean_abs, 2)}


def _make_zoom_frame(base_frame: ScreenFrame, rect_px: tuple[int, int, int, int]) -> ScreenFrame | None:
    left, top, width, height = rect_px
    try:
        with Image.open(io.BytesIO(base_frame.jpeg_bytes)) as im:
            rgb = im.convert("RGB")
            crop_w = min(rgb.width - left, width)
            crop_h = min(rgb.height - top, height)
            if crop_w <= 4 or crop_h <= 4:
                return None
            cropped = rgb.crop((left, top, left + crop_w, top + crop_h))
            target_w = min(1536, max(1024, crop_w * 2))
            scale = target_w / crop_w
            target_h = max(64, int(round(crop_h * scale)))
            # Cap the long edge so huge panoramic crops stay compact.
            if target_h > 1536:
                shrink = 1536 / target_h
                target_w = max(64, int(round(target_w * shrink)))
                target_h = 1536
            up = cropped.resize((target_w, target_h), getattr(getattr(Image, "Resampling", Image), "LANCZOS"))
            buf = io.BytesIO()
            up.save(buf, format="JPEG", quality=86, optimize=True)
            return ScreenFrame(
                jpeg_bytes=buf.getvalue(),
                width=target_w,
                height=target_h,
                seq=base_frame.seq + 1,
            )
    except Exception:  # noqa: BLE001
        return None


def _crop_frame_norm(frame: ScreenFrame, roi_norm: list[float]) -> ScreenFrame | None:
    """Crop a normalized (0..1000) region out of a frame, preserving its pixels."""
    if not frame.jpeg_bytes or not isinstance(roi_norm, list) or len(roi_norm) != 4:
        return None
    try:
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            x0 = int(round(max(0.0, min(1000.0, float(roi_norm[0]))) / 1000.0 * w))
            y0 = int(round(max(0.0, min(1000.0, float(roi_norm[1]))) / 1000.0 * h))
            rw = int(round(max(4.0, float(roi_norm[2])) / 1000.0 * w))
            rh = int(round(max(4.0, float(roi_norm[3])) / 1000.0 * h))
            x1 = min(w, x0 + rw)
            y1 = min(h, y0 + rh)
            if x1 - x0 < 4 or y1 - y0 < 4:
                return None
            cropped = rgb.crop((x0, y0, x1, y1))
            buf = io.BytesIO()
            cropped.save(buf, format="JPEG", quality=82)
            return ScreenFrame(
                jpeg_bytes=buf.getvalue(),
                width=cropped.width,
                height=cropped.height,
                seq=frame.seq,
            )
    except Exception:  # noqa: BLE001
        return None


class QwenRealtimeController:
    """Protocol/session controller for Qwen Omni Realtime behind `RealtimeSessionBridge`."""

    def __init__(
        self,
        *,
        cfg_getter: Callable[[], LLMConfig],
        coord_space_getter: Callable[[], str],
        max_steps_getter: Callable[[], int],
        latest_frame_getter: Callable[[], ScreenFrame | None],
        fresh_frame_capturer: Callable[[int], Awaitable[ScreenFrame | None]],
        action_executor: Callable[[ActionCommand, ScreenFrame | None], Awaitable[ActionResult]],
        norm_cmd_converter: Callable[[ActionCommand, ScreenFrame | None, str], ActionCommand],
        event_emitter: Callable[..., Awaitable[None]],
        label_setter: Callable[[str, str | None], Awaitable[None]],
        task_opener: Callable[[str], Awaitable[None]],
        task_closer: Callable[[str, str], Awaitable[None]],
        send_json: Callable[[dict[str, Any]], Awaitable[bool]],
        notify_session_ready: Callable[[], None],
        on_ttft_ms: Callable[[float], None],
    ) -> None:
        self._get_cfg = cfg_getter
        self._get_coord_space = coord_space_getter
        self._get_max_steps = max_steps_getter
        self._get_latest_frame = latest_frame_getter
        self._capture_fresh = fresh_frame_capturer
        self._execute_action = action_executor
        self._convert_cmd = norm_cmd_converter
        self._emit = event_emitter
        self._set_label = label_setter
        self._open_task = task_opener
        self._close_task = task_closer
        self._send_json = send_json
        self._notify_ready_event = notify_session_ready
        self._on_ttft = on_ttft_ms

        self.ready = False
        self.last_ttft_ms: float | None = None
        self._event_serial = 0
        self._connection_gen = 0
        self._turn_gen = 0
        self._user_speaking = False
        self._audio_primed = False
        self._last_audio_at = 0.0
        self._last_frame_at = 0.0
        self._last_frame_seq = -1
        self._turn_t0 = 0.0
        self._speech_stopped_at: float | None = None
        self._response_started_at: float | None = None
        self._response_active = False
        self._response_cancelled = False
        self._response_index = 0
        self._text_mode = False
        self._first_audio_logged = False
        self._task_open = False
        self._tool_busy = False
        self._step_count = 0
        self._last_user_text = ""
        self._last_user_source = ""
        self._readonly_request = False
        self._ambiguous_voice = False
        self._tool_call_counts: dict[str, int] = {}
        self._opened_urls: set[str] = set()
        self._tool_locked = False
        self._zoom_base_frame: ScreenFrame | None = None
        self._zoom_rect_px: tuple[int, int, int, int] | None = None
        self._zoom_count = 0
        self._mutating_actions = 0
        self._no_change_streak = 0
        self._last_action_change: bool | None = None
        self._action_evidence: list[dict[str, Any]] = []
        self._completion_nudges = 0
        self._observation_streak = 0
        self._speech_started_at: float | None = None
        self._busy_at_speech_start = False
        self._speech_grace_task: asyncio.Task[Any] | None = None
        self._speech_preempted = False
        self._stop_word_handled = False
        self._utterance_is_ack = False
        self._player: QwenAudioPlayer | None = None
        self._tool_task: asyncio.Task[Any] | None = None
        self._user_transcript: list[str] = []
        self._assistant_transcript: list[str] = []
        self._assistant_text: list[str] = []
        self._final_transcript = ""
        self._target_registry: dict[str, dict[str, Any]] = {}
        self._obs_frame: ScreenFrame | None = None
        self._obs_anchor: ScreenFrame | None = None
        self._obs_at = 0.0
        self._obs_ws: dict[str, Any] = {}
        self._half_duplex = os.environ.get("SKYDIVE_QWEN_MUTE_WHILE_SPEAKING", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

    # ------------------------------------------------------------------ transport
    def on_connected(self) -> None:
        self._connection_gen += 1
        self.ready = False
        self._audio_primed = False
        self._last_audio_at = 0.0
        self._last_frame_at = 0.0
        self._last_frame_seq = -1
        self._user_speaking = False
        self._response_active = False
        self._response_cancelled = False
        self._text_mode = False
        self._first_audio_logged = False
        self._user_transcript = []
        self._assistant_transcript = []
        self._assistant_text = []
        self._final_transcript = ""
        self._tool_call_counts = {}
        self._opened_urls = set()
        self._tool_locked = False
        self._clear_targets()
        self._obs_frame = None
        self._obs_anchor = None
        self._obs_at = 0.0
        self._obs_ws = {}
        self._clear_zoom()
        self._zoom_count = 0
        self._mutating_actions = 0
        self._no_change_streak = 0
        self._last_action_change = None
        self._action_evidence = []
        self._completion_nudges = 0
        self._observation_streak = 0
        self._speech_started_at = None
        self._busy_at_speech_start = False
        self._speech_preempted = False
        self._stop_word_handled = False
        self._utterance_is_ack = False
        self._cancel_speech_grace()
        self.last_ttft_ms = None
        self._turn_t0 = 0.0
        self._speech_stopped_at = None
        self._response_started_at = None
        if self._task_open:
            self._task_open = False
            asyncio.create_task(self._close_task("stopped", "reconnected"))

    async def send_session_update(self) -> None:
        await self._send_session_update(text_only=False)

    async def _send_session_update(self, *, text_only: bool) -> None:
        session = build_qwen_session_update(self._get_cfg())
        if text_only:
            session["modalities"] = ["text"]
            session["turn_detection"] = None
            session["input_audio_transcription"] = None
        await self._send({"type": "session.update", "session": session})

    async def _set_text_mode(self, enabled: bool) -> None:
        """切换实时会话的输出模态；文本输入用纯文本响应，避免生成无用音频。"""
        if self._text_mode == enabled:
            return
        self._text_mode = enabled
        await self._send_session_update(text_only=enabled)

    async def _send(self, obj: dict[str, Any]) -> bool:
        self._event_serial += 1
        obj.setdefault("event_id", f"evt_{int(time.time() * 1000)}_{self._event_serial}")
        ok = await self._send_json(obj)
        return bool(ok)

    async def consume(self, ws: Any) -> None:
        async for raw in ws:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            try:
                await self._on_event(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"[QWEN] event {ev.get('type')} handler error: {exc}", flush=True)

    async def on_disconnected(self) -> None:
        await self.cancel_current("connection_closed")
        self.ready = False
        self._notify_ready_event()

    async def aclose(self) -> None:
        self._connection_gen += 1
        await self.cancel_current("closed")
        self.ready = False

    # ------------------------------------------------------------------ audio / frames
    async def push_audio_pcm16(self, pcm16: bytes, *, force_silence: bool = False) -> None:
        if not pcm16:
            return
        if self._text_mode and not force_silence:
            return
        if self._half_duplex and self._is_playing():
            pcm16 = b"\x00" * len(pcm16)
        elif force_silence:
            pcm16 = b"\x00" * len(pcm16)
        self._audio_primed = True
        self._last_audio_at = time.monotonic()
        await self._send(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm16).decode("ascii")}
        )

    async def _append_silence(self, seconds: float = 0.12) -> None:
        pcm = b"\x00" * max(2, int(QWEN_INPUT_RATE * seconds) * 2)
        await self.push_audio_pcm16(pcm, force_silence=True)

    def _prepare_image(self, jpeg: bytes) -> bytes | None:
        if len(jpeg) <= QS_MAX_IMAGE_BYTES:
            return jpeg
        try:
            with Image.open(io.BytesIO(jpeg)) as im:
                rgb = im.convert("RGB")
        except Exception:
            return jpeg if len(jpeg) <= 190_000 else None
        for quality in (80, 65, 50, 40, 32):
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            out = buf.getvalue()
            if len(out) <= QS_MAX_IMAGE_BYTES:
                return out
        for scale in (0.85, 0.7, 0.55):
            resized = rgb.resize((max(64, int(rgb.width * scale)), max(64, int(rgb.height * scale))))
            for quality in (70, 50, 35):
                buf = io.BytesIO()
                resized.save(buf, format="JPEG", quality=quality, optimize=True)
                out = buf.getvalue()
                if len(out) <= QS_MAX_IMAGE_BYTES:
                    return out
        return None

    async def _send_frame_now(
        self,
        frame: ScreenFrame | None,
        *,
        anchor_frame: ScreenFrame | None = None,
    ) -> bool:
        if frame is None or not frame.jpeg_bytes:
            return False
        data = self._prepare_image(frame.jpeg_bytes)
        if data is None:
            print("[QWEN] screenshot could not be compressed below 170KB; skipped", flush=True)
            return False
        if not self._audio_primed or (time.monotonic() - self._last_audio_at) > 0.25:
            await self._append_silence(0.12)
        ok = await self._send(
            {"type": "input_image_buffer.append", "image": base64.b64encode(data).decode("ascii")}
        )
        if ok:
            self._last_frame_at = time.monotonic()
            self._last_frame_seq = frame.seq
            self._obs_frame = frame
            self._obs_anchor = anchor_frame or frame
            self._obs_at = self._last_frame_at
            self._obs_ws = await asyncio.to_thread(_window_snapshot)
        return ok

    async def _send_latest_frame(self, *, force_fresh: bool = False) -> bool:
        self._clear_zoom()
        frame = self._get_latest_frame()
        if force_fresh:
            try:
                seq = (frame.seq + 1) if frame is not None else 0
                fresh = await self._capture_fresh(seq)
                if fresh is not None:
                    frame = fresh
            except Exception as exc:  # noqa: BLE001
                print(f"[QWEN] fresh frame capture failed: {exc}", flush=True)
        return await self._send_frame_now(frame)

    async def _capture_region_frame(
        self, seq: int, region_norm: list[float]
    ) -> ScreenFrame | None:
        """Ask the client for a native-resolution capture of a full-screen normalized region."""
        fn: Any = self._capture_fresh
        try:
            return await fn(seq, region_norm=region_norm, timeout_s=0.8)
        except TypeError:
            return None
        except Exception as exc:  # noqa: BLE001
            print(f"[QWEN] native region capture failed: {exc}", flush=True)
            return None

    async def push_frame(self, frame: ScreenFrame, change_ratio: float = 0.0) -> None:
        if frame is None or not self.ready or not self._audio_primed:
            return
        # Keep the model's zoomed view stable until its next explicit action.
        if self._zoom_rect_px is not None:
            return
        now = time.monotonic()
        if self._user_speaking:
            min_interval = 0.9
        elif self._task_open or self._response_active or self._tool_busy:
            min_interval = 1.5
        else:
            return
        if now - self._last_frame_at < min_interval:
            return
        await self._send_frame_now(frame)

    # ------------------------------------------------------------------ turns and tasks
    def _clear_zoom(self) -> None:
        self._zoom_base_frame = None
        self._zoom_rect_px = None

    def _clear_targets(self) -> None:
        self._target_registry.clear()

    def _cancel_speech_grace(self) -> None:
        task = self._speech_grace_task
        self._speech_grace_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _is_playing(self) -> bool:
        return self._player is not None and self._player.is_playing()

    async def _stop_player(self) -> None:
        player = self._player
        self._player = None
        if player is not None:
            await player.stop()

    async def _cancel_tool_task(self) -> None:
        task = self._tool_task
        self._tool_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._tool_busy = False

    async def _close_open_task(self, outcome: str, reason: str) -> None:
        if not self._task_open:
            return
        self._task_open = False
        try:
            await self._close_task(outcome, reason)
        except Exception as exc:  # noqa: BLE001
            print(f"[QWEN] close task failed: {exc}", flush=True)
        if self._text_mode:
            await self._set_text_mode(False)

    async def cancel_current(self, reason: str = "user_stop") -> None:
        self._turn_gen += 1
        self._cancel_speech_grace()
        self._clear_zoom()
        self._response_cancelled = True
        if self._response_active:
            await self._send({"type": "response.cancel"})
        self._response_active = False
        await self._cancel_tool_task()
        await self._stop_player()
        await self._close_open_task("cancelled", reason)
        if self._text_mode:
            await self._set_text_mode(False)

    async def submit_text(self, goal: str, *, text_only: bool = False) -> bool:
        if not await self._ensure_ws_ready():
            await self._emit("error", code="qwen", message="无法连接 Qwen Realtime WebSocket。")
            return False
        self._note_user_turn(goal, "text")
        await self.cancel_current("superseded_by_new_input")
        if text_only:
            await self._set_text_mode(True)
        self._turn_gen += 1
        self._response_cancelled = False
        self._step_count = 0
        self._task_open = True
        await self._open_task(goal)
        await self._set_label("Working", "Action")
        await self._emit("live.transcript", role="user", text=goal, final=True)
        await self._send_latest_frame(force_fresh=True)
        model_text = goal
        if text_only:
            model_text = (
                "（这是用户从顶栏输入框直接发送的文字，拼写准确、不是语音转写，也确实是在要求你执行；"
                "不要把“太短、含糊、转写不完整”作为拒绝理由。）\n" + goal
            )
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": model_text}],
                },
            }
        )
        response_req: dict[str, Any] = {"type": "response.create"}
        if text_only:
            response_req["response"] = {"modalities": ["text"]}
        await self._send(response_req)
        return True

    async def _ensure_ws_ready(self) -> bool:
        # The bridge calls us only after ensure_connected(); ready reflects session.updated.
        return self.ready

    # ------------------------------------------------------------------ tool execution
    _READONLY_RE = re.compile(
        r"(?:列出|看看|看一下|显示|告诉我|有哪些|哪些|什么).{0,16}(?:窗口|屏幕|桌面)"
        r"|(?:窗口|屏幕|桌面).{0,16}(?:有哪些|哪些|有什么|什么|列出|显示)"
        r"|不要(?:点击|操作|输入|修改|执行|打开)"
        r"|只(?:汇报|描述|回答|看看|观察)"
    )
    _MUTATING_TOOLS = {
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type",
        "key",
        "press",
        "hotkey",
        "open_app",
        "open_url",
        "activate_window",
        "wait",
    }
    _ACTION_REQUEST_RE = re.compile(
        r"(?:打开|点击|点一下|点开|右键|左键|双击|输入|打字|搜索|查找|找到|发送|提交|按一下|按下|跳转|访问|"
        r"拖拽|拖动|滚动|关闭|切换到|运行|执行|启动|下载|上传|新建|创建|修改|调整|播放|最大化|最小化|"
        r"全屏|转发|转给|发给|发到|登录|填写|粘贴|复制|保存|删除|open|click|type|"
        r"search|find|send|submit|scroll|drag|launch|visit|go\s*to|press|switch)",
        re.IGNORECASE,
    )
    _INFO_QUESTION_RE = re.compile(r"(?:怎么|如何|为什么|为啥|是什么|什么意思|请问)")

    def _note_user_turn(self, text: str, source: str) -> None:
        """记住用户本轮的话并重置安全护栏状态。"""
        cleaned = (text or "").strip()
        self._last_user_text = cleaned
        self._last_user_source = source
        self._tool_call_counts = {}
        self._opened_urls = set()
        self._tool_locked = False
        self._clear_targets()
        self._obs_frame = None
        self._obs_anchor = None
        self._obs_at = 0.0
        self._obs_ws = {}
        self._clear_zoom()
        self._zoom_count = 0
        self._mutating_actions = 0
        self._no_change_streak = 0
        self._last_action_change = None
        self._action_evidence = []
        self._completion_nudges = 0
        self._observation_streak = 0
        self._readonly_request = bool(self._READONLY_RE.search(cleaned))
        compact = re.sub(r"[\s，。！？、,.!?~～…:：;；\"'“”‘’()（）]+", "", cleaned)
        self._ambiguous_voice = source == "voice" and len(compact) <= 3
        if self._readonly_request or self._ambiguous_voice:
            print(
                f"[QWEN] guard: source={source} readonly={self._readonly_request} "
                f"ambiguous={self._ambiguous_voice} text={cleaned[:80]}",
                flush=True,
            )

    def _build_action_command(self, name: str, args: dict[str, Any]) -> ActionCommand | None:
        raw = name[len("computer_"):] if name.startswith("computer_") else name
        try:
            if raw in ("click", "double_click", "right_click"):
                x, y = float(args["x"]), float(args["y"])
                if args.get("double_click") is True or raw == "double_click":
                    return ActionCommand(verb="double_click", args={"x": x, "y": y}, raw=f"double_click {x} {y}")
                button = str(args.get("button") or "left").lower()
                if raw == "right_click" or button == "right":
                    return ActionCommand(verb="right_click", args={"x": x, "y": y}, raw=f"right_click {x} {y}")
                return ActionCommand(
                    verb="click",
                    args={"x": x, "y": y, "button": button},
                    raw=f"click {x} {y} {button}",
                )
            if raw == "drag":
                vals = (float(args["start_x"]), float(args["start_y"]), float(args["end_x"]), float(args["end_y"]))
                return ActionCommand(
                    verb="drag",
                    args={"x1": vals[0], "y1": vals[1], "x2": vals[2], "y2": vals[3]},
                    raw="drag {0} {1} {2} {3}".format(*vals),
                )
            if raw == "scroll":
                direction = str(args.get("direction") or "down").lower()
                try:
                    pages = float(args.get("pages") or 1.0)
                except (TypeError, ValueError):
                    pages = 1.0
                ticks = max(1, min(20, int(round(abs(pages) * 3))))
                dx = -ticks if direction == "left" else (ticks if direction == "right" else 0)
                dy = -ticks if direction == "up" else (ticks if direction == "down" else 0)
                x = float(args.get("x", 500))
                y = float(args.get("y", 500))
                return ActionCommand(
                    verb="scroll",
                    args={"x": x, "y": y, "dx": dx, "dy": dy},
                    raw=f"scroll {x} {y} {dx} {dy}",
                )
            if raw == "type":
                text = str(args.get("text", ""))
                if not text:
                    return None
                return ActionCommand(verb="type", args={"text": text}, raw=f'type "{text}"')
            if raw in ("key", "press", "hotkey"):
                key = str(args.get("key", "")).strip()
                keys = [k.strip().lower() for k in key.split("+") if k.strip()]
                if not keys:
                    return None
                return ActionCommand(verb="press", args={"keys": keys}, raw=f"press {'+'.join(keys)}")
            if raw in ("open_app", "open_url"):
                field = "name" if raw == "open_app" else "url"
                val = str(args.get(field, "")).strip()
                if not val:
                    return None
                return ActionCommand(verb=raw, args={"text": val}, raw=f'{raw} "{val}"')
        except (KeyError, TypeError, ValueError):
            return None
        return None

    def _zoom_frame_dims(self, frame: ScreenFrame) -> tuple[int, int]:
        try:
            with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
                return im.width, im.height
        except Exception:  # noqa: BLE001
            return max(1, frame.width), max(1, frame.height)

    def _unzoom_args(self, raw: str, args: dict[str, Any]) -> tuple[dict[str, Any], ScreenFrame | None]:
        """Map coordinates relative to the active zoom view back to the full base frame."""
        if self._zoom_rect_px is None or self._zoom_base_frame is None:
            return args, None
        if raw in ("click", "double_click", "right_click"):
            coord_keys = ("x", "y")
        elif raw == "drag":
            coord_keys = ("start_x", "start_y", "end_x", "end_y")
        elif raw == "scroll":
            coord_keys = ("x", "y")
            args = dict(args)
            args.setdefault("x", 500)
            args.setdefault("y", 500)
        else:
            return args, None
        left, top, cw, ch = self._zoom_rect_px
        base_w, base_h = self._zoom_frame_dims(self._zoom_base_frame)
        out = dict(args)
        spans = {"x": (left, cw, base_w), "y": (top, ch, base_h)}
        axis_for = {
            "x": "x", "y": "y", "start_x": "x", "start_y": "y", "end_x": "x", "end_y": "y",
        }
        for key in coord_keys:
            if key not in out:
                continue
            try:
                val = float(out[key])
            except (TypeError, ValueError):
                continue
            axis = axis_for[key]
            offset, span, extent = spans[axis]
            clamped = max(0.0, min(1000.0, val))
            px = offset + (clamped / 1000.0) * span
            out[key] = round(px / max(1, extent) * 1000.0, 2)
        return out, self._zoom_base_frame

    async def _execute_zoom(self, args: dict[str, Any]) -> str:
        if self._zoom_count >= QS_MAX_ZOOM_PER_TASK:
            return f"error: zoom limit reached ({QS_MAX_ZOOM_PER_TASK} per task); use the latest screenshot"
        try:
            x = float(args.get("x", 0))
            y = float(args.get("y", 0))
            w = float(args.get("width", args.get("w", 0)))
            h = float(args.get("height", args.get("h", 0)))
        except (TypeError, ValueError):
            return "error: zoom requires numeric x, y, width, height in 0..1000"
        x = max(0.0, min(1000.0, x))
        y = max(0.0, min(1000.0, y))
        w = max(float(QS_MIN_ZOOM_SPAN), min(1000.0 - x, w))
        h = max(float(QS_MIN_ZOOM_SPAN), min(1000.0 - y, h))
        if w < QS_MIN_ZOOM_SPAN or h < QS_MIN_ZOOM_SPAN:
            return "error: zoom rectangle too small or outside 0..1000"
        base_frame = self._zoom_base_frame or self._get_latest_frame()
        if base_frame is None:
            return "error: no current screenshot to zoom"
        base_w, base_h = self._zoom_frame_dims(base_frame)
        if self._zoom_rect_px is not None:
            old_left, old_top, old_w, old_h = self._zoom_rect_px
            left = old_left + (x / 1000.0) * old_w
            top = old_top + (y / 1000.0) * old_h
            cw = (w / 1000.0) * old_w
            ch = (h / 1000.0) * old_h
        else:
            left = (x / 1000.0) * base_w
            top = (y / 1000.0) * base_h
            cw = (w / 1000.0) * base_w
            ch = (h / 1000.0) * base_h
        rect_px = (
            max(0, min(base_w - 5, int(round(left)))),
            max(0, min(base_h - 5, int(round(top)))),
            max(5, min(base_w, int(round(cw)))),
            max(5, min(base_h, int(round(ch)))),
        )
        left_px, top_px, cw_px, ch_px = rect_px
        norm_rect = [
            round(left_px / base_w * 1000, 1),
            round(top_px / base_h * 1000, 1),
            round(cw_px / base_w * 1000, 1),
            round(ch_px / base_h * 1000, 1),
        ]
        latest = self._get_latest_frame()
        req_seq = max(
            base_frame.seq,
            self._last_frame_seq,
            latest.seq if latest is not None else 0,
        ) + 1
        zoom_frame = await self._capture_region_frame(req_seq, norm_rect)
        native_zoom = zoom_frame is not None and bool(zoom_frame.jpeg_bytes)
        if not native_zoom:
            zoom_frame = _make_zoom_frame(base_frame, rect_px)
        if zoom_frame is None:
            return "error: could not crop/zoom the current screenshot"
        ok = await self._send_frame_now(zoom_frame, anchor_frame=base_frame)
        if not ok:
            return "error: failed to send zoomed view to model"
        self._zoom_base_frame = base_frame
        self._zoom_rect_px = rect_px
        self._zoom_count += 1
        self._clear_targets()
        print(
            f"[QWEN] zoom {self._zoom_count}/{QS_MAX_ZOOM_PER_TASK} rect_px={rect_px} "
            f"full={norm_rect} native={native_zoom} out={zoom_frame.width}x{zoom_frame.height}",
            flush=True,
        )
        return (
            f"ok: zoomed view active ({self._zoom_count}/{QS_MAX_ZOOM_PER_TASK}); "
            f"full_screen_rect_0_1000={norm_rect}; 后续坐标相对放大后的截图 0..1000，系统会自动换算。"
        )

    async def _verify_after_action(
        self,
        before_frame: ScreenFrame | None,
        before_ws: dict[str, Any],
        *,
        settle_s: float = 0.22,
        roi_norm: list[float] | None = None,
    ) -> str:
        if settle_s > 0:
            await asyncio.sleep(settle_s)
        after_ws = await asyncio.to_thread(_window_snapshot)
        latest = self._get_latest_frame()
        seq = max(before_frame.seq if before_frame is not None else 0, latest.seq if latest is not None else 0) + 1
        fresh: ScreenFrame | None = None
        try:
            fresh = await self._capture_fresh(seq)
        except Exception as exc:  # noqa: BLE001
            print(f"[QWEN] verification fresh frame failed: {exc}", flush=True)
        after_frame = fresh
        if after_frame is None:
            latest2 = self._get_latest_frame()
            if latest2 is not None and before_frame is not None and latest2.seq > before_frame.seq:
                after_frame = latest2
        frame_changed: bool | None = None
        metrics: dict[str, float] = {}
        if before_frame is not None and after_frame is not None:
            frame_changed, metrics = _compare_frames(before_frame, after_frame)
        roi_changed: bool | None = None
        roi_metrics: dict[str, float] = {}
        if roi_norm is not None and before_frame is not None and after_frame is not None:
            before_roi = _crop_frame_norm(before_frame, roi_norm)
            after_roi = _crop_frame_norm(after_frame, roi_norm)
            if before_roi is not None and after_roi is not None:
                roi_changed, roi_metrics = _compare_frames(before_roi, after_roi)
        ws_changed = bool(before_ws) and before_ws != after_ws
        if frame_changed is True or roi_changed is True or ws_changed:
            observed: bool | None = True
        elif frame_changed is False and roi_changed in (False, None) and not ws_changed:
            observed = False
        else:
            observed = None
        self._last_action_change = observed
        if observed is False:
            self._no_change_streak += 1
        elif observed is True:
            self._no_change_streak = 0
            self._completion_nudges = 0
        self._action_evidence.append(
            {
                "frame_changed": frame_changed,
                "roi_changed": roi_changed,
                "window_changed": ws_changed,
                "observed_change": observed,
                **metrics,
                **({f"roi_{k}": v for k, v in roi_metrics.items()} if roi_metrics else {}),
            }
        )
        parts = [f"observed_change: {'yes' if observed is True else 'no' if observed is False else 'unknown'}"]
        if metrics:
            parts.append(f"changed_ratio: {metrics.get('changed_ratio')}")
        if roi_metrics:
            parts.append(f"roi_changed: {'yes' if roi_changed is True else 'no'}")
            parts.append(f"roi_changed_ratio: {roi_metrics.get('changed_ratio')}")
        if after_ws.get("focused_title"):
            parts.append(f"active_window_title: {after_ws['focused_title']}")
        if observed is False:
            parts.append(
                "warning: 操作后画面和焦点窗口没有变化；请重新观察当前截图或先 computer_zoom，"
                "不要原样重试同一操作。"
            )
        return "; ".join(parts)

    async def _observation_gate(self, raw: str, ws_now: dict[str, Any]) -> str | None:
        """Reject actions grounded in a frame that is stale or no longer matches."""
        # zoom sees its own freshly captured ROI; list_windows/targets and
        # app/url actions do not rely on remembered screen coordinates.
        if raw in ("open_app", "open_url", "activate_window", "zoom"):
            return None
        anchor = self._obs_anchor
        if anchor is None:
            return None
        reasons: list[str] = []
        age = max(0.0, time.monotonic() - self._obs_at)
        if age > QS_OBS_MAX_AGE_S:
            reasons.append(f"frame_age={age:.1f}s")
        latest = self._get_latest_frame()
        if latest is not None and latest.seq != anchor.seq:
            changed, metrics = _compare_frames(anchor, latest)
            if changed is True and (
                metrics.get("changed_ratio", 0.0) > QS_STALE_RATIO
                or metrics.get("mean_abs_diff", 0.0) > QS_STALE_MEAN_ABS
            ):
                reasons.append(
                    f"screen_changed(ratio={metrics.get('changed_ratio')}, mean_abs={metrics.get('mean_abs_diff')})"
                )
        obs_ws = self._obs_ws or {}
        if obs_ws and ws_now:
            old_id, new_id = obs_ws.get("focused_id"), ws_now.get("focused_id")
            if old_id is not None and new_id is not None:
                if old_id != new_id:
                    reasons.append("focused_window_changed")
            else:
                old_title = str(obs_ws.get("focused_title") or "")
                new_title = str(ws_now.get("focused_title") or "")
                if old_title and new_title and old_title != new_title:
                    reasons.append("focused_title_changed")
        if not reasons:
            return None
        print(f"[QWEN] stale observation rejected ({', '.join(reasons)}); refreshing frame", flush=True)
        await self._send_latest_frame(force_fresh=True)
        self._clear_targets()
        return (
            f"error: stale_observation ({', '.join(reasons)}): 你看到的截图已过期或屏幕/焦点窗口发生了变化；"
            "系统已补发最新截图，请按最新截图重新规划，不要沿用旧坐标或旧 ref。"
        )

    def _resolve_click_ref(self, raw: str, args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        if raw not in ("click", "double_click", "right_click"):
            return args, None
        ref_raw = args.get("ref")
        if ref_raw is None or str(ref_raw).strip() == "":
            return args, None
        ref = str(ref_raw).strip().lower().lstrip("#")
        info = self._target_registry.get(ref)
        if info is None:
            return None, (
                f"error: ref \"{ref}\" 不存在或已过期；请重新调用 computer_targets 获取最新元素列表，"
                "或改用最近截图坐标 computer_click(x,y)。"
            )
        center = info.get("center_norm") or []
        if len(center) != 2:
            return None, f"error: ref \"{ref}\" 缺少坐标；请重新调用 computer_targets。"
        out = dict(args)
        out["ref"] = ref
        out["x"] = int(center[0])
        out["y"] = int(center[1])
        return out, None

    async def _execute_targets(self, args: dict[str, Any]) -> str:
        try:
            limit = int(args.get("limit", 60))
        except (TypeError, ValueError):
            limit = 60
        limit = max(1, min(120, limit))
        data = await asyncio.to_thread(collect_desktop_targets, max_targets=limit)
        result = format_targets_for_model(data, self._target_registry)
        print(f"[QWEN] targets: {len(self._target_registry)} refs ok={data.get('ok')}", flush=True)
        return result

    def _roi_norm_for_action(
        self,
        raw: str,
        args: dict[str, Any],
        ref_info: dict[str, Any] | None,
    ) -> list[float] | None:
        if raw not in ("click", "double_click", "right_click"):
            return None
        if ref_info:
            bounds = ref_info.get("bounds")
            dims = ref_info.get("screen_size")
            if (
                isinstance(bounds, list)
                and len(bounds) == 4
                and isinstance(dims, list)
                and len(dims) == 2
                and dims[0] > 0
                and dims[1] > 0
            ):
                sw, sh = float(dims[0]), float(dims[1])
                x, y, w, h = (float(v) for v in bounds)
                pad = max(24.0, max(w, h) * 0.25)
                x0, y0 = max(0.0, x - pad), max(0.0, y - pad)
                x1, y1 = min(sw, x + w + pad), min(sh, y + h + pad)
                return [
                    x0 / sw * 1000.0,
                    y0 / sh * 1000.0,
                    max(4.0, (x1 - x0) / sw * 1000.0),
                    max(4.0, (y1 - y0) / sh * 1000.0),
                ]
        try:
            cx, cy = float(args["x"]), float(args["y"])
        except (KeyError, TypeError, ValueError):
            return None
        half_w, half_h = 70.0, 50.0
        x0, y0 = max(0.0, cx - half_w), max(0.0, cy - half_h)
        x1, y1 = min(1000.0, cx + half_w), min(1000.0, cy + half_h)
        return [x0, y0, max(4.0, x1 - x0), max(4.0, y1 - y0)]

    async def _execute_tool(self, name: str, args: dict[str, Any]) -> str:
        raw = name[len("computer_"):] if name.startswith("computer_") else name
        if self._tool_locked:
            return "error: 工具调用已锁定；请停止操作并简短告诉用户。"
        if self._ambiguous_voice:
            return "error: 用户的话过短或不清晰，禁止调用任何工具；请先用语音请用户重说或确认意图。"
        if raw == "targets":
            return await self._execute_targets(args)
        if raw == "zoom":
            ws_now = await asyncio.to_thread(_window_snapshot)
            stale = await self._observation_gate("zoom", ws_now)
            if stale:
                return stale
            return await self._execute_zoom(args)
        if self._readonly_request and raw in self._MUTATING_TOOLS:
            return (
                "error: 当前是只读查看请求，只能使用 computer_list_windows；"
                "禁止点击、输入、按键或等待，请直接用已有信息回答。"
            )
        self._last_action_change = None
        try:
            if raw == "list_windows":
                return await asyncio.to_thread(_list_linux_windows)
            if raw == "activate_window":
                if args.get("window_id") is None:
                    return "error: missing window_id"
                before_frame = self._get_latest_frame()
                before_ws = await asyncio.to_thread(_window_snapshot)
                out = await asyncio.to_thread(_activate_linux_window, args.get("window_id"))
                self._clear_targets()
                if out.startswith("error:"):
                    self._last_action_change = False
                    return out
                self._clear_zoom()
                verify = await self._verify_after_action(before_frame, before_ws, settle_s=0.35)
                return f"{out}; {verify}"
            if raw == "wait":
                seconds = max(0.1, min(5.0, float(args.get("seconds", 0.5))))
                await asyncio.sleep(seconds)
                self._clear_zoom()
                return f"waited {seconds:g}s"
            ref_info = None
            if args.get("ref") is not None:
                ref_info = self._target_registry.get(str(args.get("ref")).strip())
            resolved_args, ref_error = self._resolve_click_ref(raw, args)
            if ref_error:
                self._last_action_change = False
                return ref_error
            assert resolved_args is not None
            args = resolved_args
            cmd = self._build_action_command(name, args)
            if cmd is None:
                self._last_action_change = False
                return f"error: invalid arguments for {name}"
            frame = self._get_latest_frame()
            action_args, zoom_base = self._unzoom_args(raw, args)
            if zoom_base is not None:
                cmd = self._build_action_command(name, action_args)
                if cmd is None:
                    self._last_action_change = False
                    return f"error: invalid arguments for {name}"
                action_frame: ScreenFrame | None = zoom_base
            else:
                action_frame = frame
            roi_norm = None if zoom_base is not None else self._roi_norm_for_action(raw, args, ref_info)
            before_frame = action_frame if action_frame is not None else frame
            before_ws = await asyncio.to_thread(_window_snapshot)
            stale = await self._observation_gate(raw, before_ws)
            if stale:
                self._last_action_change = None
                return stale
            mapped = self._convert_cmd(cmd, action_frame, self._get_coord_space())
            url_key = ""
            if cmd.verb == "open_url":
                url_key = _normalize_url_key(str(cmd.args.get("text") or ""))
                if url_key and url_key in self._opened_urls:
                    self._last_action_change = None
                    return (
                        f"error: 本轮任务已经打开过 {url_key}，不会重复新开标签页。"
                        "请直接查看当前页面；如果当前是 404/错误页，按 Ctrl+W 关闭当前标签页即可回到之前的页面。"
                        "不要用 Ctrl+L 输入网址绕过，也不要继续猜用户名；仍无法完成就如实告诉用户。"
                    )
            res = await self._execute_action(mapped, action_frame)
            if not res.ok:
                self._last_action_change = False
                self._clear_targets()
                self._clear_zoom()
                return f"error: {res.error or 'action failed'}"
            result = f"ok: {cmd.verb} {json.dumps(cmd.args, ensure_ascii=False)}"
            self._clear_targets()
            self._clear_zoom()
            if cmd.verb == "open_url":
                if url_key:
                    self._opened_urls.add(url_key)
                title = ""
                for _ in range(10):
                    await asyncio.sleep(0.3)
                    title = await asyncio.to_thread(_browser_active_title)
                    if title and title not in ("无标题 - Google Chrome", "Google Chrome"):
                        break
                if title:
                    result += f"; active_window_title: {title}"
                    lowered = title.lower()
                    if "page not found" in lowered or "404" in lowered:
                        self._last_action_change = False
                        return (
                            f"error: open_url landed on a 404 page ({title}); the URL or username is wrong. "
                            "不要猜用户名，不要用 Ctrl+L 重输已打开过的 URL；可按 Ctrl+W 关闭当前错误标签页"
                            "回到之前的页面，或如实告诉用户无法确认正确地址，不要当作成功。"
                        )
            verify = await self._verify_after_action(
                before_frame,
                before_ws,
                settle_s=0.05 if cmd.verb == "open_url" else 0.22,
                roi_norm=roi_norm,
            )
            result += "; " + verify
            return result
        except Exception as exc:  # noqa: BLE001
            self._last_action_change = False
            self._clear_targets()
            self._clear_zoom()
            return f"error: {exc}"

    async def _run_tool_calls(self, calls: list[dict[str, Any]], gen: int) -> None:
        self._tool_busy = True
        try:
            try:
                qwen_cap = max(1, int(os.environ.get("SKYDIVE_QWEN_MAX_STEPS", "10")))
            except ValueError:
                qwen_cap = 10
            max_steps = max(1, min(int(self._get_max_steps()), qwen_cap))
            reached_max = False
            batch_stale = False
            for item in calls:
                if gen != self._turn_gen or self._user_speaking or self._response_cancelled:
                    return
                name = str(item.get("name") or "")
                call_id = item.get("call_id") or item.get("id") or ""
                raw_args = item.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                raw_name = name[len("computer_") :] if name.startswith("computer_") else name
                if batch_stale:
                    result = (
                        "error: 上一步操作已经改变画面或视角，这一轮里排队的旧动作已取消；"
                        "请看最新截图后重新规划下一步。"
                    )
                    await self._send(
                        {
                            "type": "conversation.item.create",
                            "item": {"type": "function_call_output", "call_id": call_id, "output": result},
                        }
                    )
                    continue
                view_frame = self._get_latest_frame()
                view_ws = await asyncio.to_thread(_window_snapshot)
                zoom_key = str(self._zoom_rect_px) if self._zoom_rect_px is not None else ""
                view_key = (
                    f"{_frame_fingerprint(view_frame)}|{view_ws.get('focused_id')}|"
                    f"{str(view_ws.get('focused_title') or '')[:60]}|{zoom_key}"
                )
                signature = (
                    name + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False) + "@" + view_key
                )
                self._tool_call_counts[signature] = self._tool_call_counts.get(signature, 0) + 1
                if raw_name not in ("wait", "list_windows", "targets", "zoom") and self._tool_call_counts[signature] > 1:
                    print(f"[QWEN] repeated tool call blocked: {signature[:200]}", flush=True)
                    self._tool_locked = True
                    result = "error: 重复的工具调用已被阻止；立即等待用户的新指令。"
                    await self._send(
                        {
                            "type": "conversation.item.create",
                            "item": {"type": "function_call_output", "call_id": call_id, "output": result},
                        }
                    )
                    await self._stop_player()
                    await self._close_open_task("cancelled", "tool_loop")
                    await self._emit(
                        "live.transcript",
                        role="assistant",
                        text="我检测到自己在重复操作，已经停下。请重新告诉我你要做什么。",
                        final=True,
                    )
                    await self._set_label("Listening", None)
                    return
                if raw_name in ("wait", "list_windows", "targets"):
                    self._observation_streak += 1
                else:
                    self._observation_streak = 0
                if self._observation_streak > (2 if self._readonly_request else 3):
                    self._tool_locked = True
                    self._step_count += 1
                    print(f"[QWEN] observation loop blocked: streak={self._observation_streak}", flush=True)
                    result = "error: 连续观察多次没有进展；请停止调用工具，直接用已有信息回答或如实报告当前状态。"
                    await self._send(
                        {
                            "type": "conversation.item.create",
                            "item": {"type": "function_call_output", "call_id": call_id, "output": result},
                        }
                    )
                    continue
                self._step_count += 1
                if self._step_count > max_steps:
                    result = "error: max steps reached for this task"
                    reached_max = True
                else:
                    print(f"[QWEN] tool {name} {json.dumps(args, ensure_ascii=False)[:240]}", flush=True)
                    result = await self._execute_tool(name, args)
                    print(f"[QWEN]   -> {str(result)[:240]}", flush=True)
                    if (
                        raw_name not in ("wait", "list_windows", "targets", "zoom")
                        and not self._readonly_request
                        and not self._ambiguous_voice
                        and not str(result).startswith("error: 工具调用已锁定")
                    ):
                        self._mutating_actions += 1
                    if raw_name not in ("wait", "list_windows", "targets"):
                        # Any zoom or mutating action invalidates the rest of this batched plan.
                        batch_stale = True
                if gen != self._turn_gen or self._user_speaking or self._response_cancelled:
                    return
                await self._send(
                    {
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output", "call_id": call_id, "output": result},
                    }
                )
            if gen != self._turn_gen or self._user_speaking or self._response_cancelled:
                return
            if reached_max or self._step_count >= max_steps:
                await self._close_open_task("max_steps", "max_steps")
                await self._set_label("Listening", None)
                return
            await self._set_label("Working", "Action")
            if self._zoom_rect_px is None:
                await self._send_latest_frame(force_fresh=True)
            if gen != self._turn_gen or self._user_speaking or self._response_cancelled:
                return
            response_req: dict[str, Any] = {"type": "response.create"}
            if self._text_mode:
                response_req["response"] = {"modalities": ["text"]}
            await self._send(response_req)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"[QWEN] tool loop failed: {exc}", flush=True)
            await self._emit("error", code="qwen_tool", message=str(exc)[:200])
        finally:
            self._tool_busy = False

    # ------------------------------------------------------------------ server events
    async def _on_event(self, ev: dict[str, Any]) -> None:
        etype = str(ev.get("type") or "")
        if etype == "session.updated":
            self.ready = True
            self._notify_ready_event()
            print("[QWEN] session.updated (ready)", flush=True)
        elif etype == "session.created":
            print(f"[QWEN] session.created id={str((ev.get('session') or {}).get('id') or '')[:32]}", flush=True)
        elif etype == "error":
            err = ev.get("error") or ev
            code = str(err.get("code") or "")
            msg = str(err.get("message") or "")
            blob = f"{code} {msg}".lower()
            if "cancel" in blob and any(s in blob for s in ("no active", "not active", "no response", "no actives")):
                return
            # DashScope closes idle Realtime sessions after 300s without a generated
            # response (even while audio is streaming). The bridge reconnects on its
            # own; surfacing this to the UI just leaves a stale error toast.
            if code == "response_idle_timeout" or "no response was generated" in msg.lower():
                print("[QWEN] idle timeout; bridge will reconnect", flush=True)
                return
            print(f"[QWEN] error {code}: {msg[:300]}", flush=True)
            if not self.ready:
                self._notify_ready_event()
            await self._emit("error", code="qwen", message=(msg or code or "Qwen Realtime error")[:200])
        elif etype == "input_audio_buffer.speech_started":
            if self._text_mode:
                return
            await self._on_speech_started()
        elif etype == "input_audio_buffer.speech_stopped":
            if self._text_mode:
                return
            await self._on_speech_stopped()
        elif etype == "conversation.item.input_audio_transcription.delta":
            piece = str(ev.get("delta") or "")
            if piece:
                self._user_transcript.append(piece)
                partial = "".join(self._user_transcript).strip()
                await self._emit(
                    "live.transcript", role="user", text=partial, final=False
                )
                if partial and not self._stop_word_handled and _has_stop_word(partial):
                    self._stop_word_handled = True
                    print(f"[QWEN] stop word detected (partial): {partial[:40]}", flush=True)
                    await self._handle_voice_stop_word()
                    return
                if self._busy_at_speech_start and not self._speech_preempted and partial:
                    if _is_ack_word(partial):
                        if not self._utterance_is_ack:
                            print(f"[QWEN] acknowledgement partial ignored: {partial[:40]}", flush=True)
                        self._utterance_is_ack = True
                        self._cancel_speech_grace()
                    elif not _is_ack_prefix(partial):
                        self._utterance_is_ack = False
                        print(f"[QWEN] barge-in from partial: {partial[:40]}", flush=True)
                        await self._preempt_for_barge_in()
        elif etype == "conversation.item.input_audio_transcription.completed":
            text = str(ev.get("transcript") or "").strip() or "".join(self._user_transcript).strip()
            self._user_transcript = []
            if text:
                print(f"[QWEN] user: {text[:160]}", flush=True)
                await self._emit("live.transcript", role="user", text=text, final=True)
                if self._stop_word_handled:
                    self._stop_word_handled = False
                    return
                if _has_stop_word(text):
                    self._stop_word_handled = True
                    print(f"[QWEN] stop word detected (final): {text[:40]}", flush=True)
                    await self._handle_voice_stop_word()
                    return
                busy_at_start = self._busy_at_speech_start and not self._speech_preempted
                if busy_at_start and _is_ack_word(text):
                    print(f"[QWEN] short acknowledgement ignored: {text[:40]}", flush=True)
                    return
                self._note_user_turn(text, "voice")
                if self._task_open or self._response_active or self._is_playing():
                    await self.cancel_current("barge_in")
                self._busy_at_speech_start = False
                self._speech_preempted = False
                if not self._task_open:
                    self._task_open = True
                    self._step_count = 0
                    await self._open_task(text)
                await self._send_latest_frame(force_fresh=True)
                response_req: dict[str, Any] = {"type": "response.create"}
                if self._text_mode:
                    response_req["response"] = {"modalities": ["text"]}
                await self._send(response_req)
        elif etype == "response.created":
            await self._on_response_created()
        elif etype == "response.audio.delta":
            if self._text_mode:
                return
            await self._on_audio_delta(ev)
        elif etype == "response.audio_transcript.delta":
            piece = str(ev.get("delta") or "")
            if piece:
                self._assistant_transcript.append(piece)
                await self._emit(
                    "live.transcript",
                    role="assistant",
                    text="".join(self._assistant_transcript).strip(),
                    final=False,
                )
        elif etype == "response.audio_transcript.done":
            transcript = str(ev.get("transcript") or "").strip()
            if transcript:
                self._final_transcript = transcript
        elif etype == "response.text.delta":
            piece = str(ev.get("delta") or "")
            if piece:
                self._assistant_text.append(piece)
                if self._text_mode:
                    await self._emit(
                        "live.transcript",
                        role="assistant",
                        text="".join(self._assistant_text).strip(),
                        final=False,
                    )
        elif etype == "response.done":
            await self._on_response_done(ev)

    async def _on_speech_started(self) -> None:
        self._user_speaking = True
        self._speech_stopped_at = None
        self._speech_started_at = time.monotonic()
        self._speech_preempted = False
        self._stop_word_handled = False
        self._utterance_is_ack = False
        self._busy_at_speech_start = bool(
            self._task_open or self._response_active or self._is_playing()
        )
        self._cancel_speech_grace()
        grace_gen = self._turn_gen
        self._speech_grace_task = asyncio.create_task(
            self._speech_grace(grace_gen), name="qwen-speech-grace"
        )
        print(
            f"[QWEN] speech_started busy={self._busy_at_speech_start}",
            flush=True,
        )
        await self._emit("live.activity", who="user", active=True)
        await self._set_label("Listening", None)

    async def _on_speech_stopped(self) -> None:
        self._cancel_speech_grace()
        self._user_speaking = False
        self._speech_stopped_at = time.monotonic()
        await self._emit("live.activity", who="user", active=False)

    async def _speech_grace(self, gen: int) -> None:
        """Cancel a long utterance promptly, but let short acknowledgements pass."""
        try:
            await asyncio.sleep(0.65)
        except asyncio.CancelledError:
            return
        if gen != self._turn_gen or not self._user_speaking or self._text_mode:
            return
        if not (self._task_open or self._response_active or self._is_playing()):
            return
        print("[QWEN] speech still active after grace -> barge-in", flush=True)
        await self._preempt_for_barge_in()

    async def _preempt_for_barge_in(self) -> None:
        if self._speech_preempted:
            return
        self._speech_preempted = True
        self._cancel_speech_grace()
        await self.cancel_current("barge_in")
        if self._user_speaking:
            await self._emit("live.activity", who="user", active=True)
        await self._set_label("Listening", None)

    async def _handle_voice_stop_word(self) -> None:
        self._cancel_speech_grace()
        self._speech_preempted = True
        self._busy_at_speech_start = False
        await self.cancel_current("stop_word")
        await self._emit("live.activity", who="user", active=False)
        await self._set_label("Listening", None)

    async def _on_response_created(self) -> None:
        self._response_active = True
        self._response_cancelled = False
        self._first_audio_logged = False
        self._response_started_at = time.monotonic()
        if self._turn_t0 <= 0:
            self._turn_t0 = self._response_started_at
        self._assistant_transcript = []
        self._assistant_text = []
        self._final_transcript = ""
        self._response_index += 1
        await self._stop_player()
        if not self._text_mode:
            self._player = QwenAudioPlayer()
            self._player.start()
        await self._set_label("Working", None)

    async def _on_audio_delta(self, ev: dict[str, Any]) -> None:
        if self._response_cancelled:
            return
        b64 = ev.get("delta") or ev.get("audio") or ""
        if not b64:
            return
        try:
            pcm = base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            return
        now = time.monotonic()
        if not self._first_audio_logged:
            self._first_audio_logged = True
            anchor = self._speech_stopped_at
            if anchor is not None:
                latency = round((now - anchor) * 1000.0, 1)
            elif self._response_started_at is not None:
                latency = round((now - self._response_started_at) * 1000.0, 1)
            else:
                latency = 0.0
            self.last_ttft_ms = latency
            self._on_ttft(latency)
            print(f"[QWEN] first audio after {latency:.0f} ms", flush=True)
        if self._player is not None:
            await self._player.feed(pcm)

    async def _on_response_done(self, ev: dict[str, Any]) -> None:
        response = ev.get("response") if isinstance(ev.get("response"), dict) else {}
        status = str(response.get("status") or "")
        cancelled = self._response_cancelled or status == "cancelled"
        self._response_active = False
        player = self._player
        self._player = None
        if player is not None:
            if cancelled or self._user_speaking:
                await player.stop()
            else:
                asyncio.create_task(player.finish())

        output = response.get("output") if isinstance(response.get("output"), list) else []
        transcript = (
            self._final_transcript
            or "".join(self._assistant_transcript).strip()
            or "".join(self._assistant_text).strip()
        )
        if not transcript:
            parts: list[str] = []
            for item in output:
                if isinstance(item, dict) and item.get("type") == "message":
                    for part in item.get("content") or []:
                        if isinstance(part, dict) and part.get("transcript"):
                            parts.append(str(part["transcript"]))
                        elif isinstance(part, dict) and part.get("text"):
                            parts.append(str(part["text"]))
            transcript = "".join(parts).strip()
        if transcript and not cancelled:
            print(f"[QWEN] assistant: {transcript[:180]}", flush=True)
            await self._emit("live.transcript", role="assistant", text=transcript, final=True)

        calls = [it for it in output if isinstance(it, dict) and it.get("type") == "function_call"]
        if cancelled:
            if self._text_mode:
                await self._set_text_mode(False)
            return
        if calls:
            self._turn_gen += 1
            gen = self._turn_gen
            self._response_cancelled = False
            self._tool_task = asyncio.create_task(self._run_tool_calls(calls, gen), name="qwen-tools")
            return
        await self._finish_response()

    async def _finish_response(self) -> None:
        """Completion gate: don't trust a 'done' claim without execution evidence."""
        if not self._task_open:
            await self._set_label("Listening", None)
            return
        last_text = self._last_user_text or ""
        operational = bool(self._ACTION_REQUEST_RE.search(last_text)) and not bool(
            self._INFO_QUESTION_RE.search(last_text)
        )
        gate_on = not self._readonly_request and not self._ambiguous_voice
        missing_action = gate_on and operational and self._mutating_actions == 0
        no_visible_change = gate_on and self._last_action_change is False
        repeated_no_change = gate_on and self._no_change_streak >= 2
        if (missing_action or no_visible_change or repeated_no_change) and self._completion_nudges < 1:
            self._completion_nudges += 1
            if missing_action:
                why = "你还没有执行任何操作"
            elif no_visible_change:
                why = "最近一次操作后没有观察到画面或焦点窗口变化"
            else:
                why = "连续多次操作都没有观察到画面变化"
            nudge = (
                f"（系统检查：{why}。请不要现在宣称完成；先查看最新截图，必要时用 computer_zoom 放大或 "
                "computer_list_windows 检查当前状态，再决定继续完成还是如实告诉用户没有完成。"
                "多步任务必须完成剩余步骤。）"
            )
            print(f"[QWEN] completion gate nudge: {why}", flush=True)
            self._clear_zoom()
            await self._send_latest_frame(force_fresh=True)
            await self._send(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": nudge}],
                    },
                }
            )
            response_req: dict[str, Any] = {"type": "response.create"}
            if self._text_mode:
                response_req["response"] = {"modalities": ["text"]}
            await self._send(response_req)
            await self._set_label("Working", None)
            return
        if (missing_action or no_visible_change or repeated_no_change) and self._completion_nudges >= 1:
            print("[QWEN] completion gate: task ended unverified", flush=True)
            await self._emit(
                "live.transcript",
                role="assistant",
                text="（未验证完成：没有观察到操作生效，请检查屏幕后重试。）",
                final=True,
            )
            await self._close_open_task("unverified", "completion_unverified")
            await self._set_label("Listening", None)
            return
        await self._close_open_task("completed", "completed")
        await self._set_label("Listening", None)
