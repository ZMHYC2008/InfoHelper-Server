# 学校官网渠道（channel=site）

> 状态：**已完成并实测**（2026-11-22）
> 代码：`app/hdusite/`、`app/feed.py`
> 测试：`tests/test_hdusite_*.py`、`tests/test_feed.py`（共 88 个）

---

## 1. 它解决什么

把杭电官网的通知聚合进 `/v1`，和微信公众号文章一起出现在客户端的同一条信息流里。

**不是替代微信**，是让用户"想知道具体情况时不必频繁去浏览器"。

---

## 2. 技术底色：全站一个 CMS

杭电官网（含 19 个学院站、37 个域名）**全部是博达 Webplus**，结构统一：

```text
列表页   /13022/list.htm  →  list2.htm  →  list3.htm …
文章页   /2026/1119/c13022a303037/page.htm
正文     <div class='wp_articlecontent'>
```

所以**一个适配器吃下所有站点**，新增站点只是往 `sources.py` 加一行。

### 三个必须知道的坑

| 坑 | 表现 | 处理 |
|---|---|---|
| `class='wp_articlecontent'` 用**单引号** | 只匹配双引号 → 100% 漏，表现为"所有正文为空" | 用 `find("wp_articlecontent")` 不匹配引号 |
| `list999.htm` 返回 **200 但空** | 靠状态码判末页会死循环 | 用"本页无条目"判断结束 |
| 正文被拆成 `<span>20</span><span>2</span><span>6</span>年` | 一律换空格 → `20 2 6 年` | 行内标签**直接删掉**，块级标签换分隔符 |

第三个是实测踩出来的：第一版摘要里全是 `20 2 6 年 下 半年 英语四六级`。

---

## 3. 抓哪些栏目

### 校级部门（3 个，用户默认订阅）

| 部门 key | 名称 | 栏目数 |
|---|---|---|
| `jwc` | 教务处 | 4（通知公告 / 考试管理 / 排课选课 / 学籍管理） |
| `hdu-news` | 学校办公室 | 1（通知公告） |
| `hq` | 后勤（文一公司） | 1（通知公告） |

> **account = 部门，不是栏目。** 早期版本是"一个栏目一个 account"，
> 11/22 改成部门级：同一篇通知常同时出现在部门的多个栏目里，
> 按部门入库后 `UNIQUE(account_id, dedupe_key)` 天然合并。

### 学院（19 个，用户选一个）

用户选一个学院后，只抓该学院的一个栏目（`COLLEGE_SOURCES`）。
学院名从 `COLLEGES` 取，客户端用 `GET /v1/sources` 拿列表。

### 明确排除的

| 排除对象 | 原因（实测） |
|---|---|
| `grs/13488` 培养管理 | **70% 文章跳统一身份认证**，用户会点到登录页 |
| `math/3041` 学工动态 | **是单篇文章页，不是列表**（`wp_column_article`） |
| `jwc/13021`、`jwc/sjjx` | 停更（2023-09 / 2024-05） |
| `cbs/2587`、`cbs/2600` | 停更（2018-05 / 2024-05） |
| `tsg/13808` | 空栏目 |
| `renshi/*` | 全是招聘公示，只对教职工有意义 |
| 各学院"办公网"域名 | 90 个栏目，含党建/工会/退休老师 |

---

## 4. 增量策略：只抓新的

```text
抓第 1 页
  ├─ 逐条算 dedupe_key（博达文章 id，如 c13022a303037）
  ├─ 已在库 → 跳过，连正文都不抓
  └─ 连续 5 条都在库 → 认定追平，立即停止
```

一次增量 = 1 次列表请求 + N 次正文请求（N = 新文章数）。
首次全量实测：**6 个栏目 / 12 页 / 143 篇 / 0 错误**。

**不补历史**：`jwc/13022` 有 81 页 ≈ 1134 条，但校园通知的价值在"还没过期"。

---

## 5. 摘要从哪来

官网列表页**只有标题 + 日期**（没有摘要）。微信渠道有 `mpInfo.content`。
为了两个渠道的列表页长得一样，**入库时抓一次正文**，截前 160 字。

实测 171 篇：159 篇有摘要（93%）、69 篇有封面（40%）。

**纯附件文章**（2%）正文只有文件名，摘要改用附件名拼一句：
`附件 2 个：xxx.pdf、yyy.xlsx`。

**封面**只认 `/_upload/article/` 下的图（正文图）。模板 logo、附件图标、
统计像素都被排除。40% 的覆盖率是内容决定的——大部分通知确实没配图。

---

## 6. 存储：不改 schema

```text
channel      = "site"
account_key  = "jwc"              ← 一个部门一个来源（不是栏目）
display_name = "教务处"
dedupe_key   = "a302913"          ← 博达文章 id 的 a 部分
```

`account` 表本来就有 `channel` 字段，`UNIQUE(channel, account_key)` 正好够用。
`dedupe_key` 只取 `a<数字>`：同一篇通知在部门内不同栏目（`c13022a302913` /
`c13475a302913`）会被合并成一行。

---

## 7. 接口

### `GET /v1/feed`（新增，跨来源聚合）

```bash
GET /v1/feed?channel=site&limit=20
GET /v1/feed?account=jwc,hq
GET /v1/feed?cursor=<上一页的 next_cursor>
```

