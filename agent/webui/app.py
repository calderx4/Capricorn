"""
Capricorn WebUI

通过 Gateway API 与 agent 对话。
启动方式：python run.py --mode gateway_with_webui
"""

import html
import json
import os
import re
import threading
import requests
import streamlit as st
import uuid

# ── 配置 ────────────────────────────────────────────

# st.secrets.get() 在完全没有 secrets.toml 文件时会抛 StreamlitSecretNotFoundError
# （默认值仅在「文件存在但 key 缺失」时生效）。这里 try 兜底 + 环境变量回退。
try:
    API_BASE = st.secrets.get("api_base") or os.environ.get("GATEWAY_API_BASE", "http://127.0.0.1:8080")
except Exception:
    API_BASE = os.environ.get("GATEWAY_API_BASE", "http://127.0.0.1:8080")

st.set_page_config(page_title="Capricorn", page_icon="🤖", layout="wide")

# ── 主题感知 CSS ────────────────────────────────────

st.markdown("""
<style>
/* 浅色主题 */
[data-theme="light"] .cap-title { color: #111827; }
[data-theme="light"] .cap-sub { color: #6b7280; }
[data-theme="light"] .cap-cur {
    background: linear-gradient(135deg,#eff6ff,#dbeafe);
    border-left: 3px solid #3b82f6;
    color: #111827;
}
[data-theme="light"] .cap-cur-meta { color: #6b7280; }
/* 深色主题 */
[data-theme="dark"] .cap-title { color: #f3f4f6; }
[data-theme="dark"] .cap-sub { color: #9ca3af; }
[data-theme="dark"] .cap-cur {
    background: rgba(59,130,246,0.12);
    border-left: 3px solid #3b82f6;
    color: #f3f4f6;
}
[data-theme="dark"] .cap-cur-meta { color: #9ca3af; }
/* 公共 */
.cap-cur { padding: 8px 12px; border-radius: 8px; font-size: 0.87em; font-weight: 500; }
.cap-cur-meta { font-size: 0.75em; font-weight: 400; }
</style>
""", unsafe_allow_html=True)

# ── Session State ─────────────────────────────────────

_qp = st.query_params
_qp_thread = _qp.get("t", "default")

for key, val in [
    ("current_thread_id", _qp_thread),
    ("messages", []),
    ("session_loaded", False),
    ("unread_count", 0),
    ("manage_mode", False),
    ("agent_active", False),
    ("current_progress", []),
]:
    if key not in st.session_state:
        st.session_state[key] = val


# ── Helpers ─────────────────────────────────────────────

def _escape_progress(text):
    """HTML 转义 + 转义 Markdown 特殊字符防止 Streamlit 误解析。
    注意：必须避开 html.escape() 生成的实体（如 &#x27;）中的特殊字符。"""
    text = html.escape(text)
    text = re.sub(r'(?<!&)\*', '&#42;', text)
    text = re.sub(r'(?<!&)_', '&#95;', text)
    text = re.sub(r'(?<!&)#', '&#35;', text)
    return text


# ── API ───────────────────────────────────────────────

def _get(path, timeout=5):
    try:
        return requests.get(f"{API_BASE}{path}", timeout=timeout)
    except Exception:
        return None


def _post(path, data, timeout=60):
    try:
        return requests.post(f"{API_BASE}{path}", json=data, timeout=timeout)
    except Exception:
        return None


def _delete(path, timeout=5):
    try:
        return requests.delete(f"{API_BASE}{path}", timeout=timeout)
    except Exception:
        return None


def _load_history(tid):
    resp = _get(f"/history/{tid}")
    if resp and resp.status_code == 200:
        data = resp.json()
        st.session_state.agent_active = data.get("active", False)
        st.session_state.current_progress = data.get("progress", [])
        return data.get("messages", [])
    st.session_state.agent_active = False
    st.session_state.current_progress = []
    return []


def _switch(tid):
    st.session_state.current_thread_id = tid
    st.session_state.messages = _load_history(tid)
    st.session_state.session_loaded = True
    st.session_state.manage_mode = False
    st.query_params["t"] = tid


def _remove(tid):
    _delete(f"/sessions/{tid}")
    if st.session_state.current_thread_id == tid:
        st.session_state.current_thread_id = "default"
        st.session_state.messages = []


