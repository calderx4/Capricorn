"""渠道层 send_file 能力测试。

覆盖：
- BaseChannel.send_file 默认实现（返回 False / supports_file_delivery 默认 False）
- ChannelManager.send_file 路由（找到渠道→转发；找不到→False；异常→False）
- FeishuChannel.send_file：图片走 image 通道、普通文件走 file 通道、降级场景
"""

import json
from unittest.mock import MagicMock

import pytest

from agent.channels import BaseChannel
from agent.channels.manager import ChannelManager
from agent.channels.feishu import FeishuChannel, FEISHU_AVAILABLE

# 未安装 lark-oapi 时，跳过依赖飞书 SDK builder 类（CreateImageRequest 等）的用例。
# 这些类在 feishu.py 顶部 try-import，SDK 缺失即不存在，send_file 的上传路径会
# NameError —— 所以必须 skip，而不是报 FAILED。
_FEISHU_SDK_NEEDED = pytest.mark.skipif(
    not FEISHU_AVAILABLE, reason="lark-oapi 未安装（pip install lark-oapi）"
)


# ── 测试用 FakeChannel（实现抽象方法 + send_file）──────────────────────

class FakeChannel(BaseChannel):
    name = "fake"
    display_name = "Fake"

    def __init__(self, supports=True):
        super().__init__(MagicMock(), MagicMock())
        self.sent_files = []
        self._supports = supports

    async def start(self):
        pass

    async def stop(self):
        pass

    async def send(self, chat_id, content, **kwargs):
        pass

    async def send_file(self, chat_id, file_path, filename=None):
        self.sent_files.append((chat_id, file_path, filename))
        return self._supports

    @property
    def supports_file_delivery(self):
        return self._supports


# ── BaseChannel 默认行为 ──────────────────────────────────────────────

class TestBaseChannelDefault:

    @pytest.mark.asyncio
    async def test_default_send_file_returns_false(self):
        """BaseChannel 未覆写 send_file 时默认不支持。"""
        ch = FakeChannel(supports=False)
        # 直接调基类实现，确认默认返回 False
        ok = await BaseChannel.send_file(ch, "ou_x", "/tmp/x.bin")
        assert ok is False

    @pytest.mark.asyncio
    async def test_default_supports_file_delivery_false(self):
        """不覆写 supports_file_delivery 的子类，默认为 False。"""

        class BareChannel(BaseChannel):
            name = "bare"
            async def start(self): ...
            async def stop(self): ...
            async def send(self, chat_id, content, **kwargs): ...

        assert BareChannel(MagicMock(), MagicMock()).supports_file_delivery is False
        # 覆写过的子类为 True
        assert FakeChannel().supports_file_delivery is True


# ── ChannelManager 路由 ───────────────────────────────────────────────

def _make_manager(channels):
    cm = ChannelManager.__new__(ChannelManager)
    cm.channels = channels
    return cm


class TestChannelManagerSendFile:

    @pytest.mark.asyncio
    async def test_routes_to_matching_channel(self):
        ch = FakeChannel(supports=True)
        cm = _make_manager([ch])
        ok = await cm.send_file("fake", "ou_abc", "/path/to/file.html", "file.html")
        assert ok is True
        assert ch.sent_files == [("ou_abc", "/path/to/file.html", "file.html")]

    @pytest.mark.asyncio
    async def test_unknown_channel_returns_false(self):
        cm = _make_manager([FakeChannel()])
        ok = await cm.send_file("nonexistent", "ou_abc", "/p/f.html")
        assert ok is False

    @pytest.mark.asyncio
    async def test_unsupported_channel_returns_false(self):
        """渠道存在但不支持发文件（send_file 返回 False）→ manager 也返回 False。"""
        ch = FakeChannel(supports=False)
        cm = _make_manager([ch])
        ok = await cm.send_file("fake", "ou_abc", "/p/f.html")
        assert ok is False

    @pytest.mark.asyncio
    async def test_exception_returns_false(self):
        class BoomChannel(FakeChannel):
            async def send_file(self, chat_id, file_path, filename=None):
                raise RuntimeError("boom")
        cm = _make_manager([BoomChannel()])
        ok = await cm.send_file("fake", "ou_abc", "/p/f.html")
        assert ok is False


# ── FeishuChannel.send_file ───────────────────────────────────────────

def _make_feishu_channel():
    """构造一个未启动 WebSocket 的 FeishuChannel（仅注入 mock client）。"""
    ch = FeishuChannel.__new__(FeishuChannel)
    BaseChannel.__init__(ch, MagicMock(), MagicMock())
    ch._client = MagicMock()
    return ch


def _ok_response(key: str, key_attr: str = "image_key"):
    resp = MagicMock()
    resp.success.return_value = True
    setattr(resp.data, key_attr, key)
    return resp


