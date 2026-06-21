"""
Process utils - 后台进程组管理共享逻辑

ExecTool 和 ManageBackgroundTool 共用的进程组回收逻辑。
核心思想:每个 exec 命令用 start_new_session=True 建独立进程组,
这样后台 & / nohup 起的子进程也归入该组,killpg 一次全杀。
"""

import asyncio
import os
import re
import signal
from typing import Any, Dict, Optional

from core.utils import atomic_write, short_id


# ── 后台命令检测 ──────────────────────────────────────────

# 显式脱离会话/放后台的关键词(noahup/disown/setsid)
_BG_KEYWORD_RE = re.compile(r"\b(nohup|disown|setsid)\b", re.IGNORECASE)
# 单个 & 且非 && —— shell 后台执行符
_BG_AMPERSAND_RE = re.compile(r"(?<!&)&(?!&)")


def detect_background_command(command: str) -> bool:
    """判断命令是否会启动后台进程。

    两种情况都算:
    1. 单个 & (非 &&) —— shell 后台执行符
    2. nohup / disown / setsid —— 显式脱离会话/放后台的关键词

    Args:
        command: shell 命令字符串

    Returns:
        True 表示这条命令会让某些进程进后台
    """
    if _BG_AMPERSAND_RE.search(command):
        return True
    if _BG_KEYWORD_RE.search(command):
        return True
    return False


# ── 进程组回收 ────────────────────────────────────────────

async def terminate_process_group(
    proc: Optional[Any] = None,
    pgid: Optional[int] = None,
) -> bool:
    """终止整个进程组,回收后台 & / nohup 起的子进程。

    两段式:SIGTERM(优雅)→ 短暂等待 → SIGKILL(强杀兜底)。
    幂等:进程组已不存在时静默返回,不抛异常。

    两种调用方式:
    - 传 proc(asyncio 子进程对象):从 proc.pid 推 pgid,杀完整程后回收 proc
    - 传 pgid(进程组号):直接 killpg,用于 manage_background 按 JSON 记录停进程

    Returns:
        True 表示成功终止(或本就不存在);False 表示终止失败
    """
    # 确定目标 pgid
    if pgid is None and proc is not None:
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            return True  # 进程已不存在,视为"已终止"
    if pgid is None:
        return True  # 没有可用目标

    killed = False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True  # 进程组已退出
        except PermissionError:
            return False  # 权限不足

        if sig == signal.SIGTERM:
            # 给 0.5s 让 SIGTERM 生效,再决定是否补 SIGKILL
            await asyncio.sleep(0.5)
            try:
                # 用 kill(pid, 0) 探活:不抛异常说明还活着
                os.killpg(pgid, 0)
                continue  # 还活着,进入下一轮 SIGKILL
            except ProcessLookupError:
                killed = True
                break
        else:  # SIGKILL
            killed = True

    # 若传了 proc,确保 asyncio 侧也回收(避免僵尸)
    if proc is not None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except (asyncio.TimeoutError, Exception):
            pass

    return killed


# ── 后台进程登记(磁盘 JSON) ──────────────────────────────

def _bg_dir(workspace_root: str):
    """后台进程记录目录:workspace/team/background/"""
    from pathlib import Path
    return Path(workspace_root) / "team" / "background"


def register_background(
    workspace_root: str,
    command: str,
    proc: Any,
    cwd: str,
) -> str:
    """把一个后台进程登记到磁盘 JSON,返回 task_id。

    在 ExecTool 检测到后台命令 + 正常返回时调用。
    JSON 结构照搬 team_tasks 的范式,便于 manage_background 工具读取。
    """
    from datetime import datetime
    import json

    task_id = f"bg_{short_id()}"
    # 关键:用 proc.pid 直接作为 pgid,不能用 os.getpgid(proc.pid)。
    # 原因:start_new_session=True 时 shell 是进程组组长,它的 pid == 它创建的 pgid。
    # 但登记发生在 communicate() 返回后,此时 shell 往往已正常退出,os.getpgid(proc.pid)
    # 会抛 ProcessLookupError。而进程组号一旦分配就不会因组长死亡而改变——
    # 后台 server 仍挂在 pgid=proc.pid 这个组里,后续 killpg(proc.pid) 能杀到它。
    pgid = proc.pid

    record: Dict[str, Any] = {
        "id": task_id,
        "command": command,
        "pgid": pgid,
        "shell_pid": proc.pid,
        "cwd": cwd,
        "started_at": datetime.now().isoformat(),
        "status": "running",
    }

    bg_dir = _bg_dir(workspace_root)
    bg_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(
        bg_dir / f"{task_id}.json",
        json.dumps(record, ensure_ascii=False, indent=2),
    )
    return task_id


def list_background(workspace_root: str) -> list:
    """读取所有后台进程记录。"""
    import json
    bg_dir = _bg_dir(workspace_root)
    if not bg_dir.exists():
        return []
    records = []
    for json_path in sorted(bg_dir.glob("bg_*.json")):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                records.append(json.load(f))
        except (json.JSONDecodeError, OSError):
            continue
    return records


def update_background_status(
    workspace_root: str, task_id: str, status: str
) -> Optional[Dict[str, Any]]:
    """更新某条记录的状态。返回更新后的记录,找不到返回 None。"""
    import json
    from datetime import datetime
    json_path = _bg_dir(workspace_root) / f"{task_id}.json"
    if not json_path.exists():
        return None
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            record = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
    record["status"] = status
    record["stopped_at"] = datetime.now().isoformat()
    atomic_write(json_path, json.dumps(record, ensure_ascii=False, indent=2))
    return record