def _send(prompt, images=None, attachments=None):
    payload = {"prompt": prompt, "thread_id": st.session_state.current_thread_id}
    if images:
        payload["images"] = images
    if attachments:
        payload["attachments"] = attachments
    resp = _post("/chat", payload, timeout=500)
    if resp and resp.status_code == 200:
        data = resp.json()
        return data.get("response") if not data.get("error") else f"**错误:** {data['error']}"
    elif resp:
        return f"**错误:** {resp.json().get('error', '未知错误')}"
    return "**连接失败:** Gateway 未启动"


def _stream_worker(payload, state, lock):
    """后台线程：连接 /chat/stream SSE，把进度行 / 最终回复写进共享 state。

    线程里**不调任何 Streamlit API**（不在主线程），只写纯 Python 数据。
    主脚本 + 轮询片段通过 st.session_state._stream 读这些数据渲染。

    state 结构（线程间共享，用 lock 保护写）：
        {
          "running": bool,         # 线程是否还在跑
          "progress": list[str],   # 进度行（实时增长）
          "response": str,         # 最终回复（done 后填）
          "error": str | None,     # 错误/中断信息
        }
    """
    import time as _time

    def _set(**kw):
        with lock:
            state.update(kw)

    try:
        resp = requests.post(
            f"{API_BASE}/chat/stream", json=payload,
            stream=True, timeout=500,
            headers={"Accept": "text/event-stream"},
        )
    except Exception as e:
        _set(running=False, error=f"**连接失败:** Gateway 未启动 ({e})")
        return

    if resp.status_code != 200:
        try:
            msg = resp.json().get("error", "未知错误")
        except Exception:
            msg = f"HTTP {resp.status_code}"
        _set(running=False, error=f"**错误:** {msg}")
        return

    progress_lines = []
    response_text = ""
    buffer = ""

    def _drain_stream():
        """遍历 SSE 流；返回 ('done', None) / ('error', msg) / ('incomplete', None)"""
        nonlocal buffer, response_text
        for chunk in resp.iter_content(chunk_size=1024, decode_unicode=True):
            if not chunk:
                continue
            buffer += chunk

            # 按 \n\n 切分出完整的 SSE event block
            while "\n\n" in buffer:
                event_block, buffer = buffer.split("\n\n", 1)
                event_type = None
                data = {}

                for line in event_block.split("\n"):
                    if line.startswith("event: "):
                        event_type = line[7:]
                    elif line.startswith("data: "):
                        try:
                            data = json.loads(line[6:])
                        except Exception:
                            pass

                if not event_type:
                    continue

                if event_type == "thinking":
                    progress_lines.append(f"🧠 思考中... (第 {data.get('round', '?')} 轮)")
                elif event_type == "tool_call_start":
                    name = data.get("tool_name", "?")
                    args = data.get("tool_args_preview", "")
                    progress_lines.append(f"🔧 {name}({args})" if args else f"🔧 {name}(...)")
                elif event_type == "tool_call_end":
                    name = data.get("tool_name", "?")
                    latency = data.get("latency_ms", 0)
                    status = data.get("status", "ok")
                    icon = "✅" if status == "ok" else ("⏱️" if status == "timeout" else "❌")
                    progress_lines.append(f"{icon} {name} 完成 ({latency}ms)")
                elif event_type == "round_end":
                    round_n = data.get("round", "?")
                    tc = data.get("tool_count", 0)
                    progress_lines.append(f"📊 第 {round_n} 轮完成 ({tc} 个工具)")
                elif event_type == "consolidation_start":
                    triggered_by = data.get("triggered_by", "")
                    msg_count = data.get("message_count", 0)
                    progress_lines.append(f"🗜️ 记忆压缩中... ({triggered_by}, {msg_count} 条消息)")
                elif event_type == "consolidation_end":
                    success = data.get("success", True)
                    icon = "✅" if success else "❌"
                    progress_lines.append(f"{icon} 记忆压缩{'完成' if success else '失败'}")
                elif event_type == "tasklist_update":
                    items = data.get("items", [])
                    if items:
                        tl_lines = []
                        for item in items:
                            icon = {"pending": "⬜", "in_progress": "🔄", "completed": "✅"}.get(item.get("status"), "⬜")
                            label = item.get("activeForm") or item.get("content", "")
                            tl_lines.append(f"{icon} {label}")
                        progress_lines.append("📋 " + " | ".join(tl_lines))
                elif event_type == "response":
                    response_text = data.get("content", "")
                elif event_type == "done":
                    return "done", None
                elif event_type == "error":
                    return "error", data.get("error", "未知错误")

                # 实时把进度同步到共享 state（轮询片段会读它渲染）
                with lock:
                    state["progress"] = list(progress_lines)
        return "incomplete", None

    stream_retries = 3
    final_state, final_err = "incomplete", None
    for attempt in range(stream_retries):
        try:
            final_state, final_err = _drain_stream()
            resp.close()
            break
        except (requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ConnectionError) as e:
            resp.close()
            final_err = f"{type(e).__name__}: {e}"
            if attempt < stream_retries - 1:
                _time.sleep(2 * (attempt + 1))
                try:
                    resp = requests.post(
                        f"{API_BASE}/chat/stream", json=payload,
                        stream=True, timeout=500,
                        headers={"Accept": "text/event-stream"},
                    )
                except Exception:
                    break
            # 重试用尽 → 走中断提示

    if final_state == "done":
        _set(running=False, response=response_text or "（无响应）")
    elif final_state == "error":
        _set(running=False, error=f"**错误:** {final_err}", response=response_text)
    else:
        _set(
            running=False,
            error=f"**连接中断，未能获取完整回复。**（最后错误：{final_err or '响应被截断'}）",
            response=response_text,
        )


