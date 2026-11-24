"""学校官网（`channel="site"`）的部门与栏目注册表。

## 三层结构

```text
channel  = "site"           技术路线（和 "wechat" 同级）
account  = "jwc"            可订阅单位 = 部门（和"一个公众号"同级）
source   = 栏目列表页        抓取用的技术切分，不暴露给用户
```

## 为什么 account 是部门而不是栏目

实测：同一篇通知常被发在**同一个部门的多个栏目**里。

```text
关于参加2026年下半年四六级口语考试的通知
  /2026/1116/c13022a302913/page.htm   ← 通知公告（13022）
  /2026/1116/c13475a302913/page.htm   ← 考试管理（13475）
```

两个 URL 不同，但**文章 id `a302913` 相同**，而且都在教务处下面。

所以：

- account 用**部门**（`jwc`），一篇通知在库里**只有一行**
- `dedupe_key` 用 `a302913`（只取 a 部分），`UNIQUE(account_id, dedupe_key)` 天然去重
- 抓取时遍历该部门的所有栏目，重复的会被 upsert 到同一行

这样"栏目重叠"在入库时就消失了，而不是靠查询层去重。

## 实测依据（2026-11-22）

- 全站博达 Webplus，正文容器统一 `<div class='wp_articlecontent'>`（**单引号**）
- 12 个站点抽样，容器命中 12/12
- 94 篇正文：可读 87%，跳登录 7%（集中在 `grs/13488`），纯附件 2%，空 3%
- 无反爬：连续 20 次全 200；空 UA / curl UA / 浏览器 UA 结果一致
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Department:
    """一个可订阅的部门。等于 `account` 表里的一行。"""

    key: str      # account_key，如 "jwc"
    name: str     # 展示名，如 "教务处"
    # 属于哪个学院。None = 校级部门（教务处、后勤、学校办公室）
    #
    # 客户端"选学院"时，只看 college 非空的部门；
    # 校级部门永远默认订阅。
    college: str | None = None

    @property
    def is_college(self) -> bool:
        return self.college is not None


@dataclass(frozen=True)
class SiteSource:
    """一个栏目列表页。**不是**订阅单位，只是抓取入口。"""

    dept: str         # 属于哪个部门（Department.key）
    list_url: str     # 列表页首页（不带 listN）
    page_size: int    # 每页条数，用于估算翻页
    # 栏目名，只用于日志和排查，不进数据库
    column: str = ""


# ---------------------------------------------------------------- 校级部门

DEPARTMENTS: list[Department] = [
    Department("jwc", "教务处"),
    Department("hdu-news", "学校办公室"),
    Department("hq", "后勤（文一公司）"),
]

# ---------------------------------------------------------------- 学院

# 16 个学院的独立站点。
#
# ## 为什么少了 3 个（2026-11-24）
#
# `math`（数学科学学院）、`phy`（物理学院）、`ice`（都柏林国际学院）
# **只在校内网可访问**，公网请求会被 302 到 `webvpn.hdu.edu.cn` 的登录壳页。
# 详细证据见 `COLLEGE_SOURCES` 上方的注释。
#
# 这三个学院本身仍然存在（学校机构设置页仍单列它们），
# 拿不到内容纯粹是**网络可达性**问题，不是撤销或合并。
COLLEGE_DEPARTMENTS: list[Department] = [
    Department("me", "机械工程学院", "机械工程学院"),
    Department("ee", "电子信息学院", "电子信息学院"),
    Department("com", "通信工程学院", "通信工程学院"),
    Department("ac", "自动化学院", "自动化学院"),
    Department("computer", "计算机学院", "计算机学院"),
    Department("cybers", "网络空间安全学院", "网络空间安全学院"),
    Department("mat", "材料与环境工程学院", "材料与环境工程学院"),
    Department("eco", "经济学院", "经济学院"),
    Department("mgmt", "管理学院", "管理学院"),
    Department("acc", "会计学院", "会计学院"),
    Department("forstu", "外国语学院", "外国语学院"),
    Department("smwf", "数字媒体与文法学院", "数字媒体与文法学院"),
    Department("marxism", "马克思主义学院", "马克思主义学院"),
    Department("honor", "卓越学院", "卓越学院"),
    Department("pe", "体育教学部", "体育教学部"),
    Department("itmo", "圣光机联合学院", "圣光机联合学院"),
]


# ---------------------------------------------------------------- 栏目（抓取入口）

# 校级部门的栏目。**每个部门可以有多个栏目**，都入库到同一个 account。
PUBLIC_SOURCES: list[SiteSource] = [
    # 教务处 4 个栏目 —— 同一篇通知常同时出现在多个栏目里
    SiteSource("jwc", "https://jwc.hdu.edu.cn/13022/list.htm", 14, "通知公告"),
    SiteSource("jwc", "https://jwc.hdu.edu.cn/ksgl/list.htm", 14, "考试管理"),
    SiteSource("jwc", "https://jwc.hdu.edu.cn/pkxk/list.htm", 14, "排课选课"),
    SiteSource("jwc", "https://jwc.hdu.edu.cn/xjgl/list.htm", 14, "学籍管理"),
    # 学校办公室
    SiteSource("hdu-news", "https://www.hdu.edu.cn/tzgg/list.htm", 12, "通知公告"),
    # 后勤
    SiteSource("hq", "https://hq.hdu.edu.cn/12998/list.htm", 14, "通知公告"),
]

# 各学院的栏目（每院一个）。
#
# ## 2026-11-24 移除 3 个学院
#
# `math` / `phy` / `ice` 曾在这里，现**已移除**（同时从 COLLEGE_DEPARTMENTS 移除）。
# 实测依据：
#
#   math.hdu.edu.cn/            → 302 → webvpn.hdu.edu.cn（登录壳页，0 条目）
#   phy.hdu.edu.cn/tzgg/        → 302 → webvpn.hdu.edu.cn（同上）
#   ice.hdu.edu.cn/14956/       → 302 → webvpn.hdu.edu.cn（同上）
#
# 整站被学校放进了统一身份认证后面，公网只能拿到一个 4 KB 的空壳页
# （HTTP 200，纯文本只有学院名，没有任何 `/page.htm` 条目）。
#
# 注意：这三个学院**并没有被撤销或合并**——学校机构设置页
# （`www.hdu.edu.cn/jgsz/list.htm`）现在仍单列「数学科学学院」「物理学院」
# 「都柏林电子信息工程国际学院」，只是它们的独立站只在校园网内可访问。
# 机构设置页给的代理入口（`www.hdu.edu.cn/sxkxxy/list.htm` 等）同样只是壳页。
#
# 留着只会每轮白跑 3 个请求、并在控制台显示 3 个永远 0 篇的来源。
# 如果以后能拿到校内可访问的入口，把 Department 和 SiteSource 一起加回来即可。
COLLEGE_SOURCES: list[SiteSource] = [
    SiteSource("me", "https://me.hdu.edu.cn/12685/list.htm", 14, "通知公告"),
    SiteSource("ee", "https://ee.hdu.edu.cn/13579/list.htm", 16, "通知公告"),
    SiteSource("com", "https://com.hdu.edu.cn/12370/list.htm", 14, "通知公告"),
    SiteSource("ac", "https://ac.hdu.edu.cn/12628/list.htm", 14, "通知公告"),
    SiteSource("computer", "https://computer.hdu.edu.cn/12269/list.htm", 14, "通知公告"),
    SiteSource("cybers", "https://cybers.hdu.edu.cn/12505/list.htm", 23, "通知公告"),
    SiteSource("mat", "https://mat.hdu.edu.cn/12404/list.htm", 23, "通知公告"),
    SiteSource("eco", "https://eco.hdu.edu.cn/12427/list.htm", 14, "通知公告"),
    SiteSource("mgmt", "https://mgmt.hdu.edu.cn/12261/list.htm", 23, "通知公告"),
    SiteSource("acc", "https://acc.hdu.edu.cn/12448/list.htm", 14, "通知公告"),
    SiteSource("forstu", "https://forstu.hdu.edu.cn/12757/list.htm", 14, "通知公告"),
    SiteSource("smwf", "https://smwf.hdu.edu.cn/14171/list.htm", 14, "通知公告"),
    SiteSource("marxism", "https://marxism.hdu.edu.cn/12541/list.htm", 23, "通知公告"),
    SiteSource("honor", "https://honor.hdu.edu.cn/12326/list.htm", 14, "通知公告"),
    SiteSource("pe", "https://pe.hdu.edu.cn/12309/list.htm", 23, "通知公告"),
    SiteSource("itmo", "https://itmo.hdu.edu.cn/12472/list.htm", 14, "通知公告"),
]


ALL_DEPARTMENTS: list[Department] = DEPARTMENTS + COLLEGE_DEPARTMENTS

ALL_SOURCES: list[SiteSource] = PUBLIC_SOURCES + COLLEGE_SOURCES

BY_DEPT: dict[str, Department] = {d.key: d for d in ALL_DEPARTMENTS}

# 学院名列表（客户端"选一个学院"用）
COLLEGES: list[str] = sorted(
    d.college for d in COLLEGE_DEPARTMENTS if d.college
)


def sources_for_dept(dept_key: str) -> list[SiteSource]:
    """某个部门的全部栏目。"""
    return [s for s in ALL_SOURCES if s.dept == dept_key]


def departments_for_college(college: str | None) -> list[Department]:
    """用户订阅范围内要抓的部门（单学院，兼容旧接口）。"""

    return departments_for_colleges([college] if college else [])


def departments_for_colleges(
    colleges: list[str] | tuple[str, ...] | None,
) -> list[Department]:
    """用户订阅范围内要抓的部门。

    Args:
        colleges: 用户选的学院名列表。空 = 只订阅校级部门。
    """

    out = list(DEPARTMENTS)
    wanted = {name for name in (colleges or ()) if name}
    if wanted:
        out.extend(d for d in COLLEGE_DEPARTMENTS if d.college in wanted)
    return out


def sources_for_college(college: str | None) -> list[SiteSource]:
    """用户订阅范围内要抓的**栏目**（含所属部门）。

    这是 `departments_for_college` 的扁平化版本，
    抓取循环用它遍历。
    """
    depts = {d.key for d in departments_for_college(college)}
    return [s for s in ALL_SOURCES if s.dept in depts]
