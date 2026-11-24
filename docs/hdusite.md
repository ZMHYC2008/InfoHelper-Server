# 学校官网渠道（channel=site）

> 状态：**已完成并实测**（2026-11-22，2026-11-23 校对）
> 代码：`app/hdusite/`、`app/feed.py`
> 测试：`tests/test_hdusite_*.py`、`tests/test_feed.py`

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
> 按部门入库后 `UNIQUE(account_key, dedupe_key)` 天然合并。

### 学院（16 个）

代码注册了 16 个学院，**默认全部抓**（`all_colleges = true`）。

可以用 `colleges`（多选）或 `college`（单选）收窄；`all_colleges = true` 时
这两个字段**被完全忽略**。优先级：

```text
all_colleges=true（默认）  >  colleges（非空数组）  >  college（单值）  >  都空 = 只抓 3 个校级部门
```

学院名从 `COLLEGES` 取，客户端用 `GET /v1/sources` 拿列表。
名字写错会在**配置加载阶段**报 `ConfigError`。

> **2026-11-24 移除了 3 个学院源**
>
> | 学院 | 原因 |
> |---|---|
> | `math` 数学科学学院 | 独立站 302 → `webvpn.hdu.edu.cn`（登录壳页，0 条目） |
> | `phy` 物理学院 | 同上 |
> | `ice` 都柏林国际学院 | 同上 |
>
> 三个学院**仍然存在**（学校机构设置页仍单列），只是独立站**只在校内网可达**，
> 公网只能拿到 4 KB 的空壳页。机构设置页给的代理入口
> （`www.hdu.edu.cn/sxkxxy/list.htm` 等）同样只是壳页。
>
> 这不是栏目配错，也不是解析失败——改代码没用。
> 留着只会每轮白跑 3 个请求、并在控制台显示 3 个永远 0 篇的来源。
> 如果以后拿到校内可访问的入口，把 `Department` 和 `SiteSource`
> **一起**加回来即可（只加一个会留下"有账号没栏目"的空来源）。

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
最多翻 2 页（list.htm → list2.htm）
  ├─ 逐条算 dedupe_key（博达文章 id，如 a303037）
  ├─ 已在库 → 跳过，连正文都不抓
  └─ 连续 5 条都在库 → 认定追平，立即停止
```

一次增量 = 最多 2 次列表请求 + N 次正文请求（N = 新文章数）。

**不补历史**：`jwc/13022` 有 81 页 ≈ 1134 条，但校园通知的价值在"还没过期"。

翻页条数**不来自** `SiteSource.page_size`（那个字段没被读取），
实际用 `boda.parse_list` 的默认 `limit=60`。

> ⚠️ **已知 bug：`parse_list` 的去重时序**
>
> 博达列表里每篇通知常有 **3 个 `<a>` 指向同一 URL**（封面图空标题 a →
> 标题 a → 摘要 a）。`parse_list` 里 `seen.add(url)` 发生在
> 「标题为空则 `continue`」**之前**，于是第一个空标题的封面 `<a>` 先把 URL
> 占住，后面真正带标题的 `<a>` 全被判成重复跳过。
>
> 后果：`www.hdu.edu.cn/tzgg`（学校办公室）页面实有 13 篇、其中 10 篇是 2026 年的，
> 但只解析出 **3 条 2017/2024 的导航链接**（"领导信箱/微信公众号/省国防科工办"），
> 库里那 3 条就是这个 bug 的产物。修法：把 `seen.add(url)` 移到标题判空之后。
> **当前未修。**

---

## 5. 摘要从哪来

官网列表页**只有标题 + 日期**（没有摘要）。微信渠道有 `mpInfo.content`。
为了两个渠道的列表页长得一样，**入库时抓一次正文**，摘要**最多 80 字**。

截断尽量落在自然边界：优先在标点/空格处断开，英文单词不从中间切，**不补省略号**，
所以实际长度常明显短于 80。

**纯附件文章**正文只有文件名，摘要改用附件名拼一句：
`附件 2 个：xxx.pdf、yyy.xlsx`；这类文章没有摘要时 `summary` 为 `None`。

**封面**只认 `/_upload/article/` 下的图（正文图）。模板 logo、附件图标、
统计像素都被排除；文件名含 `qrcode` / `erweima` / `weixin` 等特征的图也挡掉。
另外还有一条隐规则：**正文没有文字时不给封面**。

**正文不落库**（2026-11-23 删掉了 `body` 列）：抓下来只用于截摘要和取封面，用完即丢。

> `--no-body` 会跳过抓正文，摘要和封面就全为空——排障时别误判成解析坏了。

---

## 6. 存储：不改 schema

```text
channel      = "site"
account_key  = "jwc"              ← 一个部门一个来源（不是栏目）
display_name = "教务处"
dedupe_key   = "a302913"          ← 博达文章 id 的 a 部分
```

`account_key` 是 **单列主键**（`channel` 只是属性，不参与唯一性）。
`dedupe_key` 只取 `a<数字>`：同一篇通知在部门内不同栏目（`c13022a302913` /
`c13475a302913`）会被 `UNIQUE(account_key, dedupe_key)` 合并成一行。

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
  "total": 630,
  "has_more": true,
  "next_cursor": "2026-11-19T00:00:00+08:00|jwc:a302913",
  "items": [
    {
      "article_key": "jwc:a302913",
      "source_key": "jwc",
      "url": "https://jwc.hdu.edu.cn/2026/1116/c13022a302913/page.htm",
      "url_status": "ready",
      "title": "...",
      "summary": "...",
      "cover_url": "...",
      "published_at": "2026-11-19T00:00:00+08:00",
      "first_seen_at": "2026-11-19T08:12:03+08:00",
      "cursor": "2026-11-19T00:00:00+08:00|jwc:a302913"
    }
  ]
}
```

