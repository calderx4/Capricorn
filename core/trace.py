"""
Trace - 结构化执行链路记录（P0 Trace Hub 原始数据源）

输出到 runtime/logs/trace.jsonl，每行一个 JSON 事件。
与 runtime/logs/trace.log（loguru 输出）并存，不冲突。

事件通过 ContextVar 关联到同一次 run()，所有事件共享 trace_id。
用 jq 按单次轨迹筛选：jq -c 'select(.trace_id=="<id>")' trace.jsonl

事件类型：
  start_run    一次对话开始（input）
  round_start  单轮思考开始
  round_end    单轮思考结束
  tool_call    单个工具调用（含 result 摘要）
  bia_update   行为纠偏规则更新（自进化中环）
  consolidation 记忆整合
  end_run      一次对话结束（output + score）

┌─ 对话隔离设计（保证不同对话不会混到一起）──────────────────────┐
│ 每条事件都带两个隔离字段：                                       │
│   - trace_id  : 单次 run() 唯一，每次 start_run() 生成新 id。   │
│   - thread_id : 一段对话（多轮）唯一，同一段对话多轮共用。       │
│                                                                 │
│ 防混轨关键：当调用方未指定 thread_id（传 "default" 或空）时，    │
│ start_run() 会自动生成一个「临时会话 id」。这样多个匿名会话各自  │
│ 独立成轨，绝不会共享 "default" 桶导致不同对话混在一起。          │
│ （注意：仅影响 trace 分组，不影响 session_manager 的会话存储。） │
└─────────────────────────────────────────────────────────────────┘

┌─ 并发安全（asyncio.gather）───────────────────────────────────┐
│ trace_id / thread_id 通过 ContextVar 随 asyncio task 传播。     │
│ start_run() 在 run() 入口（gather 之前）设置；后续 gather 并发  │
│ 执行的工具任务通过 copy_context() 继承读取，因此 gather-safe。  │
│                                                                 │
│ 评分计数器 _scores 是模块级 dict（引用类型，跨 gather 共享同一  │
│ 对象）。所有对 _scores 的读写都在 _lock 下进行，杜绝并发工具    │
│ 调用同时累加造成的计数竞态。                                    │
└─────────────────────────────────────────────────────────────────┘
"""

import json
import uuid
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from threading import Lock

from core.paths import RUNTIME_DIR

_trace_file: Path = RUNTIME_DIR / "logs" / "trace.jsonl"
_lock = Lock()

# 一次 run() 的上下文：trace_id / thread_id（只读，跨 gather 安全）
_trace_id: ContextVar[str] = ContextVar("trace_id", default="")
_thread_id: ContextVar[str] = ContextVar("trace_thread_id", default="")

# 评分信号计数器：用模块级 dict（key=trace_id）而非 ContextVar。
# 原因：asyncio.gather 会 copy_context()，ContextVar 的写操作在子任务里
# 不会反映回父协程，导致 end_run 读不到 tool_call 的累加值。
# dict 是引用类型，跨 gather 共享同一对象。所有读写均在 _lock 下进行。
_scores: dict[str, dict] = {}  # {trace_id: {"total": int, "errors": int}}

_SENSITIVE_KEYS = frozenset({
    "api_key", "apikey", "key", "secret", "password", "token",
    "authorization", "credentials", "auth", "private_key",
})

# 输出字段截断上限：防 trace.jsonl 膨胀
_MAX_RESULT_LEN = 500
_MAX_INPUT_LEN = 2000

# 调用方未指定会话时使用的占位符
_DEFAULT_THREAD_ID = "default"


def _ensure_dir():
    _trace_file.parent.mkdir(parents=True, exist_ok=True)


def _truncate(text: str, limit: int) -> str:
    """截断长文本，超过则尾部加省略号。"""
    text = str(text)
    return text[:limit] + "..." if len(text) > limit else text


def write_event(event: dict):
    """写入一个 trace 事件（自动补 ts + 上下文）。"""
    event["ts"] = datetime.now().isoformat(timespec="seconds")
    # 每条事件都带 trace_id / thread_id，保证可按单次轨迹筛选
    tid = _trace_id.get()
    if tid:
        event["trace_id"] = tid
    thid = _thread_id.get()
    if thid:
        event["thread_id"] = thid
    _ensure_dir()
    with _lock:
        with open(_trace_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _redact_args(args: dict) -> dict:
    """脱敏工具参数 + 截断值长度。"""
    args_summary = {}
    for k, v in args.items():
        if k.lower() in _SENSITIVE_KEYS:
            args_summary[k] = "***REDACTED***"
        else:
            args_summary[k] = str(v)[:200]
    return args_summary


def _new_trace_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]


def _new_ephemeral_thread_id() -> str:
    """为匿名会话生成唯一临时 thread_id（防混轨）。

    当调用方未指定 thread_id（"default" 或空）时使用，保证每次匿名会话
    独立成轨，不会与其它匿名会话共享同一个 "default" 桶。
    """
    return "sess-" + uuid.uuid4().hex[:12]


def _register_tool_result(status: str):
    """累计评分信号（end_run 据此算 score）。线程安全。"""
    tid = _trace_id.get()
    if not tid:
        return
    with _lock:
        rec = _scores.setdefault(tid, {"total": 0, "errors": 0})
        if status in ("timeout", "error"):
            rec["errors"] += 1
        rec["total"] += 1


