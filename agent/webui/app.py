"""
Capricorn WebUI

通过 Gateway API 与 agent 对话。
启动方式：python run.py --mode gateway_with_webui
"""

import html
import json
import re
import requests
import streamlit as st
import uuid

# ── 配置 ────────────────────────────────────────────

API_BASE = st.secrets.get("api_base", "http://127.0.0.1:8080")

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


def _send_streaming(prompt, images=None, attachments=None):
    """连接 /chat/stream SSE，实时展示执行步骤，返回 (最终回复, 步骤列表)"""
    payload = {"prompt": prompt, "thread_id": st.session_state.current_thread_id}
    if images:
        payload["images"] = images
    if attachments:
        payload["attachments"] = attachments

    try:
        resp = requests.post(
            f"{API_BASE}/chat/stream", json=payload,
            stream=True, timeout=500,
            headers={"Accept": "text/event-stream"},
        )
    except Exception:
        return "**连接失败:** Gateway 未启动", []

    if resp.status_code != 200:
        try:
            return f"**错误:** {resp.json().get('error', '未知错误')}", []
        except Exception:
            return f"**错误:** HTTP {resp.status_code}", []

    progress_lines = []
    response_text = ""
    placeholder = st.empty()

    # Buffer-based SSE 解析（比 iter_lines 更可靠）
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

                # 实时更新进度展示（最近 8 条，用 <br> 换行）
                if progress_lines:
                    display = progress_lines[-8:]
                    placeholder.markdown(
                        "<br>".join(
                            f"<span style='color: #888; font-size: 0.85em;'>"
                            f"{_escape_progress(l)}"
                            f"</span>"
                            for l in display
                        ),
                        unsafe_allow_html=True,
                    )
        return "incomplete", None  # 流读完但没收到 done（被截断）

    # 连接中断（ChunkedEncodingError / ConnectionError）自动重试最多 3 次
    import time as _time
    stream_retries = 3
    final_state, final_err = "incomplete", None
    for attempt in range(stream_retries):
        try:
            final_state, final_err = _drain_stream()
            resp.close()
            break  # 没抛异常就不重试（done / error / incomplete 都算本轮正常退出）
        except (requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ConnectionError) as e:
            resp.close()
            final_err = f"{type(e).__name__}: {e}"
            if attempt < stream_retries - 1:
                wait = 2 * (attempt + 1)  # 2s, 4s
                placeholder.markdown(
                    f"<span style='color: #e67e22; font-size: 0.85em;'>"
                    f"⚠️ 连接中断（{type(e).__name__}），{wait}s 后重试"
                    f"... ({attempt + 1}/{stream_retries})"
                    f"</span>",
                    unsafe_allow_html=True,
                )
                _time.sleep(wait)
                try:
                    resp = requests.post(
                        f"{API_BASE}/chat/stream", json=payload,
                        stream=True, timeout=500,
                        headers={"Accept": "text/event-stream"},
                    )
                except Exception:
                    break  # 重连都失败，跳出循环走中断提示
            else:
                pass  # 重试用尽，跳出走中断提示

    placeholder.empty()

    # 正常完成
    if final_state == "done":
        return response_text or "（无响应）", progress_lines
    # 服务端显式错误
    if final_state == "error":
        return f"**错误:** {final_err}", progress_lines
    # 连接中断 / 流被截断（重试用尽或未收到 done）
    st.error(
        f"⚠️ 连接中断，未能获取完整回复。"
        f"（已重试 {stream_retries} 次，最后错误：{final_err or '响应被截断'}）"
    )
    return response_text or "**连接中断，未能获取完整回复。**", progress_lines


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
    # 用和 elif 相同的方式渲染所有消息（避免 Streamlit 元素不匹配导致 ghost）
    for msg in st.session_state.messages:
        _render_message(msg)
    with st.chat_message("assistant"):
        response, steps = _send_streaming(prompt, images=images, attachments=attachments)
    msg = {"role": "assistant", "content": response}
    if steps:
        msg["steps"] = steps
    st.session_state.messages.append(msg)
    st.session_state.agent_active = False
    st.rerun()

elif st.session_state.messages:
    # 有历史记录 — 显示完整聊天
    for msg in st.session_state.messages:
        _render_message(msg)

    # 如果 agent 还在后台运行且响应尚未到达，显示思考中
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
        for msg in st.session_state.messages:
            _render_message(msg)
        with st.chat_message("assistant"):
            r, steps = _send_streaming(p)
        msg = {"role": "assistant", "content": r}
        if steps:
            msg["steps"] = steps
        st.session_state.messages.append(msg)
        st.session_state.agent_active = False
        st.rerun()


# ── 通知轮询 ────────────────────────────────────────

try:
    @st.fragment(run_every="10s")
    def _poll():
        try:
            resp = requests.get(f"{API_BASE}/notifications?unread=true&limit=10", timeout=5)
            n = len(resp.json().get("notifications", []))
            if n > st.session_state.unread_count:
                st.toast(f"📬 {n - st.session_state.unread_count} 条新通知")
                st.session_state.unread_count = n
                st.rerun()
            st.session_state.unread_count = n
        except Exception:
            pass
    _poll()
except Exception:
    pass

# ── Agent 状态轮询 ──────────────────────────────────────

try:
    @st.fragment(run_every="3s")
    def _poll_agent():
        if not st.session_state.get("agent_active"):
            return
        tid = st.session_state.current_thread_id
        try:
            resp = requests.get(f"{API_BASE}/threads/{tid}/active", timeout=5)
            if resp and resp.status_code == 200:
                data = resp.json()
                if data.get("active", False):
                    # 仍在运行 — 同步进度显示
                    new_progress = data.get("progress", [])
                    if new_progress != st.session_state.get("current_progress", []):
                        st.session_state.current_progress = new_progress
                        st.rerun()
                else:
                    # agent 已完成 — 加载完整历史并附带进度
                    st.session_state.agent_active = False
                    progress = st.session_state.pop("current_progress", [])
                    st.session_state.messages = _load_history(tid)
                    if progress and st.session_state.messages and st.session_state.messages[-1]["role"] == "assistant":
                        st.session_state.messages[-1]["steps"] = progress
                    st.rerun()
        except Exception:
            pass
    _poll_agent()
except Exception:
    pass