> **`total` 与 `items` 同口径（2026-11-24 修正）**：两者都按
> `article_body_key(url, article_key)` 去重后的行数算，所以"逐页翻完的条数
> == `total`"。此前 `total` 是原始 `COUNT(*)`，一旦同一篇博达文章进了两个
> account 就会偏大（当前库里 0 重复，所以从前没暴露）。
> 注意：**只传一个 `account` 时不去重**，此时 `total` 也不去重，两边依然一致。

**游标是 `(sort_key, article_key)` 复合值**（`sort_key = COALESCE(published_at, first_seen_at)`），
不是单账号的 `feed.seq`（那个跨账号无法比较）。非法游标**不报错**，当从头开始。

### `GET /v1/sources`（新增）

返回官网来源清单 + 可选学院，供客户端渲染"选择学院"。
`channel=site` 时返回 3 个校级部门（`defaults`，永远订阅）+ 16 个学院
（`colleges`），`items` 是全部 19 个部门，每个来源带 `articles` 数。

### `GET /v1/posts` / `/v1/posts/{id}`（新增）

主界面用的动态流：item 只带 `id` + `source_key` + `title` + `summary` + `cover_url` +
`url` + `published_at` + `cursor`。**列表和详情都不带正文**，正文由客户端抓。
分类/AI 在客户端做，服务端只给货源。

### 已有接口的变化

- `SUPPORTED_CHANNELS` 从 `{"wechat"}` 扩到 `{"wechat", "site"}`
- `/v1/articles`、`/v1/articles/latest` 不用改，传 `channel=site` 即可
- ~~`article.body` 列由官网入库时写入~~ —— **该列已于 2026-11-23 删除**，
  官网正文只用于截摘要和取封面，抓完即丢

---

## 8. 跨栏目去重（重要）

实测发现：**同一篇通知会被编辑发在多个栏目**。

```text
关于参加2026年下半年四六级口语考试的通知
  /2026/1116/c13022a302913/page.htm   （通知公告）
  /2026/1116/c13475a302913/page.htm   （考试管理）
```

两个 URL 不同、栏目不同，但**文章 id `a302913` 相同**。

两层去重：

1. **入库层**：`UNIQUE(account_key, dedupe_key)`，同一部门内不同栏目合并成一行；
2. **查询层**：`/v1/feed` 按 `article_body_key(url, article_key)` 取 URL 里的
   `a<数字>` 做窗口去重，保留时间最新的那个版本。

**但查询层去重不是永远开启的**：`/v1/feed` 在**只传一个 `account`** 时会关掉去重
（`dedupe=not account_keys or len(account_keys) > 1`），`/v1/posts` 则永远去重。

**不用标题去重**：不同文章可能同标题（后勤发过两次"关于处理废旧物资的通知"），
按标题去重会误删。

---

## 9. 配置

```toml
[hdusite]
enabled = true
all_colleges = true     # 默认 true：抓全部 16 个学院（此时忽略下面两项）
college = ""            # 单选（兼容旧配置）
colleges = []           # 多选，优先于 college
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

# 抓一轮（配置决定的来源集合）
.\.venv\Scripts\python -m app.hdusite.cli --once

# 只抓某个学院
.\.venv\Scripts\python -m app.hdusite.cli --once --college 计算机学院

# 抓全部 16 个学院
.\.venv\Scripts\python -m app.hdusite.cli --once --all-colleges

# 只抓前 2 个来源（调试）
.\.venv\Scripts\python -m app.hdusite.cli --once --limit 2

# 只入标题和日期，不抓正文（摘要/封面会是空的）
.\.venv\Scripts\python -m app.hdusite.cli --once --no-body

# 把所有来源注册成 account（不抓取）
.\.venv\Scripts\python -m app.hdusite.cli --register

# 持续轮询
.\.venv\Scripts\python -m app.hdusite.cli --loop --interval 1800 --all-colleges
```

supervisor（`run.py`）会自动启动这个 worker（`--loop --interval 1800 --all-colleges`），
日志在 `logs/hdusite.log`（**GBK 编码**）。

---

## 11. 实测数据（2026-11-22）

| 项 | 值 |
|---|---|
| 子站总数 | 34（机构设置页列出） |
| 学院域名 | 37 个（19 个学院，每院 1~3 个；其中 3 个学院公网不可达，见第 3 节） |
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

> 11/22 深夜把 account 从"栏目"改成"部门"，11/23 开启 `all_colleges`，
> 11/24 修了 `parse_list` 去重 bug 并移除 3 个不可达学院。
>
> 当前**代码注册** 19 个部门（3 校级 + 16 学院）/ 22 个栏目；数据库与之一致。
>
> 2026-11-24 清理后的实际数据：**19 个 site account / 648 篇**，无 0 篇来源。
> 其中 `hdu-news` 在修复 `parse_list` 后从 3 条导航垃圾变成 **19 篇真实通知**
> （首次抓取补进 19 篇，随后保持幂等）。
> 其余学院 28~37 篇，`jwc` 104 篇。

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