响应：

```json
{
  "ok": true,
  "count": 20,
  "total": 135,
  "has_more": true,
  "next_cursor": "2026-11-19T00:00:00+08:00|90",
  "items": [
    {
      "article_id": 90,
      "channel": "site",
      "account_key": "jwc",
      "account_name": "教务处",
      "title": "...",
      "summary": "...",
      "cover_url": "...",
      "published_at": "2026-11-19T00:00:00+08:00",
      "cursor": "2026-11-19T00:00:00+08:00|90"
    }
  ]
}
```

**游标是 `(published_at, article_id)` 复合值**，不是单账号的 `feed.seq`
（那个跨账号无法比较）。非法游标**不报错**，当从头开始。

### `GET /v1/sources`（新增）

返回官网来源清单 + 可选学院，供客户端渲染"选择学院"。
`channel=site` 时返回 3 个校级部门（`defaults`，永远订阅）+ 19 个学院
（`colleges`），每个来源带 `articles` 数。

### `GET /v1/posts` / `/v1/posts/{id}`（新增）

主界面用的动态流：文章按发送人（`kind=部门`）组织，列表不带正文，
详情带 `body` 全文。分类/AI 在客户端做，服务端只给货源。

### 已有接口的变化

- `SUPPORTED_CHANNELS` 从 `{"wechat"}` 扩到 `{"wechat", "site"}`
- `/v1/articles`、`/v1/articles/latest` 不用改，传 `channel=site` 即可
- `article.body` 列由官网入库时写入（微信正文由客户端抓）

---

## 8. 跨栏目去重（重要）

实测发现：**同一篇通知会被编辑发在多个栏目**。

```text
关于参加2026年下半年四六级口语考试的通知
  /2026/1116/c13022a302913/page.htm   （通知公告）
  /2026/1116/c13475a302913/page.htm   （考试管理）
```

两个 URL 不同、栏目不同，但**文章 id `a302913` 相同**。共 18 对。

`/v1/feed` 按 `a<文章id>` 去重，保留时间最新的那个栏目版本。

**不用标题去重**：不同文章可能同标题（后勤发过两次"关于处理废旧物资的通知"），
按标题去重会误删。

---

## 9. 配置

```toml
[hdusite]
enabled = true
# 留空 = 只抓校级公共栏目
college = ""
interval_seconds = 1800
```

为什么叫 `[hdusite]` 不叫 `[site]`：`[site]` 已经被"个人静态网站"占了
（根路径返回 HTML），两个都叫 site 会混淆。

学院名拼错时**配置加载阶段就报错**，不会跑起来才发现一个都没抓。

---

## 10. 常用命令

```powershell
# 列出所有来源（含学院名，供配置用）
.\.venv\Scripts\python -m app.hdusite.cli --list-sources

# 抓一轮（校级公共栏目）
.\.venv\Scripts\python -m app.hdusite.cli --once

# 含某个学院
.\.venv\Scripts\python -m app.hdusite.cli --once --college 计算机学院

# 只抓前 2 个来源（调试）
.\.venv\Scripts\python -m app.hdusite.cli --once --limit 2

# 把所有来源注册成 account（不抓取）
.\.venv\Scripts\python -m app.hdusite.cli --register

# 持续轮询
.\.venv\Scripts\python -m app.hdusite.cli --loop --college 计算机学院
```

supervisor（`run.py`）会自动启动这个 worker，日志在 `logs/hdusite.log`。

---

## 11. 实测数据（2026-11-22）

| 项 | 值 |
|---|---|
| 子站总数 | 34（机构设置页列出） |
| 学院域名 | 37 个（19 个学院，每院 1~3 个） |
| 全部可达 | 是，HTTP 200 |
| 全部博达 | 是 |
| 正文容器命中 | 12/12 抽样 |
| 正文可读率 | **87%**（94 篇抽样） |
| 跳登录 | 7%（集中在 `grs/13488`） |
| 纯附件 | 2% |
| 正文空 | 3% |
| 反爬 | **无**（连续 20 次全 200；空 UA / curl UA 都正常） |
| 编码 | 全 UTF-8（header 不带 charset，靠 meta） |

入库结果（**按栏目时代**的快照）：**7 个来源 / 171 篇 / 摘要 93% / 封面 40% / 错误 0**。

> 11/22 深夜把 account 从"栏目"改成"部门"后，当前库里是
> **3 个部门 / 135 篇**（2026-11-23 核实）；栏目重叠已在入库层合并。

---

## 12. 明确不做

| 不做 | 原因 |
|---|---|
| **就业网** `job.hdu.edu.cn` | 是第三方厂商（新中新）的 SaaS，不是学校官网；列表数据是 zlib+base64 双层编码内嵌的，属于逆向 |
| **数字杭电** `i.hdu.edu.cn` | 锐捷 SourceID 的 SSO，密码 AES 加密 + 每次下发 flowkey，要逆全部逻辑；且**存用户密码不可接受** |
| 各学院"办公网"域名 | 内部站，与学生无关 |
| `job.hdu.edu.cn` 招聘信息 | 同上，第三方数据 |

数字杭电如果以后要做，正规路径是**向学校信息中心申请 OAuth client_id**，
让密码永远不离开学校的登录页。那是沟通问题，不是技术问题。
