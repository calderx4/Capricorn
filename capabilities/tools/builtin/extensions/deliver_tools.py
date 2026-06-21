"""
Deliver File Tool - 把工作区产出交付到用户当前对话渠道

为什么有这个工具：Agent 常常为用户产出成品文件（HTML / PDF / 图片 / Excel / zip ...），
但渠道层默认只能回文字。没有这个工具时，Agent 只能让用户自己去工作区翻文件、
或者贴一大段代码让用户手动保存——交付体验很差。本工具让 Agent 一次调用就把文件
直接发到用户当前的对话渠道（飞书等）。
"""

from typing import Any, Dict

from loguru import logger

from core.base_tool import BaseTool
from core.sandbox import resolve_path as _resolve_path


class DeliverFileTool(BaseTool):
    """把工作区里的文件交付到用户当前对话渠道。"""

    auto_discover = False  # 手动注册，需要 agent 引用（读 source / channel_manager）

    def __init__(self, agent):
        self._agent = agent

    @property
    def name(self) -> str:
        return "deliver_file"

    @property
    def description(self) -> str:
        return (
            "把你在工作区里产出的成品文件，直接发送到用户当前的对话渠道（飞书等）。\n"
            "何时调用：当你为用户做出了一个要交给对方的文件时——例如 HTML 网页、PDF、图片、Excel、zip 包等。"
            "先调用本工具把文件发出去，再用普通文字回复说明用途/打开方式；"
            "不要只贴代码，也不要让用户自己去工作区找文件。\n"
            "参数：path（必填）= 工作区内文件的路径，可用相对路径（如 main/site/index.html）或绝对路径。\n"
            "图片会以可预览的图片消息发送，其它文件以可下载的附件发送。"
            "若当前没有对话渠道（CLI / WebUI 模式），返回文件在工作区内的路径。"
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "工作区内待交付文件的路径（相对或绝对）",
                },
            },
            "required": ["path"],
        }

    async def execute(self, path: str) -> str:
        cfg = self._agent.config.workspace
        try:
            resolved = _resolve_path(path, cfg.root, cfg.sandbox)
        except Exception as e:
            return f"Error: 路径解析失败：{e}"

        if not resolved.exists() or not resolved.is_file():
            return f"Error: 文件不存在或不是文件：{path}"

        source = self._agent.get_current_source()
        cm = getattr(self._agent, "_channel_manager", None)

        # 降级：无 channel_manager / 无来源 / 来源不是渠道（cli / gateway / WebUI）
        if (
            cm is None
            or source is None
            or source.get("type") in ("cli", "gateway")
            or not source.get("chat_id")
        ):
            return (
                f"已生成文件，但当前无对话渠道可推送（{self._describe_source(source)}）。\n"
                f"文件位于工作区：{resolved}"
            )

        source_type = source["type"]
        chat_id = source["chat_id"]

        # 渠道未实现 send_file（默认返回 False）→ 不假装成功
        if not self._channel_supports_file(cm, source_type):
            return f"当前渠道「{source_type}」不支持发送文件，文件位于工作区：{resolved}"

        try:
            ok = await cm.send_file(source_type, chat_id, str(resolved))
        except Exception as e:
            logger.error(f"[deliver_file] send_file error: {e}")
            return f"Error: 发送失败：{e}"

        if ok:
            return f"已通过「{source_type}」把文件发给用户：{resolved.name}"
        return f"发送未成功（渠道返回失败），文件位于工作区：{resolved}"

    @staticmethod
    def _describe_source(source) -> str:
        if source is None:
            return "source 未设置"
        return f"来源类型={source.get('type', '?')}"

    @staticmethod
    def _channel_supports_file(cm, source_type: str) -> bool:
        for ch in getattr(cm, "channels", []):
            if ch.name == source_type:
                return getattr(ch, "supports_file_delivery", False)
        return False
