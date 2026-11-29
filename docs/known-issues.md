# 已知问题与优化清单

> 生成：2026-11-23。来源：两轮独立代码审计（不同模型交叉复核）+ 实测验证。
> **2026-11-24 更新：前三项已修，见文末「已修复」。**
> **2026-11-28 更新：新增「静默停摆」一条并已加自检，见下。**
> **2026-11-29 更新：新增「already_registered 停掉整个 supervisor」，已加单实例锁。**
>
> **每条都标注了"是否已实测确认"**。标「潜在」的表示代码逻辑上不一致，
> 但当前数据不触发；标「已确认」的表示有实测证据。
> 本文只记录问题，**不包含修改**——改不改、先改哪个由人拍板。

---

## 2026-11-29：`already_registered` 把整个 supervisor 弄停了

**现象**：13:53 日志里出现

```text
[ERROR] natapp 致命错误：{'status': 'error', 'phase': 'tunnel',
  'reason': 'already_registered', 'fatal': 'false',
  'msg': '已有相同隧道正在运行 http://w2da85be.natappfree.cc ...'}
```

紧接着 `停止 server / sync / hdusite / erke / admin`，看起来像服务崩了。

**根因**：13:49 已经有一个 supervisor 在跑，13:53 又启动了一个。natapp 隧道
按 authtoken 唯一，第二个拿不到就报 `already_registered`。而 `fatal` 解析是对的
（`'false'` → False），是这个 reason **被列进了 `FATAL_REASONS`**，于是第二个实例
把自己整条链路停了。第一个实例全程正常（`w2da85be` 在线、已发布）。

**修法（两道防线）**：

1. `run.py` 启动时独占 `data/supervisor.lock`（Windows 字节锁，进程退出自动释放），
   第二个实例打印提示后直接退出——从源头上不再出现"两个 supervisor"；
2. `already_registered` 从 `FATAL_REASONS` 移除，单独按"隧道被占用"处理：
   **不停止服务**，继续按 1→60 秒退避重试，日志限流（第 1 次和之后每 10 次），
   并给出清理残留进程的命令。本机 127.0.0.1 与控制台不受影响。

**验证**：`tests/test_single_instance.py`（6 个用例）锁住「锁互斥/脏锁文件可恢复/
冲突不停服务/日志限流/fatal 仍然停」。线上：重启后再启第二个 `run.py`，
输出「已经有一个 supervisor 在运行」并退出，第一个的 natapp 不受影响。

---

## 2026-11-28：静默停摆（已加自检）

### 现象（实测）

2026-11-28 22:33 检查本机状态时发现：

| 渠道 | 情况 | 证据 |
|---|---|---|
| 官网 | 正常 | 22:00 最后一轮 `seen=110 new=0 errors=0` |
| 微信 | **停摆 5 天** | 最后一篇 11-23 19:00 入库；`risk_pause_until` 停在 11-24 19:12（已过期但非 0） |
| 二课 | **快照停在 4 天前** | 45 条活动 `last_seen_at` 全是 `11-24T20:16`；日志每 10 分钟一条 `302` + `status=auth` |

### 根因不是 bug，是「没有出口」

门闩的语义是「到期也不自动探测，等人工 `--resume`」（这是 11-24 有意设计的，
见已修复第 6 项）。问题在于：worker 每小时醒一次、看门闩、继续睡，
**日志里只有安静的心跳，没有任何一条会让人注意到**的标准。
二课 token 失效同理：状态一直在库里更新，但没人会主动去看那张表。

### 结论修正（23:45 复核）：`-2041` 不是「账号被风控」，是上游临时拒绝

前面一度判断「上游仍在风控」，**是错的**。复核证据：

| 时间 | 动作 | 结果 |
|---|---|---|
| 23:02 | 手动同步（范围=全部微信账号） | 第 1 个号 `risk_control -2041`，批量立刻停 |
| 23:38 | 单点探针：同一份凭证打 `/mp/chapters` | **成功**，`errcode=None`，5 条 |
| 23:39 | `refresh()` | 成功，但**返回同一个 accessToken**（`token_changed=False`） |
| 23:42 | `python -m app.sync --once`（8 个号） | **全部 `status=ok`，共 5 篇新文章** |

所以三件事可以确定：

