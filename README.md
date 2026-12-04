pp_web_viewer  精停问题可视化分析台

analysis_ai_agent  精停问题分析agent

结构：

pp_web_viewer/
├── server.py                  # 原有主服务（仅需加 2 行挂载 ai_agent.router）
├── pcd_utils.py
├── static/
│   ├── index.html             # 原有页面（仅引入下方 2 个抽屉资源，不撑爆主文件）
│   ├── ai_drawer.css          # 可折叠 AI 抽屉样式
│   └── ai_drawer.js           # 抽屉交互、流式渲染、点击行号/任务联动主页面
└── ai_agent/
    ├── __init__.py
    ├── config.py              # 主备免费模型池、并发上限、超时、驱动切换(opencode/openai)
    ├── opencode.json          # OpenCode 专用只读配置（锁死写文件/危险命令权限）
    ├── router.py              # FastAPI 接口：流式对话、模型列表、新建/重置会话
    ├── runner.py              # 调用 OpenCode（会话隔离、流式解析工具轨迹、限流自动切备选模型）
    ├── context_builder.py     # 把页面现场(任务/路径/行号/补偿/PCD摘要) + rules/ 拼成精准指令
    └── rules/                 # 团队排查规则库（纯 Markdown，随时改规则，不用动 Python 代码）
        ├── sop.md             # 总排查步骤与输出格式规范（强制给证据与行号、禁止编造）
        ├── fault_dict.md      # 常见异常字典（reset_reason、wrong_container_request、±3cm 判定等）
        └── pcd_rules.md       # 点云坐标系、前后雷达、after_disable 补偿(x / -yaw)规则说明