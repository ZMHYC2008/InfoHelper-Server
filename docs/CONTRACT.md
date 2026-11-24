# 项目协作契约（InfoHelper 本地服务端）

> 由通用模板实例化。通用沟通偏好以 user-profile 为准，这里只记本项目特有的约定。

## 一、决策三档

| 档位 | 覆盖范围 | 做法 |
|---|---|---|
| 自动 | 命名、格式、局部实现、内部小重构、测试写法 | 做，里程碑汇报里提一句 |
| 询问 | 新增依赖/库、架构与模块划分、数据格式/接口、改动已有结构、删除/覆盖文件 | 停，带推荐答案问 |
| 停手汇报 | 环境/配置问题、同一问题连续失败 2~3 次、意外行为、资源缺失 | 立即停，汇报发生了什么 |

## 二、工作节奏

- 每完成一个可验收节点，简短汇报：做了什么 + 下一步选项。
- 动手前先复述理解；设计没磨清就先讨论，不闷头写。
- 上下文接近降智区时，建议“本阶段收尾 → 开新会话”，由用户拍板。
- 子智能体只用于大而独立的活；小活直接做。

## 三、技术底线

- Python 3.12，项目内使用 `.venv`，不污染全局环境。
- 依赖：FastAPI、uvicorn、httpx、cryptography、pytest。
- 数据库：SQLite，WAL 模式，单文件 `data/info.db`。
- 服务只绑定 `127.0.0.1`；数据库不对外暴露。
- 中文注释，重点解释“为什么”，不是复述代码。
- 密钥、token 只放本地 `config.toml`，不提交；仓库里只放 `config.example.toml`。
- 每个阶段有明确验收标准；完成时给“做了什么、怎么验证、缺什么”。

## 四、本项目已定事项

- 隧道：natapp Web。
- 发现层：Gitee 公开仓库 + AES-256-GCM 加密地址。
- 鉴权：共享 API key（演示项目定位）。
- 数据：单库逻辑分区；`account` / `article` / `feed` 三张表。
- 身份：`account_key` 单列主键；`article_key = "<account_key>:<dedupe_key>"`。
- 游标：单来源用 `feed.seq`（数字）；跨来源聚合用
  `(sort_key, article_key)` 复合游标（`sort_key = COALESCE(published_at, first_seen_at)`）。
- 事件：**新代码只产生 `new`**。抓到不再更新，没有 `removed`。
  库里残留 251 条 `updated`（v3 重构前的历史数据），客户端按
  `article_key` upsert 即可同时兼容两者。
- 正文：**服务端不存**（`body` 列已删）；客户端自己抓。
- 抓取节奏：每号 `next_sync_at` 到期调度，默认 360 分钟；
  微信 worker 每 60 秒做一次本地检查，不是轮询上游。
- 客户端：安卓 KMP（`E:\my_project\InfoHelper\AndroidAPP`），
  按 `id`（= `article_key`）upsert。

> 历史注记：项目早期确实是 `new`/`updated`/`removed` 三种事件、按自增
> `article_id` upsert、由 wechrss 负责抓取。这些都在 2026-11-23 的 v3 重构中
> 取消了，详见 [`decisions.md`](decisions.md) 的 ADR-006 / ADR-011 / ADR-014。

## 五、验收方式

- 每个阶段结束时，提供：
  1. 交付物清单；
  2. 一段可复现的验证步骤；
  3. 已知限制 / 未完成项。
- 用户检查后再进入下一阶段。