1. **不是 token 过期**——续期拿回来的是同一个 token，而这个 token 能用；
2. **不是迁移的协议差异**——我们的 client 与 wechrss 的请求头、参数
   （`bookId/count/synckey=0`）、错误码分类逐项一致；
3. **`-2041` 是上游给的临时拒绝**，会自愈（第三方实测从数小时到数天都有）。
   原版 wechrss 里它表现为「需要处理连接」，点「立即续期」后恢复。

**真正的差距**是两边对这件事的处置方式，不是协议：

| | wechrss | 我们（修复前） |
|---|---|---|
| 遇到 -2041 | 状态提示 + 界面上有「立即续期」 | 写门闩 6 小时，**必须人工 resume** |
| 恢复手段 | 点一下按钮 | 没有刷新入口，只能 `--resume` 或等 |
| 结果 | 用户点一下就恢复 | 没人点 → 停摆 4 天 |

### 处理（本轮已做）

新增 `app/watchdog.py` + supervisor 每 5 分钟自检 + 控制台顶部红条，
把「门闩未解除 / account_issue / 二课 token 失效 / 超过 3 个周期没成功抓取」
变成一条 `ERROR` 日志和一条红条。判断依据、心跳键、阈值见
[`PROJECT-STATE.md`](PROJECT-STATE.md) §8.6。

同时补上 wechrss 有、我们之前没有的那个按钮：

- 控制台「抓取与登录」→「立即续期」→ `POST /api/credentials/refresh`；
- CLI：`python -m app.sync --refresh`；
- 两者共用 `app.sync.refresh_credentials()`，**只续期，不解除风控门闩**
  （两件事分开，避免「续期顺手把门闩清了」这种隐式副作用）；
- 清楚区分「拿到新 token」和「上游确认会话仍有效、token 未变化」。

### 顺带修掉：解除门闩后 worker 还在睡

实测流程：22:17 服务停了 → 23:00 重启 → 23:01 点「解除暂停」→ 状态确实清了，
但 sync worker **毫无动静**。原因是 `run_forever` 在门闩非 0 时执行
`time.sleep(3600)`——它 23:00:14 启动那一眼看到门闩还在，就睡满一小时，
人工解除它根本不知道。

改成门闩期间 `sleep(60)`：仍然不发出站请求（一行本地库读取/分钟），
但解除后最多一分钟就能接上。`tests/test_sync.py` 里有用例锁住
「被门闩挡住时也必须反复检查，不能一睡到底」。

### 仍未解决

- **门闩到期后仍要人工确认**（有意设计，避免自动探测延长限流）。
  现在至少有红条 + 「立即续期」两个入口，不再靠翻日志。
- **二课 token 的真实机制（2026-11-29 查清）**：不是「44 分钟固定寿命」，
  而是 RuoYi 的 **30 分钟不活动过期 + 每次请求滑动续期**。worker 20 分钟一轮，
  只要服务/电脑不中断就一直有效；11-24 那次是整机睡眠 64 分钟（20:20→21:24
  日志全空）导致过期，之后 216 次重试无一自愈——过期就是真的过期。
  仍需注意：**停机超过 30 分钟必须重贴 token**，这是上游机制，代码改不了。
- 自检只写日志 + 控制台，**没有站外通知**（邮件/IM）。要真正无人值守得再加一层。

---

## 已修复（2026-11-24）

### ✅ 1. `boda.parse_list` 去重时序 bug

**原问题**：`seen.add(url)` 在「空标题跳过」之前执行，博达列表里
每条通知 3 个 `<a>`（封面空标题 / 标题 / 摘要），封面锚点抢占 URL，
真正的标题全被当重复丢掉。`hdu-news` 页面 13 篇只解析出 3 条导航垃圾。

**修法**：把 `seen.add(url)` 移到确认标题非空之后（`app/hdusite/boda.py`）。

**附带修好**：`hdu-news` 模板把长标题截断成 `...`，完整标题只在 `title` 属性里。
新增 `_pick_title` 在可见文本和属性之间取更完整的那个——注意省略号本身算 3 个字符，
不能直接比长度，要先去掉省略号再比。

**验证**：`hdu-news` 3 → **13 条**（10 篇 2026 年真实通知，标题完整）；
其余 24 个来源条数与标题**逐条比对零差异**。新增 5 个测试。

### ✅ 2. 三个空学院源

**原问题**：`math` / `phy` / `ice` 库里 0 篇。

