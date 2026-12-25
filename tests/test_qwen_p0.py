"""Unit tests for the P0 robustness work in qwen_realtime.py.

No network, audio hardware, or niri session is needed: all side-effecting
boundaries are injected through the controller constructor.
"""
from __future__ import annotations

import asyncio
import io
import time
import unittest
from typing import Any
from unittest.mock import patch

from PIL import Image, ImageDraw

from skydive_agent.config import LLMConfig
from skydive_agent.llm import qwen_realtime as qr
from skydive_agent.llm.qwen_realtime import (
    QWEN_TOOL_SPECS,
    QwenRealtimeController,
    _compare_frames,
    _crop_frame_norm,
    _has_stop_word,
    _is_ack_word,
    build_qwen_session_update,
)
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _jpeg(width: int = 1280, height: int = 800, *, box: tuple[int, int, int, int] | None = None) -> bytes:
    im = Image.new("RGB", (width, height), "white")
    if box is not None:
        ImageDraw.Draw(im).rectangle(box, fill="black")
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _frame(seq: int = 1, *, box: tuple[int, int, int, int] | None = None) -> ScreenFrame:
    return ScreenFrame(jpeg_bytes=_jpeg(box=box), width=1280, height=800, seq=seq)


class FakeController(QwenRealtimeController):
    def __init__(self, **kwargs: Any) -> None:
        self.sent: list[dict[str, Any]] = []
        self.emitted: list[tuple[str, dict[str, Any]]] = []
        self.labels: list[tuple[str, str | None]] = []
        self.opened: list[str] = []
        self.closed: list[tuple[str, str]] = []
        self.actions: list[ActionCommand] = []
        self.latest: ScreenFrame | None = _frame()
        self.fresh: ScreenFrame | None = None
        self.snapshot: dict[str, Any] = {
            "focused_id": 1,
            "focused_title": "Test Window",
            "focused_app": "test",
            "count": 1,
        }
        defaults: dict[str, Any] = dict(
            cfg_getter=LLMConfig,
            coord_space_getter=lambda: "screen",
            max_steps_getter=lambda: 10,
            latest_frame_getter=lambda: self.latest,
            fresh_frame_capturer=self._capture,
            action_executor=self._execute,
            norm_cmd_converter=lambda cmd, frame, space: cmd,
            event_emitter=self._emit,
            label_setter=self._label,
            task_opener=self._open,
            task_closer=self._close,
            send_json=self._send,
            notify_session_ready=lambda: None,
            on_ttft_ms=lambda _ms: None,
        )
        defaults.update(kwargs)
        super().__init__(**defaults)
        self.ready = True

    async def _send(self, obj: dict[str, Any]) -> bool:
        self.sent.append(obj)
        return True

    async def _emit(self, kind: str, **data: Any) -> None:
        self.emitted.append((kind, data))

    async def _label(self, text: str, dot: str | None) -> None:
        self.labels.append((text, dot))

    async def _open(self, text: str) -> None:
        self.opened.append(text)

    async def _close(self, outcome: str, reason: str) -> None:
        self.closed.append((outcome, reason))

    async def _capture(self, seq: int) -> ScreenFrame | None:
        return self.fresh

    async def _execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.actions.append(cmd)
        return ActionResult(command=cmd, ok=True)


