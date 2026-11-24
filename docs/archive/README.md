# 历史档案（已废弃）

这里的文档记录的是**项目历史上走过的弯路**，只作考古用。
**不要照着做**：它们描述的进程、接口、表结构和字段大部分已经不存在了。

现状请看上一级目录的 [`PROJECT-STATE.md`](../PROJECT-STATE.md)、
[`account-scheduling.md`](../account-scheduling.md)、[`decisions.md`](../decisions.md)。

| 文件 | 当年在讲什么 | 现在是什么情况 |
|---|---|---|
| `wechrss-analysis.md` | 把 wechrss 4.2.0 当外部服务接入的可行性调查 | wechrss 进程已删除，微信抓取内化到 `app/wechat/` |
| `wechrss-adapter-notes.md` | 调 wechrss 各函数/接口的详细说明与坑位 | 同上，`app/wechrss_bridge.py` 也已删除 |
| `wechrss-integration-patch-plan.md` | 给 wechrss 加 integration API 的补丁设计 | 补丁不再需要；`patches/wechrss-4.2.0/` 仅留档 |
| `wechrss-plugin-research.md` | 用插件方式包住 wechrss 的调研 | 最后选了"内化"而不是"插件" |
| `wechat-risk-analysis.md` | 微信读书风控的根因分析 | **结论仍然成立**（根因是调度太频繁）， 但文中对代码现状的描述已被 2026-11-23 的修改推翻 |

## 保留它们的理由

1. **`wechat-risk-analysis.md` 是 ADR-016（低频调度 + 风控停机门闩）的依据。**
   把上游风控的行为、第三方实测、以及"为什么不能自动重试"讲清楚了。
   以后要再调调度策略，先读这份。
2. 其余四份是"为什么最终没选 wechrss 这条路"的证据。如果哪天真要回去用上游，
   能省掉重新调研的时间。

## 不要再引用的东西

- `app/wechrss_bridge.py`、`app/wechrss_client.py`、`wechat_mp.db`、integration token
- `tools/wechrss_admin.py`
- `account.active` / `account.id` / `article.id` / `article.body`
- `feed` 的 `updated` / `removed` 事件
