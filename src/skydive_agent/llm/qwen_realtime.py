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
import io
import json
import os
import re
import shutil
import subprocess
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from PIL import Image

from ..config import LLMConfig, sanitize_ascii_field, sanitize_api_token
from ..types import ActionCommand, ActionResult, ScreenFrame

QWEN_DEFAULT_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
QWEN_DEFAULT_MODEL = "qwen3.8-omni-flash-realtime"
QWEN_OUTPUT_RATE = 24000
QWEN_INPUT_RATE = 16000
QS_MAX_IMAGE_BYTES = 170_000  # keep base64 payload comfortably under the 256 KB wire cap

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
        "- computer_click：点击 (x, y)；button 可选 left/right/middle，double_click=true 为双击。\n"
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
        "10. 不要重复调用同一个工具，也不要用 computer_wait 反复等待；工具结果已经足够回答就立即回答，"
        "同一动作失败最多重试一次。\n\n"
        "安全：删除文件、发送消息、支付、修改系统设置、关闭有未保存内容的窗口等高风险操作，必须先口头向用户确认；"
        "绝不替用户输入密码、验证码或访问凭据。"
    )


QWEN_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "computer_click",
            "description": "用最近一张屏幕截图的 0..1000 归一化坐标点击鼠标。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "0..1000 横坐标（0=最左，1000=最右）"},
                    "y": {"type": "integer", "description": "0..1000 纵坐标（0=最上，1000=最下）"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "鼠标按键，默认 left"},
                    "double_click": {"type": "boolean", "description": "true 表示双击"},
                },
                "required": ["x", "y"],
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
            "description": "用默认浏览器打开一个网址。",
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
        "create_response": True,
        "interrupt_response": True,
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
        self._tool_locked = False
        self._player: QwenAudioPlayer | None = None
        self._tool_task: asyncio.Task[Any] | None = None
        self._user_transcript: list[str] = []
        self._assistant_transcript: list[str] = []
        self._assistant_text: list[str] = []
        self._final_transcript = ""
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
        self._tool_locked = False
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

    async def _send_frame_now(self, frame: ScreenFrame | None) -> bool:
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
        return ok

    async def _send_latest_frame(self, *, force_fresh: bool = False) -> bool:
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

    async def push_frame(self, frame: ScreenFrame, change_ratio: float = 0.0) -> None:
        if frame is None or not self.ready or not self._audio_primed:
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

    def _note_user_turn(self, text: str, source: str) -> None:
        """记住用户本轮的话并重置安全护栏状态。"""
        cleaned = (text or "").strip()
        self._last_user_text = cleaned
        self._last_user_source = source
        self._tool_call_counts = {}
        self._tool_locked = False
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

    async def _execute_tool(self, name: str, args: dict[str, Any]) -> str:
        raw = name[len("computer_"):] if name.startswith("computer_") else name
        if self._tool_locked:
            return "error: 工具调用已锁定；请停止操作并简短告诉用户。"
        if self._ambiguous_voice:
            return "error: 用户的话过短或不清晰，禁止调用任何工具；请先用语音请用户重说或确认意图。"
        if self._readonly_request and raw in self._MUTATING_TOOLS:
            return (
                "error: 当前是只读查看请求，只能使用 computer_list_windows；"
                "禁止点击、输入、按键或等待，请直接用已有信息回答。"
            )
        try:
            if raw == "list_windows":
                return await asyncio.to_thread(_list_linux_windows)
            if raw == "activate_window":
                if args.get("window_id") is None:
                    return "error: missing window_id"
                out = await asyncio.to_thread(_activate_linux_window, args.get("window_id"))
                if out.startswith("error:"):
                    return out
                await asyncio.sleep(0.45)
                return out
            if raw == "wait":
                seconds = max(0.1, min(5.0, float(args.get("seconds", 0.5))))
                await asyncio.sleep(seconds)
                return f"waited {seconds:g}s"
            cmd = self._build_action_command(name, args)
            if cmd is None:
                return f"error: invalid arguments for {name}"
            frame = self._get_latest_frame()
            mapped = self._convert_cmd(cmd, frame, self._get_coord_space())
            res = await self._execute_action(mapped, frame)
            if not res.ok:
                return f"error: {res.error or 'action failed'}"
            return f"ok: {cmd.verb} {json.dumps(cmd.args, ensure_ascii=False)}"
        except Exception as exc:  # noqa: BLE001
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
                signature = name + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False)
                self._tool_call_counts[signature] = self._tool_call_counts.get(signature, 0) + 1
                if self._tool_call_counts[signature] > 1:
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
                self._step_count += 1
                if self._step_count > max_steps:
                    result = "error: max steps reached for this task"
                    reached_max = True
                else:
                    print(f"[QWEN] tool {name} {json.dumps(args, ensure_ascii=False)[:240]}", flush=True)
                    result = await self._execute_tool(name, args)
                    print(f"[QWEN]   -> {str(result)[:240]}", flush=True)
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
                await self._emit(
                    "live.transcript", role="user", text="".join(self._user_transcript).strip(), final=False
                )
        elif etype == "conversation.item.input_audio_transcription.completed":
            text = str(ev.get("transcript") or "").strip() or "".join(self._user_transcript).strip()
            self._user_transcript = []
            if text:
                print(f"[QWEN] user: {text[:160]}", flush=True)
                self._note_user_turn(text, "voice")
                await self._emit("live.transcript", role="user", text=text, final=True)
                if not self._task_open:
                    self._task_open = True
                    self._step_count = 0
                    await self._open_task(text)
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
        if self._response_active or self._is_playing() or self._task_open:
            print("[QWEN] speech_started -> barge-in", flush=True)
        await self.cancel_current("barge_in")
        self._user_speaking = True
        await self._emit("live.activity", who="user", active=True)
        await self._set_label("Listening", None)
        await self._send_latest_frame(force_fresh=True)

    async def _on_speech_stopped(self) -> None:
        self._user_speaking = False
        self._speech_stopped_at = time.monotonic()
        await self._emit("live.activity", who="user", active=False)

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
        await self._close_open_task("completed", "completed")
        await self._set_label("Listening", None)
