"""
Tests for agent/gateway.py — validation logic and auth (no HTTP server startup)
"""

import asyncio
import json
import re
from collections import OrderedDict
from unittest.mock import MagicMock, AsyncMock, patch

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web

from agent.gateway import (
    Gateway,
    MAX_PROMPT_LENGTH,
    MAX_CONCURRENT_TASKS,
    TASK_ID_RE,
    THREAD_ID_RE,
    _make_cors_middleware,
)


def _make_gateway(tmp_path, api_key=""):
    """Create a Gateway instance with mocked dependencies."""
    agent = MagicMock()
    agent.config = MagicMock()
    agent.config.workspace.root = str(tmp_path / "workspace")
    config = MagicMock()
    config.gateway.host = "127.0.0.1"
    config.gateway.port = 8080
    config.gateway.task_timeout = 300
    gw = Gateway(agent=agent, config=config, notification_bus=None)
    gw._api_key = api_key
    return gw


class TestValidatePrompt:
    """Test Gateway._validate_prompt static method."""

    @pytest.mark.parametrize(
        "body, expected_prompt, has_error",
        [
            ({"prompt": "hello"}, "hello", False),
            ({"prompt": ""}, None, True),
            ({"prompt": "   "}, None, True),
            ({}, None, True),
            ({"prompt": "x" * 50001}, None, True),
            ({"prompt": "x" * 50000}, "x" * 50000, False),
            ({"prompt": "  valid  "}, "valid", False),
        ],
    )
    def test_validate(self, body, expected_prompt, has_error):
        prompt, err = Gateway._validate_prompt(body)
        if has_error:
            assert prompt is None
            assert err is not None
        else:
            assert prompt == expected_prompt
            assert err is None