def _compute_score(hit_max_iterations: bool) -> tuple[float, int, int]:
    """写入即打分（原则4）。

    score = 1.0 - 错误工具占比 - 0.5*(是否爆迭代上限)
    - 全部工具成功且正常结束 → 1.0
    - 工具半数出错 → 0.5
    - 爆迭代上限（任务未完成）额外扣 0.5
    钳到 [0, 1]。返回 (score, total, errors)。
    """
    tid = _trace_id.get()
    with _lock:
        rec = _scores.get(tid, {"total": 0, "errors": 0})
        total, errors = rec["total"], rec["errors"]
    score = 1.0
    if total > 0:
        score -= errors / total
    if hit_max_iterations:
        score -= 0.5
    return max(0.0, min(1.0, round(score, 3))), total, errors


# ── run 级（一次完整对话）──────────────────────────────────────


def start_run(thread_id: str, user_input: str, source: str = "",
              model: str = "") -> str:
    """标记一次 run() 开始，返回新建的 trace_id。

    在 agent.run() 入口调用，设置 ContextVar，后续所有事件自动归属。
    必须在同一个 asyncio task 的上下文里调用（ContextVar 天然随任务传播）。

    防混轨：thread_id 为空或 "default"（匿名会话）时，自动生成临时会话 id，
    避免多个匿名会话共享 "default" 桶导致不同对话混在一起。
    注意：此处理仅作用于 trace 分组，不影响 session_manager 的会话存储
    （session 仍使用调用方传入的原始 thread_id）。

    model：本次 run 使用的模型名（如 "MiniMax-M3"）。作为 run 级常量记入
    start_run，是 LLM 后训练必备的来源标签，也便于 agent 优化时按模型切分。
    """
    trace_id = _new_trace_id()
    if not thread_id or thread_id == _DEFAULT_THREAD_ID:
        thread_id = _new_ephemeral_thread_id()
    _trace_id.set(trace_id)
    _thread_id.set(thread_id)
    with _lock:
        _scores[trace_id] = {"total": 0, "errors": 0}
    event = {
        "type": "start_run",
        "input": _truncate(user_input, _MAX_INPUT_LEN),
        "source": source or "agent",
    }
    if model:
        event["model"] = model
    write_event(event)
    return trace_id


def end_run(output: str, hit_max_iterations: bool = False,
            error: bool = False, error_msg: str = ""):
    """标记一次 run() 结束，写入 output + 自动计算的 score。"""
    score, total, errors = _compute_score(hit_max_iterations)
    if error:
        score = 0.0
    event = {
        "type": "end_run",
        "output": _truncate(output, _MAX_INPUT_LEN),
        "tool_total": total,
        "tool_errors": errors,
        "hit_max_iterations": hit_max_iterations,
        "score": score,
    }
    if error and error_msg:
        event["error"] = _truncate(error_msg, 500)
    write_event(event)
    # 清理本次轨迹的计数器，避免内存泄漏
    tid = _trace_id.get()
    with _lock:
        _scores.pop(tid, None)


# ── round 级 ──────────────────────────────────────────────────

def round_start(round: int, msg_count: int):
    write_event({"type": "round_start", "round": round, "msg_count": msg_count})


def round_end(round: int, tool_calls: int, latency_ms: int, tokens: dict = None):
    event = {
        "type": "round_end",
        "round": round,
        "tool_calls": tool_calls,
        "latency_ms": latency_ms,
    }
    if tokens:
        event["tokens"] = tokens
    write_event(event)


# ── tool 级 ───────────────────────────────────────────────────

def tool_call(round: int, tool: str, args: dict, latency_ms: int,
              status: str, result: str = ""):
    """记录单个工具调用。

    result 为工具返回摘要（已由调用方截断），status 决定是否计入 score 错误。
    """
    _register_tool_result(status)
    event = {
        "type": "tool_call",
        "round": round,
        "tool": tool,
        "args": _redact_args(args),
        "latency_ms": latency_ms,
        "status": status,
    }
    if result:
        event["result"] = _truncate(result, _MAX_RESULT_LEN)
    write_event(event)


# ── 自进化中环 ────────────────────────────────────────────────

def bia_update(content: str, mode: str, dedup: bool, tokens: int):
    """记录行为纠偏规则更新，让自进化闭环可见。"""
    write_event({
        "type": "bia_update",
        "rule": _truncate(content, 500),
        "mode": mode,
        "dedup": dedup,
        "tokens": tokens,
    })


# ── 记忆整合 ──────────────────────────────────────────────────

def consolidation(triggered_by: str, messages_before: int, messages_after: int,
                  success: bool, thread_id: str = ""):
    """记录记忆整合事件。

    consolidation 可能在 run() 之外触发（如 cron），此时无 trace_id 上下文。
    允许显式传 thread_id 兜底。
    """
    event = {
        "type": "consolidation",
        "triggered_by": triggered_by,
        "messages_before": messages_before,
        "messages_after": messages_after,
        "success": success,
    }
    # consolidation 可能在无 trace 上下文时触发，显式补 thread_id
    if thread_id and not _thread_id.get():
        event["thread_id"] = thread_id
    write_event(event)
