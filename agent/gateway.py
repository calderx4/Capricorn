"""
Gateway - HTTP 服务

职责：
- POST /chat：远程调用 agent（共享 session）
- POST /task：异步任务
- GET /task/{task_id}：查询任务状态
- GET /jobs：列出 cron 任务
- GET /health：健康检查
- GET /events：SSE 实时推送通知
- GET /notifications：查询通知列表
- POST /notifications/read：标记通知已读
"""

import asyncio
import base64
import hmac
import json
import os
import re
import time
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Dict

from core.paths import RUNTIME_DIR

from aiohttp import web
from loguru import logger

from core.utils import atomic_write
from agent.events import QueueEventSink, format_progress_line

MAX_PROMPT_LENGTH = 50000
MAX_CONCURRENT_TASKS = 20
MAX_CONCURRENT_AGENT_RUNS = 20  # /chat + /chat/stream 共享的并发 agent 上限（防 LLM 成本滥用）
MAX_TASK_TIMEOUT = 3600  # 单个异步任务最长 1 小时
MAX_SSE_CLIENTS = 50
# 整个请求体上限（aiohttp client_max_size，含 multipart 多文件 + 协议开销）。
CLIENT_MAX_SIZE = 50 * 1024 * 1024
# 单个上传文件上限（per-file）。必须严格 < CLIENT_MAX_SIZE，否则 aiohttp 会先
# 在请求体层截断，下面的流式 per-file 检查永远触发不了（曾经的死代码 bug）。
MAX_UPLOAD_SIZE = 30 * 1024 * 1024
# 视为本地回环的 host：这些地址上不强制要求 GATEWAY_API_KEY
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TASK_ID_RE = re.compile(r'^[0-9a-f]{8}$')


async def _sse_write(resp: web.StreamResponse, data: bytes):
    """写入 SSE 数据，兼容 sync/async 版本的 StreamResponse.write()"""
    result = resp.write(data)
    if asyncio.iscoroutine(result):
        await result
    await resp.drain()
THREAD_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')


@web.middleware
async def security_headers_middleware(request, handler):
    """安全响应头"""
    resp = await handler(request)
    if isinstance(resp, web.StreamResponse):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
    return resp


def _make_cors_middleware(allowed_origin: str):
    """CORS 中间件：仅放行单个 origin（WebUI 的 streamlit 端口）。

    预留给浏览器侧直接 fetch gateway 的场景（当前 WebUI 走 streamlit 服务端
    转发，未必需要；但保留以便将来前端直连）。仅在 webui=True 时启用，
    且只允许本机 streamlit 那一个 origin，把暴露面限制到最小。
    OPTIONS 预检直接短路返回 204。
    """
    @web.middleware
    async def _cors(request, handler):
        if request.method == "OPTIONS":
            resp = web.Response(status=204)
        else:
            resp = await handler(request)
        resp.headers["Access-Control-Allow-Origin"] = allowed_origin
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        return resp
    return _cors


