"""
Tests for run preemption (统一终止 + 会话抢占)

验证 CapricornAgent.chat() 的抢占语义：
- 同 thread_id 的第二次 chat 会取消并等待第一次退出
- 被取消的 run 在 agent.run() 的 CancelledError 分支里落盘中断标记
- 不同 thread_id 互不抢占
- get_active_run 反映在跑状态
"""

import asyncio
from unittest.mock import MagicMock, AsyncMock, patch

import pytest

from agent.executor import CapricornAgent


def _make_agent(tmp_path, mock_llm):
    """构造一个最小可用的 CapricornAgent（绕过 initialize，手动装组件）。"""
    from config.settings import WorkspaceConfig
    agent = CapricornAgent.__new__(CapricornAgent)
    agent.config = MagicMock()
    agent.config.workspace = WorkspaceConfig(root=str(tmp_path))
    agent.config.memory = MagicMock()
    agent.config.memory.enabled = False
    agent.config.agent = {"max_iterations": 50}

    from memory.session import SessionManager
    from memory.long_term import LongTermMemory
    agent.llm_client = mock_llm
    agent.session_manager = SessionManager(agent.config.workspace)
    agent.long_term_memory = LongTermMemory(agent.config.workspace)
    agent.history_log = MagicMock()
    agent.history_log.add = MagicMock()
    agent._notification_bus = MagicMock()
    agent._notification_bus.get_unread.return_value = []
    agent._notification_bus.mark_read = AsyncMock()
    agent.graph = MagicMock()
    agent._active_runs = {}
    from asyncio import Lock
    agent._run_lock = Lock()
    return agent


class TestPreemption:

    async def test_second_chat_cancels_first_run(self, tmp_path, mock_llm):
        """同 thread 第二次 chat 取消第一次，并等它退出后才跑自己。"""
        agent = _make_agent(tmp_path, mock_llm)
        block_event = asyncio.Event()
        first_started = asyncio.Event()

        async def first_run(user_input, thread_id="default", **kwargs):
            session = agent.session_manager.get_session(thread_id)
            session.add_message("user", user_input)
            agent.session_manager.save_session(session)
            first_started.set()
            try:
                await asyncio.wait_for(block_event.wait(), timeout=10)
                return "first done"
            except asyncio.CancelledError:
                # 模拟 agent.py 的 CancelledError 分支：落盘中断标记
                interrupt_msg = "⛔ [已中断]"
                session.add_message("assistant", interrupt_msg, interrupted=True)
                agent.session_manager.save_session(session)
                raise

        agent.graph.run = first_run

        # 启动第一次 chat（不 await，让它跑在后台）
        task1 = asyncio.create_task(agent.chat("first", thread_id="t1"))
        await first_started.wait()  # 确保第一次已进入阻塞
        assert agent.get_active_run("t1") is not None, "第一次 run 应已注册"

        # 第二次 chat：换成立即返回的实现，会抢占第一次
        second_result = "second done"
        second_run_called = asyncio.Event()

        async def second_run(user_input, thread_id="default", **kwargs):
            second_run_called.set()
            return second_result

        agent.graph.run = second_run
        result2 = await agent.chat("second", thread_id="t1")

        # 第二次正常返回自己的结果
        assert result2 == second_result
        assert second_run_called.is_set()

        # 第一次被取消并已退出
        await asyncio.sleep(0.1)
        assert task1.done()

        # 中断标记已落盘到 session
        session = agent.session_manager.get_session("t1")
        contents = [m.get("content", "") for m in session.messages]
        assert any("[已中断]" in c for c in contents), \
            "被抢占的 run 应落盘中断标记"

    async def test_different_threads_no_preemption(self, tmp_path, mock_llm):
        """不同 thread_id 互不抢占，可并发。"""
        agent = _make_agent(tmp_path, mock_llm)

        ev1 = asyncio.Event()
        ev2 = asyncio.Event()
        done1 = asyncio.Event()
        done2 = asyncio.Event()

        async def run1(user_input, thread_id="default", **kwargs):
            session = agent.session_manager.get_session(thread_id)
            session.add_message("user", user_input)
            agent.session_manager.save_session(session)
            ev1.set()
            await asyncio.wait_for(done1.wait(), timeout=10)
            return "r1"

        async def run2(user_input, thread_id="default", **kwargs):
            session = agent.session_manager.get_session(thread_id)
            session.add_message("user", user_input)
            agent.session_manager.save_session(session)
            ev2.set()
            await asyncio.wait_for(done2.wait(), timeout=10)
            return "r2"

        # 两个不同 thread 并发
        agent.graph.run = run1
        task1 = asyncio.create_task(agent.chat("m1", thread_id="tA"))
        await ev1.wait()

        agent.graph.run = run2
        task2 = asyncio.create_task(agent.chat("m2", thread_id="tB"))
        await ev2.wait()

        # 两个都在跑，互不取消
        assert not task1.done()
        assert not task2.done()
        assert agent.get_active_run("tA") is not None
        assert agent.get_active_run("tB") is not None

        # 放它们完成
        done1.set()
        done2.set()
        r1 = await task1
        r2 = await task2
        assert r1 == "r1"
        assert r2 == "r2"

    async def test_get_active_run_none_when_idle(self, tmp_path, mock_llm):
        """无在跑 run 时 get_active_run 返回 None。"""
        agent = _make_agent(tmp_path, mock_llm)

        async def quick_run(user_input, thread_id="default", **kwargs):
            return "ok"

        agent.graph.run = quick_run
        assert agent.get_active_run("t1") is None
        await agent.chat("hi", thread_id="t1")
        assert agent.get_active_run("t1") is None, "完成后应清除"

    async def test_preempt_then_active_run_cleared(self, tmp_path, mock_llm):
        """抢占完成后注册表正确清除，不残留旧引用。"""
        agent = _make_agent(tmp_path, mock_llm)
        block_event = asyncio.Event()
        first_started = asyncio.Event()

        async def first_run(user_input, thread_id="default", **kwargs):
            session = agent.session_manager.get_session(thread_id)
            session.add_message("user", user_input)
            agent.session_manager.save_session(session)
            first_started.set()
            try:
                await asyncio.wait_for(block_event.wait(), timeout=10)
                return "first"
            except asyncio.CancelledError:
                raise

        async def second_run(user_input, thread_id="default", **kwargs):
            return "second"

        agent.graph.run = first_run
        task1 = asyncio.create_task(agent.chat("a", thread_id="tx"))
        await first_started.wait()

        agent.graph.run = second_run
        await agent.chat("b", thread_id="tx")

        # 注册表应只反映最新状态
        assert agent.get_active_run("tx") is None
        await asyncio.sleep(0.1)
        assert task1.done()
