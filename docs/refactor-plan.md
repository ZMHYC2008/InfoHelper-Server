# 重构计划：自包含项目 + 浏览器控制台

> 状态：**已完成（2026-11-23）**。本文是当时的计划与拍板记录，保留作考古。
> 计划外的变化：微信抓取从"插件包裹 wechrss"改成了**彻底内化**到 `app/wechat/`。
> 现状见 [`PROJECT-STATE.md`](PROJECT-STATE.md)。
> 拍板方式：4 个选择题，全部采纳推荐项。

## 1. 已拍板决策

| # | 决策 | 选择 |
|---|---|---|
| 1 | 重构范围 | 只重组服务端 + 收拢外部依赖；**AndroidAPP 原地不动** |
| 2 | 浏览器界面定位 | **管理控制台**（不是 Web 阅读器，不做 AI 页面） |
| 3 | 控制台技术栈 | **FastAPI + 纯静态单页**（无 Node、无 CDN） |
| 4 | 版本控制 | **先 `git init` + 首次提交**，再动目录 |

## 2. 目标结构

```text
InfoHelper/                      ← 项目根（整体可拷贝）
├── local-server/                ← 服务端（保留目录名，避免破坏现有工作目录）
│   ├── app/
│   │   └── admin/               ← 新增：控制台后端（路由 + 任务）
│   ├── web/                     ← 新增：控制台前端（静态单页）
│   ├── tools/ tests/ docs/ client/
│   ├── data/ logs/ dist/        ← 运行时（git 忽略）
│   └── config.toml ...          ← 密钥（git 忽略）
├── website/                     ← 个人网站（从 personal-website 迁入）
├── external/
│   ├── wechrss/                 ← 第三方（源码 + 补丁；.venv/data 不入 git）
│   └── natapp/natapp.exe        ← 隧道客户端
├── AndroidAPP/                  ← 客户端（不动）
└── docs/                        ← 跨端文档（后续）
```

所有配置改**相对项目根**的路径，整个文件夹换盘也能跑。

> 为什么保留 `local-server` 而不改名 `server`：当前会话的工作目录就是它，
> 改名会让所有相对路径失效。命名收益远小于风险，暂时保留。

## 3. 非目标

- 不搬 AndroidAPP（独立 git、IDE 工程、AGENTS.md 绝对路径）。
- 不做浏览器阅读器、不做 Web 端 AI。
- 不重写 wechrss、不改它的补丁方式。
- 控制台**绝不**经 natapp 暴露。

## 4. 分阶段

| 阶段 | 内容 | 验收 |
|---|---|---|
| **0 冻结基线** | `git init` + 首次提交；备份 `data/` | 有回滚点 |
| **1 收拢外部依赖** | `website/`、`external/wechrss`、`external/natapp`；`config.toml` 改路径 | 222 测试绿；`run.py` 能启动 |
| **2 控制台后端** | `app/admin/`、8001 端口、后台任务表 | 所有接口 curl 通 |
| **3 控制台前端** | 静态单页，8 个页面 | 浏览器可操作 |
| **4 集成** | supervisor 拉起 admin；公网 `/admin` 404 | 端到端 |

## 5. 控制台设计

- **独立端口 8001，只绑 `127.0.0.1`**。不与 80（natapp 转发端口）共用，
  公网完全碰不到。不用 token 也无法从公网访问。
- 后端 `app/admin/`：
  - `server.py`：独立 FastAPI 应用；
  - `routes.py`：JSON 接口；
  - `tasks.py`：后台任务（触发一轮抓取，返回 task id，前端轮询）；
  - 复用 `app.db`、`app.security`、`app.hdusite`（`app.wechrss_client` 后来被内化删除）。
- 前端 `web/`：`index.html` + `app.js` + `style.css`，原生 `fetch`，离线可用。
- MVP 页面：

| 页面 | 功能 |
|---|---|
| 总览 | 服务/隧道/worker 状态、库统计、最近抓取、发布地址 |
| 文章 | 列表（渠道/来源/搜索）、详情（含 `body`） |
| 来源 | 公众号/部门、文章数、active |
| 抓取 | 手动跑微信入库 / 官网抓取（可选学院） |
| 公众号 | wechrss 状态、添加、删除、触发同步 |
| 请求 | 统计、封禁列表、封禁/解封 |
| 日志 | tail worker / supervisor 日志 |
| 系统 | 配置（脱敏）、健康检查、强制发布 |

## 6. 风险与回滚

- **venv 不能搬**：Windows venv 嵌绝对路径；移动后按 `requirements.txt` 重建。
- **wechrss 迁移**：连同 `.venv`/`data` 一起移动（约 143 MB），迁移后跑
  `python -c "import fastapi"` 和一次健康检查；失败就移回去。
- **data 备份**：阶段 0 已有压缩备份。
- 每个阶段一个 commit；出问题 `git reset --hard` 回上一节点。

## 7. 进度

- [x] 阶段 0：git + 备份（`backup/data-20261123.zip`；首次提交 `71d6e9f`）
- [x] 阶段 1：收拢外部依赖
  - `website/`、`external/wechrss`、`external/natapp` 全部移入 `local-server/`
  - `config.toml` / `config.example.toml` 路径同步
- [x] 微信内化（比原计划的"插件包裹"更彻底）
  - 删除 wechrss 进程 / `wechat_mp.db` / ingest / enrich / integration_api 调用
  - 新增 `app/wechat/`（client/auth/identity/limiter/models/errors）
  - 新增 `app/sync.py`（`--login` / `--once` / `--loop` / `--book`）
  - schema 迁移：`account_key` / `article_key` 业务键；删 `author/read_num/
    like_num/last_seen_at/updated_at/summary_checked_at/body`
  - 文章只发 `new`；API 统一 `id` + `source_key`
  - 旧长链批量归一化（169/169）
  - 测试：201 绿（删除了 33 条过时用例；`test_sync`/`test_wechat` 补充中）
- [x] 阶段 2：控制台后端
  - `app/admin/server.py`（8001，只绑回环），路由：status/accounts/posts/enrich/
    sync/login/requests/bans/logs/config
- [x] 阶段 3：控制台前端
  - `web/` 单页（原生 JS，无构建）：总览 / 文章 / 账号 / 抓取与登录 / 请求 / 日志 / 配置
- [x] 阶段 4：集成验收
  - supervisor 自动拉起控制台；`/healthz` + `8001/api/status` 端到端通过
  - 测试 239 passed

> `external/wechrss/` 暂时保留作对照；验证通过后删除。
> `website/` 和 `external/` 现在都在 `local-server` 里，git 会覆盖源码
> （`.venv`/`data`/`natapp.exe` 已忽略）。`AndroidAPP` 仍是独立仓库。
