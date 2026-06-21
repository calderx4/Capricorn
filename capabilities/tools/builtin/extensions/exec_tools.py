"""
Exec Tools - 终端执行工具

提供 shell 命令执行功能。
sandbox=True 时 cwd 和路径参数限制在 workspace 内。
blocked_commands 配置项独立于 sandbox，始终生效。
"""

import asyncio
from typing import Any, Dict, List
from loguru import logger

from core.base_tool import BaseTool
from core.sandbox import check_path, check_command, check_command_allowlist
from capabilities.tools.builtin.extensions.process_utils import (
    detect_background_command,
    list_background,
    register_background,
    terminate_process_group,
    update_background_status,
)


class ExecTool(BaseTool):
    """Shell 命令执行工具"""

    MAX_TIMEOUT = 120  # 单条命令最长 120 秒

    def __init__(self, workspace_root: str = "./workspace", sandbox: bool = True,
                 blocked_commands: List[str] = None,
                 allowed_commands: List[str] = None):
        self._workspace_root = workspace_root
        self._sandbox = sandbox
        self._blocked_commands = blocked_commands or []
        self._allowed_commands = allowed_commands or []

    @classmethod
    def from_config(cls, config: dict) -> "ExecTool":
        return cls(
            config["workspace_root"],
            config.get("sandbox", True),
            config.get("blocked_commands", []),
            config.get("allowed_commands", []),
        )

    @property
    def name(self) -> str:
        return "exec"

    @property
    def description(self) -> str:
        return (
            "执行 shell 命令，返回 stdout/stderr/exit code。适用场景：运行脚本、安装包、git 操作、编译、测试。\n"
            "支持 shell 特性：管道 (|)、重定向 (>/>>)、组合命令 (&&/||/;)、变量展开 ($VAR)、命令替换 $(...)。\n"
            "若配置了 allowed_commands 白名单，命令替换 $(...)、反引号、换行、单个 & 会被拒绝（防绕过白名单启动额外程序）。\n"
            "参数：cwd（工作目录）、timeout（超时秒数，默认30，最大120）。\n"
            "后台命令：检测到单个 & 或 nohup/disown 时，命令返回后后台进程会保留（不自动杀），"
            "并自动登记到一个 task_id（返回文本里会带）。可用 manage_background(action='list'/'stop'/'stop_all') 查看/停止它们。"
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The shell command to execute"
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory (optional)"
                },
                "timeout": {
                    "type": "integer",
                    "description": "Timeout in seconds (default: 30)",
                    "default": 30
                }
            },
            "required": ["command"]
        }

    async def _terminate_process_group(self, proc) -> None:
        """终止整个进程组(委托给模块级 terminate_process_group)。"""
        await terminate_process_group(proc=proc)

    async def execute(self, command: str, cwd: str = None, timeout: int = 30) -> str:
        timeout = min(max(timeout, 1), self.MAX_TIMEOUT)
        # 危险命令检查（黑名单，独立于 sandbox）
        allowed, reason = check_command(command, self._blocked_commands)
        if not allowed:
            return f"Error: {reason}"
        # 白名单校验（可选：配置 allowed_commands 后，只有白名单内的程序可执行）
        allowed, reason = check_command_allowlist(command, self._allowed_commands)
        if not allowed:
            return f"Error: {reason}"

        # 默认 cwd 为 workspace root，sandbox 模式下额外校验路径
        effective_cwd = cwd or self._workspace_root
        if self._sandbox:
            allowed, reason = check_path(effective_cwd, self._workspace_root, True)
            if not allowed:
                return f"Error: {reason}"

        proc = None
        try:
            logger.debug(f"Executing command: {command} (cwd={effective_cwd})")

            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=effective_cwd,
                # 独立进程组：让后台 `&` / `nohup` 起的子进程也归入本命令的进程组，
                # 这样超时/异常时 _terminate_process_group() 一次 killpg 全部回收，
                # 不会泄漏成孤儿进程（曾导致 ToolMessage 无法正常返回）。
                start_new_session=True,
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=timeout
                )
            except asyncio.TimeoutError:
                # 杀整个进程组（含后台 & 进程），不只是 shell
                await self._terminate_process_group(proc)
                return f"Error: Command timed out after {timeout} seconds"

            result = []

            if stdout:
                stdout_text = stdout.decode('utf-8', errors='replace')
                if stdout_text.strip():
                    result.append(stdout_text.strip())

            if stderr:
                stderr_text = stderr.decode('utf-8', errors='replace')
                if stderr_text.strip():
                    result.append(f"[stderr] {stderr_text.strip()}")

            output = "\n".join(result)

            if proc.returncode != 0:
                output = f"{output}\n[exit code: {proc.returncode}]"

            logger.debug(f"Command completed with exit code {proc.returncode}")

            final_output = output if output else "(no output)"

            # 后台命令检测:正常返回路径才登记(保留语义——agent 可能还要用这个后台服务)
            # 超时/异常路径已被 _terminate_process_group 杀掉,不登记
            if detect_background_command(command):
                try:
                    task_id = register_background(
                        workspace_root=self._workspace_root,
                        command=command,
                        proc=proc,
                        cwd=effective_cwd,
                    )
                    final_output += (
                        f"\n\n[后台服务已启动 task_id={task_id} | "
                        f"用 manage_background(action='list') 查看所有后台进程,"
                        f"action='stop', task_id='{task_id}' 可停止它]"
                    )
                    logger.info(f"Registered background process: {task_id}")
                except Exception as e:
                    logger.warning(f"Failed to register background process: {e}")

            return final_output

        except asyncio.CancelledError:
            # 抢占取消：CancelledError 是 BaseException，不会进下面的 except Exception，
            # 必须单独回收进程组，否则后台 `&` / nohup 起的子进程会泄漏成孤儿进程。
            # 回收后必须 raise，让取消继续向上传播——抢占方靠 CancelledError
            # 判断旧 run 已退出；若吞掉返回正常结果，抢占方会误判为正常结束。
            if proc is not None and proc.returncode is None:
                try:
                    await self._terminate_process_group(proc)
                except Exception:
                    pass
            logger.debug(f"Command '{command}' cancelled (preempted), process group reaped")
            raise

        except Exception as e:
            # 子进程已起但 communicate 过程异常：也要回收进程组，避免泄漏
            if proc is not None and proc.returncode is None:
                try:
                    await self._terminate_process_group(proc)
                except Exception:
                    pass
            logger.error(f"Failed to execute command '{command}': {e}")
            return f"Error: {str(e)}"

    async def cleanup(self) -> None:
        """agent 关闭时兜底:杀掉所有仍登记为 running 的后台进程。

        平时靠 agent 主动 manage_background 管理,这里扫一遍防止泄漏。
        Ctrl+C / 崩溃场景无法触发(需正常走 cleanup 路径)。
        """
        try:
            records = list_background(self._workspace_root)
            running = [r for r in records if r.get("status") == "running"]
            if not running:
                return
            logger.info(f"Cleanup: stopping {len(running)} background process(es)")
            for r in running:
                tid = r.get("id")
                pgid = r.get("pgid")
                if pgid is not None:
                    await terminate_process_group(pgid=pgid)
                update_background_status(self._workspace_root, tid, "stopped")
            logger.info(f"Cleanup: stopped {len(running)} background process(es)")
        except Exception as e:
            logger.warning(f"ExecTool cleanup failed: {e}")
