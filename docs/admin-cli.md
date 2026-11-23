# 本机管理：请求统计、IP 封禁与浏览器控制台

以下命令在服务端项目根目录执行。工具直接读取本地配置和 SQLite，不经过 natapp；示例 IP 是文档保留地址。

## 请求统计与 IP 封禁

使用 [`tools/request_stats.py`](../tools/request_stats.py)：

```powershell
# 最近 24 小时：总请求、独立 IP、状态分布、Top IP 和路径
.\.venv\Scripts\python tools\request_stats.py stats --hours 24
.\.venv\Scripts\python tools\request_stats.py stats --hours 24 --json

# 查看封禁记录，手工封禁、解封
.\.venv\Scripts\python tools\request_stats.py bans
.\.venv\Scripts\python tools\request_stats.py ban 203.0.113.5 --seconds 3600 --reason 手工封禁
.\.venv\Scripts\python tools\request_stats.py unban 203.0.113.5

# 清理旧请求日志，默认保留 [security].log_retention_days 天
.\.venv\Scripts\python tools\request_stats.py prune
```

如需替换配置，在子命令前传 `--config <path>`。数据来自 `[paths].db_file`（默认 `data/info.db`）中的 `request_log` 和 `ip_ban`。手工封禁、解封最多约 5 秒生效；封禁跨重启保留，回环请求不封禁。自动封禁的默认规则是 10 分钟内 20 次 401 封 1 小时，可在 `[security]` 调整。

## 浏览器控制台

正常执行 `run.py` 时由 supervisor 启动；也可以单独启动 [`app.admin.server`](../app/admin/server.py)：

```powershell
.\.venv\Scripts\python -m app.admin.server
```

打开 <http://127.0.0.1:8001/>。管理入口只绑定回环，不经过 natapp，也不属于 `/v1`。

- **总览 / 账号**：查看数据量、公众号和登录状态，添加公众号。
- **抓取与扫码登录**：手动同步、重新扫码；`auth_expired` 表示登录失效，`risk_control` 表示微信侧限频或风控。
- **文章**：查看并手动补全单篇缺失字段；补全不发新的文章事件。
- **请求治理 / 日志 / 配置**：查看流量、管理 IP 封禁、浏览日志尾部和运行参数。日志默认在 `logs/`。

命令行扫码和同步见 [README 的微信登录与同步](../README.md#微信登录与同步仅本机)。
