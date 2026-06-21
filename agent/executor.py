"""
Executor - Agent 执行器

职责：
- 初始化所有组件
- 协调执行
- 资源管理
"""

import asyncio
from typing import Optional
from pathlib import Path
from contextvars import ContextVar
from loguru import logger
from langchain_core.messages import AIMessage

from agent.agent import CapricornGraph
from config.settings import Config
from capabilities.capability_registry import CapabilityRegistry
from capabilities.skills.manager import SkillManager
from memory.session import SessionManager
from memory.long_term import LongTermMemory
from memory.history import HistoryLog
from core.paths import (
    PROMPTS_DIR, ROLES_DIR,
    BUILTIN_EXTENSIONS, WORKFLOW_EXTENSIONS, VERTICAL_HUB_DIR,
)
from core.prompt_utils import build_vertical_section
from core.consolidation import consolidate_if_needed

# 防止 LangChain OpenAI patch 被重复应用
_lc_openai_patched = False


def _ensure_lc_openai_extras_patch():
    """一次性 patch：让 LangChain OpenAI 保留非标准字段（如 reasoning_content）。

    DeepSeek 等模型在响应中返回 reasoning_content 等非标准字段，
    LangChain 默认会丢弃。这个 patch 确保这些字段通过 additional_kwargs 保留。
    """
    global _lc_openai_patched
    if _lc_openai_patched:
        return
    _lc_openai_patched = True

    from langchain_openai.chat_models import base as _lc_base

    _LC_KNOWN_KEYS = {
        "role", "content", "name", "id", "function_call", "tool_calls",
        "audio", "refusal", "parsed",
    }

    _orig_to_msg = _lc_base._convert_dict_to_message
    def _to_msg_with_extras(_dict):
        msg = _orig_to_msg(_dict)
        if isinstance(msg, AIMessage):
            for k, v in _dict.items():
                if k not in _LC_KNOWN_KEYS and k not in msg.additional_kwargs:
                    msg.additional_kwargs[k] = v
        return msg
    _lc_base._convert_dict_to_message = _to_msg_with_extras

    _orig_to_dict = _lc_base._convert_message_to_dict
    def _to_dict_with_extras(message, api="chat/completions"):
        d = _orig_to_dict(message, api=api)
        if isinstance(message, AIMessage) and message.additional_kwargs:
            for k, v in message.additional_kwargs.items():
                if k not in d:
                    d[k] = v
        return d
    _lc_base._convert_message_to_dict = _to_dict_with_extras


# 当前对话来源（contextvars 保障并发安全，CronTool 创建任务时读取）
_current_source: ContextVar[dict | None] = ContextVar("_current_source", default=None)


