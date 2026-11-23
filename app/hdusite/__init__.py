"""学校官网渠道（`channel="site"`）。

构成：

```text
boda.py      博达 Webplus 的通用解析（列表页 / 正文页 / 分页）
sources.py   可抓栏目注册表（6 个校级 + 19 个学院）
ingest.py    抓取 → 入库，只抓新增
cli.py       命令行入口（--once / --loop / --list-sources）
```
"""

from app.hdusite.ingest import (
    CHANNEL,
    SiteIngestStats,
    article_key,
    ensure_accounts,
    run_forever,
    run_once,
)
from app.hdusite.sources import (
    ALL_DEPARTMENTS,
    ALL_SOURCES,
    BY_DEPT,
    COLLEGE_DEPARTMENTS,
    COLLEGE_SOURCES,
    COLLEGES,
    DEPARTMENTS,
    Department,
    PUBLIC_SOURCES,
    SiteSource,
    departments_for_college,
    sources_for_college,
    sources_for_dept,
)

__all__ = [
    "CHANNEL",
    "SiteIngestStats",
    "article_key",
    "ensure_accounts",
    "run_forever",
    "run_once",
    "ALL_DEPARTMENTS",
    "ALL_SOURCES",
    "BY_DEPT",
    "COLLEGE_DEPARTMENTS",
    "COLLEGE_SOURCES",
    "COLLEGES",
    "DEPARTMENTS",
    "Department",
    "PUBLIC_SOURCES",
    "SiteSource",
    "departments_for_college",
    "sources_for_college",
    "sources_for_dept",
]
