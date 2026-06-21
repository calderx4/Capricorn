"""
Weekly Review Workflow — note-taking vertical 范例 workflow

每周回顾：扫描近 7 天的日记，产出一份结构化周报 Markdown。
演示 workflow 怎么组合"本 vertical 的 note_stats + note_search 工具"，
并把整理好的草稿交给上层 LLM 润色。

通过 LLM function calling 调用，工具名 `workflow_weekly_review`。
"""

from datetime import datetime, timedelta
from typing import Any, Dict

from loguru import logger

from core.base_workflow import BaseWorkflow


class WeeklyReviewWorkflow(BaseWorkflow):
    """每周回顾 workflow

    依赖（由 executor 在调用时通过 tools 注入）:
    - note_search（本 vertical）—— 拉 #daily 日记
    - note_stats（本 vertical）—— 给出本周字数/标签统计

    产出:
    - stage="planned" + 一份周报草稿骨架 + 统计数据，
      上层 LLM 据此生成最终 Markdown 并用 note_create 落盘到 notes/review/ 下。
    """

    @property
    def name(self) -> str:
        return "weekly_review"

    @property
    def description(self) -> str:
        return (
            "生成本周（近 7 天）日记回顾。自动汇总每日完成项、统计字数与高频标签，"
            "产出一份周报草稿骨架交给你润色。无必填参数；"
            "可选 end_date(YYYY-MM-DD，默认今天)。"
        )

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "end_date": {
                    "type": "string",
                    "description": "回顾区间的截止日（含），格式 YYYY-MM-DD，默认今天",
                }
            },
            "required": [],
        }

    async def execute(self, tools: Any = None, **kwargs) -> Dict[str, Any]:
        end_str = kwargs.get("end_date")
        try:
            end_date = datetime.strptime(end_str, "%Y-%m-%d") if end_str else datetime.now()
        except ValueError:
            return {"error": f"end_date 格式错误，应为 YYYY-MM-DD，收到: {end_date}"}

        start_date = end_date - timedelta(days=6)
        period = f"{start_date.strftime('%Y-%m-%d')} ~ {end_date.strftime('%Y-%m-%d')}"

        # ── Step 1: 拉 #daily 日记 ──
        if tools is None or not hasattr(tools, "get"):
            return {"error": "tools registry unavailable"}
        search_tool = tools.get("note_search")
        stats_tool = tools.get("note_stats")
        if search_tool is None or stats_tool is None:
            return {
                "error": "note_search / note_stats 未注册（确认 active vertical = note-taking？）"
            }

        daily_hits = await search_tool.execute(tag="daily")
        stats_json = await stats_tool.execute()

        # ── Step 2: 产出周报草稿骨架 ──
        # 注：实际逐日提取「完成项」留给上层 LLM（它读 daily_hits 后归纳），
        # 这里只给结构和上下文 —— 这是 workflow 的典型用法：
        # "做掉机械的收集，把需要理解的归纳交给 LLM"。
        skeleton = (
            f"# 周报 {period}\n\n"
            f"## 本周统计\n{stats_json}\n\n"
            f"## 每日完成项\n"
            f"<从下列日记中逐篇提取，按日分组，每条一行>\n"
            f"{daily_hits}\n\n"
            f"## 本周思考汇总\n<从日记的 💡 思考 段落归纳，去重>\n\n"
            f"## 下周计划\n<从各天的「明日计划」合并、去重、排优先级>\n"
        )

        logger.info(f"weekly_review: period={period}, daily_hits_lines={len(daily_hits.splitlines())}")

        return {
            "stage": "planned",
            "period": period,
            "stats": stats_json,
            "draft": skeleton,
            "next_action": (
                "请基于 draft 润色生成正式周报，"
                "并用 note_create(title='review-{period}', content=...) 落盘到 notes/review/。"
            ),
        }
