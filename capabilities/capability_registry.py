"""
Capability Registry - 能力注册中心

职责：
- 统一管理 Tool（builtin / mcp / workflow）
- 提供 create 工厂方法
- 协调执行
- v0.4.0：支持 vertical 多根扫描（内置 + active vertical 叠加）
"""

import importlib.util
import inspect
import json
from typing import Dict, Any, Iterable
from loguru import logger

from pathlib import Path

from capabilities.tools.registry import ToolRegistry
from core.base_tool import BaseTool
from core.base_workflow import BaseWorkflow
from core.paths import BUILTIN_EXTENSIONS, WORKFLOW_EXTENSIONS, VERTICAL_HUB_DIR


class CapabilityRegistry:
    """能力注册中心 - 统一管理所有 Tool（builtin / mcp / workflow）"""

    def __init__(self):
        self.tools = ToolRegistry()
        self._mcp_manager = None
        self._vertical_dir: Path = None  # active vertical 目录；None = 纯通用

    @classmethod
    async def create(cls, mcp_servers: Dict[str, Any] = None, workspace_root: str = "./workspace",
                     sandbox: bool = True, skill_manager=None, blocked_commands: list = None,
                     allowed_commands: list = None, vertical_active: str = None) -> "CapabilityRegistry":
        registry = cls()
        registry._workspace_root = workspace_root
        registry._sandbox = sandbox
        registry._skill_manager = skill_manager
        registry._blocked_commands = blocked_commands or []
        registry._allowed_commands = allowed_commands or []

        # active vertical 解析（None = 纯通用，向后兼容）
        registry._vertical_dir = None
        if vertical_active:
            vdir = VERTICAL_HUB_DIR / vertical_active
            if not vdir.exists():
                raise FileNotFoundError(
                    f"Active vertical '{vertical_active}' not found at {vdir}"
                )
            registry._vertical_dir = vdir
            logger.info(f"Active vertical: {vertical_active} ({vdir})")

        # 注册内置工具（第 1 层：原子执行）—— 含 active vertical 的 tools/
        await registry._register_builtin_tools()

        # 注册 MCP 工具（第 2 层：联网中级执行）—— 合并 vertical 的 mcp.json
        await registry._register_mcp_tools(mcp_servers)

        # 注册工作流工具（第 3 层：复杂执行）—— 含 active vertical 的 workflows/
        await registry._register_workflow_tools()

        # 注册技能工具
        if skill_manager:
            await registry._register_skill_tools(skill_manager)

        logger.info(f"CapabilityRegistry initialized with {len(registry.tools)} tools")
        return registry

    def _content_dirs(self, kind: str) -> list[Path]:
        """返回要扫描的目录列表：内置根 + (可选) active vertical 根。

        kind: "tools" | "workflows"。vertical 子目录约定同名（tools/、workflows/）。
        """
        builtin = {"tools": BUILTIN_EXTENSIONS, "workflows": WORKFLOW_EXTENSIONS}[kind]
        dirs = [builtin]
        if self._vertical_dir is not None:
            v = self._vertical_dir / kind
            if v.exists():
                dirs.append(v)
        return dirs

    def _scan_dir(self, ext_dir: Path, base_class: type, config: dict = None):
        """扫描单个目录，yield 基类子类的实例（auto_discover=True）。"""
        if not ext_dir.exists():
            return
        for py_file in sorted(ext_dir.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(py_file.stem, py_file)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception as e:
                logger.error(f"Failed to import {py_file}: {e}")
                continue
            for _, cls in inspect.getmembers(module, inspect.isclass):
                if (issubclass(cls, base_class)
                        and cls is not base_class
                        and cls.__module__ == module.__name__
                        and getattr(cls, "auto_discover", True)):
                    try:
                        yield cls.from_config(config or {})
                    except Exception as e:
                        logger.error(f"Failed to instantiate {cls.__name__}: {e}")

    def _discover_multi(self, dirs: Iterable[Path], base_class: type, config: dict = None):
        """扫描多个目录（内置 + vertical），合并 yield。工具名全局唯一，重名由 register 报错。"""
        for d in dirs:
            yield from self._scan_dir(d, base_class, config)

    async def _register_builtin_tools(self):
        config = {
            "workspace_root": self._workspace_root,
            "sandbox": self._sandbox,
            "blocked_commands": self._blocked_commands,
            "allowed_commands": self._allowed_commands,
        }
        for tool in self._discover_multi(self._content_dirs("tools"), BaseTool, config):
            self.tools.register(tool, layer="builtin")
            logger.debug(f"Auto-discovered builtin tool: {tool.name}")

    async def _register_mcp_tools(self, mcp_servers: Dict[str, Any]):
        # 合并 config 的 mcp_servers + active vertical 的 mcp.json（vertical 优先，可覆盖同名）
        # 注意：mcp_servers 来源 config，已是 MCPServerConfig 对象；vertical 的 mcp.json 是
        # 运行时读的裸 dict（且 ${ENV} 未解析），必须先解析 env + 转 MCPServerConfig，
        # 否则下游 MCPClientManager 用 cfg.enabled 属性访问会崩（'dict' object has no attribute 'enabled'）
        from config.settings import Config, MCPServerConfig

        servers = dict(mcp_servers or {})
        if self._vertical_dir is not None:
            vmcp = self._vertical_dir / "mcp.json"
            if vmcp.exists():
                try:
                    with open(vmcp, "r", encoding="utf-8") as f:
                        vdata = json.load(f)
                    # 兼容 {"name": {...}} 和 {"mcp_servers": {...}} 两种写法
                    vservers = vdata.get("mcp_servers", vdata)
                    # 解析 env + 转 MCPServerConfig，和 config.mcp_servers 保持类型一致
                    vservers = Config._resolve_env_vars(vservers)
                    vservers = {
                        name: MCPServerConfig(**cfg) for name, cfg in vservers.items()
                    }
                    servers.update(vservers)
                    logger.info(f"Vertical MCP merged: {list(vservers.keys())}")
                except Exception as e:
                    logger.error(f"Failed to load vertical mcp.json ({vmcp}): {e}")

        if not servers:
            return

        from capabilities.tools.mcp.mcp_client import MCPClientManager
        self._mcp_manager = MCPClientManager(servers, workspace_root=self._workspace_root)
        await self._mcp_manager.connect(self.tools, layer="mcp")

    async def _register_workflow_tools(self):
        from capabilities.tools.workflow.workflow_wrapper import WorkflowToolWrapper

        for wf in self._discover_multi(self._content_dirs("workflows"), BaseWorkflow):
            wrapper = WorkflowToolWrapper(wf, self.tools)
            self.tools.register(wrapper, layer="workflow")
            logger.debug(f"Auto-discovered workflow: {wf.name}")

    async def _register_skill_tools(self, skill_manager):
        from capabilities.tools.builtin.extensions.skill_tool import SkillViewTool

        if skill_manager.get_available_skills():
            tool = SkillViewTool(skill_manager)
            self.tools.register(tool, layer="builtin")

    def get_langchain_tools(self) -> list:
        return self.tools.get_langchain_tools()

    async def cleanup(self):
        # 调用各工具的 cleanup 钩子(ExecTool 在此清理后台进程等)
        for tool in self.tools.all_tools():
            try:
                await tool.cleanup()
            except Exception as e:
                logger.warning(f"Tool '{tool.name}' cleanup failed: {e}")
        if self._mcp_manager:
            await self._mcp_manager.disconnect()
        logger.debug("CapabilityRegistry cleanup completed")
