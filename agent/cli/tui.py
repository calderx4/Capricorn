"""
Capricorn TUI — 交互式终端。

设计要点：
- prompt_toolkit PromptSession + patch_stdout 异步输入
- patch_stdout(raw=True) 允许 ANSI 颜色码安全通过
- 单 asyncio loop：主 prompt 循环 + render loop 并发
- Ctrl+C 中断路径：第一次取消当前轮，第二次退出
"""

from __future__ import annotations

import asyncio
import io
import shutil
import signal
import sys
from typing import TYPE_CHECKING, Any

from loguru import logger
from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.filters import has_suggestion
from prompt_toolkit.layout import Layout
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    HSplit,
)
from prompt_toolkit.layout.dimension import D
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from agent.events import QueueEventSink


if TYPE_CHECKING:
    from agent.executor import CapricornAgent

# ── ANSI 颜色常量 ─────────────────────────────────────────
DIM = "\033[2m"
RESET = "\033[0m"
BLUE = "\033[34m"
GRAY = "\033[90m"

# 输入框精致样式
# 输入框标题「● You」用蓝色 (#7aa2f7)，与绿色 (#9ece6a) Capricorn 回复框区分；
# 输入框本身即「用户消息」，不再额外 echo。
_FRAME_STYLE = Style.from_dict({
    "frame":            "#7aa2f7",
    "frame.border":     "#7aa2f7",
    "frame.label":      "bold #7aa2f7",
    "prompt":           "bold #c0caf5",
})


# ── Rich Panel 渲染（opencode / Claude-Code 风格对话框） ────

# 角色 box 配色：用户蓝框，助手绿框
_USER_BORDER = "#7aa2f7"
_ASST_BORDER = "#9ece6a"
_USER_TITLE = "#7aa2f7"
_ASST_TITLE = "#9ece6a"

from rich.box import ROUNDED as _ROUNDED_BOX

_BOX_MAP = {"rounded": _ROUNDED_BOX}


def _term_width(default: int = 100) -> int:
    """当前终端宽度，clamp 到 [60, 120] 防止换行错位。"""
    try:
        cols = shutil.get_terminal_size((default, 24)).columns
    except Exception:
        cols = default
    return max(60, min(120, cols))


def _render_panel(
    body: str,
    *,
    title: str,
    border: str,
    title_style: str,
    box: str = "rounded",
) -> str:
    """把一段正文渲染为 rich Panel，返回带 ANSI 的字符串。

    通过 StringIO + force_terminal 捕获输出，再交给上层 print()，
    这样能和 patch_stdout(raw=True) + prompt_toolkit 输入框安全共存。
    """
    width = _term_width()
    buf = io.StringIO()
    console = Console(
        file=buf,
        force_terminal=True,
        color_system="256",
        width=width,
        legacy_windows=False,
        soft_wrap=False,
    )
    panel = Panel(
        Text(body),  # 纯 Text：保留换行，不做 markdown 重排
        title=f"[{title_style}]{title}[/]",
        title_align="left",
        border_style=border,
        box=_BOX_MAP.get(box, _ROUNDED_BOX),
        padding=(0, 1),
        expand=False,
        width=min(width, max(40, _visible_width(body) + 4)),
    )
    console.print(panel, end="")
    return buf.getvalue()


def _visible_width(text: str) -> int:
    """估算多行文本里最长一行的可见宽度（忽略 ANSI）。"""
    import re

    clean = re.sub(r"\033\[[0-9;]*m", "", text)
    return max((len(line) for line in clean.splitlines() or [""]), default=0)


def _box_user(text: str) -> str:
    """用户消息框：● You，蓝框。"""
    return _render_panel(
        text,
        title="● You",
        border=_USER_BORDER,
        title_style=_USER_TITLE,
    )


def _box_assistant(text: str) -> str:
    """助手回复框：◆ Capricorn，绿框。"""
    # 截断过宽的内容，否则 Panel 会按 expand=False + width 溢出
    return _render_panel(
        text,
        title="◆ Capricorn",
        border=_ASST_BORDER,
        title_style=_ASST_TITLE,
    )

_HELP_TEXT = """\
快捷键
  Enter            发送消息（agent 跑着时即抢占上一轮）
  \\ + Enter        换行（行尾打一个反斜杠再回车，续行输入）
  Esc              取消当前轮
  Ctrl+C           连按 2 次退出（第 1 次取消当前轮）
  Ctrl+D           退出

命令
  /help            显示此帮助
  /clear           清屏
  /exit, /quit     退出

提示
  agent 思考/工具调用过程中也能输入新消息，回车后旧任务立刻取消处理新消息。
  Esc / Ctrl+C 也能中断当前轮，保留会话。
"""


