"""
Tests for background process management:
- process_utils: detect_background_command / register / list / update / terminate
- ExecTool: 后台命令自动登记 + 返回 task_id
- ManageBackgroundTool: list / stop / stop_all
- ExecTool.cleanup: 关闭时扫所有 running 记录 killpg
"""

import asyncio
import json
import socket

import pytest

from capabilities.tools.builtin.extensions.exec_tools import ExecTool
from capabilities.tools.builtin.extensions.background_tools import ManageBackgroundTool
from capabilities.tools.builtin.extensions.process_utils import (
    detect_background_command,
    list_background,
    register_background,
    update_background_status,
)


# ── Helpers ───────────────────────────────────────────────

def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _pkill(pattern: str) -> None:
    proc = await asyncio.create_subprocess_shell(
        f"pkill -9 -f '{pattern}' || true",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()


async def _port_in_use(port: int) -> bool:
    proc = await asyncio.create_subprocess_shell(
        f"lsof -ti :{port} || true",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return bool(out and out.strip())


# ── detect_background_command ─────────────────────────────

class TestDetectBackgroundCommand:

    @pytest.mark.parametrize(
        "command, expected",
        [
            # 后台执行符
            ("sleep 10 &", True),
            ("nohup python3 -m http.server 8000 &", True),
            # 显式后台关键词
            ("nohup python3 server.py", True),
            ("disown %1", True),
            ("setsid foo", True),
            # 非后台
            ("echo ok", False),
            ("a && b && c", False),       # && 是逻辑与,不是后台
            ("a || b", False),
            ("echo $(whoami)", False),    # $() 是命令替换,不是后台
            ("ls -la", False),
            ("", False),
        ],
    )
    def test_detection(self, command, expected):
        assert detect_background_command(command) is expected


# ── ExecTool 自动登记 ─────────────────────────────────────

class TestExecRegistration:
    """exec 跑后台命令 → 自动登记 + 返回 task_id;普通命令不登记。"""

    async def test_background_command_registered(self, tmp_path):
        port = _free_port()
        pattern = f"http.server {port}"
        cmd = f"nohup python3 -m http.server {port} > /tmp/_t_bg.log 2>&1 & sleep 1; echo started"
        tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        try:
            result = await tool.execute(command=cmd, timeout=15)
            # 1) 返回含 task_id
            assert "task_id=bg_" in result
            # 2) 提取 task_id
            task_id = result.split("task_id=")[1].split(" ")[0]
            assert task_id.startswith("bg_")
            # 3) 磁盘 JSON 存在
            records = list_background(str(tmp_path))
            assert len(records) == 1
            assert records[0]["id"] == task_id
            assert records[0]["status"] == "running"
            assert records[0]["command"] == cmd
        finally:
            await _pkill(pattern)

    async def test_normal_command_not_registered(self, tmp_path):
        """普通命令(无 &)不登记。"""
        tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        result = await tool.execute(command="echo hello")
        assert "hello" in result
        assert "task_id" not in result
        # 没有登记记录
        assert list_background(str(tmp_path)) == []

    async def test_timeout_command_not_registered(self, tmp_path):
        """超时的命令不登记(已被进程组杀掉)。"""
        tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        result = await tool.execute(command="sleep 999", timeout=2)
        assert "timed out" in result.lower()
        # 超时路径不登记
        assert list_background(str(tmp_path)) == []


# ── ManageBackgroundTool ──────────────────────────────────

class TestManageBackground:

    async def test_list_empty(self, tmp_path):
        """无后台进程时 list 返回提示。"""
        tool = ManageBackgroundTool(workspace_root=str(tmp_path))
        result = await tool.execute(action="list")
        assert "没有" in result or "无" in result

    async def test_stop_nonexistent_task(self, tmp_path):
        """stop 不存在的 task_id 友好报错。"""
        tool = ManageBackgroundTool(workspace_root=str(tmp_path))
        result = await tool.execute(action="stop", task_id="bg_nope")
        assert "找不到" in result or "Error" in result

    async def test_list_after_register(self, tmp_path):
        """exec 登记 → manage_background list 能看到。"""
        port = _free_port()
        pattern = f"http.server {port}"
        exec_tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        mgr_tool = ManageBackgroundTool(workspace_root=str(tmp_path))
        try:
            r = await exec_tool.execute(
                command=f"nohup python3 -m http.server {port} > /tmp/_t.log 2>&1 & sleep 1; echo ok",
                timeout=15,
            )
            task_id = r.split("task_id=")[1].split(" ")[0]
            listing = await mgr_tool.execute(action="list")
            assert task_id in listing
            assert "running" in listing
        finally:
            await _pkill(pattern)

    async def test_stop_kills_process(self, tmp_path):
        """stop 真正杀掉后台进程 + 更新状态。"""
        port = _free_port()
        pattern = f"http.server {port}"
        exec_tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        mgr_tool = ManageBackgroundTool(workspace_root=str(tmp_path))
        try:
            r = await exec_tool.execute(
                command=f"nohup python3 -m http.server {port} > /tmp/_t.log 2>&1 & sleep 1; echo ok",
                timeout=15,
            )
            task_id = r.split("task_id=")[1].split(" ")[0]
            # 确认 server 在跑
            await asyncio.sleep(0.3)
            assert await _port_in_use(port), "server 应在运行"
            # stop
            result = await mgr_tool.execute(action="stop", task_id=task_id)
            assert "已停止" in result
            # 确认 server 死了
            await asyncio.sleep(0.5)
            assert not await _port_in_use(port), "server 应已被杀"
            # 状态更新
            records = list_background(str(tmp_path))
            stopped = [r for r in records if r["id"] == task_id]
            assert stopped and stopped[0]["status"] == "stopped"
        finally:
            await _pkill(pattern)

    async def test_stop_all(self, tmp_path):
        """stop_all 批量停止所有 running 进程。"""
        port1 = _free_port()
        port2 = _free_port()
        exec_tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        mgr_tool = ManageBackgroundTool(workspace_root=str(tmp_path))
        try:
            await exec_tool.execute(
                command=f"nohup python3 -m http.server {port1} > /tmp/_t1.log 2>&1 & sleep 1; echo ok",
                timeout=15,
            )
            await exec_tool.execute(
                command=f"nohup python3 -m http.server {port2} > /tmp/_t2.log 2>&1 & sleep 1; echo ok",
                timeout=15,
            )
            # 两个都在跑
            await asyncio.sleep(0.3)
            assert await _port_in_use(port1)
            assert await _port_in_use(port2)
            # stop_all
            result = await mgr_tool.execute(action="stop_all")
            assert "已停止" in result
            assert "2" in result
            # 都死了
            await asyncio.sleep(0.5)
            assert not await _port_in_use(port1)
            assert not await _port_in_use(port2)
        finally:
            await _pkill(f"http.server {port1}")
            await _pkill(f"http.server {port2}")

    async def test_stop_all_when_none_running(self, tmp_path):
        """没有 running 进程时 stop_all 友好返回。"""
        mgr_tool = ManageBackgroundTool(workspace_root=str(tmp_path))
        result = await mgr_tool.execute(action="stop_all")
        assert "没有" in result or "无" in result

    async def test_unknown_action(self, tmp_path):
        """未知 action 友好报错。"""
        mgr_tool = ManageBackgroundTool(workspace_root=str(tmp_path))
        result = await mgr_tool.execute(action="frobnicate")
        assert "Error" in result


# ── ExecTool.cleanup ──────────────────────────────────────

class TestExecCleanup:

    async def test_cleanup_kills_running(self, tmp_path):
        """ExecTool.cleanup() 杀掉所有 running 后台进程。"""
        port = _free_port()
        pattern = f"http.server {port}"
        exec_tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        try:
            await exec_tool.execute(
                command=f"nohup python3 -m http.server {port} > /tmp/_t.log 2>&1 & sleep 1; echo ok",
                timeout=15,
            )
            await asyncio.sleep(0.3)
            assert await _port_in_use(port), "server 应在运行"
            # 调 cleanup
            await exec_tool.cleanup()
            await asyncio.sleep(0.5)
            assert not await _port_in_use(port), "cleanup 应杀掉 server"
            # 状态都变 stopped
            records = list_background(str(tmp_path))
            assert all(r["status"] == "stopped" for r in records)
        finally:
            await _pkill(pattern)

    async def test_cleanup_no_op_when_empty(self, tmp_path):
        """没有后台进程时 cleanup 不报错。"""
        exec_tool = ExecTool(workspace_root=str(tmp_path), sandbox=False)
        await exec_tool.cleanup()  # 应静默成功
