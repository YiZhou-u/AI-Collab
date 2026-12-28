# AI 实时协作

本地网页展示 Codex → Antigravity → Codex 的讨论、消息转交和运行状态。输入问题后点击「开始协作」。

## Windows 启动

安装 Python 3、Node.js、Codex CLI 和 Antigravity CLI，并分别登录。双击 `打开协作页面.cmd`，或在项目目录运行 `python live.py`，然后访问 <http://127.0.0.1:8765/>。

CLI 需能从终端调用。默认从 `%LOCALAPPDATA%\agy\bin\agy.exe` 启动 Antigravity，优先使用 npm 安装的 Codex。默认模型为本机测试通过的 `gpt-6-luna`。如果账户不支持该模型，可在 PowerShell 中设置后启动：

```powershell
$env:COLLAB_CODEX_MODEL = '你的可用模型名称'
python .\live.py
```

## 运行说明

- Codex 以只读模式运行。每次讨论创建独立 CLI 会话。
- Antigravity 通过流式事件显示回复，Codex 在消息完成时显示回复。
- 桌面聊天不会自动同步到页面。日志保存在内存中，服务重启后清空。
- 调用会使用各 CLI 账户的可用额度。

## 许可证

将项目加入已有仓库时，沿用该仓库根目录中的许可证文件，并确认其适用于本项目。