class _CompactPromptSession(PromptSession):
    """PromptSession 子类：full_screen=False，输入框带标题。

    PromptSession 默认 layout 的第一个子节点是
    ``ConditionalContainer(Frame(main_input_container), filter=show_frame,
    alternative_content=main_input_container)``。
      - show_frame=True  → 渲染 Frame 那支（内联模式也能正确画出 ┌─┐/│ │/└─┘）
      - show_frame=False → 渲染 alternative_content（裸输入，无框）—— 旧版
        传 False 所以框从不显示。

    _create_layout 里 ConditionalContainer.content 已经是 Frame 展开后的 HSplit，
    拿不到原始 Frame widget，没法改它的 title。所以这里直接用
    alternative_content（即 main_input_container，真正的输入区）重新包一个
    带标题「● You」的 Frame，并替换掉那个 ConditionalContainer。
    这样无论 show_frame 是什么都画框，且框顶带标题；标题用蓝色（与绿色
    Capricorn 框区分），prompt 跑完后输入框的最终态本身就充当「用户消息」，
    不再额外 echo 一个 You 框。
    """

    def _create_application(self, *args, **kwargs) -> Application:
        app = super()._create_application(*args, **kwargs)
        app.full_screen = False

        # 内联模式下窗口缩放时，旧帧（更宽的右边框）残影清不掉 —— prompt_toolkit 的
        # _on_resize 用 erase_down 清除，但溢出右边界的旧框线仍在。这里在原始重绘前
        # 补一次：光标回到框顶，对框高范围内每一行都「擦到行尾」（含溢出的右边框），
        # 再交给原始 _on_resize 正常重绘。无法 100% 干净（内联模式固有限制），但能
        # 显著缓解拉宽窄时的多框叠加。
        original_on_resize = app._on_resize

        def _on_resize_clean():
            try:
                out = app.output
                cp = app.renderer._cursor_pos
                # 上移到框顶（prompt 文本行通常在第 2 行，框顶在其上 1 行）
                up = max(0, cp.y)
                for _ in range(up):
                    out.cursor_up()
                # 框高度范围内逐行擦到行尾，再下移，覆盖溢出的右边框
                for _ in range(up + 1):
                    out.erase_end_of_line()
                    out.cursor_down()
                # 回到原位
                for _ in range(up + 1):
                    out.cursor_up()
                out.flush()
            except Exception:
                pass
            original_on_resize()

        app._on_resize = _on_resize_clean
        return app

    def _create_layout(self) -> Layout:
        """用带标题「● You」的 Frame 包住主输入区，高度跟随实际输入行数。

        multiline=True 下 PromptSession 会为补全菜单预留大量高度，导致框撑满
        整屏。这里给 Frame 一个动态高度 Dimension（preferred_height 每次渲染
        都会重新求值），让框高度 = 实际输入行数 + 2（上下边框）：空输入 3 行，
        换行越多越高，永远贴合内容，不再撑满屏幕。宽度不设，跟随终端自适应。
        """
        layout = super()._create_layout()
        outer = layout.container
        if not isinstance(outer, HSplit) or not outer.children:
            return layout

        first = outer.children[0]
        if not isinstance(first, ConditionalContainer):
            return layout

        # main_input_container：真正的输入区（含 prompt 文本 + buffer）
        main_input = first.alternative_content

        # 动态高度：根据 buffer 文本换行数决定。multiline 模式下文本会带 \n。
        # preferred_height 在每次渲染时都会调用 to_dimension(height)，而
        # to_dimension 对 callable 会当场求值 → 每次渲染都重新算高度。
        def _dynamic_height() -> "D":
            try:
                line_count = max(1, self.default_buffer.document.line_count)
            except Exception:
                line_count = 1
            h = min(12, line_count + 2)  # 输入行数 + 上下边框 2 行
            return D(preferred=h, max=h)

        framed = Frame(
            main_input,
            title="● You",
            style="class:frame",
            height=_dynamic_height,
        )
        # Frame 是 widget，要取它内部的 container（带 reset/write_to_screen 等方法）
        # 才能直接塞进 HSplit.children；否则 Application.reset() 会缺方法报错。
        outer.children[0] = framed.container
        return layout


