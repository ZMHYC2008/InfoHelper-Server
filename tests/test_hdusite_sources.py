"""部门与栏目注册表的测试。

核心断言：**account = 部门**（和"一个公众号"同级），栏目只是抓取入口。
"""

from __future__ import annotations

import pytest

from app.hdusite.sources import (
    ALL_DEPARTMENTS,
    ALL_SOURCES,
    BY_DEPT,
    COLLEGE_DEPARTMENTS,
    COLLEGE_SOURCES,
    COLLEGES,
    DEPARTMENTS,
    PUBLIC_SOURCES,
    Department,
    SiteSource,
    departments_for_college,
    sources_for_college,
    sources_for_dept,
)


# ---------------------------------------------------------------- 结构

def test_departments_are_the_subscription_unit():
    """校级部门 3 个：教务处、学校办公室、后勤。

    这是产品决策：和「杭电学生」这种公众号同级。
    """
    keys = {d.key for d in DEPARTMENTS}
    assert keys == {"jwc", "hdu-news", "hq"}


def test_every_source_belongs_to_a_known_department():
    for s in ALL_SOURCES:
        assert s.dept in BY_DEPT, f"{s.list_url} 的部门 {s.dept} 不存在"


def test_every_department_has_at_least_one_source():
    for d in ALL_DEPARTMENTS:
        assert sources_for_dept(d.key), f"{d.key} 没有栏目"


def test_department_keys_unique():
    keys = [d.key for d in ALL_DEPARTMENTS]
    assert len(keys) == len(set(keys))


def test_source_urls_unique():
    urls = [s.list_url for s in ALL_SOURCES]
    assert len(urls) == len(set(urls))


def test_jwc_has_four_columns():
    """教务处有 4 个栏目 —— 同一通知会出现在多个栏目里，
    所以必须有跨栏目去重（靠 dedupe_key = a<id>）。
    """
    cols = sources_for_dept("jwc")
    assert len(cols) == 4
    urls = {s.list_url for s in cols}
    assert "https://jwc.hdu.edu.cn/13022/list.htm" in urls
    assert "https://jwc.hdu.edu.cn/ksgl/list.htm" in urls


# ---------------------------------------------------------------- 学院

def test_college_departments_have_college_field():
    for d in COLLEGE_DEPARTMENTS:
        assert d.college is not None
        assert d.is_college is True


def test_public_departments_are_not_colleges():
    for d in DEPARTMENTS:
        assert d.college is None
        assert d.is_college is False


def test_college_names_unique_and_sorted():
    assert COLLEGES == sorted(set(COLLEGES))
    assert len(COLLEGES) == 16


def test_exactly_one_department_per_college():
    """每个学院只挂一个部门（用户选一个学院）。"""
    counts: dict[str, int] = {}
    for d in COLLEGE_DEPARTMENTS:
        counts[d.college] = counts.get(d.college, 0) + 1
    assert all(n == 1 for n in counts.values()), counts


def test_no_office_network_domains():
    """不用"办公网"域名（mechanical / management 这类内部站）。"""
    banned = ("mechanical.", "management.", "accounting.", "foreignedu.",
              "marxnew.", "zhuoyue.")
    for s in ALL_SOURCES:
        for b in banned:
            assert b not in s.list_url, f"{s.list_url} 用了办公网域名 {b}"


def test_no_login_required_columns():
    """排除实测需要登录的栏目（grs/13488 有 70% 跳 SSO）。"""
    for s in ALL_SOURCES:
        assert "grs.hdu.edu.cn" not in s.list_url


def test_webvpn_only_colleges_are_excluded():
    """数学 / 物理 / 都柏林三院只在校内网可达，公网抓不到，已移出注册表。

    ## 实测依据（2026-11-24）

    ```text
    math.hdu.edu.cn/          → 302 → webvpn.hdu.edu.cn（4 KB 壳页，0 条目）
    phy.hdu.edu.cn/tzgg/      → 302 → webvpn.hdu.edu.cn（同上）
    ice.hdu.edu.cn/14956/     → 302 → webvpn.hdu.edu.cn（同上）
    ```

    三个学院**仍然存在**（学校机构设置页仍单列），只是独立站进了统一身份认证。
    留着它们只会每轮白跑 3 个请求、并在控制台显示永远是 0 篇的来源。

    如果以后拿到校内可访问的入口，把 Department 和 SiteSource 一起加回来，
    并删掉这条测试。
    """

    for key in ("math", "phy", "ice"):
        assert key not in BY_DEPT, f"{key} 还留在部门表里"
        assert sources_for_dept(key) == [], f"{key} 还留着栏目"


def test_every_college_department_is_reachable_shape():
    """移除后剩下的每个学院都必须有且只有一个栏目，且 URL 是独立站。

    防止将来"只删部门不删栏目"或"只删栏目不删部门"的半吊子改动 ——
    `run_once` 会给每个 Department 建 account，即使它没有栏目，
    那样又会长出只有账号没有内容的空来源。
    """

    for d in COLLEGE_DEPARTMENTS:
        cols = sources_for_dept(d.key)
        assert len(cols) == 1, f"{d.key} 应该有且只有一个栏目，实际 {len(cols)}"
        assert cols[0].dept == d.key


# ---------------------------------------------------------------- 订阅范围

def test_departments_for_college_none_returns_public():
    assert departments_for_college(None) == list(DEPARTMENTS)


def test_departments_for_college_empty_string_returns_public():
    assert departments_for_college("") == list(DEPARTMENTS)


def test_departments_for_college_adds_one():
    got = departments_for_college("计算机学院")
    assert len(got) == len(DEPARTMENTS) + 1
    assert any(d.key == "computer" for d in got)


def test_departments_for_college_unknown_name_returns_public():
    """拼错的学院名不崩，退回校级部门。"""
    assert departments_for_college("不存在的学院") == list(DEPARTMENTS)


def test_sources_for_college_covers_all_columns_of_selected_dept():
    """选了计算机学院 → 教务处的 4 个栏目也要抓。"""
    got = sources_for_college("计算机学院")
    depts = {s.dept for s in got}
    assert depts == {"jwc", "hdu-news", "hq", "computer"}


def test_sources_for_college_without_college():
    got = sources_for_college(None)
    assert {s.dept for s in got} == {"jwc", "hdu-news", "hq"}
    assert len(got) == len(PUBLIC_SOURCES)


# ---------------------------------------------------------------- 不变性

def test_department_is_immutable():
    d = Department("k", "n")
    with pytest.raises(Exception):
        d.key = "other"  # type: ignore[misc]


def test_source_is_immutable():
    s = SiteSource("k", "https://x/list.htm", 14)
    with pytest.raises(Exception):
        s.dept = "other"  # type: ignore[misc]


def test_every_source_has_https_and_list_url():
    for s in ALL_SOURCES:
        assert s.list_url.startswith("https://"), s.list_url
        assert s.list_url.endswith("/list.htm"), s.list_url
        assert s.page_size >= 1
