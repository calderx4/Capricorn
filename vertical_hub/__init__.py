"""
vertical_hub —— 垂直领域扩展根目录

每个子目录(<vertical-name>/)是一个独立 vertical,需要时通过
config.json 的 `"vertical": { "active": "<name>" }` 激活。

约定每个 vertical 必须包含 vertical.yaml(标识 + 描述),可选包含:
- tools/        BaseTool 子类(自动发现,active 时叠加到 builtin 之上)
- skills/<name>/SKILL.md  纯 prompt 知识(无代码)
- workflows/<name>/       BaseWorkflow 子类(可组合 tools)
- mcp.json     MCP 服务器配置(active 时合并到 config.mcp_servers)
- prompts/     bia.md / cron.md 领域覆盖(可覆盖 builtin)
"""
