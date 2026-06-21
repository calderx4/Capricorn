"""
Tests for exec_tools.py — ExecTool

重点验证进程组隔离与回收（start_new_session + killpg）：
- 超时时杀掉整个进程组，含后台 `&` / `nohup` 起的子进程
- 正常返回时保留后台进程（保留 agent 起 dev server 的能力）
"""

import asyncio
import socket

import pytest

from capabilities.tools.builtin.extensions.exec_tools import ExecTool


# ── Helpers ───────────────────────────────────────────────

def _make_exec_tool(tmp_path, sandbox=False):
    """构造 ExecTool。测试里 sandbox=False，命令在系统级执行（http.server 等需系统 PATH）。"""
    return ExecTool(workspace_root=str(tmp_path), sandbox=sandbox)


def _free_port() -> int:
    """取一个空闲端口（绑定后立即释放，给 http.server 用）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _pkill(pattern: str) -> None:
    """兜底清理：杀掉匹配 pattern 的残留进程，防止测试失败导致泄漏。"""
    proc = await asyncio.create_subprocess_shell(
        f"pkill -9 -f '{pattern}' || true",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()


async def _server_alive(port: int) -> bool:
    """检查指定端口是否还有 http.server 在监听。"""
    proc = await asyncio.create_subprocess_shell(
        f"lsof -ti :{port} || true",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    return bool(stdout and stdout.strip())


# ── Basic Tests ───────────────────────────────────────────

class TestExecToolBasic:

    async def test_simple_command(self, tmp_path):
        """普通命令返回 stdout"""
        tool = _make_exec_tool(tmp_path)
        result = await tool.execute(command="echo hello")
        assert "hello" in result

    async def test_exit_code_in_output(self, tmp_path):
        """非零退出码会附在输出里"""
        tool = _make_exec_tool(tmp_path)
        result = await tool.execute(command="exit 7")
        assert "7" in result

    async def test_no_output(self, tmp_path):
        """无输出命令返回占位文本"""
        tool = _make_exec_tool(tmp_path)
        result = await tool.execute(command="true")
        assert result == "(no output)"

    async def test_stderr_captured(self, tmp_path):
        """stderr 被捕获并标注"""
        tool = _make_exec_tool(tmp_path)
        result = await tool.execute(command="echo oops 1>&2")
        assert "stderr" in result
        assert "oops" in result


# ── Process Group Isolation Tests ─────────────────────────

class TestProcessGroupCleanup:
    """核心：验证 start_new_session + killpg 能回收后台进程。"""

    async def test_timeout_kills_background_process_group(self, tmp_path):
        """超时时杀掉整个进程组：后台 http.server 不能残留。"""
        port = _free_port()
        pattern = f"http.server {port}"
        # 后台起 server（重定向到文件，模拟原故障现场），主进程 sleep 999 必然超时
        cmd = (
            f"nohup python3 -m http.server {port} > /tmp/_exec_srv_{port}.log 2>&1 &"
            f" sleep 999"
        )
        tool = _make_exec_tool(tmp_path)
        try:
            result = await tool.execute(command=cmd, timeout=2)
            # 1) 返回超时错误
            assert "timed out" in result.lower()
            # 2) 给 killpg 一点时间生效
            await asyncio.sleep(0.5)
            # 3) 关键断言：后台 server 必须已被回收
            assert not await _server_alive(port), \
                "超时后后台 http.server 仍在运行 —— 进程组回收失败"
        finally:
            await _pkill(pattern)

    async def test_normal_return_keeps_background_process(self, tmp_path):
        """正常返回时保留后台进程（保留 agent 起 dev server 的能力）。"""
        port = _free_port()
        pattern = f"http.server {port}"
        # 后台起 server，主进程 sleep 1 后 echo（会正常返回，不超时）
        cmd = (
            f"nohup python3 -m http.server {port} > /tmp/_exec_srv_{port}.log 2>&1 &"
            f" sleep 1; echo started"
        )
        tool = _make_exec_tool(tmp_path)
        try:
            result = await tool.execute(command=cmd, timeout=15)
            assert "started" in result
            # 关键断言：正常返回时后台 server 应该还活着
            await asyncio.sleep(0.3)
            assert await _server_alive(port), \
                "正常返回后后台 http.server 不在运行 —— 不应被回收"
        finally:
            await _pkill(pattern)

    async def test_multiple_dangling_in_complex_pipeline(self, tmp_path):
        """复杂场景：多个后台进程 + 超时，全部回收。"""
        port1 = _free_port()
        port2 = _free_port()
        cmd = (
            f"nohup python3 -m http.server {port1} > /tmp/_exec_s1.log 2>&1 &"
            f" nohup python3 -m http.server {port2} > /tmp/_exec_s2.log 2>&1 &"
            f" sleep 999"
        )
        tool = _make_exec_tool(tmp_path)
        try:
            result = await tool.execute(command=cmd, timeout=2)
            assert "timed out" in result.lower()
            await asyncio.sleep(0.5)
            assert not await _server_alive(port1), "server1 未被回收"
            assert not await _server_alive(port2), "server2 未被回收"
        finally:
            await _pkill(f"http.server {port1}")
            await _pkill(f"http.server {port2}")


# ── Preemption / Cancellation Tests ───────────────────────

class TestCancelReapsProcessGroup:
    """抢占取消 execute 协程时，整个进程组（含后台子进程）必须被回收。

    CancelledError 是 BaseException，不进 except Exception；必须靠单独的
    except asyncio.CancelledError 分支调 _terminate_process_group。
    """

    async def test_cancel_reaps_background_on_preempt(self, tmp_path):
        """取消正在执行的 exec（含后台 http.server）→ 子进程组全部回收。"""
        port = _free_port()
        pattern = f"http.server {port}"
        # 后台起 server + 主进程 sleep 999（模拟被抢占的长命令）
        cmd = (
            f"nohup python3 -m http.server {port} > /tmp/_exec_cxl_{port}.log 2>&1 &"
            f" sleep 999"
        )
        tool = _make_exec_tool(tmp_path)
        try:
            task = asyncio.create_task(tool.execute(command=cmd, timeout=120))
            # 确认 server 已起来
            await asyncio.sleep(1.0)
            assert await _server_alive(port), "前置：后台 server 应在运行"

            # 抢占式取消
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            # 给 _terminate_process_group 一点时间生效
            await asyncio.sleep(0.5)
            # 关键断言：取消后后台 server 必须已被回收
            assert not await _server_alive(port), \
                "取消 execute 后后台 http.server 仍在运行 —— CancelledError 回收失败"
        finally:
            await _pkill(pattern)

    async def test_cancel_propagates_cancelled_error(self, tmp_path):
        """取消 execute 必须 re-raise CancelledError（不能吞成正常返回）。

        抢占方靠 CancelledError 判断旧 run 已退出。
        """
        tool = _make_exec_tool(tmp_path)
        task = asyncio.create_task(tool.execute(command="sleep 999", timeout=120))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