**实测根因**：三个学院的独立站整站被 302 到 `webvpn.hdu.edu.cn` 登录壳页
（HTTP 200，但只有 4 KB、纯文本只有学院名、0 个 `/page.htm`）。
机构设置页给的代理入口（`www.hdu.edu.cn/sxkxxy/list.htm` 等）同样只是壳页。

**重要纠正**：这三个学院**没有**被撤销或合并 —— 学校机构设置页
（`www.hdu.edu.cn/jgsz/list.htm`）现在仍单列「数学科学学院」「物理学院」
「都柏林电子信息工程国际学院」。**它们只是只在校内网可达**。
（审计阶段的"已并入理学院"结论是错的，理学院 `cos.hdu.edu.cn` 是另一个独立学院。）

**修法**：从 `COLLEGE_DEPARTMENTS` 和 `COLLEGE_SOURCES` **一起移除**这 3 个
（只删一个会留下"有账号没栏目"的空来源，因为 `run_once` 给每个 Department 建 account）。

**结果**：19 学院 → **16 学院**；来源 25 → 22 栏目。

**副作用已处理**：数据库里 `math`/`phy`/`ice` 三个空 account 已一并删除，
`/v1/sources` 和 `/v1/accounts` 现在只返回 19 个有效来源。

**放弃的替代方案**：曾考虑改用「理学院」`cos.hdu.edu.cn/12358` 替代。
实测能抓到 15 条，但**全是研究生招生**（调剂/复试/推免），
最新只到 2026-06-29，对学生日常通知价值低，所以没加。
将来需要的话加回来很容易（加一个 Department + 一个 SiteSource）。

### ✅ 3. `client/terminal.py` 字段名

**原问题**：读 `data["account"]["key"]` 和 `item["article_id"]`，
这两个 v3 都不存在 → 所有文章落在 key `"None"` 上、"新增/更新"判定失效。

**修法**：改读 `data["account_key"]` 和 `item["article_key"]`；
缺主键的条目跳过并提示（不再硬塞 `"None"`）；`更新` 标签改为 `已存在`
（v3 没有 `updated` 事件）。

**验证**：新增 `tests/test_client_terminal.py`（8 个用例，之前**零覆盖**）；
对真实服务端跑了两轮（latest → incremental），`account_key` 正确、无 `None` key、游标正常推进。

### ✅ 5. `/v1/feed` 的 `total` 与 `/v1/posts` 的 `stats` 口径

**原问题**：`items` 走 `ROW_NUMBER() OVER (PARTITION BY article_body_key(...))`
去重，而 `total` / `stats` 是原始 `COUNT(*)`。一旦同一篇博达文章进了两个
account（`/c<栏目>a<文章id>/page.htm` 里 `a<id>` 相同），`total` 就会
**大于实际能翻出来的条数**。

**修法**：抽出 `_candidate_sql()`，让分页和计数**共用同一份候选 SQL**；
新增 `count_feed_by_channel()`，`post_stats` 改用它。
`dedupe` 开关与 `select_feed` 的取法保持一致（单账号时不去重）。

**验证**：新增 `tests/test_feed_dedup_counts.py`（7 个用例），
用**真实的跨账号重复数据**（`a900001` 同时在 jwc 和 hq）把口径钉死。
变异测试确认：改回旧口径后有 6 个测试变红。

**线上验证**：逐页翻完 877 条，服务端报 `total=877`，完全一致。

### ✅ 6. `_write_articles` 无条件清零风控门闩

**原问题**：每次写库成功都执行 `set_setting("risk_pause_until", "0")`，
把"必须人工确认才恢复"的保证抹掉。触发路径是**并发**：

- 门闩建立**之前**就发出、还没回来的请求，回来时顺手抹掉；
- 控制台同步线程（`app/admin/server.py` 的 `_sync_worker`）和后台
  `run_forever` 是两个独立入口、各持独立限速器，可以同时跑。

**修法**（`app/sync.py`）：

- 成功时**只清 `account_issue`**，不动 `risk_pause_until`；
- 而且 `account_issue` 只在**没有活跃门闩**时才清——否则控制台会显示"正常"
  但实际停机，自相矛盾；
- 门闩只由 `--resume` / 控制台「解除暂停」清除。