class CapricornTUI:
    """Capricorn 交互式 TUI。"""

    def __init__(self, agent: "CapricornAgent", thread_id: str = "default"):
        self.agent = agent
        self.thread_id = thread_id
        self._sink = QueueEventSink(maxsize=500)

        self._prompt_session = _CompactPromptSession(history=InMemoryHistory())
        self._key_bindings = self._build_key_bindings()

        self._run_task: asyncio.Task | None = None
        self._stop_requested = False
        self._sigint_count = 0

    # ── Key bindings ────────────────────────────────

    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("escape")
        def _esc(event):
            if self._run_task is not None and not self._run_task.done():
                print(f"{DIM}⏹ 已取消{RESET}")
                self._run_task.cancel()
            else:
                print(f"{DIM}（无正在运行的任务）{RESET}")

        # 换行 / 发送规则（终端无关，不依赖 Shift+Enter 转义序列）：
        #   - 行尾是反斜杠 \ 时按 Enter：删掉那个 \，插入换行（续行）
        #   - 否则按 Enter：发送整段消息
        # multiline=True 下默认 Enter 会插入换行，所以这里把 Enter 显式绑成
        # 自己的处理（不交给默认的换行行为）。
        @kb.add("enter", filter=~has_suggestion)
        def _enter(event):
            buf = event.current_buffer
            doc = buf.document
            # 当前行光标前以 \ 结尾 → 续行：删掉 \，插入换行
            if doc.text_before_cursor.endswith("\\"):
                buf.delete_before_cursor(count=1)
                buf.insert_text("\n")
            else:
                buf.validate_and_handle()

        return kb

    # ── Welcome banner ─────────────────────────────

    def _print_banner(self) -> None:
        """启动欢迎横幅：版本 + 一句话介绍 + 快捷键速查。"""
        # 主题色：capricorn 紫蓝
        ACCENT = "\033[38;5;111m"  # 蓝
        GREEN = "\033[38;5;149m"   # 绿
        BOLD = "\033[1m"
        print()
        print(f"{ACCENT}{BOLD}  ✦ Capricorn{RESET} {DIM}v0.1.0{RESET}")
        print(f"{DIM}  通用 + 垂直 Agent Runtime · 直接输入开始对话{RESET}")
        print()
        print(
            f"  {GREEN}↵{RESET} 发送   "
            f"{GREEN}\\\\{GREEN}↵{RESET} 换行   "
            f"{GREEN}Esc{RESET} 取消   "
            f"{GREEN}/help{RESET} 帮助   "
            f"{GREEN}/clear{RESET} 清屏   "
            f"{GREEN}Ctrl+C/D{RESET} 退出"
        )
        print()

    # ── 入口 ────────────────────────────────────────

    async def run(self) -> None:
        if not sys.stdin.isatty():
            await self._run_fallback()
            return

        self._print_banner()
        print()

        logger.remove()
        logger.add(sys.stderr, level="WARNING")

        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGINT, self._on_sigint)
        except NotImplementedError:
            signal.signal(signal.SIGINT, lambda *_: self._on_sigint())

        render_task = asyncio.create_task(self._render_loop(), name="tui-render")
        try:
            await self._prompt_loop()
        finally:
            self._stop_requested = True
            render_task.cancel()
            try:
                await render_task
            except asyncio.CancelledError:
                pass
            await self._cleanup()

    # ── 主 prompt 循环 ──────────────────────────────

    async def _prompt_loop(self) -> None:
        while not self._stop_requested:
            try:
                with patch_stdout(raw=True):
                    text = await self._prompt_session.prompt_async(
                        [("class:prompt", "❯ ")],
                        key_bindings=self._key_bindings,
                        show_frame=True,
                        multiline=True,
                        style=_FRAME_STYLE,
                    )
            except EOFError:
                print("\n👋 再见！")
                self._stop_requested = True
                return
            except KeyboardInterrupt:
                continue
            except asyncio.CancelledError:
                return

            text = text.strip()
            if not text:
                continue

            if text in ("/exit", "/quit", ":q"):
                print("👋 再见！")
                self._stop_requested = True
                return
            if text == "/clear":
                print("\033[2J\033[H", end="")
                self._print_banner()
                continue
            if text in ("/help", "/?"):
                print(_HELP_TEXT)
                continue

            self._sigint_count = 0
            # 不再 echo 额外的 You 框：输入框本身标题就是「● You」，它跑完留下的
            # 最终态已经充当用户消息；这里只留一行空行分隔，接着走 agent 回复。
            print()

            self._run_task = asyncio.create_task(
                self.agent.chat(
                    text,
                    thread_id=self.thread_id,
                    on_event=self._sink.emit,
                    source={"type": "cli"},
                ),
                name=f"agent-run-{id(text)}",
            )

    # ── Render loop ─────────────────────────────────

    @staticmethod
    def _fmt_latency(ms: float) -> str:
        return f"{ms/1000:.1f}s" if ms >= 1000 else f"{int(ms)}ms"

    def _dim_line(self, text: str) -> None:
        """打印一条 dim 紧凑进度行（左侧 2 空格缩进）。"""
        # 截断到终端可视宽度，避免换行错位
        limit = max(20, _term_width() - 2)
        if len(text) > limit:
            text = text[: limit - 1] + "…"
        print(f"{DIM}  {text}{RESET}")

    async def _render_loop(self) -> None:
        try:
            while True:
                try:
                    evt = await asyncio.wait_for(self._sink.queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue

                kind = evt.get("type")
                data = evt.get("data", {})

                if kind == "thinking":
                    # 紧凑：不加 round 数字，round 信息归到 round_end
                    self._dim_line("🧠 思考中...")

                elif kind == "tool_call_start":
                    name = data.get("tool_name", "?")
                    args = data.get("tool_args_preview", "")
                    tail = f"({args})" if args else "(...)"
                    self._dim_line(f"⠿ {name}{tail}")

                elif kind == "tool_call_end":
                    name = data.get("tool_name", "?")
                    latency = data.get("latency_ms", 0)
                    status = data.get("status", "ok")
                    icon = "✓" if status == "ok" else ("⏱" if status == "timeout" else "✗")
                    self._dim_line(f"⠿ {icon} {name} · {self._fmt_latency(latency)}")

                elif kind == "round_end":
                    round_n = data.get("round", "?")
                    tc = data.get("tool_count", 0)
                    latency = data.get("latency_ms", 0)
                    self._dim_line(f"↳ 第 {round_n} 轮 · {tc} 工具 · {self._fmt_latency(latency)}")

                elif kind == "tasklist_update":
                    items = data.get("items", [])
                    if items:
                        _ICONS = {"pending": "○", "in_progress": "◐", "completed": "●"}
                        parts = []
                        for it in items:
                            ic = _ICONS.get(it.get("status"), "○")
                            label = it.get("activeForm") or it.get("content", "")
                            parts.append(f"{ic} {label}")
                        self._dim_line("📋 " + "  ".join(parts))

                elif kind == "consolidation_start":
                    triggered_by = data.get("triggered_by", "")
                    msg_count = data.get("message_count", 0)
                    self._dim_line(f"🗜 记忆压缩中... ({triggered_by}, {msg_count} 条)")

                elif kind == "consolidation_end":
                    ok = data.get("success", True)
                    self._dim_line(f"{'✓' if ok else '✗'} 记忆压缩{'完成' if ok else '失败'}")

                elif kind == "run_end":
                    total = data.get("total_rounds", "?")
                    tools = data.get("tools_used", []) or []
                    if tools:
                        self._dim_line(f"✓ 共 {total} 轮 · 工具 [{', '.join(tools)}]")
                    else:
                        self._dim_line(f"✓ 共 {total} 轮")

                # run_start / round_start 不单独打印，避免噪音

                elif kind == "response":
                    content = data.get("content", "")
                    if content.startswith("⛔ [已中断]"):
                        print(f"\n{DIM}⏹ 已中断，处理新消息...{RESET}")
                    else:
                        # 助手回复用绿框包住，前面留一行空白做分隔
                        print()
                        print(_box_assistant(content), end="")
                        print()
        except asyncio.CancelledError:
            return

    # ── Ctrl+C ──────────────────────────────────────

    def _on_sigint(self) -> None:
        self._sigint_count += 1
        if self._run_task is not None and not self._run_task.done():
            if self._sigint_count == 1:
                print(f"{DIM}⏹ 已取消（再按 Ctrl+C 退出）{RESET}")
                self._run_task.cancel()
            else:
                self._stop_requested = True
                try:
                    self._prompt_session.app.exit()
                except Exception:
                    pass
        else:
            if self._sigint_count >= 2:
                self._stop_requested = True
                try:
                    self._prompt_session.app.exit()
                except Exception:
                    pass

    # ── Cleanup ─────────────────────────────────────

    async def _cleanup(self) -> None:
        if self._run_task is not None and not self._run_task.done():
            self._run_task.cancel()
            try:
                await self._run_task
            except (asyncio.CancelledError, Exception):
                pass
        logger.remove()
        logger.add(sys.stderr, level="INFO")

    # ── 非 TTY 降级 ─────────────────────────────────

    async def _run_fallback(self) -> None:
        print(f"{DIM}检测到非 TTY 输入，降级回阻塞输入模式{RESET}\n")
        loop = asyncio.get_running_loop()
        while True:
            try:
                text = await loop.run_in_executor(None, lambda: input("❯ ").strip())
            except (EOFError, KeyboardInterrupt):
                print("\n👋 再见！")
                return

            if not text:
                continue
            if text.lower() in ("exit", "quit"):
                print("👋 再见！")
                return
            if text.lower() == "help":
                print(_HELP_TEXT)
                continue
            if text.lower() == "clear":
                print("\033[2J\033[H", end="")
                continue

            print(_box_user(text))

            try:
                response = await self.agent.chat(
                    text,
                    thread_id=self.thread_id,
                    on_event=self._sink.emit,
                    source={"type": "cli"},
                )
                print()
                print(_box_assistant(response), end="")
                print()
            except Exception as e:
                print(f"❌ 错误: {e}\n")
