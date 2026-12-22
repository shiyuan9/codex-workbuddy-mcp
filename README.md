# codex-workbuddy-mcp

在 Codex 里把任务交给本机 WorkBuddy，完成后在**当前对话**展示可折叠的问答卡片。Codex 提问在右，WorkBuddy 回复在左。无需另外打开网页、侧栏或浮窗。

![问答卡片示意图，使用字母头像](docs/conversation.svg)

**适用环境**　Windows 10/11、Python 3.12、已登录的 WorkBuddy 桌面版、可在 PowerShell 执行的 `codex.exe`。桌面兼容逻辑基于 WorkBuddy 5.13.2。项目由社区维护，未获 OpenAI 或腾讯官方支持。

## 安装

从 [Releases](https://github.com/shiyuan9/codex-workbuddy-mcp/releases) 下载 ZIP 并解压，或用 Git 获取源码。在项目根目录执行安装脚本。

```powershell
git clone https://github.com/shiyuan9/codex-workbuddy-mcp.git
Set-Location codex-workbuddy-mcp
py -3.12 install.py
codex mcp get workbuddy_bridge
```

使用 ZIP 时只需执行最后两行。脚本在项目下创建独立的 `.venv`，通过 Codex CLI 注册 stdio 服务，并复制 `skills/workbuddy-inline` 到 Codex 技能目录。它会保留同名配置并停止安装。**安装后保留项目目录**，重启 Codex，再新建对话。

## 第一次使用

1. 打开 WorkBuddy 并登录。对 Codex 说「检查 WorkBuddy 连接状态，不派发任务」。
2. 如果找不到 Sidecar，打开 WorkBuddy 的 **设置 → 模型**，等辅助任务模型加载后关闭设置并重新检查。5.13.2 可能按需启动后台服务，普通聊天不一定触发它。
3. 对 Codex 说「让 WorkBuddy 回答 5+6 等于多少，只回复数字，不调用工具」。这一步会使用 WorkBuddy 模型额度。

等待时，Codex 可以在聊天中报告进度。任务结束后，技能调用 `workbuddy_card`，由支持 visualize 的 Codex 客户端显示结果。长消息可以展开，卡片不实时刷新。若客户端缺少可视化能力或当前会话没有可写的可视化目录，技能会直接展示文本问答。外部 MCP 客户端可直接读取 `answer`。

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `workbuddy_status` | 不传参数时检查桌面连接，传入 `task_id` 时查询任务 |
| `workbuddy_start` | 发送 `prompt` 并返回 `task_id`。涉及文件时请传入绝对路径 `cwd` |
| `workbuddy_wait` | 以同一 ID 等待，单次最多 55 秒，未完成可再次等待 |
| `workbuddy_cancel` | 请求取消已连接的任务，无法撤回已执行的操作 |
| `workbuddy_list` | 查看当前 MCP 进程的任务 |
| `workbuddy_card` | 传入本次 ID 和宿主提供的 `visualization_dir`，生成卡片。仅回顾最近记录时省略 ID |

默认模型为 `deepseek-v4.1-flash`。账号不支持时通过 `model` 指定可用的模型 ID。可选 `identity` 为 `online-search`（检索）、`S1`（基础检查）、`S2`（依赖审查）、`S3`（可维护性）。审查复用需要相同的角色、工作目录、绝对路径 `review_target` 及 `resume_review=true`。未找到原会话时会报告错误。

### 卡片与头像

点击深蓝色标题栏可以收起或展开整段对话。收起后仍能看到模型、任务状态和耗时。长消息可以单独展开。

渲染时优先读取本机已安装应用的 PNG 图标，缺失时回退到字母头像。也可以为 MCP 进程设置 `WB_CODEX_ICON` 和 `WB_WORKBUDDY_ICON`，值为本机 PNG 绝对路径，单张最多 100,000 字节。仓库未分发厂商图标。

## 权限和本地数据

- 桥接器调用 WorkBuddy 桌面内部接口，依赖本机当前用户的登录状态和服务版本。仅在自己的可信设备上使用。桌面升级后可能需要适配。
- 使用 WorkBuddy 的 `default` 模式。后台没有人工确认界面，额外的 ACP 权限请求会被取消。已有权限仍可能允许工具读写文件或访问网络。角色和工作目录提示不构成沙箱。
- 提问、工作目录和相关内容会交给 WorkBuddy 及其模型。避免发送密钥或未获授权的数据。本项目本身不提供公网服务。
- 最近任务以明文写入 `%USERPROFILE%\.codex-workbuddy-mcp\jobs.sqlite`，新派发时清理较早的已结束记录，另存本地活动日志。可用 `WB_MONITOR_DIR` 覆盖目录。卡片写入当前线程的 Codex 可视化目录。
- WorkBuddy 没有保存正文时，会尝试在其 `projects` 下补存提问与最终回复；不会覆盖已存在的正文。任务索引可能写入 `workbuddy.db`，审查复用也会在个人配置目录登记。建议先备份 WorkBuddy 个人数据。多账号共用一个配置目录时请避免使用历史补录。任务已完成但补录失败时，先查看返回的 `history` 字段，不要重复派发。

## 升级与卸载

确认要移除的是本项目的注册项，再运行 `codex mcp remove workbuddy_bridge`。将 Codex 技能目录下的 `workbuddy-inline` 移到技能目录**之外**做备份。默认技能目录为 `%USERPROFILE%\.codex\skills`，若设置了 `CODEX_HOME` 则使用该路径下的 `skills`。升级时更新源码后重新运行安装脚本。移除服务不会清除历史记录。

## 离线验证

完成依赖安装后，下列测试不要求 WorkBuddy 登录，也不调用真实模型。只想测试代码时，可用 `py -3.12 install.py --prepare-only` 准备环境，不注册服务。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

## 来源与许可

基于 [gosick233-cloud/Codex-WorkBuddy-Desktop-Bridge](https://github.com/gosick233-cloud/Codex-WorkBuddy-Desktop-Bridge/tree/c00a8e5eab809a97963277e71ec008abb3d372ae) 修改，保留上游 [MIT 许可](LICENSE)。本版本增加动态管道兼容、共享桌面服务下的独立会话、问答补录、内嵌卡片、配套技能与安装脚本。