def _start_stream_thread(prompt, images=None, attachments=None):
    """启动后台线程跑 SSE，主脚本立即返回（非阻塞）。

    把共享状态存进 st.session_state._stream，轮询片段读它渲染进度 / 收尾。
    返回 True 表示已启动。
    """
    payload = {"prompt": prompt, "thread_id": st.session_state.current_thread_id}
    if images:
        payload["images"] = images
    if attachments:
        payload["attachments"] = attachments

    lock = threading.Lock()
    state = {"running": True, "progress": [], "response": "", "error": None}
    st.session_state._stream = state
    st.session_state._stream_lock = lock

    t = threading.Thread(target=_stream_worker, args=(payload, state, lock), daemon=True)
    st.session_state._stream_thread = t
    t.start()
    return True


def _render_message(msg):
    """渲染单条消息（带步骤折叠），if/elif 分支共用"""
    with st.chat_message(msg["role"]):
        steps = msg.get("steps")
        if steps:
            with st.expander(f"📝 执行步骤 ({len(steps)} 步)", expanded=False):
                for step in steps:
                    st.text(step)
        st.markdown(msg["content"])


def _upload_files(files):
    """上传文件到 gateway，返回响应"""
    try:
        multipart_files = [("files", (f.name, f.getvalue(), f.type)) for f in files]
        return requests.post(f"{API_BASE}/upload", files=multipart_files, timeout=30)
    except Exception:
        return None


if not st.session_state.session_loaded:
    st.session_state.messages = _load_history(st.session_state.current_thread_id)
    st.session_state.session_loaded = True


# ── 侧边栏 ─────────────────────────────────────────

