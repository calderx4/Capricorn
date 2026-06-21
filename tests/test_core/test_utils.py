"""
Tests for core/utils.py
"""

import os
import re
from pathlib import Path

import pytest

from core.utils import (
    strip_thinking_tags,
    atomic_write,
    short_id,
    compute_excluded_tools,
    load_class_from_file,
    load_module_from_file,
    repair_dangling_tool_calls,
)


class TestStripThinkingTags:
    @pytest.mark.parametrize(
        "input_text, expected",
        [
            ("<thinking>inner</thinking>result", "result"),
            ("<thinking>a</thinking>x<thinking>b</thinking>y", "xy"),
            ("<thinking>\nline1\nline2\n</thinking>output", "output"),
            ("plain text", "plain text"),
            ("", ""),
            ("no tags here at all", "no tags here at all"),
            ("<thinking>only thinking</thinking>", ""),
            ("before<thinking>mid</thinking>after", "beforeafter"),
        ],
    )
    def test_strip(self, input_text, expected):
        assert strip_thinking_tags(input_text) == expected


class TestAtomicWrite:
    def test_writes_file_content(self, tmp_path):
        target = tmp_path / "test.txt"
        atomic_write(target, "hello world")
        assert target.read_text(encoding="utf-8") == "hello world"

    def test_creates_parent_dirs(self, tmp_path):
        target = tmp_path / "a" / "b" / "c" / "file.txt"
        atomic_write(target, "nested")
        assert target.read_text(encoding="utf-8") == "nested"

    def test_overwrites_existing(self, tmp_path):
        target = tmp_path / "test.txt"
        atomic_write(target, "first")
        atomic_write(target, "second")
        assert target.read_text(encoding="utf-8") == "second"

    def test_cleanup_on_error(self, tmp_path):
        target = tmp_path / "test.txt"
        target.write_text("original", encoding="utf-8")
        # Force write failure by making target a directory
        target.unlink()
        target.mkdir()
        with pytest.raises(OSError):
            atomic_write(target, "fail")
        # Temp files should be cleaned up — directory still exists (it's the target)
        tmp_files = list(target.parent.glob("*.tmp"))
        assert len(tmp_files) == 0

    def test_unicode_content(self, tmp_path):
        target = tmp_path / "unicode.txt"
        content = "你好世界 🌍 مرحبا"
        atomic_write(target, content)
        assert target.read_text(encoding="utf-8") == content


class TestShortId:
    def test_returns_8_chars(self):
        sid = short_id()
        assert len(sid) == 8

    def test_hex_chars_only(self):
        for _ in range(50):
            assert re.match(r"^[0-9a-f]{8}$", short_id())

    def test_unique(self):
        ids = {short_id() for _ in range(100)}
        assert len(ids) == 100


class TestComputeExcludedTools:
    @pytest.mark.parametrize(
        "all_tools, role_tools, must_exclude, expected",
        [
            # role_tools="all" → only must_exclude
            (["a", "b", "c"], "all", ("cron", "spawn"), ["cron", "spawn"]),
            # role_tools=None → only must_exclude
            (["a", "b", "c"], None, ("cron",), ["cron"]),
            # specific whitelist → complement + must_exclude
            (["a", "b", "c"], ["a", "b"], ("cron",), ["c", "cron"]),
            # must_exclude item already excluded — no duplicate
            (["a", "b", "c"], ["a"], ("b",), ["b", "c"]),
            # empty role_tools list → only must_exclude
            (["a", "b"], [], ("cron",), ["cron"]),
            # empty all_tools
            ([], "all", ("cron",), ["cron"]),
        ],
    )
    def test_compute(self, all_tools, role_tools, must_exclude, expected):
        result = compute_excluded_tools(all_tools, role_tools, must_exclude)
        assert sorted(result) == sorted(expected)


class TestLoadClassFromFile:
    def test_loads_class_successfully(self, tmp_path):
        py_file = tmp_path / "mymodule.py"
        py_file.write_text(
            "class MyClass:\n    value = 42\n",
            encoding="utf-8",
        )
        cls = load_class_from_file(str(py_file), "MyClass")
        assert cls.value == 42

    def test_attribute_error_on_missing_class(self, tmp_path):
        py_file = tmp_path / "mymodule.py"
        py_file.write_text("x = 1\n", encoding="utf-8")
        with pytest.raises(AttributeError):
            load_class_from_file(str(py_file), "NonExistent")

    def test_accepts_path_object(self, tmp_path):
        py_file = tmp_path / "mymodule.py"
        py_file.write_text("class Foo:\n    pass\n", encoding="utf-8")
        cls = load_class_from_file(py_file, "Foo")
        assert cls.__name__ == "Foo"


class TestLoadModuleFromFile:
    def test_loads_module(self, tmp_path):
        py_file = tmp_path / "helper.py"
        py_file.write_text(
            "def greet(name):\n    return f'hello {name}'\n",
            encoding="utf-8",
        )
        mod = load_module_from_file(str(py_file))
        assert mod.greet("world") == "hello world"

    def test_accepts_path_object(self, tmp_path):
        py_file = tmp_path / "helper.py"
        py_file.write_text("VALUE = 99\n", encoding="utf-8")
        mod = load_module_from_file(py_file)
        assert mod.VALUE == 99