**验证**：新增 6 个测试锁住这条约束。注意真实触发路径是并发，
从 `sync_account` 入口测不出来（入口处有门闩检查会直接 `paused`），
所以测试直接调 `_write_articles` 模拟时序。
变异测试确认：塞回旧代码后有 3 个测试变红。

### ✅ 7. worker 重启退避

**原问题**：微信同步 / 官网抓取 / 控制台三个 worker 是**固定** 5/10/5 秒重启。
崩溃原因若是持续性的（配置写坏、端口被占），会无限快速重启：
刷日志、反复抢 SQLite 写锁。

**修法**：新增 `RestartBackoff`（`app/supervisor.py`），
指数退避 1 → 2 → 4 → … → 上限（sync/admin 60 秒，hdusite 120 秒），
**稳定运行 60 秒后清零**——否则一次偶发崩溃会让之后每次重启都等很久。

对齐 `_run_natapp_forever` 的既有做法，只是多了"稳定即重置"。

**验证**：`tests/test_supervisor_backoff.py`（6 个用例），
覆盖递增、封顶、重置、未到重置时间不重置，以及"三个 worker 各自独立"。

**顺带修掉**：启动日志里写死的「全部 19 个学院」改成从
`COLLEGE_DEPARTMENTS` 读实际数量（学院数会变，写死必然漂移）。

### ✅ 8. 控制台：官网周期调不了 / 改了没效果 / 日期格式

**用户反馈（2026-11-24）**：

1. 账号页官网那几行改不了周期，写的是「独立任务 · 固定周期」；
2. 官网周期「调不了，刷新就没了」；
3. 日期显示成 `2026/11/24 00:00:00` 这种。

**根因（三个独立问题）**：

| 现象 | 真正的原因 |
|---|---|
| 改不了 | 前端把非微信行的 `interval`/`quiet` 输入框 `disabled` 了，也没有保存按钮 |
| 改了没效果 | **后端其实接受**并写进库，但 `app/hdusite/ingest.py` 的 worker **完全不读** `account` 的调度字段 → 死配置。用户看到"保存成功"，实际什么都没发生 |
| 日期难看 | `fmtDate` 用 `toLocaleString()`，跟随浏览器 locale；官网文章只有日期（时间恒 `00:00:00`），于是满屏 `2026/11/24 00:00:00` |

**修法**：

- 官网周期改成控制台「设置」页的**全局设置**（`app_meta.hdusite_interval_seconds`），
  worker 每轮重读。睡眠切成 30 秒一段，改短了会提前醒来 → **不用重启**。
  取值优先级：`--interval`（锁定）> 控制台 > `[hdusite].interval_seconds`。
- 官网账号行的 PATCH 明确返回 400 并指路「设置」页，不再静默写死配置。
- 账号页官网行显示「跟随全局：N 分钟」+「去设置改」链接。
- `fmtDate` 改成固定 `YYYY-MM-DD HH:MM`，时间正好 `00:00` 时只显示日期，
  不依赖 locale。

**顺带修掉一个更隐蔽的 bug**：微信账号「下次抓取」输入框留空时，前端会发
`next_sync_at: null`，后端把它解读成"清空排期"——于是**只想改周期也会让这个号
永不抓取**。现在留空 = 保持当前排期，要停必须勾「暂停」复选框。

**验证**：`tests/test_admin_scheduling.py`（9 个用例）锁住
设置读写、范围校验、恢复默认、微信仍可调、官网拒绝、留空不清空、显式暂停。
线上实测：改 60 秒后 worker 在 1 分钟内打出「官网抓取周期已更新为 60 秒」，
无需重启。

---

### ✅ 4. 数据库残留清理

已删除 `math`/`phy`/`ice` 三行 account，以及 `hdu-news` 的 3 条页脚导航
（`a267534` 领导信箱 / `a267536` 微信公众号 / `a34298` 省国防科工办）。
脚本执行前自动备份到 `backup/data-before-cleanup-20261124-0919.zip`。

清理后：**27 account / 877 article / 1128 feed**；
官网 19 个部门 / 648 篇，微信 8 个号 / 229 篇。
没有 0 篇文章的 site account，没有孤儿 feed，代码注册表与数据库完全一致。

> 补充：那 3 条导航链接是页脚真实存在的链接（不是 bug 产物），
> bug 只是让它们成了**唯一**结果。删掉后，`hdu-news` 现在是 19 篇正常通知。

---

## 一、会产生错误数据 / 漏抓（优先处理）

