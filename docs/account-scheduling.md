# 账号与抓取调度

> 2026-11-23。控制台里所有“周期 / 时段 / 下次抓取”的行为都以这份为准。

## 1. 账号是什么

一个来源 = 一行 `account`。微信公众号和官网部门/学院使用同一张表，
`channel` 区分 `wechat` / `site`。

| 字段 | 含义 |
|---|---|
| `account_key` | **唯一主键**（微信 `MP_WXS_<bid>`；官网 `jwc` / `computer` 等） |
| `channel` | `wechat` / `site`，只用于展示和路由，不是外键 |
| `display_name` | 展示名 |
| `kind` | 公众号 / 部门 / 学院（为空时按渠道兜底） |
| `avatar_url` | 本地缓存头像的相对 URL（`/avatars/...`），可能为 null |
| `sync_interval_minutes` | 抓取周期；**0 = 继承全局** |
| `quiet_hours` | 禁止抓取时段（`HH:MM-HH:MM`）；**空 = 继承全局** |
| `next_sync_at` | 下次尝试时间；**NULL = 暂停/不抓** |
| `last_synced_at` | 上次尝试时间 |
| `last_status` | 上次结果：`ok` / `risk_control` / `auth_expired` / `error` |
| `created_at` | 首次入库时间 |

## 2. 调度模型：到点必试一次

后台每 60 秒只做一次**本地**检查，不发任何上游请求：

```text
due = 所有 next_sync_at <= now 的账号
for 账号 in due:
    尝试抓取一次（可能成功，也可能被登录/风控/网络拦住）
    按结果计算下一次 next_sync_at
```

也就是说：**`next_sync_at` 到了就一定尝试一次**，它相当于一个
“外挂的定时器”；账号是否暂停只看 `next_sync_at` 是否为 NULL。

## 3. 抓取之后，下一次时间怎么算

| 结果 | 下一次 |
|---|---|
| 成功（ok） | now + 账号周期（0 则用全局默认） |
| 风控（risk_control） | now + `[wechrss].risk_pause_seconds`（默认 6 小时） |
| 登录失效（auth_expired） | now + 30 分钟 |
| 其他错误（error） | now + 15 分钟 |
| 暂停/人工 | `next_sync_at = NULL` |

算出来的时间如果落在**禁止时段**内，会顺延到时段结束（支持跨午夜，
例如 `23:00-07:00` 会把 02:00 顺延到 07:00）。

## 4. 全局默认与账号覆盖

配置文件：

```toml
[sync]
default_interval_minutes = 360
quiet_hours = ""            # 空 = 不限制

[hdusite]
all_colleges = true         # 官网默认抓全部 19 个学院
```

- 账号的 `sync_interval_minutes = 0` → 用 `[sync].default_interval_minutes`。
- 账号的 `quiet_hours` 为空 → 用 `[sync].quiet_hours`。
- 控制台「设置」页保存的是**运行时覆盖**（存 `app_meta`），优先级高于
  `config.toml`；点「恢复默认」会删掉覆盖，回到配置文件的值。

## 5. 风控门闩与恢复

- 上游返回 429 / `-2041` / `-2010` 时，除了写 `last_status`，还会写全局
  `app_meta.risk_pause_until`。
- **门闩非 0 就整段暂停**：后台、控制台同步、手动补全都不发出站请求。
  到达预计时间也**不会自动探测**，必须人工确认恢复。
- 恢复方式：
  - 控制台「总览」/「设置」点「解除风控暂停」；
  - 或命令行 `python -m app.sync --resume`。
- 风控是**账号级/会话级**的，不是单号问题；手机端微信读书正常不代表
  API 会话没被限。恢复后建议先单号小流量验证。

## 6. 官网（channel=site）为什么没有“下次抓取”

官网由独立的 `app.hdusite.cli --loop` worker 抓取，周期是
`[hdusite].interval_seconds`（默认 1800 秒），不参与微信的
`next_sync_at` 调度。

因此控制台里官网账号的「周期 / 时段 / 下次抓取」是只读的，并标注
“独立任务 · 固定周期”；给官网写非空 `next_sync_at` 会返回 400。

## 7. 控制台页面能做什么

| 页面 | 功能 |
|---|---|
| 总览 | 数据量、全局策略、登录状态、风控门闩、公网隧道 |
| 账号 | 添加公众号；查看头像/类型/周期/时段/下次抓取/上次状态；改周期、时段、下次抓取 |
| 文章 | 按渠道/账号/标题/补全状态筛选；单条或批量补全摘要/URL/封面 |
| 抓取与登录 | 扫码登录（开始/取消）；同步全部或单号，查看进度与结果 |
| 设置 | 全局周期、全局禁止时段、恢复默认、风控暂停/恢复 |
| 请求治理 | 请求统计、封禁/解封 |
| 日志 / 配置 | 日志尾部、只读配置 |

## 8. 常见问题

**为什么某个号一直不抓？**
看它的 `next_sync_at` 是否为 NULL（暂停），再看 `last_status` 是否
`risk_control` / `auth_expired`；如果是风控，先解除门闩并确认上游恢复。

**为什么改了周期没立刻抓？**
周期只影响“下次时间”的计算；当前 `next_sync_at` 不变。要立即抓，
在“抓取与登录”里手动同步一次，或在账号页直接改下次抓取时间。

**为什么官网改了周期没用？**
官网走 `[hdusite].interval_seconds`，不是账号周期；见第 6 节。

**为什么同步被 409 拒绝？**
风控门闩非 0。确认上游恢复后解除暂停。
