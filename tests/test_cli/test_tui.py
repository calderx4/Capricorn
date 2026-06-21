"""
CapricornTUI 控制流测试。

不测视觉渲染，只测：
- _build_key_bindings：Esc 键绑定存在
- _on_sigint：第一次取消当前轮；第二次退出；空闲时退出
- _run_fallback：非 TTY 降级
- QueueEventSink 集成（事件入队）
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.cli.tui import CapricornTUI
from agent.events import QueueEventSink


def _make_tui(agent: MagicMock | None = None, thread_id: str = "default") -> CapricornTUI:
    if agent is None:
        agent = MagicMock()
        agent.chat = AsyncMock(return_value="ok")
    return CapricornTUI(agent, thread_id=thread_id)


# ── _on_sigint ──────────────────────────────────────


class TestSigint:

    def test_first_sigint_cancels_run(self):
        tui = _make_tui()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        tui._run_task = fake_task
        tui._prompt_session.app.exit = MagicMock()

        with patch("builtins.print"):
            tui._on_sigint()

        fake_task.cancel.assert_called_once()
        assert tui._stop_requested is False
        assert tui._sigint_count == 1

    def test_second_sigint_exits(self):
        tui = _make_tui()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        tui._run_task = fake_task
        tui._prompt_session.app.exit = MagicMock()

        with patch("builtins.print"):
            tui._on_sigint()
            tui._on_sigint()

        assert tui._stop_requested is True
        tui._prompt_session.app.exit.assert_called()

    def test_sigint_when_idle_exits(self):
        tui = _make_tui()
        tui._run_task = None
        tui._prompt_session.app.exit = MagicMock()

        with patch("builtins.print"):
            tui._on_sigint()  # 第一次不退出
            assert tui._stop_requested is False
            tui._on_sigint()  # 第二次退出

        assert tui._stop_requested is True
        tui._prompt_session.app.exit.assert_called()


# ── Key bindings ────────────────────────────────────


class TestKeyBindings:

    def test_key_bindings_has_escape(self):
        tui = _make_tui()
        all_keys = []
        for b in tui._key_bindings.bindings:
            for k in b.keys:
                all_keys.append(getattr(k, "value", str(k)))
        assert "escape" in all_keys

    def test_esc_with_run_in_flight_cancels(self):
        tui = _make_tui()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        tui._run_task = fake_task

        escape_handler = None
        for b in tui._key_bindings.bindings:
            keys = [getattr(k, "value", str(k)) for k in b.keys]
            if "escape" in keys:
                escape_handler = b.handler
                break
        assert escape_handler is not None

        with patch("builtins.print"):
            escape_handler(MagicMock())

        fake_task.cancel.assert_called_once()
        assert tui._stop_requested is False


# ── QueueEventSink 集成 ─────────────────────────────


class TestQueueEventSinkIntegration:

    @pytest.mark.asyncio
    async def test_sink_emits_into_queue(self):
        sink = QueueEventSink(maxsize=10)
        await sink.emit("thinking", {"round": 1})
        evt = sink.queue.get_nowait()
        assert evt == {"type": "thinking", "data": {"round": 1}}

    @pytest.mark.asyncio
    async def test_sink_drops_on_full(self):
        sink = QueueEventSink(maxsize=2)
        await sink.emit("a", {})
        await sink.emit("b", {})
        await sink.emit("c", {})
        assert sink.queue.qsize() == 2


# ── Render loop 事件处理 ────────────────────────────


class TestRenderLoopEventHandling:

    @pytest.mark.asyncio
    async def test_render_loop_consumes_events(self):
        tui = _make_tui()

        for kind, data in [
            ("thinking", {"round": 1}),
            ("tool_call_start", {"tool_name": "exec", "tool_args_preview": "ls", "call_id": "c1"}),
            ("tool_call_end", {"tool_name": "exec", "latency_ms": 100, "status": "ok", "call_id": "c1"}),
            ("round_end", {"round": 1, "tool_count": 1, "latency_ms": 100}),
            ("response", {"content": "你好，世界"}),
        ]:
            await tui._sink.emit(kind, data)

        with patch("builtins.print") as mock_print:
            task = asyncio.create_task(tui._render_loop())
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        assert mock_print.call_count >= 4


# ── 非 TTY 降级 ─────────────────────────────────────


class TestFallback:

    @pytest.mark.asyncio
    async def test_fallback_returns_after_exit(self):
        tui = _make_tui()

        with patch("agent.cli.tui.sys") as mock_sys:
            mock_sys.stdin.isatty.return_value = False
            with patch("agent.cli.tui.asyncio.get_running_loop") as mock_get_loop:
                fake_loop = MagicMock()
                fake_loop.run_in_executor = AsyncMock(side_effect=["exit", None])
                mock_get_loop.return_value = fake_loop
                with patch("builtins.print"):
                    await tui._run_fallback()
                tui.agent.chat.assert_not_called()


# ── Constructor ─────────────────────────────────────


class TestConstructor:

    def test_default_thread_id(self):
        tui = _make_tui()
        assert tui.thread_id == "default"

    def test_custom_thread_id(self):
        tui = _make_tui(thread_id="my_thread")
        assert tui.thread_id == "my_thread"

    def test_initial_state(self):
        tui = _make_tui()
        assert tui._run_task is None
        assert tui._stop_requested is False
        assert tui._sigint_count == 0