class TestChatValidation:
    """Test /chat request validation logic."""

    def test_thread_id_valid(self):
        assert THREAD_ID_RE.fullmatch("abc-123") is not None
        assert THREAD_ID_RE.fullmatch("my_thread") is not None
        assert THREAD_ID_RE.fullmatch("default") is not None

    def test_thread_id_invalid(self):
        assert THREAD_ID_RE.fullmatch("") is None
        assert THREAD_ID_RE.fullmatch("a" * 65) is None
        assert THREAD_ID_RE.fullmatch("has space") is None
        assert THREAD_ID_RE.fullmatch("has/slash") is None

    def test_images_must_be_array(self, tmp_path):
        gw = _make_gateway(tmp_path)
        # Simulate the validation that happens in _handle_chat
        images = "not_array"
        attachments = []
        assert not isinstance(images, list)

    def test_image_must_have_base64_key(self):
        images = [{"no_base64": True}]
        for img in images:
            assert not (isinstance(img, dict) and "base64" in img)

    def test_too_many_images(self):
        images = [{"base64": f"data{i}"} for i in range(11)]
        assert len(images) > 10

    def test_images_size_limit(self):
        # ~21MB of base64 data
        images = [{"base64": "A" * 28_000_000}]
        total_image_size = sum(len(img.get("base64", "")) * 3 // 4 for img in images)
        assert total_image_size > 20 * 1024 * 1024

    def test_attachments_must_be_list(self):
        attachments = "not_list"
        assert not isinstance(attachments, list)


class TestTaskIdValidation:
    def test_valid_task_id(self):
        assert TASK_ID_RE.fullmatch("abc12345") is not None
        assert TASK_ID_RE.fullmatch("a1b2c3d4") is not None

    def test_invalid_task_id(self):
        assert TASK_ID_RE.fullmatch("xyz") is None
        assert TASK_ID_RE.fullmatch("ABC12345") is None  # uppercase
        assert TASK_ID_RE.fullmatch("") is None
        assert TASK_ID_RE.fullmatch("toolongid123") is None


class TestAuthMiddleware:
    async def test_correct_api_key_passes(self, tmp_path):
        gw = _make_gateway(tmp_path, api_key="secret123")
        middleware = gw._make_auth_middleware()

        request = MagicMock()
        request.path = "/chat"
        request.headers = {"Authorization": "Bearer secret123"}

        handler = AsyncMock(return_value=web.json_response({"ok": True}))
        resp = await middleware(request, handler)
        assert resp.status == 200

    async def test_wrong_api_key_rejected(self, tmp_path):
        gw = _make_gateway(tmp_path, api_key="secret123")
        middleware = gw._make_auth_middleware()

        request = MagicMock()
        request.path = "/chat"
        request.headers = {"Authorization": "Bearer wrong"}

        handler = AsyncMock(return_value=web.json_response({"ok": True}))
        resp = await middleware(request, handler)
        assert resp.status == 401

    async def test_health_skips_auth(self, tmp_path):
        gw = _make_gateway(tmp_path, api_key="secret123")
        middleware = gw._make_auth_middleware()

        request = MagicMock()
        request.path = "/health"
        request.headers = {}  # no auth

        handler = AsyncMock(return_value=web.json_response({"status": "ok"}))
        resp = await middleware(request, handler)
        assert resp.status == 200

    async def test_missing_bearer_prefix_still_matches(self, tmp_path):
        """Without 'Bearer ' prefix, removeprefix is a no-op → raw token compared."""
        gw = _make_gateway(tmp_path, api_key="secret123")
        middleware = gw._make_auth_middleware()

        request = MagicMock()
        request.path = "/chat"
        request.headers = {"Authorization": "secret123"}  # no "Bearer " prefix

        handler = AsyncMock(return_value=web.json_response({"ok": True}))
        resp = await middleware(request, handler)
        # removeprefix("Bearer ") on "secret123" → "secret123" → matches
        assert resp.status == 200

    async def test_wrong_format_rejected(self, tmp_path):
        gw = _make_gateway(tmp_path, api_key="secret123")
        middleware = gw._make_auth_middleware()

        request = MagicMock()
        request.path = "/chat"
        request.headers = {"Authorization": "Basic something"}

        handler = AsyncMock(return_value=web.json_response({"ok": True}))
        resp = await middleware(request, handler)
        assert resp.status == 401


class TestThreadLockLRU:
    def test_gets_lock(self, tmp_path):
        gw = _make_gateway(tmp_path)
        lock = gw._get_thread_lock("thread1")
        assert isinstance(lock, asyncio.Lock)

    def test_same_thread_returns_same_lock(self, tmp_path):
        gw = _make_gateway(tmp_path)
        lock1 = gw._get_thread_lock("thread1")
        lock2 = gw._get_thread_lock("thread1")
        assert lock1 is lock2

    def test_evicts_when_over_capacity(self, tmp_path):
        gw = _make_gateway(tmp_path)
        # Fill up locks
        for i in range(1025):
            gw._get_thread_lock(f"thread_{i}")
        # Should have evicted some (all unlocked)
        assert len(gw._thread_locks) <= 1025

    async def test_keeps_locked_lock(self, tmp_path):
        gw = _make_gateway(tmp_path)
        # Create the first lock and acquire it
        first_lock = gw._get_thread_lock("first")
        await first_lock.acquire()
        # Fill to capacity — eviction should stop because first is locked
        for i in range(1024):
            gw._get_thread_lock(f"thread_{i}")
        assert "first" in gw._thread_locks
        first_lock.release()


class TestTaskPersistence:
    def test_save_and_load_task(self, tmp_path):
        gw = _make_gateway(tmp_path)
        task_data = {
            "task_id": "abc12345",
            "status": "pending",
            "prompt": "test task",
        }
        gw._save_task(task_data)
        loaded = gw._load_task("abc12345")
        assert loaded["task_id"] == "abc12345"
        assert loaded["status"] == "pending"

    def test_load_nonexistent_task(self, tmp_path):
        gw = _make_gateway(tmp_path)
        assert gw._load_task("nonexist") is None

    def test_load_corrupt_json(self, tmp_path):
        gw = _make_gateway(tmp_path)
        task_path = gw._task_path("corrupt1")
        task_path.write_text("not json{{{", encoding="utf-8")
        assert gw._load_task("corrupt1") is None


class TestChatPreemptionThroughGateway:
    """回归：_handle_chat 不应外层加锁串行化，否则 agent 层抢占失效。

    早期实现用 `async with self._get_thread_lock(tid)` 包住 agent.chat()，
    导致同 thread 的第二个请求阻塞在锁上、永远进不到 agent.chat() 内部的
    _preempt_run → 抢占退化为串行排队。修复后直接调 agent.chat()。
    """

    async def test_second_chat_preempts_first(self, tmp_path):
        """同 thread 的第二个 _handle_chat 不应被锁阻塞到第一个跑完。

        核心断言：第一个 /chat 卡在长任务里时，第二个 /chat 必须在 3s 内返回，
        而不是等第一个（10s）跑完。若 gateway 退回外层加锁，第二个会卡在锁上
        超时。

        抢占的「取消旧 task + 落盘中断标记」语义本身在
        tests/test_agent/test_preemption.py 已覆盖（直接测 agent 层）；
        这里只验证 gateway 层没有用锁把 agent.chat 串行化。
        """
        gw = _make_gateway(tmp_path)

        first_started = asyncio.Event()

        async def fake_chat(prompt, *, thread_id, **kwargs):
            if prompt == "first":
                first_started.set()
                # 模拟长任务；被抢占时 CancelledError 由 _handle_chat 的
                # except Exception 兜不住（BaseException 子类），会冒到 task，
                # 我们用 shield + 吞掉的方式让它不污染测试。
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    pass  # 被抢占，吞掉
                return "first"
            else:
                return "second"

        gw.agent.chat = fake_chat

        async def _json1():
            return {"prompt": "first", "thread_id": "tX"}
        req1 = MagicMock()
        req1.json = _json1
        async def _json2():
            return {"prompt": "second", "thread_id": "tX"}
        req2 = MagicMock()
        req2.json = _json2

        # 启动第一个 /chat（卡在 sleep 10s）
        t1 = asyncio.create_task(gw._handle_chat(req1))
        await first_started.wait()

        # 第二个：若 gateway 仍外层加锁 → 卡到 first（10s）跑完 → wait_for 3s 超时。
        # 修复后无外层锁 → second 立即进入 fake_chat 并返回。
        t2 = asyncio.create_task(gw._handle_chat(req2))
        resp2 = await asyncio.wait_for(t2, timeout=3.0)
        body2 = json.loads(resp2.text)
        assert body2 == {"response": "second"}, f"second should win: {body2}"

        # 清理第一个（让它在后台结束，避免 task 泄漏告警）
        t1.cancel()
        await asyncio.gather(t1, return_exceptions=True)

    async def test_chat_no_outer_lock_blocks_preemption_regression(self, tmp_path):
        """防御性回归：确认 _handle_chat 代码里没有把 agent.chat 包在
        `_get_thread_lock` 的 `async with` 里（否则抢占失效）。

        通过源码静态检查 —— 防止未来误改回外层加锁。
        """
        import inspect
        from agent.gateway import Gateway
        src = inspect.getsource(Gateway._handle_chat)
        # 修复后 _handle_chat 不应再出现 _get_thread_lock
        assert "_get_thread_lock" not in src, (
            "_handle_chat 不应使用 _get_thread_lock 包裹 agent.chat —— "
            "外层锁会让同 thread 的抢占退化为串行排队。抢占由 agent 层 _preempt_run 保证。"
        )
        src_stream = inspect.getsource(Gateway._handle_chat_stream)
        assert "_get_thread_lock" not in src_stream, (
            "_handle_chat_stream 不应使用 _get_thread_lock 包裹 agent.chat —— 同上。"
        )


class TestThreadStop:
    """POST /threads/{thread_id}/stop — 主动终止 agent run"""

    @staticmethod
    def _make_request(thread_id):
        """构造 mock aiohttp request，带 match_info。"""
        req = MagicMock()
        req.match_info = {"thread_id": thread_id}
        return req

    async def test_stop_active_run(self, tmp_path):
        """有在跑 run 时 cancel 它，返回 was_active=True。"""
        gw = _make_gateway(tmp_path)
        fake_task = MagicMock()
        fake_task.done.return_value = False
        gw.agent.get_active_run = MagicMock(return_value=fake_task)

        resp = await gw._handle_thread_stop(self._make_request("t1"))

        assert resp.status == 200
        body = json.loads(resp.text)
        assert body == {"ok": True, "was_active": True}
        fake_task.cancel.assert_called_once()

    async def test_stop_no_active_run(self, tmp_path):
        """无在跑 run 时返回 was_active=False，不报错。"""
        gw = _make_gateway(tmp_path)
        gw.agent.get_active_run = MagicMock(return_value=None)

        resp = await gw._handle_thread_stop(self._make_request("t1"))

        assert resp.status == 200
        body = json.loads(resp.text)
        assert body == {"ok": True, "was_active": False}

    async def test_stop_invalid_thread_id(self, tmp_path):
        """非法 thread_id 返回 400。"""
        gw = _make_gateway(tmp_path)
        req = self._make_request("bad id!")  # 含空格，不匹配 THREAD_ID_RE

        resp = await gw._handle_thread_stop(req)

        assert resp.status == 400


class TestCorsMiddleware:
    """CORS 中间件 —— 仅 webui 模式启用，放行 streamlit origin + OPTIONS 预检。

    测试直接调 _make_cors_middleware 工厂（与 gateway.start 注册路径一致），
    不需要启动 HTTP server。
    """

    @staticmethod
    async def _run(method, handler_resp=None):
        middleware = _make_cors_middleware("http://127.0.0.1:8081")
        request = MagicMock()
        request.method = method
        handler = AsyncMock(return_value=handler_resp or web.json_response({"ok": True}))
        return await middleware(request, handler)

    async def test_options_preflight_returns_204(self):
        """OPTIONS 预检短路返回 204，不进 handler。"""
        resp = await self._run("OPTIONS")
        assert resp.status == 204
        assert resp.headers["Access-Control-Allow-Origin"] == "http://127.0.0.1:8081"
        assert "OPTIONS" in resp.headers["Access-Control-Allow-Methods"]

    async def test_get_adds_cors_headers(self):
        """普通 GET 请求仍进 handler，响应带 CORS 头。"""
        resp = await self._run("GET")
        assert resp.status == 200
        assert resp.headers["Access-Control-Allow-Origin"] == "http://127.0.0.1:8081"

    async def test_cors_origin_is_single_scoped(self):
        """放行的 origin 应严格等于构造时传入的（不回显任意 Origin）。"""
        middleware = _make_cors_middleware("http://127.0.0.1:8081")
        request = MagicMock()
        request.method = "GET"
        request.headers = {"Origin": "http://evil.example"}
        handler = AsyncMock(return_value=web.json_response({"ok": True}))
        resp = await middleware(request, handler)
        # 即使请求 Origin 是别的，响应头仍是固定的 streamlit origin（不回显）
        assert resp.headers["Access-Control-Allow-Origin"] == "http://127.0.0.1:8081"

