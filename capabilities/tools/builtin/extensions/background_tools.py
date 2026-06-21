"""
Background Tools - 后台进程管理工具

配合 ExecTool 使用:exec 检测到后台命令(& / nohup)时自动登记进程,
本工具让 agent 能列出 / 停止这些登记过的后台进程。

数据存放:workspace/team/background/{task_id}.json(磁盘范式,照搬 team_tasks)。
进程组回收:复用 process_utils.terminate_process_group。
"""

import json
from typing import Any, Dict

from loguru import logger

from core.base_tool import BaseTool
from capabilities.tools.builtin.extensions.process_utils import (
    list_background,
    terminate_process_group,
    update_background_status,
)


class ManageBackgroundTool(BaseTool):
    """后台进程管理工具:list / stop / stop_all"""

    auto_discover = True  # 自动注册(无外部依赖,靠 workspace_root 即可)

    def __init__(self, workspace_root: str = "./workspace", sandbox: bool = True,
                 blocked_commands: list = None, allowed_commands: list = None):
        # from_config 会传这些参数(和 ExecTool 同构),本工具只用 workspace_root
        self._workspace_root = workspace_root

    @classmethod
    def from_config(cls, config: dict) -> "ManageBackgroundTool":
        return cls(workspace_root=config.get("workspace_root", "./workspace"))

    @property
    def name(self) -> str:
        return "manage_background"

    @property
    def description(self) -> str:
        return (
            "管理 exec 工具起的后台进程(dev server 等长驻服务)。\n"
            "用法:\n"
            "  list     — 列出所有登记的后台进程(返回 task_id/cmd/pgid/status/started_at)\n"
            "  stop     — 停止指定后台进程(必填 task_id;按进程组 SIGTERM→SIGKILL 回收)\n"
            "  stop_all — 停止所有仍在运行的后台进程\n"
            "说明:exec 检测到单个 & 或 nohup/disown/setsid 时,会在返回里带一个 task_id 并自动登记。\n"
            "     正常起的后台服务不会被自动杀(保留 agent 用 dev server 的能力),不需要时用本工具显式停止。\n"
            "     进程组号(pgid)在 agent 重启后可能失效,stop 时若进程已不存在会返回友好提示。"
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "stop", "stop_all"],
                    "description": "操作类型",
                },
                "task_id": {
                    "type": "string",
                    "description": "目标后台进程的 task_id(stop 时必填,格式 bg_xxxxxxxx)",
                },
            },
            "required": ["action"],
        }

    async def execute(self, action: str, task_id: str = None, **kwargs) -> str:
        if action == "list":
            return self._handle_list()
        elif action == "stop":
            if not task_id:
                return "Error: stop 操作需要 task_id 参数"
            return await self._handle_stop(task_id)
        elif action == "stop_all":
            return await self._handle_stop_all()
        else:
            return f"Error: 未知操作 '{action}',可用: list / stop / stop_all"

    def _handle_list(self) -> str:
        records = list_background(self._workspace_root)
        if not records:
            return "当前没有登记的后台进程"
        # 精简展示字段
        items = []
        for r in records:
            items.append({
                "task_id": r.get("id"),
                "status": r.get("status"),
                "cmd": _truncate(r.get("command", ""), 60),
                "pgid": r.get("pgid"),
                "started_at": r.get("started_at"),
            })
        return json.dumps(items, ensure_ascii=False, indent=2)

    async def _handle_stop(self, task_id: str) -> str:
        records = list_background(self._workspace_root)
        target = next((r for r in records if r.get("id") == task_id), None)
        if not target:
            return f"Error: 找不到 task_id='{task_id}'。用 manage_background(action='list') 查看可用进程"

        if target.get("status") == "stopped":
            return f"task_id='{task_id}' 已经是停止状态"

        pgid = target.get("pgid")
        if pgid is None:
            update_background_status(self._workspace_root, task_id, "stopped")
            return f"task_id='{task_id}' 没有 pgid 记录(可能是旧记录),已标记为 stopped"

        killed = await terminate_process_group(pgid=pgid)
        update_background_status(self._workspace_root, task_id, "stopped")

        if killed:
            cmd_preview = _truncate(target.get("command", ""), 50)
            logger.info(f"Stopped background process {task_id} (pgid={pgid})")
            return f"已停止 {task_id} (cmd: {cmd_preview}, pgid={pgid})"
        else:
            return f"task_id='{task_id}' 终止失败(权限不足?)"

    async def _handle_stop_all(self) -> str:
        records = list_background(self._workspace_root)
        running = [r for r in records if r.get("status") == "running"]
        if not running:
            return "没有正在运行的后台进程"

        stopped_ids = []
        for r in running:
            tid = r.get("id")
            pgid = r.get("pgid")
            if pgid is not None:
                await terminate_process_group(pgid=pgid)
            update_background_status(self._workspace_root, tid, "stopped")
            stopped_ids.append(tid)

        logger.info(f"Stopped {len(stopped_ids)} background processes: {stopped_ids}")
        return f"已停止 {len(stopped_ids)} 个后台进程: {stopped_ids}"


def _truncate(s: str, max_len: int) -> str:
    """截断字符串到指定长度,超长加省略号(便于 JSON 展示)。"""
    s = s.replace("\n", "\\n")
    return s[:max_len - 3] + "..." if len(s) > max_len else s
