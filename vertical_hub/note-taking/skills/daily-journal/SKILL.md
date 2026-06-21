---
name: daily-journal
description: |
  日记/每日笔记写作规范。触发场景：
  - 用户说"写今天的日记"、"记录今天"、"daily note"
  - 需要按固定结构（日期标题 + 完成项 + 思考 + 明日计划）归档当天内容
  - 需要用 #daily 标签便于后续检索

  不适用：项目笔记、会议纪要（用通用 note_create 即可）。
available: true
---

# Daily Journal 写作规范

## 文件命名

`YYYY-MM-DD.md`（如 `2026-06-14.md`），放在 `workspace/notes/journal/` 下。

## 固定结构

```markdown
# 2026-06-14

## ✅ 完成
- <今天实际做完的事，动词开头，一条一行>

## 💡 思考
- <值得记录的想法、踩的坑、灵感>

## 📅 明日计划
- <明天要推进的事>
```

## 必备标签

正文末尾加一行：`#daily`

## 写作准则

- **完成项**只写真正做完的，不写"打算做"。做了一半写"完成 X 的前半部分"。
- **思考**不超过 5 条，每条不超过两行。流水账放完成项，不放思考。
- **明日计划**要可执行（"写完 X 模块的测试"），不要"研究 X"这种含糊项。
- 用 `note_create` 工具落盘，title 用日期（如 `2026-06-14`），content 用上面的结构。
- 跨日回顾时，先用 `note_search tag=daily` 拉出近期日记再总结。

## 衔接其他工具

- 想知道最近写了多少 → `note_stats` 看 files 数和 #daily 出现次数。
- 想找某天的记录 → `note_search keyword=关键词` 或直接 read_file `notes/journal/YYYY-MM-DD.md`。
