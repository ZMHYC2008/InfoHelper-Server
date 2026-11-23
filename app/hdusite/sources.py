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

COLLEGE_DEPARTMENTS: list[Department] = [
    Department("me", "机械工程学院", "机械工程学院"),
    Department("ee", "电子信息学院", "电子信息学院"),
    Department("com", "通信工程学院", "通信工程学院"),
    Department("ac", "自动化学院", "自动化学院"),
    Department("computer", "计算机学院", "计算机学院"),
    Department("cybers", "网络空间安全学院", "网络空间安全学院"),
    Department("mat", "材料与环境工程学院", "材料与环境工程学院"),
    Department("math", "数学科学学院", "数学科学学院"),
    Department("phy", "物理学院", "物理学院"),
    Department("eco", "经济学院", "经济学院"),
    Department("mgmt", "管理学院", "管理学院"),
    Department("acc", "会计学院", "会计学院"),
    Department("forstu", "外国语学院", "外国语学院"),
    Department("smwf", "数字媒体与文法学院", "数字媒体与文法学院"),
    Department("marxism", "马克思主义学院", "马克思主义学院"),
    Department("honor", "卓越学院", "卓越学院"),
    Department("pe", "体育教学部", "体育教学部"),
    Department("itmo", "圣光机联合学院", "圣光机联合学院"),
    Department("ice", "都柏林国际学院", "都柏林国际学院"),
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
COLLEGE_SOURCES: list[SiteSource] = [
    SiteSource("me", "https://me.hdu.edu.cn/12685/list.htm", 14, "通知公告"),
    SiteSource("ee", "https://ee.hdu.edu.cn/13579/list.htm", 16, "通知公告"),
    SiteSource("com", "https://com.hdu.edu.cn/12370/list.htm", 14, "通知公告"),
    SiteSource("ac", "https://ac.hdu.edu.cn/12628/list.htm", 14, "通知公告"),
    SiteSource("computer", "https://computer.hdu.edu.cn/12269/list.htm", 14, "通知公告"),
    SiteSource("cybers", "https://cybers.hdu.edu.cn/12505/list.htm", 23, "通知公告"),
    SiteSource("mat", "https://mat.hdu.edu.cn/12404/list.htm", 23, "通知公告"),
    # 数学学院 3041 是单篇文章页，用 3042「学子风采」代替
    SiteSource("math", "https://math.hdu.edu.cn/3042/list.htm", 14, "学子风采"),
    # 物理学院用短路径
    SiteSource("phy", "https://phy.hdu.edu.cn/tzgg/list.htm", 14, "通知公告"),
    SiteSource("eco", "https://eco.hdu.edu.cn/12427/list.htm", 14, "通知公告"),
    SiteSource("mgmt", "https://mgmt.hdu.edu.cn/12261/list.htm", 23, "通知公告"),
    SiteSource("acc", "https://acc.hdu.edu.cn/12448/list.htm", 14, "通知公告"),
    SiteSource("forstu", "https://forstu.hdu.edu.cn/12757/list.htm", 14, "通知公告"),
    SiteSource("smwf", "https://smwf.hdu.edu.cn/14171/list.htm", 14, "通知公告"),
    SiteSource("marxism", "https://marxism.hdu.edu.cn/12541/list.htm", 23, "通知公告"),
    SiteSource("honor", "https://honor.hdu.edu.cn/12326/list.htm", 14, "通知公告"),
    SiteSource("pe", "https://pe.hdu.edu.cn/12309/list.htm", 23, "通知公告"),
    SiteSource("itmo", "https://itmo.hdu.edu.cn/12472/list.htm", 14, "通知公告"),
    # 都柏林的 xytz 只有 2 条，用 14956「学院动态」（10 条，更新到 11-21）
    SiteSource("ice", "https://ice.hdu.edu.cn/14956/list.htm", 10, "学院动态"),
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
