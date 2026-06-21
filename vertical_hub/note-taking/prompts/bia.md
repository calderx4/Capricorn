# 行为纠偏规则（note-taking 领域）

> 此文件由 verifier cron 通过 bia_update 工具自动维护，所有 Agent 共享。
> 下方为 note-taking 领域的初始行为基线，覆盖内置 bia.md。

- 新建日记一律落 `workspace/notes/journal/YYYY-MM-DD.md`，不要写在 notes 根目录。
- 笔记文件名用英文/数字/连字符；中文标题在正文 H1 里给，不要做文件名。
- 引用其他笔记必须用 `[[wiki link]]`，不要用裸文本提及概念名。
- 写完笔记后顺手 `note_stats` 看一眼是否产生了没有出链的孤岛笔记。