with st.sidebar:
    tab_sess, tab_cron = st.tabs(["会话", "任务"])

    # ── 会话 ────────────────────────────────────────
    with tab_sess:
        col_a, col_b = st.columns([3, 2])
        with col_a:
            if st.button("✚ 新对话", use_container_width=True):
                _switch(uuid.uuid4().hex[:8])
                st.rerun()
        with col_b:
            label = "完成" if st.session_state.manage_mode else "管理"
            if st.button(label, use_container_width=True):
                st.session_state.manage_mode = not st.session_state.manage_mode
                st.rerun()

        st.divider()
        st.caption("历史记录")

        resp = _get("/sessions")
        sessions = resp.json().get("sessions", []) if resp and resp.status_code == 200 else []

        if sessions:
            for s in sessions:
                tid = s["thread_id"]
                cur = tid == st.session_state.current_thread_id
                title = (s["first_message"] or tid)[:36]
                meta = f"{s['message_count']}条 · {s['updated_at']}"

                if st.session_state.manage_mode:
                    col_t, col_d = st.columns([5, 1])
                    with col_t:
                        if st.button(title, key=f"sm_{tid}", use_container_width=True):
                            _remove(tid)
                            st.rerun()
                    with col_d:
                        if st.button("×", key=f"sd_{tid}", use_container_width=True):
                            _remove(tid)
                            st.rerun()
                elif cur:
                    st.markdown(
                        f'<div class="cap-cur">{title}<br>'
                        f'<span class="cap-cur-meta">{meta}</span></div>',
                        unsafe_allow_html=True,
                    )
                else:
                    if st.button(title, key=f"s_{tid}", use_container_width=True):
                        _switch(tid)
                        st.rerun()
        else:
            st.caption("暂无对话")

    # ── 任务 ────────────────────────────────────────
    with tab_cron:
        st.subheader("定时任务")
        resp = _get("/jobs")
        jobs = resp.json().get("jobs", []) if resp and resp.status_code == 200 else []
        if jobs:
            for job in jobs:
                icon = {"active": "🟢", "paused": "⏸️", "queued": "⏳", "running": "🔄"}.get(job.get("status"), "⚪")
                t = "🔄" if job.get("type") == "recurring" else "📌"
                with st.expander(f"{icon} {t} {job.get('name', 'unnamed')}"):
                    st.text(f"调度: {job.get('schedule', '-')}")
                    rs = job.get("last_run_status") or "-"
                    rs_icon = "✅" if rs == "success" else ("❌" if rs == "failed" else "⚪")
                    st.text(f"上次: {rs_icon} {rs}")
                    st.text(f"下次: {job.get('next_run_at', '-')[:19]}")
                    if st.button("删除", key=f"del_{job['id']}"):
                        _post("/chat", {"prompt": f"删除定时任务 {job['id']}"}, timeout=60)
                        st.rerun()
        else:
            st.caption("暂无定时任务")

        st.divider()
        st.subheader("通知")
        resp = _get("/notifications?unread=true&limit=10")
        notifications = resp.json().get("notifications", []) if resp and resp.status_code == 200 else []
        st.session_state.unread_count = len(notifications)
        if notifications:
            for n in reversed(notifications):
                d = n["data"]
                icon = "✅" if d.get("status") == "success" else "❌"
                ts = n["timestamp"][:16]
                with st.expander(f"{icon} {d.get('job_name', '未命名')}"):
                    st.text(d.get("message", "")[:200])
                    if st.button("已读", key=f"r_{n['id']}"):
                        _post("/notifications/read", {"ids": [n["id"]]}, timeout=5)
                        st.rerun()
        else:
            st.caption("暂无未读通知")


# ── 主内容区 ────────────────────────────────────────

# agent 正在跑（后台线程在读 SSE）——此时主脚本空闲，所有 widget 真正可点。
# 这是非阻塞模型的核心：_stream_worker 在后台线程读 SSE，主脚本只读它的状态。
_stream = st.session_state.get("_stream")
_stream_active = bool(_stream and _stream.get("running"))

# 终止语义：WebUI 不提供停止按钮。
# 当上一轮还在跑、用户又发送新消息时，agent 层的 _preempt_run() 会自动
# 取消旧 run 并立即处理新消息（旧 run 在 CancelledError 分支落盘 +
# 追加「[已中断]」标记）。所以这里发送按钮保持原生行为即可。
chat_response = st.chat_input("输入消息...", accept_file="multiple")
if chat_response:
    prompt = chat_response.text or ""
    if not prompt.strip() and not chat_response.files:
        st.stop()

    images = []
    attachments = []

    # 上传文件到 gateway
    if chat_response.files:
        upload_resp = _upload_files(chat_response.files)
        if upload_resp and upload_resp.status_code == 200:
            for f_info in upload_resp.json().get("files", []):
                attachments.append(f_info["path"])
                if f_info.get("base64"):
                    images.append({
                        "base64": f_info["base64"],
                        "content_type": f_info.get("content_type", "image/png"),
                    })
                # 显示上传文件信息
                st.session_state.messages.append({
                    "role": "user",
                    "content": f"📎 {f_info['filename']}"
                })
        else:
            st.session_state.messages.append({
                "role": "user",
                "content": "⚠️ 文件上传失败"
            })

    if prompt.strip():
        st.session_state.messages.append({"role": "user", "content": prompt})
    st.session_state.agent_active = True
    st.session_state.current_progress = []

    # 启动后台线程跑 SSE（非阻塞），立即 rerun —— 主脚本永不卡住
    _start_stream_thread(prompt, images=images, attachments=attachments)
    st.rerun()