class TestFeishuImageVsFileDetection:

    def test_png_is_image_by_magic(self):
        assert FeishuChannel._is_image("x.dat", b"\x89PNG\r\n\x1a\n") is True

    def test_jpeg_is_image_by_magic(self):
        assert FeishuChannel._is_image("x.dat", b"\xff\xd8\xff\xe0") is True

    def test_html_not_image(self):
        assert FeishuChannel._is_image("index.html", b"<!DOCTYPE html>") is False

    def test_image_by_extension(self):
        assert FeishuChannel._is_image("photo.png", b"\x00" * 8) is True
        assert FeishuChannel._is_image("photo.jpg", b"\x00" * 8) is True

    def test_feishu_file_type_known(self):
        assert FeishuChannel._feishu_file_type("a.pdf") == "pdf"
        assert FeishuChannel._feishu_file_type("a.xlsx") == "xls"

    def test_feishu_file_type_fallback_stream(self):
        assert FeishuChannel._feishu_file_type("index.html") == "stream"
        assert FeishuChannel._feishu_file_type("archive.zip") == "stream"


class TestFeishuSendFile:

    # 这些用例触达 _upload_image_sync / _upload_file_sync，会构建真实的
    # CreateImageRequest.builder()... —— 需要 lark-oapi 才能实例化。
    pytestmark = _FEISHU_SDK_NEEDED

    @pytest.mark.asyncio
    async def test_image_routed_to_image_channel(self, tmp_path):
        """png → 上传为 image，以 image 消息发送。"""
        ch = _make_feishu_channel()
        f = tmp_path / "pic.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

        ch._client.im.v1.image.create.return_value = _ok_response("img_key_1", "image_key")
        # 让 _send_message_sync 真实跑通：message.create 返回 success
        send_resp = MagicMock()
        send_resp.success.return_value = True
        ch._client.im.v1.message.create.return_value = send_resp

        ok = await ch.send_file("ou_user", str(f))
        assert ok is True
        ch._client.im.v1.image.create.assert_called_once()
        ch._client.im.v1.file.create.assert_not_called()
        # 校验最终发送的消息类型是 image
        sent_req = ch._client.im.v1.message.create.call_args.args[0]
        body = sent_req.request_body
        content = json.loads(body.content)
        assert body.msg_type == "image"
        assert content == {"image_key": "img_key_1"}

    @pytest.mark.asyncio
    async def test_file_routed_to_file_channel(self, tmp_path):
        """html → 上传为 file，以 file 消息发送。"""
        ch = _make_feishu_channel()
        f = tmp_path / "index.html"
        f.write_text("<!DOCTYPE html><html></html>", encoding="utf-8")

        ch._client.im.v1.file.create.return_value = _ok_response("file_key_1", "file_key")
        send_resp = MagicMock()
        send_resp.success.return_value = True
        ch._client.im.v1.message.create.return_value = send_resp

        ok = await ch.send_file("ou_user", str(f), filename="site.html")
        assert ok is True
        ch._client.im.v1.file.create.assert_called_once()
        ch._client.im.v1.image.create.assert_not_called()

        sent_req = ch._client.im.v1.message.create.call_args.args[0]
        body = sent_req.request_body
        assert body.msg_type == "file"
        assert json.loads(body.content) == {"file_key": "file_key_1"}

    @pytest.mark.asyncio
    async def test_group_chat_id_uses_chat_id_type(self, tmp_path):
        """oc_ 开头（群聊）→ receive_id_type = chat_id。"""
        ch = _make_feishu_channel()
        f = tmp_path / "a.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n")
        ch._client.im.v1.image.create.return_value = _ok_response("k", "image_key")
        send_resp = MagicMock()
        send_resp.success.return_value = True
        ch._client.im.v1.message.create.return_value = send_resp

        await ch.send_file("oc_group", str(f))
        sent_req = ch._client.im.v1.message.create.call_args.args[0]
        assert sent_req.receive_id_type == "chat_id"

    @pytest.mark.asyncio
    async def test_no_client_returns_false(self, tmp_path):
        ch = _make_feishu_channel()
        ch._client = None
        f = tmp_path / "a.html"
        f.write_text("x")
        assert await ch.send_file("ou_user", str(f)) is False

    @pytest.mark.asyncio
    async def test_missing_file_returns_false(self, tmp_path):
        ch = _make_feishu_channel()
        assert await ch.send_file("ou_user", str(tmp_path / "nope.html")) is False

    @pytest.mark.asyncio
    async def test_oversized_file_returns_false(self, tmp_path):
        ch = _make_feishu_channel()
        f = tmp_path / "big.html"
        # 写一个超过 _MAX_FILE_BYTES（30MB）的稀疏大文件
        f.write_bytes(b"\x00" * (32 * 1024 * 1024))
        assert await ch.send_file("ou_user", str(f)) is False

    @pytest.mark.asyncio
    async def test_upload_failure_returns_false(self, tmp_path):
        """image.create 返回 failure → send_file 返回 False，不会调用 message.create。"""
        ch = _make_feishu_channel()
        f = tmp_path / "a.png"
        f.write_bytes(b"\x89PNG\r\n\x1a\n")
        fail_resp = MagicMock()
        fail_resp.success.return_value = False
        fail_resp.code = 99
        fail_resp.msg = "denied"
        ch._client.im.v1.image.create.return_value = fail_resp

        assert await ch.send_file("ou_user", str(f)) is False
        ch._client.im.v1.message.create.assert_not_called()

    def test_supports_file_delivery_true(self):
        assert FeishuChannel.__new__(FeishuChannel).supports_file_delivery is True