> 本节三项 **已于 2026-11-24 修复**，保留原文作为证据存档。
> 现状见文首「已修复」。

### 1. `boda.parse_list` 去重时序 bug —— ~~已确认 ❗~~ **已修复**

**位置**：`app/hdusite/boda.py:228-241`

```python
for m in ITEM_RE.finditer(html):
    url = urljoin(base_url, m.group(1))
    if url in seen:
        continue
    seen.add(url)          # ← 问题：在判空标题之前就占了坑
    title = text_of(m.group(2))
    if not title:
        ...
    if not title:
        continue           # ← 空标题的锚点已经把 URL 记进 seen 了
```

**现象**：博达列表里每篇通知常有 3 个 `<a>` 指向同一 URL（封面图空标题 a →
标题 a → 摘要 a）。第一个空标题的封面 `<a>` 先把 URL 塞进 `seen`，后面真正
带标题的 `<a>` 全被当成重复跳过。

**实测证据**（我亲手跑的）：

```
https://www.hdu.edu.cn/tzgg/list.htm   HTTP 200, 60944 bytes
  href 里 page.htm 链接总数 : 33
  去重后（按 URL）          : 13
  带 /YYYY/MMDD/ 的真文章    : 13   （其中 10 篇是 2026 年的）
  parse_list 实际返回        : 3    ← 只有 3 条！
  返回的是：领导信箱(2017) / 微信公众号(2024) / 省国防科工办(2017)
```

**影响**：`hdu-news`（学校办公室，**默认订阅的 3 个校级部门之一**）
库里那 3 条全是导航垃圾，从来没抓到过任何真实通知。

**修法**：把 `seen.add(url)` 移到「确认标题非空」之后。一行位置调整。

**风险**：几乎为零——只是不再把"空标题的重复锚点"当成权威去重依据。
需要回归的是 `tests/test_hdusite_boda.py` 里关于去重的用例。

---

### 2. 三个学院源永远抓不到 —— ~~已确认~~ **已修复**（移除）

> **本节结论有误，以下是纠正后的版本。**
>
> 原文说 "`math` / `phy` 已重组为「理学院」`cos.hdu.edu.cn`" —— **这是错的**。
> 实测学校机构设置页（`www.hdu.edu.cn/jgsz/list.htm`）现在仍单列
> 「数学科学学院」「物理学院」「都柏林电子信息工程国际学院」。
> 它们**没有被撤销或合并**，只是独立站只在校内网可达。
> 理学院（`cos`）是另一个独立存在的学院，不是它们的合并体。
>
> 已按「三个都摘掉」处理（不新增理学院 —— 它内容以研究生招生为主，
> 最新只到 2026-06-29，对学生日常价值低；将来需要再加回来很容易）。

**现象**：`math`(0) / `phy`(0) / `ice`(0) 三个学院，库里 0 篇。

**根因**：整站被学校迁到 WebVPN / 统一身份认证后面，公网只能拿到登录壳页：

```
GET https://ice.hdu.edu.cn/14956/list.htm        → 302
GET https://https-ice-hdu-edu-cn-443.webvpn...   → 302
GET https://webvpn.hdu.edu.cn?returnUrl=...      → 200（壳页，0 条 page.htm）
```

`math` / `phy` 已重组为「**理学院**」`cos.hdu.edu.cn`（可达，通知公告
`/12358` 有 15 条，但最新只到 2026-06-29，更新偏慢）。

**这不是抓取策略或解析的问题**，改代码没用。只能改配置：

| 学院 | 建议 |
|---|---|
| `math` | 摘掉，或换成理学院 `cos` |
| `phy` | 摘掉（2026-09 才新成立，无稳定通知流） |
| `ice` | 摘掉（对外的只有招生信息） |

**待拍板**：是「新增一个理学院来源 + 摘掉这三个」，还是「三个都摘掉」。

---

## 二、逻辑不一致（当前数据不触发，但会咬人）

### 3. `/v1/feed` 的 `total` 与 `items` 口径不一致 —— 潜在

**位置**：`app/feed.py:120-142`（`count_feed`）vs `app/feed.py:69-81`（`select_page` 的去重）

- `items` 走 `ROW_NUMBER() OVER (PARTITION BY article_body_key(url, article_key))` 去重；
- `total` 是**未去重**的 `COUNT(*)`。

