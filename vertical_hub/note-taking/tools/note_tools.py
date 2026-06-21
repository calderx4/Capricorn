"""
Note-taking 工具集 — 垂直领域范例工具

本目录下的工具只在 active vertical = "note-taking" 时被加载。
和 capabilities/tools/builtin/extensions/ 下的同名工具冲突时直接报错（工具名全局唯一）。

演示要点：
- 继承 BaseTool，实现 name / description / parameters / execute 四个抽象成员
- from_config 自动接收 {workspace_root, sandbox, ...}，本范例受 sandbox 约束写到 workspace 下
- 参数用 JSON Schema 声明，LLM function calling 会按它传参
"""

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from loguru import logger

from core.base_tool import BaseTool
from core.sandbox import resolve_path  # 内置沙箱路径解析（防穿越）


# ── 常量 ─────────────────────────────────────────────────
NOTES_DIR_NAME = "notes"          # 笔记根目录（相对 workspace root）
TAG_RE = re.compile(r"#([A-Za-z\u4e00-\u9fa5][\w\u4e00-\u9fa5-]*)")  # #tag / #中文标签
FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)       # YAML front matter


class CreateNoteTool(BaseTool):
    """创建一篇 Markdown 笔记。

    演示一个最简单的写工具：参数校验靠 JSON Schema，业务逻辑放在 execute。
    输出文件落到 workspace/notes/<title>.md，受 sandbox 约束。
    """

    def __init__(self, workspace_root: str = "./workspace", sandbox: bool = True):
        self._workspace_root = Path(workspace_root)
        self._sandbox = sandbox

    @property
    def name(self) -> str:
        return "note_create"

    @property
    def description(self) -> str:
        return (
            "创建一篇 Markdown 笔记并写入 workspace/notes/。"
            "输入:title(文件名,不含扩展名)、content(Markdown 正文)、tags(可选,标签数组)。"
            "输出:笔记的相对路径。同名笔记会被覆盖。"
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "笔记文件名（不含 .md，不含路径分隔符）",
                },
                "content": {
                    "type": "string",
                    "description": "笔记正文（Markdown）",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选标签列表，会同时写入正文末尾的 #tag 行",
                },
            },
            "required": ["title", "content"],
        }

    async def execute(self, title: str, content: str, tags: List[str] = None) -> str:
        # 防注入：title 不能含路径分隔符
        if "/" in title or "\\" in title or title.startswith("."):
            return "Error: title 不能包含路径分隔符或以 . 开头"

        body = content.rstrip() + "\n"
        if tags:
            body += "\n" + " ".join(f"#{t}" for t in tags) + "\n"

        rel = f"{NOTES_DIR_NAME}/{title}.md"
        path = resolve_path(rel, self._workspace_root, sandbox=self._sandbox)

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        logger.info(f"note_create: wrote {path} ({len(body)} bytes)")
        return rel


class SearchNotesTool(BaseTool):
    """按关键词或标签搜索笔记。

    演示只读工具：扫描 workspace/notes/ 下所有 .md，返回匹配行。
    没有引入外部依赖（纯 stdlib），体现"领域工具可以很轻"。
    """

    def __init__(self, workspace_root: str = "./workspace", sandbox: bool = True):
        self._workspace_root = Path(workspace_root)
        self._sandbox = sandbox

    @property
    def name(self) -> str:
        return "note_search"

    @property
    def description(self) -> str:
        return (
            "在 workspace/notes/ 下搜索笔记。"
            "输入:keyword(关键词,全文匹配) 或 tag(# 标签,如 daily);两者都给则 AND。"
            "输出:每行 'filename: 匹配片段',最多 20 条。"
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "全文关键词（可选）"},
                "tag": {"type": "string", "description": "标签，不含 #（可选）"},
            },
            "required": [],
        }

    async def execute(self, keyword: str = "", tag: str = "") -> str:
        if not keyword and not tag:
            return "Error: 至少提供 keyword 或 tag 之一"

        notes_dir = (resolve_path(NOTES_DIR_NAME, self._workspace_root, sandbox=self._sandbox))
        if not notes_dir.exists():
            return f"No notes found ({notes_dir} 不存在)"

        wanted_tag = f"#{tag}" if tag and not tag.startswith("#") else tag
        hits: List[str] = []

        for md in sorted(notes_dir.rglob("*.md")):
            try:
                text = md.read_text(encoding="utf-8")
            except Exception:
                continue

            if wanted_tag and wanted_tag not in text:
                continue

            if keyword:
                # 取关键词首次出现的上下文行
                idx = text.find(keyword)
                if idx < 0:
                    continue
                line_start = text.rfind("\n", 0, idx) + 1
                line_end = text.find("\n", idx)
                snippet = text[line_start: line_end if line_end > 0 else len(text)].strip()
                hits.append(f"{md.relative_to(self._workspace_root)}: {snippet[:100]}")
            else:
                # 只按标签筛，列出文件名
                hits.append(f"{md.relative_to(self._workspace_root)}")

            if len(hits) >= 20:
                hits.append("... (truncated at 20 results)")
                break

        return "\n".join(hits) if hits else "No matches"


class NoteStatsTool(BaseTool):
    """统计笔记库概况。

    演示"输出结构化数据"的工具：返回 JSON 字符串，LLM 可直接读取再加工。
    """

    def __init__(self, workspace_root: str = "./workspace", sandbox: bool = True):
        self._workspace_root = Path(workspace_root)
        self._sandbox = sandbox

    @property
    def name(self) -> str:
        return "note_stats"

    @property
    def description(self) -> str:
        return (
            "统计 workspace/notes/ 下笔记库概况：文件数、总字数、所有标签及出现次数。"
            "无参数。输出 JSON 字符串。"
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self) -> str:
        import json

        notes_dir = resolve_path(NOTES_DIR_NAME, self._workspace_root, sandbox=self._sandbox)
        if not notes_dir.exists():
            return json.dumps({"files": 0, "words": 0, "tags": {}}, ensure_ascii=False)

        files = list(notes_dir.rglob("*.md"))
        total_words = 0
        tag_counts: Dict[str, int] = {}

        for md in files:
            try:
                text = md.read_text(encoding="utf-8")
            except Exception:
                continue
            total_words += len(text)
            for m in TAG_RE.finditer(text):
                tag_counts[m.group(1)] = tag_counts.get(m.group(1), 0) + 1

        # 按出现次数降序
        sorted_tags = dict(sorted(tag_counts.items(), key=lambda x: -x[1]))
        return json.dumps(
            {
                "files": len(files),
                "words": total_words,
                "tags": sorted_tags,
                "generated_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
        )