class CapricornAgent:
    """Capricorn Agent 执行器"""

    def __init__(self, config: Config, config_path: str = None):
        self.config = config
        self.config_path = config_path
        self.graph: Optional[CapricornGraph] = None
        self.llm_client = None
        self.capability_registry: Optional[CapabilityRegistry] = None
        self.skill_manager: Optional[SkillManager] = None
        self.session_manager: Optional[SessionManager] = None
        self.long_term_memory: Optional[LongTermMemory] = None
        self.history_log: Optional[HistoryLog] = None
        self._cron_scheduler = None
        self._notification_bus = None
        self._channel_manager = None  # ChannelManager（deliver_file 工具发文件用，run.py 注入）
        self._bia_path: Optional[str] = None
        self._roles: dict = {}
        self._team_config: dict = {}
        self._active_dir: Optional[Path] = None
        self._cron_prompt_path: Optional[str] = None
        self._system_prompt_path: Optional[str] = None
        self._vertical_dir: Optional[Path] = None     # active vertical 目录；None = 纯通用
        self._vertical_info: Optional[dict] = None    # {name, description} → prompt signal
        self._vertical_section: str = ""              # 注入 system prompt 的领域 signal

        # 运行注册表：thread_id → 正在跑的 chat task。统一在 agent 层做，
        # gateway/cli/webui/feishu/cron 都走 chat()，抢占语义对所有入口一致。
        # 主防线在 agent 层；Gateway 的 _thread_locks 作为双保险。
        self._active_runs: dict[str, asyncio.Task] = {}
        self._run_lock = asyncio.Lock()

    @classmethod
    async def create(cls, config: Config, config_path: str = None, notification_bus=None) -> "CapricornAgent":
        agent = cls(config, config_path)
        agent._notification_bus = notification_bus
        await agent.initialize()
        return agent

    async def initialize(self):
        """初始化所有组件"""
        logger.info("Initializing Capricorn Agent...")

        # 1. 初始化 LLM 客户端
        self._init_llm_client()

        # 1b. 解析 active vertical（None = 纯通用，向后兼容）
        self._resolve_vertical()

        # 2. 初始化技能管理器（内置 skills + active vertical 的 skills）
        skills_dirs = [self.config.skills.get("skills_dir", "capabilities/skills/skills")]
        if self._vertical_dir:
            v_skills = self._vertical_dir / "skills"
            if v_skills.exists():
                skills_dirs.append(str(v_skills))
        self.skill_manager = SkillManager(skills_dirs)

        # 3. 初始化能力注册中心（auto-discovery: builtin + mcp + workflow + skill + vertical 叠加）
        self.capability_registry = await CapabilityRegistry.create(
            self.config.mcp_servers,
            workspace_root=self.config.workspace.root,
            sandbox=self.config.workspace.sandbox,
            skill_manager=self.skill_manager,
            blocked_commands=self.config.blocked_commands,
            allowed_commands=self.config.allowed_commands,
            vertical_active=self.config.vertical.active,
        )

        # 4. 加载角色系统（内置 + active vertical，vertical 同名覆盖）
        self._load_roles()
        self._bia_path = str(Path(self.config.workspace.root) / "memory" / "bia.md")
        self._active_dir = WORKFLOW_EXTENSIONS
        self._cron_prompt_path = str(PROMPTS_DIR / "cron.md")
        self._team_config = self.config.team.model_dump()

        # 4b. vertical 覆盖 bia / cron / system prompt（若 vertical 提供了的话）
        if self._vertical_dir:
            v_bia = self._vertical_dir / "prompts" / "bia.md"
            if v_bia.exists():
                self._bia_path = str(v_bia)
            v_cron = self._vertical_dir / "prompts" / "cron.md"
            if v_cron.exists():
                self._cron_prompt_path = str(v_cron)
            v_system = self._vertical_dir / "prompts" / "system.md"
            if v_system.exists():
                self._system_prompt_path = str(v_system)

        # 4c. 构建 vertical signal section（注入 system prompt，让 agent 知道当前领域）
        self._vertical_section = build_vertical_section(self._vertical_info)

        # 5. 注册 BIA 工具（手动，需要 bia_path）
        from core.utils import load_class_from_file
        bia_tool_path = BUILTIN_EXTENSIONS / "bia_tools.py"
        if bia_tool_path.exists():
            BiaUpdateTool = load_class_from_file(bia_tool_path, "BiaUpdateTool")
            bia_tool = BiaUpdateTool(bia_path=self._bia_path, llm_client=self.llm_client)
            self.capability_registry.tools.register(bia_tool, layer="builtin")
            logger.info("BIA tool registered")

        # 5b. 注册 Quality 工具（手动，需要 llm_client）
        quality_tool_path = BUILTIN_EXTENSIONS / "quality_tools.py"
        if quality_tool_path.exists():
            QualityCheckTool = load_class_from_file(quality_tool_path, "QualityCheckTool")
            quality_tool = QualityCheckTool(llm_client=self.llm_client)
            self.capability_registry.tools.register(quality_tool, layer="builtin")
            logger.info("Quality check tool registered (LLM-based)")

        # 6. 注册 Team 工具（如果定义了 roles）
        if self._roles:
            team_tool_path = BUILTIN_EXTENSIONS / "team_tools.py"
            if team_tool_path.exists():
                from core.utils import load_module_from_file
                _team_mod = load_module_from_file(team_tool_path)

                task_tool = _team_mod.TaskManageTool(
                    workspace_root=self.config.workspace.root,
                    team_config=self._team_config,
                )
                self.capability_registry.tools.register(task_tool, layer="builtin")

                spawn_config = _team_mod.SpawnConfig(
                    roles=self._roles,
                    bia_path=self._bia_path,
                    workspace_root=self.config.workspace.root,
                    sandbox=self.config.workspace.sandbox,
                    max_iterations=self.config.agent.get("max_iterations", 50),
                    max_questions=self.config.team.max_questions,
                    max_attempts=self.config.team.max_attempts,
                    max_concurrent=self.config.team.max_concurrent,
                )
                spawn_tool = _team_mod.SpawnTool(
                    llm_client=self.llm_client,
                    capability_registry=self.capability_registry,
                    skill_manager=self.skill_manager,
                    long_term_memory=self.long_term_memory,
                    config=spawn_config,
                )
                self.capability_registry.tools.register(spawn_tool, layer="builtin")

                check_status_tool = _team_mod.CheckStatusTool(
                    workspace_root=self.config.workspace.root,
                )
                self.capability_registry.tools.register(check_status_tool, layer="builtin")

                get_result_tool = _team_mod.GetResultTool(
                    workspace_root=self.config.workspace.root,
                )
                self.capability_registry.tools.register(get_result_tool, layer="builtin")

                logger.info(f"Team tools registered (roles: {list(self._roles.keys())})")

                # 校验角色白名单工具是否都已注册
                registered = set(self.capability_registry.tools.list_tools())
                for role_name, role_def in self._roles.items():
                    role_tools = role_def.get("tools")
                    if role_tools and role_tools != "all":
                        missing = set(role_tools) - registered
                        if missing:
                            logger.warning(
                                f"Role '{role_name}' whitelist has unregistered tools: {missing}"
                            )

        # 6b. 注册 Deliver 工具（手动注册，需要 agent 引用读 source / channel_manager）
        deliver_tool_path = BUILTIN_EXTENSIONS / "deliver_tools.py"
        if deliver_tool_path.exists():
            from core.utils import load_class_from_file
            DeliverFileTool = load_class_from_file(deliver_tool_path, "DeliverFileTool")
            self.capability_registry.tools.register(
                DeliverFileTool(agent=self), layer="builtin"
            )
            logger.info("Deliver file tool registered")

        # 7. 初始化会话管理器
        self.session_manager = SessionManager(self.config.workspace)

        # 8. 初始化长期记忆
        self.long_term_memory = LongTermMemory(self.config.workspace)

        # 9. 初始化历史日志
        self.history_log = HistoryLog(self.config.workspace, max_entries=self.config.memory.max_history_entries)

        # 10. 初始化 Cron 调度器
        if self.config.cron.enabled:
            from agent.scheduler import CronScheduler
            from capabilities.tools.builtin.extensions.cron_tools import CronTool

            self._cron_scheduler = CronScheduler(self.config)
            self._cron_scheduler.initialize(
                llm_client=self.llm_client,
                capability_registry=self.capability_registry,
                skill_manager=self.skill_manager,
                long_term_memory=self.long_term_memory,
                notification_bus=self._notification_bus,
                cron_prompt_path=self._cron_prompt_path,
                bia_path=self._bia_path,
                roles=self._roles,
                active_dir=str(self._active_dir),
                agent=self,
            )

            cron_tool = CronTool(self._cron_scheduler)
            self.capability_registry.tools.register(cron_tool, layer="builtin")

        # 11. 构建图（system prompt：vertical 提供则用 vertical，否则用内置）
        system_prompt_path = self._system_prompt_path or str(PROMPTS_DIR / "system.md")

        self.graph = CapricornGraph(
            self.capability_registry,
            self.skill_manager,
            self.session_manager,
            self.long_term_memory,
            self.llm_client,
            sandbox=self.config.workspace.sandbox,
            max_iterations=self.config.agent.get("max_iterations", 50),
            system_prompt_path=system_prompt_path,
            bia_path=self._bia_path,
            vertical_section=self._vertical_section,
        )

        logger.info("✓ Capricorn Agent initialized")

    def _resolve_vertical(self):
        """解析 active vertical：设 _vertical_dir / _vertical_info。active=None → 纯通用。"""
        import yaml
        vcfg = self.config.vertical
        self._vertical_dir = None
        self._vertical_info = None
        if not vcfg.active:
            return
        vdir = VERTICAL_HUB_DIR / vcfg.active
        if not vdir.exists():
            raise FileNotFoundError(f"Active vertical '{vcfg.active}' not found at {vdir}")
        vmeta = vdir / "vertical.yaml"
        if not vmeta.exists():
            raise FileNotFoundError(
                f"vertical.yaml missing in active vertical '{vcfg.active}': {vmeta}"
            )
        with open(vmeta, "r", encoding="utf-8") as f:
            meta = yaml.safe_load(f) or {}
        self._vertical_dir = vdir
        self._vertical_info = {
            "name": meta.get("name", vcfg.active),
            "description": meta.get("description", ""),
        }
        logger.info(f"Vertical active: {self._vertical_info['name']} — {self._vertical_info['description']}")

    def _load_roles(self):
        """加载角色定义：内置 config/roles/ + (可选) active vertical 的 roles/（vertical 同名覆盖）。"""
        import yaml
        roles_dirs = [ROLES_DIR]
        if self._vertical_dir is not None:
            v_roles = self._vertical_dir / "roles"
            if v_roles.exists():
                roles_dirs.append(v_roles)

        for roles_dir in roles_dirs:
            if not roles_dir.exists():
                continue
            for yaml_file in sorted(roles_dir.glob("*.yaml")):
                try:
                    with open(yaml_file, "r", encoding="utf-8") as f:
                        role_def = yaml.safe_load(f)

                    role_name = role_def.get("name", yaml_file.stem)
                    prompt_rel = role_def.get("prompt")
                    prompt_path = str((roles_dir / prompt_rel).resolve()) if prompt_rel else None

                    self._roles[role_name] = {
                        "name": role_name,
                        "description": role_def.get("description", ""),
                        "prompt_path": prompt_path,
                        "tools": role_def.get("tools", "all"),
                    }
                except Exception as e:
                    logger.error(f"Failed to load role {yaml_file}: {e}")

        if self._roles:
            logger.info(f"Roles loaded: {list(self._roles.keys())}")

    def _init_llm_client(self):
        """初始化 LLM 客户端"""
        llm_config = self.config.llm

        if llm_config.provider == "anthropic":
            from langchain_anthropic import ChatAnthropic
            self.llm_client = ChatAnthropic(
                model=llm_config.model,
                temperature=llm_config.temperature,
                max_tokens=llm_config.max_tokens,
                api_key=llm_config.api_key
            )
        elif llm_config.provider == "openai":
            from langchain_openai import ChatOpenAI

            openai_params = {
                "model": llm_config.model,
                "temperature": llm_config.temperature,
                "max_tokens": llm_config.max_tokens,
                "api_key": llm_config.api_key
            }

            if llm_config.api_base:
                openai_params["base_url"] = llm_config.api_base

            self.llm_client = ChatOpenAI(**openai_params)
            _ensure_lc_openai_extras_patch()
        else:
            raise ValueError(f"Unsupported LLM provider: {llm_config.provider}")

        logger.debug(f"Initialized LLM client: {llm_config.provider}/{llm_config.model}")
        if llm_config.api_base:
            logger.debug(f"Using custom API base: {llm_config.api_base}")

    def set_channel_manager(self, channel_manager) -> None:
        """注入 ChannelManager（由 run.py 在加载渠道后调用）。

        deliver_file 工具通过它把文件发到用户当前对话渠道。
        """
        self._channel_manager = channel_manager

    def get_current_source(self) -> dict | None:
        """读取当前对话来源（{type, chat_id}），供 deliver_file 等工具使用。

        读的是 chat() 入口设置的 _current_source ContextVar（并发安全）。
        """
        return _current_source.get()

    async def chat(self, user_input: str, thread_id: str = "default",
                   images: list = None, attachments: list = None,
                   on_event=None, source: dict = None,
                   extra_system_prompt: str = "") -> str:
        if not self.graph:
            raise RuntimeError("Agent not initialized")

        # 设置 source（CronTool 创建任务时读取，ContextVar 保障并发安全）
        if source is None:
            source = {"type": "cli"} if thread_id == "default" else {"type": "gateway"}
        token = _current_source.set(source)
        try:
            # ── 抢占语义（统一覆盖所有入口：gateway/cli/webui/feishu/cron）──
            # 同 thread_id 的旧 run 还没结束就来了新请求 → 取消旧 run 并等它
            # 在 run() 的 CancelledError 分支里落盘 + 追加「[已中断]」标记。
            # 这样 agent 下一轮读历史时知道上一轮中断在哪。
            await self._preempt_run(thread_id)

            current = asyncio.current_task()
            async with self._run_lock:
                self._active_runs[thread_id] = current
            try:
                return await self._chat_inner(user_input, thread_id, images, attachments, on_event,
                                              extra_system_prompt=extra_system_prompt)
            except asyncio.CancelledError:
                # 被抢占取消（另一条新消息的 _preempt_run 取消了本 task）。
                # session 已在 graph.run() 的 CancelledError 分支落盘中断标记。
                # 这里返回空字符串，让调用方（channel/gateway/cli）静默跳过，
                # 不对用户发送任何回复——新消息会被独立处理并得到回应。
                return ""
            finally:
                async with self._run_lock:
                    # 只在自己仍是注册者时清除（避免清掉抢占后立刻注册的新 task）
                    if self._active_runs.get(thread_id) is current:
                        self._active_runs.pop(thread_id, None)
        finally:
            _current_source.reset(token)

    async def _preempt_run(self, thread_id: str) -> None:
        """取消同 thread 的在跑 run 并等它退出（落盘完成）。

        shield 保证即使外层把本 task 也取消了，旧 run 仍能跑完落盘。
        旧 run 抛 CancelledError / 正常异常都吞掉——抢占方不关心它的结果，
        只关心它已干净退出、session 状态已落盘。
        """
        async with self._run_lock:
            prev = self._active_runs.get(thread_id)
        if prev is None or prev.done():
            return
        logger.info(f"[Preempt] 取消 thread '{thread_id}' 的在跑 run，处理新请求")
        prev.cancel()
        try:
            await asyncio.shield(prev)
        except (asyncio.CancelledError, Exception):
            pass

    def get_active_run(self, thread_id: str) -> "asyncio.Task | None":
        """返回 thread 的在跑 run（未完成）；无则 None。供 Gateway /stop 端点等调用。"""
        t = self._active_runs.get(thread_id)
        return t if (t is not None and not t.done()) else None

    async def _chat_inner(self, user_input: str, thread_id: str,
                           images: list, attachments: list,
                           on_event, extra_system_prompt: str = "") -> str:
        """chat() 的内部实现（_current_source 已设置）。"""
        await self._check_and_consolidate_memory(thread_id, on_event=on_event)

        notifications = ""
        unread_ids = []
        if self._notification_bus:
            unread = self._notification_bus.get_unread()
            if unread:
                lines = []
                for n in unread:
                    d = n["data"]
                    ts = n["timestamp"][:16]
                    name = d.get("job_name", "未命名任务")
                    msg = d.get("message", "")[:300]
                    status = d.get("status", "")
                    icon = "✅" if status == "success" else "❌"
                    lines.append(f"{icon} [{ts}] {name}: {msg}")
                notifications = (
                    "# 未读通知\n\n"
                    "以下是你之前设定的定时任务执行结果，请在回复中视情况自然提及：\n\n"
                    + "\n".join(lines)
                )
                unread_ids = [n["id"] for n in unread]

        response = await self.graph.run(
            user_input, thread_id, notifications=notifications,
            images=images, attachments=attachments,
            on_event=on_event,
            extra_system_prompt=extra_system_prompt,
        )

        if unread_ids:
            await self._notification_bus.mark_read(unread_ids)

        return response

    async def _check_and_consolidate_memory(self, thread_id: str, on_event=None):
        """对话前检查：是否需要整合记忆"""
        try:
            mem_cfg = self.config.memory
            if not mem_cfg.enabled:
                return

            session = self.session_manager.get_session(thread_id)
            messages = session.get_history()

            await consolidate_if_needed(
                session_manager=self.session_manager,
                session_id=thread_id,
                messages=messages,
                active_dir=self._active_dir,
                long_term_memory=self.long_term_memory,
                history_log=self.history_log,
                llm_client=self.llm_client,
                mem_config=mem_cfg,
                on_event=on_event,
            )

        except Exception as e:
            logger.exception(f"Memory consolidation error: {e}")

    async def cleanup(self):
        logger.info("Cleaning up resources...")

        if self._cron_scheduler:
            self._cron_scheduler.stop()

        if self.capability_registry:
            await self.capability_registry.cleanup()

        logger.info("✓ Cleanup completed")
