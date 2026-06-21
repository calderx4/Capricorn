"""
Settings - 配置管理

职责：
- 加载配置文件
- 解析环境变量
- 配置验证
"""

import json
import os
from pathlib import Path
from typing import Dict, Any, Optional
from pydantic import BaseModel, Field
from loguru import logger


class WorkspaceConfig(BaseModel):
    """工作空间配置"""

    root: str = "./workspace"
    memory_dir: str = "memory"
    session_dir: str = "sessions"
    sandbox: bool = True  # True = 文件操作限制在 workspace 内；False = 允许访问任意路径

    def get_memory_path(self, filename: str) -> Path:
        """
        获取记忆文件路径

        Args:
            filename: 文件名（如 MEMORY.md, HISTORY.md）

        Returns:
            完整路径
        """
        return Path(self.root) / self.memory_dir / filename

    def get_session_path(self, thread_id: str) -> Path:
        """
        获取会话文件路径

        Args:
            thread_id: 会话 ID

        Returns:
            完整路径
        """
        return Path(self.root) / self.session_dir / f"{thread_id}.jsonl"


class LLMConfig(BaseModel):
    """LLM 配置"""

    provider: str
    model: str
    api_key: str
    api_base: str = None
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, gt=0)


class MCPServerConfig(BaseModel):
    """MCP 服务器配置"""

    type: str  # stdio, sse, streamable_http
    command: str = None
    args: list = Field(default_factory=list)
    env: Dict[str, str] = Field(default_factory=dict)
    url: str = None
    headers: Dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    enabled_tools: list = Field(default_factory=lambda: ["*"])
    tool_timeout: int = Field(default=30, gt=0)


class MemoryConfig(BaseModel):
    """记忆整合配置"""

    enabled: bool = True
    message_threshold: int = Field(default=20, gt=0)
    messages_to_keep: int = Field(default=10, gt=0)
    token_threshold: int = Field(default=8000, gt=0)
    max_memory_tokens: int = Field(default=3000, gt=0)
    max_history_entries: int = Field(default=100, gt=0)
    consolidation_ratio: float = Field(default=0.5, gt=0, lt=1.0)


class CronConfig(BaseModel):
    """Cron 调度配置"""

    enabled: bool = False
    tick_interval: int = Field(default=60, gt=0)
    fresh_session: bool = False


class TeamConfig(BaseModel):
    """Team 多Agent配置"""

    max_concurrent: int = Field(default=5, gt=0)
    max_attempts: int = Field(default=3, gt=0)
    max_questions: int = Field(default=3, gt=0)


class GatewayConfig(BaseModel):
    """Gateway HTTP 配置"""

    host: str = "127.0.0.1"
    port: int = Field(default=8080, gt=0)
    task_timeout: int = Field(default=600, gt=0)


class FeishuConfig(BaseModel):
    """飞书 Channel 配置"""

    enabled: bool = False
    app_id: str = ""
    app_secret: str = ""
    # 事件验签：为空时无法校验事件来源，存在伪造风险（见 FeishuChannel.start 的告警）
    encrypt_key: str = ""
    verification_token: str = ""
    allow_from: list[str] = Field(default_factory=lambda: ["*"])


class ChannelsConfig(BaseModel):
    """多平台 Channel 配置"""

    feishu: FeishuConfig = Field(default_factory=FeishuConfig)


class VerticalConfig(BaseModel):
    """垂直领域配置（v0.4.0）

    active=None → 纯通用（= v0.3.0 行为，完全向后兼容）。
    active="<name>" → 在内置能力之上叠加 vertical_hub/<name>/ 的领域内容。
    """

    hub_dir: str = "vertical_hub"   # vertical 根目录（相对 project root）
    active: Optional[str] = None    # None = 不加载任何 vertical


class Config(BaseModel):
    """主配置类"""

    workspace: WorkspaceConfig
    llm: LLMConfig
    mcp_servers: Dict[str, MCPServerConfig] = Field(default_factory=dict)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    skills: Dict[str, Any] = Field(default_factory=dict)
    agent: Dict[str, Any] = Field(default_factory=dict)
    blocked_commands: list[str] = Field(default_factory=list)
    # 可选：exec 命令白名单。非空时只有列出的程序名可执行（argv[0] 匹配）。
    # 公开部署（飞书/gateway 对外）时强烈建议配置，黑名单易被绕过。
    allowed_commands: list[str] = Field(default_factory=list)
    cron: CronConfig = Field(default_factory=CronConfig)
    team: TeamConfig = Field(default_factory=TeamConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    vertical: VerticalConfig = Field(default_factory=VerticalConfig)

    @classmethod
    def load(cls, config_path: str) -> "Config":
        """
        加载配置文件

        Args:
            config_path: 配置文件路径

        Returns:
            Config 实例

        Raises:
            FileNotFoundError: 配置文件不存在
            ValidationError: 配置验证失败
        """
        path = Path(config_path)

        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        # 解析环境变量
        data = cls._resolve_env_vars(data)

        config = cls(**data)

        # workspace.root 绝对路径解析（基于配置文件位置 = config/config.json → parent = config/ → parent = project root）
        if not Path(config.workspace.root).is_absolute():
            project_root = path.resolve().parent.parent
            config.workspace.root = str(project_root / config.workspace.root)

        return config

    @staticmethod
    def _resolve_env_vars(data: Any) -> Any:
        """
        递归解析环境变量

        支持格式：
        - ${ENV_VAR_NAME} - 完整替换
        - "prefix ${ENV_VAR} suffix" - 字符串中嵌入
        """
        if isinstance(data, str):
            if "${" not in data:
                return data
            import re
            def _replace(m):
                val = os.getenv(m.group(1))
                if val is None:
                    logger.warning(f"Environment variable not set: {m.group(1)}")
                    return m.group(0)
                return val
            return re.sub(
                r'\$\{([^}]+)\}',
                _replace,
                data,
            )

        if isinstance(data, dict):
            return {k: Config._resolve_env_vars(v) for k, v in data.items()}

        if isinstance(data, list):
            return [Config._resolve_env_vars(item) for item in data]

        return data

    def __repr__(self) -> str:
        return f"<Config(workspace={self.workspace.root}, llm={self.llm.provider})>"