class TestRepairDanglingToolCalls:
    """消息序列自愈：补悬空 tool_use、降级孤儿 tool_result。"""

    # ── BaseMessage（LangChain）形态 ──────────────────────

    def test_dangling_aime_message_gets_fallback_result(self):
        """悬空 tool_use：AIMessage 有 tool_call 但无对应 ToolMessage。"""
        from langchain_core.messages import (
            HumanMessage, AIMessage, ToolMessage,
        )
        messages = [
            HumanMessage(content="hi"),
            AIMessage(content="", tool_calls=[{"id": "c1", "name": "exec", "args": {}}]),
            # 没有 c1 的 ToolMessage
            HumanMessage(content="next"),
        ]
        repaired = repair_dangling_tool_calls(messages)
        # 多出一条 ToolMessage，且紧跟在 AIMessage 之后
        assert len(repaired) == 4
        assert isinstance(repaired[2], ToolMessage)
        assert repaired[2].tool_call_id == "c1"
        assert "Error" in repaired[2].content
        # 后续消息保留
        assert isinstance(repaired[3], HumanMessage)

    def test_complete_sequence_is_idempotent(self):
        """序列完整时不改动。"""
        from langchain_core.messages import (
            HumanMessage, AIMessage, ToolMessage,
        )
        messages = [
            HumanMessage(content="hi"),
            AIMessage(content="", tool_calls=[{"id": "c1", "name": "exec", "args": {}}]),
            ToolMessage(content="done", tool_call_id="c1"),
            AIMessage(content="ok"),
        ]
        repaired = repair_dangling_tool_calls(messages)
        assert len(repaired) == len(messages)

    def test_multiple_dangling_calls_one_ai_message(self):
        """同一条 AIMessage 发起多个悬空调用 → 每个都补一条。"""
        from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
        messages = [
            AIMessage(content="", tool_calls=[
                {"id": "a", "name": "read_file", "args": {}},
                {"id": "b", "name": "exec", "args": {}},
            ]),
        ]
        repaired = repair_dangling_tool_calls(messages)
        # 1 AI + 2 补的 ToolMessage
        assert len(repaired) == 3
        ids = {m.tool_call_id for m in repaired if isinstance(m, ToolMessage)}
        assert ids == {"a", "b"}

    def test_dangling_after_some_completed(self):
        """一条 AI 消息里部分 call 有结果、部分没有。"""
        from langchain_core.messages import HumanMessage, AIMessage, ToolMessage
        messages = [
            AIMessage(content="", tool_calls=[
                {"id": "ok", "name": "exec", "args": {}},
                {"id": "missing", "name": "read_file", "args": {}},
            ]),
            ToolMessage(content="done", tool_call_id="ok"),
        ]
        repaired = repair_dangling_tool_calls(messages)
        # 补 missing，不动 ok
        assert len(repaired) == 3
        repaired_ids = {m.tool_call_id for m in repaired if isinstance(m, ToolMessage)}
        assert repaired_ids == {"ok", "missing"}

    # ── dict（session）形态 ──────────────────────────────

    def test_dict_form_dangling_repair(self):
        """session dict 形态：补出来的也是 dict。"""
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": "exec", "args": {}}
            ]},
            {"role": "user", "content": "again"},
        ]
        repaired = repair_dangling_tool_calls(messages)
        assert len(repaired) == 4
        inserted = repaired[2]
        assert isinstance(inserted, dict)
        assert inserted["role"] == "tool"
        assert inserted["tool_call_id"] == "c1"
        assert "Error" in inserted["content"]

    def test_dict_form_complete_idempotent(self):
        messages = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": "exec", "args": {}}
            ]},
            {"role": "tool", "content": "ok", "tool_call_id": "c1"},
        ]
        assert len(repair_dangling_tool_calls(messages)) == len(messages)

    # ── 孤儿 tool_result 降级 ────────────────────────────

    def test_orphan_tool_result_demoted(self):
        """孤儿 ToolMessage（找不到发起它的 AI 消息）→ 降级为 HumanMessage。"""
        from langchain_core.messages import HumanMessage, ToolMessage
        messages = [
            ToolMessage(content="orphan", tool_call_id="nobody_called_me"),
            HumanMessage(content="hi"),
        ]
        repaired = repair_dangling_tool_calls(messages)
        # 不应该再有 ToolMessage
        assert not any(isinstance(m, ToolMessage) for m in repaired)
        assert any(
            isinstance(m, HumanMessage) and "orphan" in m.content
            for m in repaired
        )

    # ── 边界 ─────────────────────────────────────────────

    def test_empty_messages(self):
        assert repair_dangling_tool_calls([]) == []

    def test_no_tool_calls_at_all(self):
        from langchain_core.messages import HumanMessage, AIMessage
        messages = [HumanMessage(content="a"), AIMessage(content="reply")]
        assert len(repair_dangling_tool_calls(messages)) == 2