# ── 后台线程活跃时：渲染历史（实时进度由 _poll_stream fragment 负责画）─────
elif _stream_active:
    # 只渲染已有的历史消息。
    # 实时进度不在这里画 —— 交给文件末尾的 _poll_stream fragment 自渲染，
    # 这样刷新进度只需要 fragment 局部 rerun，不用 full-app rerun
    # （避免 run_every 定时器打到已销毁 fragment 的「孤儿」告警）。
    for msg in st.session_state.messages:
        _render_message(msg)

# ── 后台线程刚结束：收尾，把结果写成 assistant 消息 ────
elif _stream and not _stream.get("running") and st.session_state.get("agent_active"):
    _lock = st.session_state.get("_stream_lock")
    with _lock:
        response = _stream.get("response") or ""
        progress = list(_stream.get("progress", []))
        error = _stream.get("error")
    # 清理后台线程状态
    st.session_state.pop("_stream", None)
    st.session_state.pop("_stream_lock", None)
    st.session_state.pop("_stream_thread", None)

    content = error or response or "（无响应）"
    msg = {"role": "assistant", "content": content}
    if progress:
        msg["steps"] = progress
    st.session_state.messages.append(msg)
    st.session_state.agent_active = False
    st.rerun()

elif st.session_state.messages:
    # 有历史记录 — 显示完整聊天
    for msg in st.session_state.messages:
        _render_message(msg)

    # 断连续跑场景：后台 agent 还在跑（SSE 已断），靠服务端 active 查询兜底
    if st.session_state.get("agent_active") and st.session_state.messages and st.session_state.messages[-1]["role"] == "user":
        progress = st.session_state.get("current_progress", [])
        with st.chat_message("assistant"):
            if progress:
                display = progress[-8:]
                st.markdown(
                    "<br>".join(
                        f"<span style='color: #888; font-size: 0.85em;'>"
                        f"{_escape_progress(l)}"
                        f"</span>"
                        for l in display
                    ),
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    "<span style='color: #888; font-size: 0.9em;'>🧠 思考中...</span>",
                    unsafe_allow_html=True,
                )

elif st.session_state.get("agent_active"):
    # agent 还在跑但 history 还没到（极端时序），显示思考中
    with st.chat_message("assistant"):
        st.markdown(
            "<span style='color: #888; font-size: 0.9em;'>🧠 思考中...</span>",
            unsafe_allow_html=True,
        )

else:
    # 无消息 — 显示欢迎页
    st.markdown("""
    <div style="text-align: center; padding: 80px 20px 20px;">
        <div style="font-size: 2.8em; margin-bottom: 16px;">🤖</div>
        <h1 class="cap-title" style="font-size: 1.6em; font-weight: 600; margin: 0 0 6px;">
            ✨ 你好，欢迎使用 Capricorn
        </h1>
        <p class="cap-sub" style="font-size: 0.9em; margin: 0 0 36px;">
            解答问题 · 编写代码 · 数据分析 · 方案规划
        </p>
    </div>
    """, unsafe_allow_html=True)

    health = _get("/health")
    if not (health and health.status_code == 200):
        st.warning("Gateway 未连接。请先启动：`python run.py --mode gateway_with_webui`")

    cols = st.columns(5)
    for col, (label, prefix) in zip(cols, [
        ("💻 代码编写", "帮我编写一段代码："),
        ("💡 问题解答", "我有一个问题想问你："),
        ("📊 数据分析", "帮我分析一下这份数据："),
        ("🎯 方案规划", "帮我规划一个方案："),
        ("📝 文档生成", "帮我生成一份文档："),
    ]):
        with col:
            if st.button(label, use_container_width=True):
                st.session_state._pending = prefix

    if st.session_state.get("_pending"):
        p = st.session_state.pop("_pending")
        st.session_state.messages.append({"role": "user", "content": p})
        st.session_state.agent_active = True
        st.session_state.current_progress = []
        # 启动后台线程，立即 rerun
        _start_stream_thread(p)
        st.rerun()


