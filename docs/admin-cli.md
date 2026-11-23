# 本机管理 CLI

> 位置：`E:\InfoHelper\local-server\tools\`
> 这些命令只在服务器本机运行，直接读 `config.toml` 和本地 SQLite，不经过 natapp。
> 终端和公网都没有这些能力。

## 1. wechrss 账号管理

文件：[`tools/wechrss_admin.py`](../tools/wechrss_admin.py)

在项目根目录运行：

```powershell
.\.venv\Scripts\python tools\wechrss_admin.py --help
```

### 常用命令

```powershell
# 整体状态：登录、风控、scheduler、DB 统计
.\.venv\Scripts\python tools\wechrss_admin.py status

# 列出所有公众号
.\.venv\Scripts\python tools\wechrss_admin.py list

# 查看一个公众号的详情 + 最近同步记录
.\.venv\Scripts\python tools\wechrss_admin.py show MP_WXS_3073501248

# 手动触发一次同步（会真的请求微信读书；风控/登录失效时会被拒绝）
.\.venv\Scripts\python tools\wechrss_admin.py sync MP_WXS_3073501248

# 改名 / 改同步间隔（分钟，60~10080）
.\.venv\Scripts\python tools\wechrss_admin.py update MP_WXS_3073501248 --name 新名字
.\.venv\Scripts\python tools\wechrss_admin.py update MP_WXS_3073501248 --interval 120

# 停用 / 启用
.\.venv\Scripts\python tools\wechrss_admin.py update MP_WXS_3073501248 --disable
.\.venv\Scripts\python tools\wechrss_admin.py update MP_WXS_3073501248 --enable

# 删除：必须 confirm 与 book_id 完全相同
.\.venv\Scripts\python tools\wechrss_admin.py delete MP_WXS_3073501248 --confirm MP_WXS_3073501248

# 连同 wechrss 里的文章一起删（本地镜像仍保留）
.\.venv\Scripts\python tools\wechrss_admin.py delete MP_WXS_3073501248 --confirm MP_WXS_3073501248 --delete-articles
```

说明：

- `status` 里的 `account_issue`：
  - 空字符串：正常；
  - `auth_expired`：微信读书登录过期，需要去 wechrss 设置页续期/重新扫码；
  - `risk_control`：微信侧风控，需要人工处理。
- `sync` 会复用 wechrss 的同步队列，不会启动第二个 scheduler。
- `delete` 只删 wechrss 里的订阅；下一次 ingest（≤30 秒）会把本地账号标记为
  `active=0`，`/v1` 对旧 key 返回 404，但历史文章/feed 仍保留。
  重新添加同一个 `book_id` 会自动恢复 `active=1`。
- 所有命令都支持 `--config <path>` 指定别的配置文件。

## 2. 请求统计与 IP 封禁

文件：[`tools/request_stats.py`](../tools/request_stats.py)

```powershell
# 最近 24 小时统计：总请求、独立 IP、状态分布、Top IP/路径
.\.venv\Scripts\python tools\request_stats.py stats --hours 24

# 机器可读
.\.venv\Scripts\python tools\request_stats.py stats --hours 24 --json

# 查看封禁记录（生效中/已过期）
.\.venv\Scripts\python tools\request_stats.py bans

# 手工封禁 / 解封（运行中的服务最多 5 秒后生效）
.\.venv\Scripts\python tools\request_stats.py ban 203.0.113.5 --seconds 3600 --reason 手工封禁
.\.venv\Scripts\python tools\request_stats.py unban 203.0.113.5

# 清理过期日志（默认用 config [security].log_retention_days）
.\.venv\Scripts\python tools\request_stats.py prune
```

说明：

- 数据来自 `data/info.db` 的 `request_log` / `ip_ban`；
- 回环地址（127.0.0.1）不会被封禁；
- 自动封禁规则：10 分钟内 20 次 401 → 封 1 小时（可在 `config.toml [security]` 改）；
- 封禁跨重启保留。

## 3. 相关配置

```toml
[wechrss]
host = "127.0.0.1"
port = 8080
integration_token = "..."

[security]
enabled = true
log_requests = true
requests_per_minute = 120
account_requests_per_minute = 10
unauthorized_limit = 20
unauthorized_window_seconds = 600
ban_seconds = 3600
log_retention_days = 30
```

## 4. 数据位置

- 本地库：`data/info.db`（`account` / `article` / `feed` / `request_log` / `ip_ban`）
- wechrss 库：`E:\my_project\InfoHelper\external\wechrss\data\wechat_mp.db`
- supervisor 日志：`logs/supervisor.log`
- 入库日志：`logs/ingest.log`
- 补全日志：`logs/enrich.log`