class Gateway:
    """HTTP Gateway 服务"""

    def __init__(self, agent, config, notification_bus=None, webui: bool = False):
        self.agent = agent
        self.config = config
        self._notification_bus = notification_bus
        self.webui = webui
        self.host = config.gateway.host
        self.port = config.gateway.port
        self.start_time = time.time()
        self.tasks_dir = RUNTIME_DIR / "tasks"
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        self._running_tasks: Dict[str, asyncio.Task] = {}
        self._thread_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._background_tasks: set = set()  # 客户端断连后继续在后台运行的 agent 任务
        self._active_threads: Dict[str, asyncio.Task] = {}  # thread_id → 正在运行的 agent task
        self._thread_progress: Dict[str, list] = {}  # thread_id → 格式化的进度行（断连后仍可查询）
        self._active_agent_runs = 0  # 当前并发 agent 运行数（/chat + /chat/stream 共享上限）
        self._api_key = os.environ.get("GATEWAY_API_KEY", "")
        self._default_task_timeout = config.gateway.task_timeout

    def _acquire_agent_run_slot(self) -> bool:
        """占用一个并发 agent 运行名额；成功返回 True，已满返回 False。"""
        if self._active_agent_runs >= MAX_CONCURRENT_AGENT_RUNS:
            return False
        self._active_agent_runs += 1
        return True

    def _release_agent_run_slot(self) -> None:
        if self._active_agent_runs > 0:
            self._active_agent_runs -= 1

    async def start(self):
        """启动 HTTP 服务"""
        # 非 localhost 绑定必须设置 GATEWAY_API_KEY，否则所有端点裸奔（fail-secure）
        if self.host not in _LOOPBACK_HOSTS and not self._api_key:
            raise RuntimeError(
                f"Gateway 绑定到 {self.host}（非回环地址）但未设置 GATEWAY_API_KEY —— "
                "拒绝启动。请设置 GATEWAY_API_KEY 环境变量，或绑定到 127.0.0.1。"
            )

        middlewares = [security_headers_middleware]
        if self._api_key:
            middlewares.append(self._make_auth_middleware())

        # WebUI（streamlit）跨端口访问 gateway → 浏览器 JS 需要 CORS。
        # 仅 webui=True 时启用，且只放行 streamlit 那一个本机 origin。
        if self.webui:
            webui_origin = f"http://{self.host}:{self.port + 1}"
            middlewares.append(_make_cors_middleware(webui_origin))
            logger.info(f"[Gateway] CORS enabled for WebUI origin: {webui_origin}")

        app = web.Application(middlewares=middlewares, client_max_size=CLIENT_MAX_SIZE)
        app.add_routes([
            web.post("/chat", self._handle_chat),
            web.post("/chat/stream", self._handle_chat_stream),
            web.post("/upload", self._handle_upload),
            web.post("/task", self._handle_task_create),
            web.get("/task/{task_id}", self._handle_task_status),
            web.get("/sessions", self._handle_sessions),
            web.get("/history/{thread_id}", self._handle_history),
            web.get("/threads/{thread_id}/active", self._handle_thread_active),
            web.post("/threads/{thread_id}/stop", self._handle_thread_stop),
            web.delete("/sessions/{thread_id}", self._handle_session_delete),
            web.get("/jobs", self._handle_jobs),
            web.get("/health", self._handle_health),
            web.get("/events", self._handle_sse),
            web.get("/notifications", self._handle_notifications),
            web.post("/notifications/read", self._handle_notifications_read),
        ])

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        logger.info(f"Gateway started on {self.host}:{self.port}" + (" (with WebUI)" if self.webui else ""))
        if not self._api_key:
            logger.warning(
                "[Gateway] ⚠ GATEWAY_API_KEY 未设置 —— 所有 HTTP 端点无认证。"
                f"当前绑定 {self.host}（仅本机可访问），本地自测可接受；"
                "公网/多用户部署前请设置 GATEWAY_API_KEY 环境变量启用认证。"
            )
        if self._api_key:
            logger.info("Gateway authentication enabled")

        try:
            while True:
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await runner.cleanup()

    @property
    def _cron_scheduler(self):
        return getattr(self.agent, "_cron_scheduler", None)

    @staticmethod
    def _validate_prompt(body: dict):
        """校验 prompt，返回 (prompt, error_response)"""
        prompt = body.get("prompt", "").strip()
        if not prompt:
            return None, web.json_response({"error": "prompt is required"}, status=400)
        if len(prompt) > MAX_PROMPT_LENGTH:
            return None, web.json_response({"error": f"prompt too long (max {MAX_PROMPT_LENGTH})"}, status=400)
        return prompt, None

    @staticmethod
    def _validate_images(images, attachments) -> web.Response | None:
        """校验 images 和 attachments，返回 error_response 或 None"""
        if not isinstance(images, list) or not isinstance(attachments, list):
            return web.json_response({"error": "images and attachments must be arrays"}, status=400)
        for img in images:
            if not isinstance(img, dict) or "base64" not in img:
                return web.json_response({"error": "Each image must be a dict with 'base64' key"}, status=400)
        if len(images) > 10:
            return web.json_response({"error": "Too many images (max 10)"}, status=400)
        total_image_size = sum(len(img.get("base64", "")) * 3 // 4 for img in images)
        if total_image_size > 20 * 1024 * 1024:
            return web.json_response({"error": "Images too large (max 20MB total)"}, status=400)
        return None

    def _make_auth_middleware(self):
        """创建 API Key 认证中间件（设置 GATEWAY_API_KEY 环境变量启用）"""
        api_key = self._api_key

        @web.middleware
        async def auth_middleware(request, handler):
            if request.path == "/health":
                return await handler(request)
            auth = request.headers.get("Authorization", "")
            token = auth.removeprefix("Bearer ").strip()
            if not hmac.compare_digest(token, api_key):
                return web.json_response({"error": "Unauthorized"}, status=401)
            return await handler(request)

        return auth_middleware

    # ── Handlers ──────────────────────────────────────

    async def _handle_chat(self, request: web.Request) -> web.Response:
        """POST /chat"""
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        prompt, err = self._validate_prompt(body)
        if err:
            return err

        thread_id = body.get("thread_id", "default")
        if not THREAD_ID_RE.fullmatch(thread_id):
            return web.json_response({"error": "Invalid thread_id"}, status=400)

        images = body.get("images", [])
        attachments = body.get("attachments", [])

        err = self._validate_images(images, attachments)
        if err:
            return err

        if not self._acquire_agent_run_slot():
            return web.json_response({"error": "Too many concurrent agent runs"}, status=429)
        try:
            # 不在同 thread 上加锁串行化 —— 抢占语义由 agent 层的 _preempt_run 保证：
            # 同 thread 的新请求会取消并等待旧 run 在 run() 的 CancelledError 分支里
            # 干净退出（落盘中断标记）。外层锁反而会让新请求阻塞在 chat() 之外，
            # 永远触发不了抢占（实测退化为串行排队）。
            response = await self.agent.chat(
                prompt, thread_id=thread_id,
                images=images, attachments=attachments,
                source={"type": "gateway"},
            )
            return web.json_response({"response": response})
        except Exception as e:
            logger.error(f"/chat error: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)
        finally:
            self._release_agent_run_slot()

    async def _handle_chat_stream(self, request: web.Request) -> web.StreamResponse:
        """POST /chat/stream — SSE 流式返回 FC 循环执行步骤"""
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        prompt, err = self._validate_prompt(body)
        if err:
            return err

        thread_id = body.get("thread_id", "default")
        if not THREAD_ID_RE.fullmatch(thread_id):
            return web.json_response({"error": "Invalid thread_id"}, status=400)

        images = body.get("images", [])
        attachments = body.get("attachments", [])

        err = self._validate_images(images, attachments)
        if err:
            return err

        # 初始化 SSE 响应
        resp = web.StreamResponse()
        resp.content_type = "text/event-stream; charset=utf-8"
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["Connection"] = "keep-alive"
        await resp.prepare(request)

        sink = QueueEventSink(maxsize=200)
        agent_task = None

        async def _run_agent():
            try:
                # 不在同 thread 上加锁串行化 —— 抢占语义由 agent 层的 _preempt_run 保证。
                # 旧 run 被 cancel 后收到 CancelledError 即停止发事件、不再写 progress，
                # 所以这里直接重置 progress 列表即可，无需外层锁防交错（加锁反而会
                # 阻止新请求进入 agent.chat，导致抢占失效、退化为串行排队）。
                progress = []
                self._thread_progress[thread_id] = progress
                # 包装 on_event：同时存储进度行，确保断连后仍可查询
                async def _on_event(event_type, data):
                    self._append_progress(progress, event_type, data)
                    await sink.emit(event_type, data)
                await self.agent.chat(
                    prompt, thread_id=thread_id,
                    images=images, attachments=attachments,
                    on_event=_on_event,
                    source={"type": "gateway"},
                )
            except asyncio.CancelledError:
                logger.debug("SSE /chat/stream agent task cancelled (stop/preempt)")
                # agent.run() 的 CancelledError 分支已 emit response + run_end，
                # 这里只补一个 cancelled 信号，让前端区分「用户/抢占终止」与「真出错」
                await sink.emit("cancelled", {"reason": "Request cancelled"})
            except Exception as e:
                logger.error(f"SSE /chat/stream agent error: {e}")
                await sink.emit("error", {"error": "Internal server error"})
            finally:
                sink.mark_done()
                self._release_agent_run_slot()

        # 并发上限检查：满了直接拒绝，不创建 agent task
        if not self._acquire_agent_run_slot():
            error_data = json.dumps({"error": "Too many concurrent agent runs"}, ensure_ascii=False)
            await _sse_write(resp, f"event: error\ndata: {error_data}\n\n".encode("utf-8"))
            await _sse_write(resp, b"event: done\ndata: {}\n\n")
            return resp

        try:
            # 启动 agent task
            agent_task = asyncio.create_task(_run_agent())
            self._active_threads[thread_id] = agent_task

            # 流式读取事件
            while True:
                try:
                    event = await asyncio.wait_for(sink.queue.get(), timeout=30)
                    event_type = event.get("type", "unknown")
                    data = json.dumps(event.get("data", {}), ensure_ascii=False)
                    await _sse_write(resp, f"event: {event_type}\ndata: {data}\n\n".encode("utf-8"))
                    # 终止事件：收到 run_end 或 error 后，再排空队列然后退出
                    if event_type in ("run_end", "error"):
                        # 排空队列中剩余事件
                        while not sink.queue.empty():
                            remaining = sink.queue.get_nowait()
                            rt = remaining.get("type", "unknown")
                            rd = json.dumps(remaining.get("data", {}), ensure_ascii=False)
                            await _sse_write(resp, f"event: {rt}\ndata: {rd}\n\n".encode("utf-8"))
                        break
                except asyncio.TimeoutError:
                    if sink._done.is_set():
                        break
                    # keepalive
                    await _sse_write(resp, b":keepalive\n\n")

            # 发送完成信号
            await _sse_write(resp, b"event: done\ndata: {}\n\n")

        except (ConnectionResetError, ConnectionError):
            logger.debug("SSE /chat/stream client disconnected")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"SSE /chat/stream error: {e}")
            try:
                error_data = json.dumps({"error": "Internal server error"}, ensure_ascii=False)
                await _sse_write(resp, f"event: error\ndata: {error_data}\n\n".encode("utf-8"))
            except Exception:
                pass
        finally:
            if agent_task and not agent_task.done():
                # 客户端断连 — 让 agent 在后台继续运行
                # 结果会保存到 session history，用户切回来时可以获取
                logger.info(f"SSE client disconnected, agent for thread '{thread_id}' continues in background")
                self._background_tasks.add(agent_task)
                agent_task.add_done_callback(self._background_tasks.discard)
                agent_task.add_done_callback(self._log_background_exception)
                # agent 完成后清理 _active_threads 和 _thread_progress
                def _cleanup_bg(t, tid=thread_id):
                    self._active_threads.pop(tid, None)
                    self._thread_progress.pop(tid, None)
                agent_task.add_done_callback(_cleanup_bg)
            elif agent_task:
                # agent 正常完成，立即清除
                self._active_threads.pop(thread_id, None)
            # 不 await — SSE handler 立即返回，agent 在后台完成

        return resp

    async def _handle_upload(self, request: web.Request) -> web.Response:
        """POST /upload — 上传文件到 workspace"""
        upload_dir = Path(self.agent.config.workspace.root) / "main" / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)

        results = []
        try:
            reader = await request.multipart()
        except Exception:
            return web.json_response({"error": "Invalid multipart request"}, status=400)

        while True:
            part = await reader.next()
            if part is None:
                break
            if not part.name or not part.filename:
                continue
            # 流式读取并累加：超限即放弃这个 part，避免一次性把整个文件读进内存
            chunks = []
            total = 0
            too_large = False
            try:
                while not part.at_eof():
                    chunk = await part.read_chunk()
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_UPLOAD_SIZE:
                        too_large = True
                        break
                    chunks.append(chunk)
            except Exception as e:
                # 单个 part 读取异常（边界损坏 / 客户端断连）：跳过该 part，不毁掉整批上传
                logger.warning(f"Upload part {part.filename!r} read error: {e}")
                continue
            if too_large:
                # 排空该 part 残余数据，保持 multipart 解析状态干净
                try:
                    while not part.at_eof():
                        if not await part.read_chunk():
                            break
                except Exception:
                    pass
                logger.warning(f"Upload skipped (too large): {part.filename} (>{MAX_UPLOAD_SIZE} bytes)")
                results.append({
                    "filename": part.filename,
                    "status": "skipped",
                    "error": f"File too large (max {MAX_UPLOAD_SIZE} bytes)",
                })
                continue
            data = b"".join(chunks)
            # 兼容 RFC 2388 Content-Transfer-Encoding（旧 curl -F 等客户端可能用 base64 编码 part，
            # read_chunk 不自动解码——补偿原 part.read(decode=True) 的语义）
            cte = part.headers.get("Content-Transfer-Encoding", "").lower()
            if cte == "base64":
                try:
                    data = base64.b64decode(data, validate=False)
                except Exception as e:
                    logger.warning(f"Upload {part.filename!r} base64 decode failed: {e}")
                    continue
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            raw_name = Path(part.filename).name  # 去掉路径组件
            rand_suffix = uuid.uuid4().hex[:4]
            safe_name = f"{ts}_{rand_suffix}_{raw_name}"
            dest = upload_dir / safe_name
            # 安全校验：确保写入路径在 upload_dir 内
            if not dest.resolve().is_relative_to(upload_dir.resolve()):
                logger.warning(f"Upload rejected (path escape): {part.filename}")
                continue
            dest.write_bytes(data)

            content_type = part.headers.get("Content-Type", "") or ""
            is_image = content_type.startswith("image/")
            result = {
                "filename": part.filename,
                "saved_as": safe_name,
                "path": f"main/uploads/{safe_name}",
                "size": len(data),
                "is_image": is_image,
            }
            if is_image:
                result["base64"] = base64.b64encode(data).decode()
                result["content_type"] = content_type
            results.append(result)
            logger.info(f"Uploaded: {part.filename} -> {safe_name} ({len(data)} bytes)")

        return web.json_response({"files": results})

    async def _handle_task_create(self, request: web.Request) -> web.Response:
        """POST /task"""
        if len(self._running_tasks) >= MAX_CONCURRENT_TASKS:
            return web.json_response({"error": "Too many concurrent tasks"}, status=429)

        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        prompt, err = self._validate_prompt(body)
        if err:
            return err

        task_id = uuid.uuid4().hex[:8]
        task_timeout = body.get("timeout", self._default_task_timeout)
        if not isinstance(task_timeout, int) or task_timeout <= 0:
            task_timeout = self._default_task_timeout
        task_timeout = min(task_timeout, MAX_TASK_TIMEOUT)
        task_data = {
            "task_id": task_id,
            "status": "pending",
            "prompt": prompt,
            "result": None,
            "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "finished_at": None,
            "error": None,
            "steps": [],
            "timeout": task_timeout,
        }
        self._save_task(task_data)

        asyncio_task = asyncio.create_task(self._run_task(task_id, prompt))
        self._running_tasks[task_id] = asyncio_task

        return web.json_response({"task_id": task_id, "status": "pending"})

    async def _handle_task_status(self, request: web.Request) -> web.Response:
        """GET /task/{task_id}"""
        task_id = request.match_info["task_id"]
        if not TASK_ID_RE.fullmatch(task_id):
            return web.json_response({"error": "Invalid task_id"}, status=400)
        task_data = self._load_task(task_id)
        if not task_data:
            return web.json_response({"error": "Task not found"}, status=404)
        return web.json_response(task_data)

    async def _handle_jobs(self, request: web.Request) -> web.Response:
        """GET /jobs — 列出 cron 任务"""
        scheduler = self._cron_scheduler
        if not scheduler:
            return web.json_response({"jobs": []})
        return web.json_response({"jobs": scheduler.list_jobs()})

    async def _handle_health(self, request: web.Request) -> web.Response:
        """GET /health"""
        scheduler = self._cron_scheduler
        cron_jobs = len(scheduler.list_jobs()) if scheduler else 0

        return web.json_response({
            "status": "ok",
            "cron_jobs": cron_jobs,
            "uptime": int(time.time() - self.start_time),
        })

    async def _handle_sse(self, request: web.Request) -> web.StreamResponse:
        """GET /events — SSE 实时推送通知"""
        if not self._notification_bus:
            return web.json_response({"error": "Notification service not available"}, status=503)

        if len(self._notification_bus._subscribers) >= MAX_SSE_CLIENTS:
            return web.json_response({"error": "Too many SSE connections"}, status=429)

        resp = web.StreamResponse()
        resp.content_type = "text/event-stream; charset=utf-8"
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["Connection"] = "keep-alive"
        await resp.prepare(request)

        queue = self._notification_bus.subscribe()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30)
                    data = json.dumps(event, ensure_ascii=False)
                    await _sse_write(resp, f"data: {data}\n\n".encode("utf-8"))
                except asyncio.TimeoutError:
                    await _sse_write(resp, b":keepalive\n\n")
        except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
            pass
        except Exception as e:
            logger.debug(f"SSE stream error: {e}")
        finally:
            self._notification_bus.unsubscribe(queue)

        return resp

    async def _handle_notifications(self, request: web.Request) -> web.Response:
        """GET /notifications — 查询通知列表"""
        if not self._notification_bus:
            return web.json_response({"notifications": []})

        unread_only = request.query.get("unread", "false").lower() == "true"
        try:
            limit = int(request.query.get("limit", "20"))
            limit = max(1, min(limit, 100))
        except ValueError:
            limit = 20
        notifications = self._notification_bus.get_recent(limit=limit, unread_only=unread_only)
        return web.json_response({"notifications": notifications})

    async def _handle_notifications_read(self, request: web.Request) -> web.Response:
        """POST /notifications/read — 标记通知已读"""
        if not self._notification_bus:
            return web.json_response({"error": "Notification service not available"}, status=503)

        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        ids = body.get("ids", [])
        if not isinstance(ids, list) or len(ids) > 100:
            return web.json_response({"error": "Invalid ids parameter"}, status=400)
        if not all(isinstance(i, str) for i in ids):
            return web.json_response({"error": "Invalid id format"}, status=400)
        await self._notification_bus.mark_read(ids)
        return web.json_response({"ok": True})

    # ── Sessions ─────────────────────────────────────

    async def _handle_sessions(self, request: web.Request) -> web.Response:
        """GET /sessions — 列出所有会话"""
        session_dir = self.agent.session_manager.session_dir
        sessions = []
        for f in sorted(session_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
            tid = f.stem
            msg_count = 0
            first_content = ""
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                            if data.get("content") or data.get("tool_calls"):
                                msg_count += 1
                            if not first_content and data.get("role") == "user" and data.get("content"):
                                first_content = data["content"][:80]
                        except json.JSONDecodeError:
                            continue
            except OSError:
                continue
            sessions.append({
                "thread_id": tid,
                "message_count": msg_count,
                "first_message": first_content,
                "updated_at": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                "mtime": f.stat().st_mtime,
            })
        sessions.sort(key=lambda s: s["mtime"], reverse=True)
        # 不返回 mtime 给前端
        for s in sessions:
            s.pop("mtime", None)
        return web.json_response({"sessions": sessions})

    async def _handle_history(self, request: web.Request) -> web.Response:
        """GET /history/{thread_id} — 获取会话的 user/assistant 消息"""
        thread_id = request.match_info["thread_id"]
        if not THREAD_ID_RE.fullmatch(thread_id):
            return web.json_response({"error": "Invalid thread_id"}, status=400)
        # 用 get_session() 而非 load_session()：优先读内存缓存，
        # 确保 agent 正在运行时也能拿到已添加但未落盘的用户消息
        session = self.agent.session_manager.get_session(thread_id)
        display = []
        for msg in session.messages:
            role = msg.get("role")
            content = msg.get("content", "")
            if role in ("user", "assistant") and content and content.strip() and not msg.get("tool_calls"):
                display.append({"role": role, "content": content})
        task = self._active_threads.get(thread_id)
        active = task is not None and not task.done()
        return web.json_response({
            "messages": display,
            "active": active,
            "progress": self._thread_progress.get(thread_id, []),
        })

    async def _handle_thread_active(self, request: web.Request) -> web.Response:
        """GET /threads/{thread_id}/active — 查询线程是否有 agent 正在运行"""
        thread_id = request.match_info["thread_id"]
        if not THREAD_ID_RE.fullmatch(thread_id):
            return web.json_response({"error": "Invalid thread_id"}, status=400)
        task = self._active_threads.get(thread_id)
        active = task is not None and not task.done()
        return web.json_response({
            "active": active,
            "progress": self._thread_progress.get(thread_id, []),
        })

    async def _handle_thread_stop(self, request: web.Request) -> web.Response:
        """POST /threads/{thread_id}/stop — 主动终止正在跑的 agent run。

        统一走 agent 层注册表（agent.get_active_run），覆盖前台 SSE run、
        客户端断连后的后台续跑、以及未来 channel 直连路径。被取消的 run
        会在 agent.run() 的 CancelledError 分支里落盘 + 追加中断标记。
        """
        thread_id = request.match_info["thread_id"]
        if not THREAD_ID_RE.fullmatch(thread_id):
            return web.json_response({"error": "Invalid thread_id"}, status=400)
        task = self.agent.get_active_run(thread_id)
        if task is None:
            return web.json_response({"ok": True, "was_active": False})
        task.cancel()
        logger.info(f"[Stop] 取消 thread '{thread_id}' 的 agent run（用户主动终止）")
        return web.json_response({"ok": True, "was_active": True})

    async def _handle_session_delete(self, request: web.Request) -> web.Response:
        """DELETE /sessions/{thread_id} — 删除会话"""
        thread_id = request.match_info["thread_id"]
        if not THREAD_ID_RE.fullmatch(thread_id):
            return web.json_response({"error": "Invalid thread_id"}, status=400)
        self.agent.session_manager.clear_session(thread_id)
        self._thread_locks.pop(thread_id, None)
        self._thread_progress.pop(thread_id, None)
        return web.json_response({"ok": True})

    # ── Thread Lock LRU ───────────────────────────────

    def _get_thread_lock(self, thread_id: str) -> asyncio.Lock:
        if thread_id in self._thread_locks:
            self._thread_locks.move_to_end(thread_id)
            return self._thread_locks[thread_id]
        lock = asyncio.Lock()
        self._thread_locks[thread_id] = lock
        # 超容量时淘汰最早的空闲锁，跳过正在持有的
        while len(self._thread_locks) > 1024:
            oldest_id, oldest_lock = next(iter(self._thread_locks.items()))
            if oldest_lock.locked():
                break  # 最早的锁正在使用，停止淘汰
            self._thread_locks.popitem(last=False)
        return lock

    @staticmethod
    def _log_background_exception(task: asyncio.Task):
        """后台 agent 任务的异常日志回调，防止未观察到的异常"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error(f"Background agent task failed: {exc}")

    @staticmethod
    def _append_progress(progress: list, event_type: str, event_data: dict):
        """将 SSE 事件格式化为进度行并追加到列表"""
        line = format_progress_line(event_type, event_data)
        if line is not None:
            progress.append(line)
            # 上限保护：超过 500 行时截断旧数据
            if len(progress) > 500:
                del progress[:len(progress) - 500]

    # ── 异步任务执行 ──────────────────────────────────

    async def _run_task(self, task_id: str, prompt: str):
        task_data = self._load_task(task_id)
        if not task_data:
            logger.error(f"Task {task_id} data file missing")
            self._running_tasks.pop(task_id, None)
            return

        steps = task_data.setdefault("steps", [])
        timeout = task_data.get("timeout", self._default_task_timeout)
        task_data["status"] = "running"
        steps.append({"ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "event": "started"})
        self._save_task(task_data)

        try:
            result = await asyncio.wait_for(
                self.agent.chat(prompt, thread_id=f"task_{task_id}",
                                source={"type": "gateway"}),
                timeout=timeout,
            )
            task_data["status"] = "done"
            task_data["result"] = result
            steps.append({"ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "event": "completed"})
        except asyncio.TimeoutError:
            logger.warning(f"Task {task_id} timed out after {timeout}s")
            task_data["status"] = "timeout"
            task_data["error"] = f"Task timed out after {timeout}s"
            steps.append({"ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "event": "timeout", "detail": f"exceeded {timeout}s limit"})
        except Exception as e:
            logger.error(f"Task {task_id} failed: {e}")
            task_data["status"] = "failed"
            task_data["error"] = "Internal error"
            steps.append({"ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "event": "failed", "detail": str(e)[:500]})
        finally:
            task_data["finished_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            self._save_task(task_data)
            self._running_tasks.pop(task_id, None)

    # ── 持久化 ────────────────────────────────────────

    def _task_path(self, task_id: str) -> Path:
        return self.tasks_dir / f"{task_id}.json"

    def _save_task(self, data: dict):
        path = self._task_path(data["task_id"])
        atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))

    def _load_task(self, task_id: str) -> dict | None:
        path = self._task_path(task_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