# ── 后台 SSE 线程状态轮询（fragment 自渲染，避免 full rerun 孤儿告警）─────
# 关键设计：这个 fragment 把「进度展示」直接画在自己的 render context 里，
# 并用 fragment 局部 st.rerun()（只刷新 fragment，不是 full-app）来刷新。
#
# 为什么不能用 full st.rerun()：旧实现里 fragment 调 full st.rerun() 会销毁整个
# fragment 树，而 run_every 的定时器仍挂在被销毁的 fragment id 上 → 每秒刷
# "The fragment with id ... does not exist anymore" 告警。
# fragment 内部的 st.rerun() 默认只重跑 fragment 自身，不碰主脚本，不会孤儿。
#
# 完成收尾（把结果落成 assistant 消息）仍由主脚本做——fragment 检测到线程
# 结束时触发一次 full rerun，让主脚本走到收尾分支把结果落盘成消息。

@st.fragment(run_every=1)
def _poll_stream():
    _s = st.session_state.get("_stream")
    if not _s:
        return
    _lock = st.session_state.get("_stream_lock")

    running = bool(_s.get("running"))
    # ── 还在跑：在 fragment 里画实时进度（fragment 局部刷新，不 full rerun）──
    if running:
        with st.chat_message("assistant"):
            progress = []
            if _lock:
                with _lock:
                    progress = list(_s.get("progress", []))
            if progress:
                display = progress[-8:]
                st.markdown(
                    "<br>".join(
                        f"<span style='color: #888; font-size: 0.85em;'>"
                        f"{_escape_progress(l)}"
                        f"</span>"
                        for l in display
                    ),
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    "<span style='color: #888; font-size: 0.9em;'>🧠 思考中...</span>",
                    unsafe_allow_html=True,
                )
        return  # 不 full rerun —— fragment 自己会被 run_every 再次刷新

    # ── 线程刚结束：触发一次 full rerun，让主脚本走收尾分支 ──
    # （只在线程刚 running→done 这一拍触发；收尾分支会清掉 _stream，
    #  之后这里 _s 为 None 直接 return，不再重复 full rerun）
    if st.session_state.get("agent_active"):
        st.rerun()

_poll_stream()


# ── 通知轮询 ────────────────────────────────────────
# 注意：内部用 fragment 局部 st.rerun()（只刷 fragment）。绝不在 fragment 里
# 调 full st.rerun()，否则 run_every 定时器会打到已销毁的 fragment → 孤儿告警。

@st.fragment(run_every="10s")
def _poll():
    try:
        resp = requests.get(f"{API_BASE}/notifications?unread=true&limit=10", timeout=5)
        n = len(resp.json().get("notifications", []))
        if n > st.session_state.unread_count:
            st.toast(f"📬 {n - st.session_state.unread_count} 条新通知")
        st.session_state.unread_count = n
    except Exception:
        pass

_poll()


# ── 断连续跑兜底轮询（active 查询）──────────────────────
# 当 _stream 不存在但 agent_active 仍 True（SSE 断连后台续跑场景），
# 靠服务端 active 查询收尾。同样避免 fragment 内 full rerun：只在状态真变化时
# 写 session_state，由后续交互自然刷新；完成时打 toast 提示。
#
# 注意：这里只在「agent 完成」这一拍触发一次 full rerun（极低频），
# 不会像旧实现那样每秒 full rerun。

@st.fragment(run_every="3s")
def _poll_agent():
    if not st.session_state.get("agent_active"):
        return
    if st.session_state.get("_stream"):
        return  # 后台线程还在，交给 _poll_stream
    tid = st.session_state.current_thread_id
    try:
        resp = requests.get(f"{API_BASE}/threads/{tid}/active", timeout=5)
        if resp and resp.status_code == 200:
            data = resp.json()
            if data.get("active", False):
                new_progress = data.get("progress", [])
                if new_progress != st.session_state.get("current_progress", []):
                    st.session_state.current_progress = new_progress
            else:
                # agent 已完成 — 加载完整历史并附带进度，然后 full rerun 收尾
                st.session_state.agent_active = False
                progress = st.session_state.pop("current_progress", [])
                st.session_state.messages = _load_history(tid)
                if progress and st.session_state.messages and st.session_state.messages[-1]["role"] == "assistant":
                    st.session_state.messages[-1]["steps"] = progress
                st.rerun()  # agent 完成（低频）→ 一次 full rerun 让 UI 落定
    except Exception:
        pass

_poll_agent()