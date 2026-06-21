"""CLI 交互式 TUI（Claude-Code 风格）。

prompt_toolkit 做异步输入（后台线程读 stdin），rich 做实时进度渲染，
agent 运行时既可输入新消息抢占，也可 Ctrl+C 中断当前轮（不退出）。
"""
