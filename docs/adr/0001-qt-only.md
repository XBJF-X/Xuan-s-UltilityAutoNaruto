# ADR 0001：v0.18 Qt-only 收口

- 状态：已采纳（v0.18）
- 决策：停止跟踪 `frontend/`，桌面界面只保留 PySide6；后端继续 FastAPI + WS v1 信封。
- 理由：避免 Vue/pywebview 双栈维护；Qt 直接消费现有 HTTP/WS 协议；安装包不再携带 WebView2。
- 失效条件：需要 Web 端远程访问时，另立服务端 Web 前端，不复用桌面壳。
