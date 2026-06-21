"""
Core utilities - 共享工具函数
"""

import importlib.util
import os
import re
import tempfile
import uuid
from pathlib import Path


def strip_thinking_tags(text: str) -> str:
    """移除 <thinking>...</thinking> 标签及其内容"""
    return re.sub(r"<thinking>.*?</thinking>\s*", "", text, flags=re.DOTALL).strip()


def atomic_write(path: Path, content: str) -> None:
    """原子写入：先写临时文件，再 rename 替换。防止崩溃时截断。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, str(path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def short_id() -> str:
    """生成 8 字符短 ID"""
    return uuid.uuid4().hex[:8]


def compute_excluded_tools(all_tool_names: list, role_tools, must_exclude: tuple) -> list:
    """根据角色工具白名单计算要排除的工具列表。

    Args:
        all_tool_names: 所有可用工具名称列表
        role_tools: 角色配置的工具（"all"、列表、或 None）
        must_exclude: 必须排除的工具名称元组
    """
    if role_tools == "all" or not role_tools:
        return list(must_exclude)
    excluded = [t for t in all_tool_names if t not in role_tools]
    for t in must_exclude:
        if t not in excluded:
            excluded.append(t)
    return excluded


def load_class_from_file(path, class_name):
    """从指定 Python 文件加载一个类。

    Args:
        path: Python 文件路径（Path 或 str）
        class_name: 要加载的类名

    Returns:
        类对象

    Raises:
        AttributeError: 文件中不存在指定类名
    """
    mod = load_module_from_file(path)
    return getattr(mod, class_name)


def load_module_from_file(path):
    """从指定 Python 文件加载整个模块。

    Args:
        path: Python 文件路径（Path 或 str）

    Returns:
        模块对象
    """
    path = Path(path)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── 消息序列自愈：修补悬空的 tool_use / 孤儿 tool_result ─────────────

def repair_dangling_tool_calls(messages):
    """修补消息序列里不完整的 tool 调用，避免触发 LLM 服务端
    `tool call result does not follow tool call` 类校验报错（Anthropic 2013 等）。

    会处理两种异常：
    1. 悬空 tool_use：AIMessage 发起了 tool_call，但没有对应的 ToolMessage 结果。
       → 紧跟在该 AI 消息之后补一条 "Error: ..." 的 ToolMessage，让 agent
         重读历史时还能看到上下文、知道当时中断在哪，而不是失忆。
    2. 孤儿 tool_result：ToolMessage 的 tool_call_id 找不到发起它的 AIMessage。
       → 降级成普通文本（保留信息但不破坏序列）。

    支持两种消息形态：
    - LangChain BaseMessage（ToolMessage / AIMessage / HumanMessage 等）
    - session dict（{"role": ..., "content": ..., "tool_calls": [...], ...}）

    幂等：序列完整时原样返回（浅拷贝），不改原列表。
    """
    if not messages:
        return list(messages)

    # 1) 统一抽取所有 tool_call id 与已有 tool_result id
    seen_result_ids = set()
    ai_tool_call_ids = []  # [(msg_index, call_id)]
    for idx, msg in enumerate(messages):
        _role, _tool_calls = _extract_role_and_tool_calls(msg)
        if _role == "tool":
            tc_id = _get_tool_call_id(msg)
            if tc_id:
                seen_result_ids.add(tc_id)
        elif _role == "assistant" and _tool_calls:
            for tc in _tool_calls:
                cid = _get_id_from_tc(tc)
                if cid:
                    ai_tool_call_ids.append((idx, cid))

    dangling_ids = {cid for _, cid in ai_tool_call_ids if cid not in seen_result_ids}
    if not dangling_ids:
        # 序列完整，仍需检查孤儿 tool_result（见下）
        return _demote_orphan_tool_results(messages)

    # 2) 为每个悬空 tool_use 补一条错误 ToolMessage，紧跟在对应 AI 消息之后。
    #    同一条 AI 消息若发起多个悬空调用，按 call 顺序补齐多条。
    repaired = []
    pending_repair = dangling_ids
    for idx, msg in enumerate(messages):
        repaired.append(msg)
        _role, _tool_calls = _extract_role_and_tool_calls(msg)
        if _role != "assistant" or not _tool_calls:
            continue
        # 这条 AI 消息里悬空的 call（保持原顺序）
        missing_here = [
            tc for tc in _tool_calls
            if _get_id_from_tc(tc) in pending_repair
        ]
        for tc in missing_here:
            cid = _get_id_from_tc(tc)
            name = _get_name_from_tc(tc)
            repaired.append(_make_fallback_tool_message(
                cid, name, msg, ref=messages,
            ))
    return _demote_orphan_tool_results(repaired)


def _demote_orphan_tool_results(messages):
    """把找不到发起方的 ToolMessage 降级成普通文本消息，避免它悬在序列里。"""
    # 收集所有 AI 消息发起过的 tool_call id
    known_ids = set()
    for msg in messages:
        _role, _tool_calls = _extract_role_and_tool_calls(msg)
        if _role == "assistant" and _tool_calls:
            for tc in _tool_calls:
                cid = _get_id_from_tc(tc)
                if cid:
                    known_ids.add(cid)

    out = []
    for msg in messages:
        _role, _ = _extract_role_and_tool_calls(msg)
        if _role == "tool":
            tc_id = _get_tool_call_id(msg)
            if tc_id and tc_id not in known_ids:
                out.append(_demote_tool_message(msg))
                continue
        out.append(msg)
    return out


# ── 形态适配 helper（LangChain BaseMessage / session dict 两套都支持）──

def _extract_role_and_tool_calls(msg):
    """返回 (role, tool_calls)。
    role: 'system' | 'user' | 'assistant' | 'tool' | None
    tool_calls: list of call dict（来自 AIMessage.tool_calls 或 session dict）
    """
    # LangChain BaseMessage：用 type 名判断
    type_name = type(msg).__name__
    if type_name == "ToolMessage":
        return "tool", None
    if type_name == "HumanMessage":
        return "user", None
    if type_name == "SystemMessage":
        return "system", None
    if type_name == "AIMessage":
        return "assistant", getattr(msg, "tool_calls", None) or None

    # session dict
    if isinstance(msg, dict):
        role = msg.get("role")
        if role == "tool":
            return "tool", None
        if role == "assistant":
            return "assistant", msg.get("tool_calls") or None
        if role in ("user", "system"):
            return role, None
        return role, None

    return None, None


def _get_tool_call_id(msg):
    """从 ToolMessage / tool dict 取 tool_call_id。"""
    type_name = type(msg).__name__
    if type_name == "ToolMessage":
        return getattr(msg, "tool_call_id", None)
    if isinstance(msg, dict):
        return msg.get("tool_call_id")
    return None


def _get_id_from_tc(tc):
    """从单个 tool_call dict 取 id，兼容 {'id':..} 与 LangChain 的 {'id':..}。"""
    if isinstance(tc, dict):
        return tc.get("id")
    return None


def _get_name_from_tc(tc):
    if isinstance(tc, dict):
        return tc.get("name", "unknown")
    return "unknown"


def _make_fallback_tool_message(call_id, tool_name, ai_msg, ref=None):
    """构造一条兜底的 ToolMessage（错误结果）。

    产出的消息形态跟随 ai_msg：dict 输入 → dict 输出（session 层用）；
    BaseMessage 输入 → LangChain ToolMessage（agent 层用）。

    ref：传入原 messages 列表仅用于将来扩展（如带上时间戳上下文），当前未用。
    """
    content = (
        "Error: 该工具调用（{name}）的上一次执行结果缺失（进程崩溃 / 超时 / "
        "断连等原因导致结果未落盘）。这是系统自动补的占位结果，请根据需要重新"
        "发起调用。"
    ).format(name=tool_name)

    if isinstance(ai_msg, dict):
        return {
            "role": "tool",
            "content": content,
            "tool_call_id": call_id,
        }
    from langchain_core.messages import ToolMessage
    return ToolMessage(content=content, tool_call_id=call_id)


def _demote_tool_message(msg):
    """把孤儿 ToolMessage 降级为 HumanMessage（保留信息，避免破坏序列）。"""
    from langchain_core.messages import HumanMessage
    type_name = type(msg).__name__
    if type_name == "ToolMessage":
        content = getattr(msg, "content", "") or ""
        tc_id = getattr(msg, "tool_call_id", "") or ""
        text = f"[orphan tool result] {content}" if content else "[orphan tool result]"
        if tc_id:
            text += f" (tool_call_id={tc_id})"
        return HumanMessage(content=text)
    if isinstance(msg, dict):
        content = msg.get("content", "") or ""
        tc_id = msg.get("tool_call_id", "") or ""
        text = f"[orphan tool result] {content}" if content else "[orphan tool result]"
        if tc_id:
            text += f" (tool_call_id={tc_id})"
        return {"role": "user", "content": text}
    return msg