`app/posts.py:52-63` 的 `post_stats` 同理（`/v1/posts` 永远去重，`stats` 从不）。

**实测**：当前库里 859 篇，按去重键算**也是 859**，所以现在两者相等。

**什么时候会咬人**：同一篇博达文章进了多个 `account`
（比如以后把「理学院」和某个学院都算上、或某篇通知被两个部门转发）。

**修法**：`count_feed` / `post_stats` 复用同一套去重 CTE，或把字段明确改名成
`raw_total` 并写进契约。

> ✅ **已修（2026-11-24 第二轮）**：见文首「已修复」第 5 项。

---

### 4. `_write_articles` 无条件清零风控门闩 —— 已确认 ❗

> ✅ **已修（2026-11-24 第二轮）**：见文首「已修复」第 6 项。

**位置**：`app/sync.py:233-234`

```python
set_setting(conn, "account_issue", "")
set_setting(conn, "risk_pause_until", "0")   # ← 每次成功写库都执行
```

**问题**：文档（和设计意图）说"风控后必须人工确认才恢复"。但只要有**任何一次**
抓取成功写库，门闩就被抹成 0。触发路径：

- 门闩生效前就在飞的请求，写库时门闩已经建立了；
- **控制台的同步线程**（`app/admin/server.py` 的 `_sync_worker`）和
  `run_forever` 是两个独立入口、各持独立限速器，可以同时跑。

**影响**：风控保护被削弱，可能出现"刚被风控就又继续打上游"。

**修法方向**：成功时只清 `account_issue`，**不清** `risk_pause_until`；
门闩只由 `--resume` / 控制台「解除暂停」清除。

---

### 5. `upsert_account` 冲突时会改 `channel` —— 潜在

**位置**：`app/db.py:410-425`

`account_key` 是主键，冲突时 `ON CONFLICT DO UPDATE` 会更新 `channel`。
如果同一个 key 被 `wechat` 和 `site` 复用（理论上 `MP_WXS_*` 和 `jwc`
不会撞），后一次抓取会把归属改掉，`article` 的 join 结果随之变化。

**当前风险**：极低（key 空间不重叠）。**如果以后官网也支持自定义 key，要当心。**

---

### 6. 配置类型校验吃掉 `bool` —— 潜在

**位置**：`app/config.py:198-205` 的 `_require`

Python 里 `bool` 是 `int` 的子类，所以 TOML 里写 `port = true` 会被当成 `1`
通过校验，`port` 就变成 1。

**影响**：低（没人会这么写），但报错信息会很莫名其妙。

**修法**：`_require` 里加一条 `isinstance(value, bool) and expected is int` 的排除。

---

### 7. 非数字配置抛 `ValueError` 而非 `ConfigError` —— 已确认

**位置**：`app/config.py:336-351`

`float(raw.get(...))` / `int(raw.get(...))` 直接调用，配了非数字值（比如
`request_interval_seconds = "两秒"`）会抛裸 `ValueError`，启动时看到的是
Python 栈追踪而不是"[wechrss].xxx 类型不对"。

**影响**：低——只是报错不友好。

---

## 三、健壮性 / 运维

### 8. supervisor 重启退避 —— ~~已确认~~ **已修复**

> ✅ 2026-11-24 已改：三个 worker 都换成 `RestartBackoff` 指数退避
> （1→2→4→…→60 秒，hdusite 上限 120 秒），稳定运行 60 秒后清零。
> 见文首「已修复」第 7 项。下面是修复前的记录。

| 子进程 | 修复前的重启间隔 |
|---|---|
| sync | 固定 5 秒 |
| hdusite | 固定 10 秒 |
| admin | 固定 5 秒 |
| natapp | 指数退避 1→60 秒（本来就是） |
| server | **退出即整体停机**（不重启，有意设计） |

**注意**：`app.server` 退出会让整个 supervisor 停机（HTTP 服务挂了就没有意义
继续跑），这是**有意设计，不是 bug**。

---

### 9. 控制台完全无鉴权、不受请求治理 —— 已确认（设计如此）

`app/admin/server.py` **没有挂** `SecurityMiddleware`：

- 不写 `request_log`、不限流、不封禁、无任何鉴权；
- 任何能访问 `127.0.0.1:8001` 的本机进程都能封 IP、改排期、触发同步、读配置。

