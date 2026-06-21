"""DeliverFileTool 测试。

覆盖：
- 文件不存在 → Error
- 无渠道（CLI / gateway / source=None / channel_manager=None）→ 降级返回路径
- 渠道不支持发文件 → 明确告知不支持
- 飞书来源 + 支持渠道 → 调用 channel_manager.send_file，成功/失败文案
"""

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock

import pytest

_spec = importlib.util.spec_from_file_location(
    "deliver_tools",
    "capabilities/tools/builtin/extensions/deliver_tools.py",
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
DeliverFileTool = _mod.DeliverFileTool


def _load_tool(agent):
    return DeliverFileTool(agent)


def _mock_agent(workspace_root: str, source, channel_manager=None):
    """构造一个 mock agent：暴露 config.workspace / get_current_source / _channel_manager。"""
    agent = MagicMock()
    agent.config.workspace.root = workspace_root
    agent.config.workspace.sandbox = True
    agent.get_current_source.return_value = source
    agent._channel_manager = channel_manager
    return agent


def _mock_cm(supports=True, send_ok=True):
    """构造一个 mock ChannelManager，含一个名为 feishu 的渠道。"""
    cm = MagicMock()
    cm.send_file = AsyncMock(return_value=send_ok)
    ch = MagicMock()
    ch.name = "feishu"
    ch.supports_file_delivery = supports
    cm.channels = [ch]
    return cm


class TestDeliverFileMissing:

    @pytest.mark.asyncio
    async def test_file_not_found(self, workspace_root):
        agent = _mock_agent(workspace_root, source={"type": "feishu", "chat_id": "ou_1"},
                            channel_manager=_mock_cm())
        tool = _load_tool(agent)
        result = await tool.execute(path="nope.html")
        assert "Error" in result
        assert "不存在" in result


class TestDeliverFileDegrade:

    @pytest.mark.asyncio
    async def test_no_channel_manager(self, workspace_root):
        """channel_manager=None（CLI/WebUI 模式）→ 降级返回路径。"""
        (Path(workspace_root) / "f.html").write_text("x")
        agent = _mock_agent(workspace_root, source={"type": "feishu", "chat_id": "ou_1"},
                            channel_manager=None)
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "无对话渠道" in result
        assert "f.html" in result

    @pytest.mark.asyncio
    async def test_cli_source(self, workspace_root):
        (Path(workspace_root) / "f.html").write_text("x")
        agent = _mock_agent(workspace_root, source={"type": "cli"}, channel_manager=_mock_cm())
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "无对话渠道" in result

    @pytest.mark.asyncio
    async def test_gateway_source(self, workspace_root):
        (Path(workspace_root) / "f.html").write_text("x")
        agent = _mock_agent(workspace_root, source={"type": "gateway"}, channel_manager=_mock_cm())
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "无对话渠道" in result

    @pytest.mark.asyncio
    async def test_source_none(self, workspace_root):
        (Path(workspace_root) / "f.html").write_text("x")
        agent = _mock_agent(workspace_root, source=None, channel_manager=_mock_cm())
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "无对话渠道" in result


class TestDeliverFileUnsupportedChannel:

    @pytest.mark.asyncio
    async def test_channel_does_not_support_file(self, workspace_root):
        (Path(workspace_root) / "f.html").write_text("x")
        agent = _mock_agent(
            workspace_root,
            source={"type": "feishu", "chat_id": "ou_1"},
            channel_manager=_mock_cm(supports=False),
        )
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "不支持发送文件" in result


class TestDeliverFileSuccess:

    @pytest.mark.asyncio
    async def test_routes_to_channel_manager(self, workspace_root):
        (Path(workspace_root) / "f.html").write_text("x")
        cm = _mock_cm(supports=True, send_ok=True)
        agent = _mock_agent(
            workspace_root,
            source={"type": "feishu", "chat_id": "ou_target"},
            channel_manager=cm,
        )
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "已通过" in result and "feishu" in result
        cm.send_file.assert_awaited_once()
        args = cm.send_file.call_args.args
        assert args[0] == "feishu"
        assert args[1] == "ou_target"
        assert args[2].endswith("f.html")

    @pytest.mark.asyncio
    async def test_send_failure_message(self, workspace_root):
        (Path(workspace_root) / "f.html").write_text("x")
        cm = _mock_cm(supports=True, send_ok=False)
        agent = _mock_agent(
            workspace_root,
            source={"type": "feishu", "chat_id": "ou_1"},
            channel_manager=cm,
        )
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "发送未成功" in result

    @pytest.mark.asyncio
    async def test_send_exception_returns_error(self, workspace_root):
        (Path(workspace_root) / "f.html").write_text("x")
        cm = _mock_cm(supports=True, send_ok=True)
        cm.send_file = AsyncMock(side_effect=RuntimeError("network down"))
        agent = _mock_agent(
            workspace_root,
            source={"type": "feishu", "chat_id": "ou_1"},
            channel_manager=cm,
        )
        tool = _load_tool(agent)
        result = await tool.execute(path="f.html")
        assert "Error" in result and "network down" in result
