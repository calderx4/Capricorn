"""Vertical system tests（v0.4.0）—— X+V 合并机制。

覆盖：prompt signal、SkillManager 多目录、CapabilityRegistry 多根扫描、VerticalConfig。
"""

import pytest

from core.prompt_utils import build_vertical_section
from capabilities.skills.manager import SkillManager
from capabilities.capability_registry import CapabilityRegistry
from config.settings import VerticalConfig


class TestBuildVerticalSection:
    """prompt signal —— 让 agent 知道当前在垂直领域。"""

    def test_with_info(self):
        s = build_vertical_section({"name": "note-taking", "description": "笔记助手 — Markdown 笔记"})
        assert "note-taking" in s
        assert "当前垂直领域" in s
        assert "笔记助手 — Markdown 笔记" in s

    def test_none_returns_empty(self):
        assert build_vertical_section(None) == ""

    def test_empty_name_returns_empty(self):
        assert build_vertical_section({}) == ""
        assert build_vertical_section({"name": "", "description": "x"}) == ""

    def test_missing_description_omitted(self):
        s = build_vertical_section({"name": "demo"})
        assert "demo" in s
        assert "领域定位" not in s


class TestSkillManagerMultiDir:
    """技能合并：内置 + active vertical 的 skills。"""

    def test_accepts_list_and_merges(self):
        sm = SkillManager(["capabilities/skills/skills", "vertical_hub/note-taking/skills"])
        skills = set(sm.list_skills())
        # 内置仍在
        assert "frontend-dev" in skills
        # vertical 新增（note-taking 独有）
        assert "daily-journal" in skills
        assert "knowledge-graph" in skills

    def test_accepts_string_backcompat(self):
        """单字符串仍工作（向后兼容）。"""
        sm = SkillManager("capabilities/skills/skills")
        assert "frontend-dev" in set(sm.list_skills())

    def test_none(self):
        sm = SkillManager(None)
        assert sm.list_skills() == []


class TestContentDirs:
    """CapabilityRegistry._content_dirs：内置根 + (可选) vertical 根。"""

    def test_builtin_only_when_no_vertical(self):
        reg = CapabilityRegistry()
        reg._vertical_dir = None
        assert len(reg._content_dirs("tools")) == 1
        assert len(reg._content_dirs("workflows")) == 1

    def test_adds_vertical_dir_when_exists(self, tmp_path):
        reg = CapabilityRegistry()
        (tmp_path / "tools").mkdir()
        (tmp_path / "tools" / "dummy.py").write_text("# placeholder")
        reg._vertical_dir = tmp_path
        dirs = reg._content_dirs("tools")
        assert len(dirs) == 2  # builtin + vertical

    def test_skips_missing_vertical_subdir(self, tmp_path):
        """vertical 存在但没有 tools/ 子目录 → 只返回 builtin，不报错。"""
        reg = CapabilityRegistry()
        reg._vertical_dir = tmp_path  # tmp_path 下没有 tools/
        assert len(reg._content_dirs("tools")) == 1


class TestVerticalConfig:
    def test_defaults_backward_compatible(self):
        v = VerticalConfig()
        assert v.hub_dir == "vertical_hub"
        assert v.active is None  # 默认纯通用 = v0.3.0 行为

    def test_active_can_be_set(self):
        v = VerticalConfig(active="note-taking")
        assert v.active == "note-taking"

    def test_explicit_none_allowed(self):
        """config.json 里 'active': null 必须能解析（回归：曾因 str 类型拒绝 None）。"""
        v = VerticalConfig(active=None)
        assert v.active is None

    def test_real_config_loads(self):
        """真实 config.json 能加载且含 vertical 字段。"""
        from config.settings import Config
        cfg = Config.load("config/config.json")
        # active 可由用户自由切换（null=纯通用；"<name>"=叠加该 vertical）
        assert cfg.vertical.hub_dir == "vertical_hub"
        assert cfg.vertical.active is None or isinstance(cfg.vertical.active, str)


class TestBuildPromptWithVertical:
    """build_prompt 应替换 {{vertical_section}} 占位符。"""

    def test_placeholder_replaced(self, tmp_path):
        from core.prompt_utils import build_prompt
        template = tmp_path / "sys.md"
        template.write_text("head\n\n{{vertical_section}}\n\ntail", encoding="utf-8")
        result = build_prompt(
            str(template),
            vertical_section=build_vertical_section({"name": "demo", "description": "d"}),
        )
        assert "{{vertical_section}}" not in result
        assert "demo" in result

    def test_empty_section_leaves_no_trace(self, tmp_path):
        from core.prompt_utils import build_prompt
        template = tmp_path / "sys.md"
        template.write_text("head\n\n{{vertical_section}}\n\ntail", encoding="utf-8")
        result = build_prompt(str(template), vertical_section="")
        assert "{{vertical_section}}" not in result
        assert "当前垂直领域" not in result