**当前可接受**（单用户本机、只绑回环、不经过 natapp）。
**但如果以后要在别的机器上开控制台，必须先加 token。**

---

### 10. 头像端点两套实现不一致 —— 已确认

- `app/health.py:142-160`（对外 `/avatars`）：正则 → 拒绝 `.`/`..` →
  `resolve()` 后校验父目录。三层防护。
- `app/admin/server.py:349-358`（控制台 `/avatars`）：只有正则 + `is_file()`。

**问题**：控制台那条路径如果 `data/avatars/` 里有符号链接，`FileResponse`
会跟随链接读到目录外。

**当前风险**：低（控制台只回环，而且要先能在本机往 avatars 目录里写软链）。

**修法**：把 `health.py` 那套校验抽成公用函数，两边都调。

---

### 11. 每连接执行 `PRAGMA journal_mode=WAL` + 每请求新开连接写日志 —— 低

**位置**：`app/db.py:128-134`、`app/security.py:299-317`

- 每个请求都会新开一个 SQLite 连接写 `request_log` 并 commit；
- 每个连接都执行一次 `PRAGMA journal_mode=WAL`；
- 三个进程（sync / hdusite / server）共用一个库。

**影响**：低流量下无感（有 30 秒 busy timeout）。高并发时写锁排队，
请求延迟上升，极端情况 `database is locked`。

**这不是现在要修的东西**，但知道比不知道好。

---

## 四、代码卫生（不急）

### 12. `list_site_sources` 的 N+1 相关子查询 —— 低

`app/feed.py:145-156` 对 22 个部门各跑一次 `COUNT(*)` 子查询。22 行规模下无感，
可以改成 `LEFT JOIN ... GROUP BY`，收益有限。

### 13. `select_feed_events` 的索引利用不上 —— 低

`app/db.py:701-717`：`WHERE a.account_key = ? AND f.seq > ?`，
现有索引 `idx_feed_article_seq(article_key, seq)` 需要先知道 `article_key` 才能用，
而这里是从 `account_key` 出发。数据量涨到十万级才会明显。

### 14. `unknown_college` 是死代码 —— 低

`app/api.py:231-244` 定义了 `_check_college`，但 `/v1/sources` 没有 `college` 参数，
**没有任何路由调用它**。学院名合法性只在配置加载阶段校验。

### 15. 过期脚本一堆 —— 已确认

见 README「工具脚本状态」表格。6 个脚本已经跑不通（`no such column: a.id` 等），
`client/terminal.py` 能连上但字段名对不上、本地记录全落到 key `"None"`。

**建议**：要么修 `client/terminal.py`（它是"示例客户端"，坏的示例会误导人），
要么明确标注为"历史脚本"。其余过程脚本留着即可。

---

## 五、审计确认**没问题**的点（避免重复怀疑）

1. `/v1/articles/latest` 的 `BEGIN` + 同连接读（`app/api.py:357-380`）
   确实提供 WAL 快照，不会读到撕裂的状态。
2. `app/feed.py` 的复合游标 `(sort_key, article_key) < (?, ?)` 参数顺序正确，
   SQLite 行值比较符合预期，没有漏页证据。
3. `latest_articles` 的 `rows[1:]`（`app/api.py:365-368`）**是对的**：
   外层是 `ORDER BY f.seq ASC`，`rows[0]` 恰好是候选里最旧的那条，丢掉它保留最新 N 条。
   （审计过程中一度怀疑这是 bug，实测确认无问题。）
4. 风控门闩的 epoch 单位一致（`app/sync.py:125-137`、`512-514`）。
5. 时间格式统一 `+08:00`、秒级精度，字符串排序安全（中国无夏令时）。
6. `_stop_children`（`app/supervisor.py:623-651`）按 5 秒 terminate 后 kill，
   正常情况能回收全部子进程。

---

## 六、测试盲区

| 区域 | 风险 | 说明 |
|---|---|---|
| `_shift_out_of_quiet` 跨午夜 | 中 | `tests/test_sync.py` 只覆盖空 `quiet_hours`；`22:00-06:00` 的边界没测 |
| `fetch_source` 的"连续 5 条即停" | 中 | 没覆盖"中途插入新文章"的情形 |
| supervisor 重启/发布竞态 | 中 | 几乎没有测试 |

这不是"要补大量测试"的理由，但上面三块确实是"改坏了不会有人发现"的区域。