class QwenP0Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        patcher = patch.object(
            qr,
            "_window_snapshot",
            lambda: {
                "focused_id": 1,
                "focused_title": "Test Window",
                "focused_app": "test",
                "count": 1,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_session_update_and_tools(self) -> None:
        session = build_qwen_session_update(LLMConfig())
        self.assertFalse(session["turn_detection"]["create_response"])
        self.assertFalse(session["turn_detection"]["interrupt_response"])
        names = [t["function"]["name"] for t in QWEN_TOOL_SPECS]
        self.assertIn("computer_zoom", names)

    def test_ack_and_stop_word_helpers(self) -> None:
        self.assertTrue(_is_ack_word("嗯"))
        self.assertTrue(_is_ack_word("好的。"))
        self.assertTrue(_is_ack_word("OK"))
        self.assertFalse(_is_ack_word("打开浏览器"))
        self.assertTrue(_has_stop_word("停"))
        self.assertTrue(_has_stop_word("先暂停一下"))
        self.assertTrue(_has_stop_word("取消任务"))
        self.assertFalse(_has_stop_word("继续"))
        self.assertFalse(_has_stop_word("打开设置"))

    async def test_zoom_maps_coordinates_and_expires(self) -> None:
        ctl = FakeController()
        ctl.fresh = _frame(seq=2, box=(380, 230, 520, 360))
        res = await ctl._execute_tool("computer_zoom", {"x": 200, "y": 200, "width": 200, "height": 200})
        self.assertTrue(res.startswith("ok: zoomed view active"), res)
        self.assertEqual(ctl._zoom_rect_px, (256, 160, 256, 160))
        self.assertEqual(ctl._zoom_count, 1)
        self.assertTrue(any(m.get("type") == "input_image_buffer.append" for m in ctl.sent))

        res = await ctl._execute_tool("computer_click", {"x": 500, "y": 500})
        self.assertIn("observed_change: yes", res)
        self.assertEqual(len(ctl.actions), 1)
        self.assertAlmostEqual(ctl.actions[0].args["x"], 300.0, places=1)
        self.assertAlmostEqual(ctl.actions[0].args["y"], 300.0, places=1)
        self.assertIsNone(ctl._zoom_rect_px)
        self.assertIsNotNone(ctl._last_action_change)

    async def test_zoom_limit_and_scroll_default_center(self) -> None:
        ctl = FakeController()
        for _ in range(3):
            res = await ctl._execute_tool("computer_zoom", {"x": 100, "y": 100, "width": 200, "height": 200})
            self.assertTrue(res.startswith("ok:"), res)
        res = await ctl._execute_tool("computer_zoom", {"x": 100, "y": 100, "width": 200, "height": 200})
        self.assertIn("zoom limit reached", res)
        res = await ctl._execute_tool("computer_scroll", {"direction": "down", "pages": 1})
        self.assertTrue(res.startswith("ok: scroll"), res)
        self.assertEqual(len(ctl.actions), 1)

    async def test_duplicate_action_same_view_blocked_and_changed_view_allowed(self) -> None:
        ctl = FakeController()
        ctl._note_user_turn("打开浏览器", "voice")
        ctl._task_open = True
        call = [
            {
                "name": "computer_click",
                "call_id": "c1",
                "arguments": '{"x": 500, "y": 500}',
            }
        ]
        await ctl._run_tool_calls(call, ctl._turn_gen)
        self.assertEqual(len(ctl.actions), 1)
        self.assertFalse(ctl._tool_locked)
        # Same frame + same focused window => same view key, second identical click must be blocked.
        await ctl._run_tool_calls(call, ctl._turn_gen)
        self.assertTrue(ctl._tool_locked)
        self.assertEqual(len(ctl.actions), 1)
        self.assertIn(("cancelled", "tool_loop"), ctl.closed)

    async def test_completion_gate_nudges_once_then_marks_unverified(self) -> None:
        ctl = FakeController()
        ctl.latest = None
        ctl._note_user_turn("打开浏览器", "voice")
        ctl._task_open = True
        await ctl._finish_response()
        self.assertEqual(ctl._completion_nudges, 1)
        self.assertEqual(ctl.closed, [])
        self.assertTrue(any("系统检查" in str(m) for m in ctl.sent))
        await ctl._finish_response()
        self.assertIn(("unverified", "completion_unverified"), ctl.closed)
        self.assertTrue(any(kind == "live.transcript" and "未验证" in str(data) for kind, data in ctl.emitted))

    async def test_informational_question_is_not_gated(self) -> None:
        ctl = FakeController()
        ctl.latest = None
        ctl._note_user_turn("怎么打开浏览器", "text")
        ctl._task_open = True
        await ctl._finish_response()
        self.assertEqual(ctl._completion_nudges, 0)
        self.assertIn(("completed", "completed"), ctl.closed)

    async def test_voice_ack_does_not_interrupt_and_stop_word_cancels(self) -> None:
        ctl = FakeController()
        ctl._task_open = True
        ctl._response_active = True
        await ctl._on_event({"type": "input_audio_buffer.speech_started"})
        self.assertTrue(ctl._busy_at_speech_start)
        await ctl._on_event({"type": "input_audio_buffer.speech_stopped"})
        await ctl._on_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "嗯",
            }
        )
        self.assertTrue(ctl._task_open)
        self.assertFalse(any(m.get("type") == "response.cancel" for m in ctl.sent))
        self.assertFalse(any(m.get("type") == "response.create" for m in ctl.sent))

        await ctl._on_event({"type": "input_audio_buffer.speech_started"})
        await ctl._on_event({"type": "input_audio_buffer.speech_stopped"})
        await ctl._on_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "取消",
            }
        )
        self.assertFalse(ctl._task_open)
        self.assertIn(("cancelled", "stop_word"), ctl.closed)
        self.assertTrue(any(m.get("type") == "response.cancel" for m in ctl.sent))

    async def test_partial_transcript_distinguishes_ack_and_barge_in(self) -> None:
        ctl = FakeController()
        ctl._task_open = True
        ctl._response_active = True
        await ctl._on_event({"type": "input_audio_buffer.speech_started"})
        await ctl._on_event({"type": "conversation.item.input_audio_transcription.delta", "delta": "嗯"})
        await asyncio.sleep(0.75)  # grace must have been cancelled for an ack
        self.assertFalse(ctl._speech_preempted)
        self.assertTrue(ctl._task_open)
        await ctl._on_event({"type": "input_audio_buffer.speech_stopped"})
        await ctl._on_event(
            {"type": "conversation.item.input_audio_transcription.completed", "transcript": "嗯。"}
        )
        self.assertFalse(any(m.get("type") == "response.cancel" for m in ctl.sent))

        await ctl._on_event({"type": "input_audio_buffer.speech_started"})
        await ctl._on_event({"type": "conversation.item.input_audio_transcription.delta", "delta": "打开"})
        self.assertTrue(ctl._speech_preempted)
        self.assertFalse(ctl._task_open)
        self.assertIn(("cancelled", "barge_in"), ctl.closed)
        self.assertTrue(any(m.get("type") == "response.cancel" for m in ctl.sent))
        ctl._cancel_speech_grace()
        await asyncio.sleep(0)

    async def test_open_url_is_not_reopened_in_same_task(self) -> None:
        ctl = FakeController()
        ctl._note_user_turn("打开我的 GitHub 主页", "text")
        with patch.object(qr, "_browser_active_title", lambda: "GitHub"):
            first = await ctl._execute_tool("computer_open_url", {"url": "https://github.com/"})
            second = await ctl._execute_tool("computer_open_url", {"url": "https://github.com"})
        self.assertTrue(first.startswith("ok:"), first)
        self.assertTrue(second.startswith("error:"), second)
        self.assertIn("已经打开过", second)
        self.assertEqual(len(ctl.actions), 1)
        self.assertEqual(ctl.actions[0].verb, "open_url")

        ctl._note_user_turn("再打开一次 GitHub", "text")
        with patch.object(qr, "_browser_active_title", lambda: "GitHub"):
            third = await ctl._execute_tool("computer_open_url", {"url": "https://www.github.com"})
        self.assertTrue(third.startswith("ok:"), third)
        self.assertEqual(len(ctl.actions), 2)

    async def test_open_url_404_guides_close_tab_not_guessing(self) -> None:
        ctl = FakeController()
        ctl._note_user_turn("打开我的 GitHub 主页", "text")
        with patch.object(
            qr, "_browser_active_title", lambda: "Page not found · GitHub - Google Chrome"
        ):
            result = await ctl._execute_tool(
                "computer_open_url", {"url": "https://github.com/not-a-real-user-xyz"}
            )
        self.assertTrue(result.startswith("error:"), result)
        self.assertIn("404", result)
        self.assertIn("Ctrl+W", result)
        self.assertIn("不要猜用户名", result)

    async def test_voice_command_creates_response_after_vad(self) -> None:
        ctl = FakeController()
        ctl.fresh = _frame(seq=5)
        await ctl._on_event({"type": "input_audio_buffer.speech_started"})
        await ctl._on_event({"type": "input_audio_buffer.speech_stopped"})
        await ctl._on_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "打开浏览器",
            }
        )
        self.assertTrue(ctl._task_open)
        self.assertEqual(ctl.opened, ["打开浏览器"])
        self.assertTrue(any(m.get("type") == "response.create" for m in ctl.sent))
        self.assertFalse(ctl._last_action_change is False)
        # Avoid leaking the 650 ms speech-grace task if one is still pending.
        ctl._cancel_speech_grace()
        await asyncio.sleep(0)

    async def test_local_roi_catches_change_global_diff_misses(self) -> None:
        before = _frame(seq=1)
        after = _frame(seq=2, box=(634, 394, 645, 405))
        global_changed, _ = _compare_frames(before, after)
        self.assertFalse(global_changed)
        roi = [390.0, 375.0, 320.0, 250.0]
        crop_before = _crop_frame_norm(before, roi)
        crop_after = _crop_frame_norm(after, roi)
        self.assertIsNotNone(crop_before)
        self.assertIsNotNone(crop_after)
        roi_changed, _ = _compare_frames(crop_before, crop_after)
        self.assertTrue(roi_changed)

        ctl = FakeController()
        ctl.fresh = after
        result = await ctl._verify_after_action(
            before,
            {"focused_id": 1, "focused_title": "Test Window", "focused_app": "test", "count": 1},
            settle_s=0,
            roi_norm=roi,
        )
        self.assertIn("observed_change: yes", result)
        self.assertIn("roi_changed: yes", result)

    def test_click_ref_resolves_to_normalized_center_and_roi(self) -> None:
        ctl = FakeController()
        info = {
            "ref": "t1",
            "role": "push button",
            "name": "OK",
            "bounds": [100, 100, 200, 50],
            "center_norm": [156, 78],
            "screen_size": [2560, 1600],
        }
        ctl._target_registry["t1"] = info
        resolved, err = ctl._resolve_click_ref("click", {"ref": "t1", "button": "left"})
        self.assertIsNone(err)
        self.assertEqual(resolved["x"], 156)
        self.assertEqual(resolved["y"], 78)
        roi = ctl._roi_norm_for_action("click", resolved, info)
        self.assertIsNotNone(roi)
        self.assertGreater(roi[2], 0)
        self.assertGreater(roi[3], 0)
        self.assertLessEqual(roi[0] + roi[2], 1000.0)
        self.assertLessEqual(roi[1] + roi[3], 1000.0)

    def test_roi_for_coordinate_click_and_non_click(self) -> None:
        ctl = FakeController()
        coord_roi = ctl._roi_norm_for_action("click", {"x": 500, "y": 500}, None)
        self.assertEqual(coord_roi, [430.0, 450.0, 140.0, 100.0])
        self.assertIsNone(ctl._roi_norm_for_action("scroll", {"x": 500, "y": 500}, None))

    def test_negative_instruction_marks_zoom_request_readonly(self) -> None:
        ctl = FakeController()
        ctl._note_user_turn("请调用 computer_zoom 放大屏幕中央，然后描述看到什么，不要点击。", "text")
        self.assertTrue(ctl._readonly_request)

    async def test_zoom_is_exempt_from_stale_observation_gate(self) -> None:
        ctl = FakeController()
        ctl._obs_anchor = _frame(seq=1)
        ctl._obs_at = time.monotonic() - 60.0
        self.assertIsNone(await ctl._observation_gate("zoom", {}))


if __name__ == "__main__":
    unittest.main()
