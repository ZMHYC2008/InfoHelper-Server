"""二课（erke）渠道：抓取「报名中 / 进行中」的活动列表。

## 上游接口

```http
POST https://erke.hdu.edu.cn/prod-api/wechat/activityList?pageSize=100&pageNum=1
Authorization: Bearer <token>
{"activityStatuses":[8,9,10,11,12], "activityContentArray":[], "hostName":""}

→ {"code":200,"msg":"查询成功","total":37,"rows":[{...}]}
```

这个接口是给学校微信端 H5（`/weixin/`）用的，返回的就是完整活动实体：
标题、活动介绍全文（`txt`）、海报（`postId`）、时间、地点、名额、已报名数。

## 鉴权

`Authorization: Bearer <token>`。token 是学生在 erke 网页端登录后
`localStorage.token` 里的 JWT，payload 只有 `login_user_key`，**没有 `exp`**，
有效期由服务端 Redis 控制（实测 ≥ 44 分钟）。

所以：**不能自动续期，也不能存密码**。失效后需要人重新粘一个。
这也是为什么 `status` 里要把「令牌失效」单独区分出来 —— 它不是一个
可以靠重试解决的错误。

## 为什么每个请求都带一整套浏览器头

上一轮用 `python requests` 裸请求被 WAF 拦过（疑 TLS 指纹）。
现在 httpx + 完整浏览器头能稳定通过；如果哪天又被拦，
第一件事是来这里核对 header，而不是改业务逻辑。
"""

from __future__ import annotations

import httpx

from app.db import get_setting

BASE_URL = "https://erke.hdu.edu.cn"
LIST_PATH = "/prod-api/wechat/activityList"

# 控制台里存 token 的 app_meta 键。
TOKEN_SETTING_KEY = "erke_token"

# 要抓的状态：报名中 / 即将开始 / 签到中 / 待签退 / 签退中。
#
# ## 为什么含 9（即将开始）
#
# 9 表示「报名已截止、活动还没开始」。排除它的话，每个活动都会在
# 8→9 时从列表里消失、9→10 时又冒出来 —— 客户端按「响应里没有就删」
# 处理，用户看到的是「我刚报名的活动没了，半小时后又回来了」。
# 含 9 之后列表语义变成「未结束的活动」，单调推进，只会在真结束时消失。
#
# ## 为什么不含 5（完结通过）
#
# 5 是活动已完结。用户要的是「正在报名、正在进行」，完结的不该占位。
STATUSES: tuple[int, ...] = (8, 9, 10, 11, 12)

PAGE_SIZE = 100
MAX_PAGES = 20

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ErkeError(Exception):
    """抓取失败（网络、WAF、返回格式不对）。可以重试。"""


class ErkeAuthError(ErkeError):
    """token 缺失或失效。**重试没有意义**，必须换 token。"""


def headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": BASE_URL,
        "Referer": BASE_URL + "/",
    }


def request_body(statuses: tuple[int, ...] = STATUSES) -> dict:
    return {
        "activityStatuses": list(statuses),
        "activityContentArray": [],
        "hostName": "",
    }


def fetch_page(
    token: str,
    *,
    page_num: int = 1,
    page_size: int = PAGE_SIZE,
    statuses: tuple[int, ...] = STATUSES,
    timeout: float = 25.0,
    client: httpx.Client | None = None,
) -> dict:
    """取一页，返回上游的原始 JSON（`{code,msg,total,rows}`）。"""

    url = f"{BASE_URL}{LIST_PATH}?pageSize={page_size}&pageNum={page_num}"
    owns_client = client is None
    if client is None:
        client = httpx.Client(follow_redirects=False, timeout=timeout)

    try:
        response = client.post(
            url,
            headers=headers(token),
            json=request_body(statuses),
        )
    except httpx.HTTPError as exc:
        raise ErkeError(f"请求二课接口失败：{exc}") from exc

    if response.status_code in (301, 302, 303, 307, 308):
        raise ErkeAuthError("二课接口重定向到 CAS，token 已失效")

    if response.status_code in (401, 403):
        raise ErkeAuthError(f"二课接口返回 {response.status_code}，token 无效")

    if response.status_code != 200:
        raise ErkeError(f"二课接口返回 HTTP {response.status_code}")

    try:
        data = response.json()
    except ValueError as exc:
        raise ErkeError("二课接口返回的不是 JSON（可能被 WAF 拦截）") from exc

    if not isinstance(data, dict):
        raise ErkeError("二课接口返回结构异常")

    code = data.get("code")
    if code != 200:
        message = str(data.get("msg") or "未知错误")
        # RuoYi 在 token 失效时也可能返回 401 的业务码
        if code in (401, 403) or "登录" in message or "认证" in message:
            raise ErkeAuthError(f"二课接口返回 {code}：{message}")
        raise ErkeError(f"二课接口返回 {code}：{message}")

    return data


def fetch_all(
    token: str,
    *,
    statuses: tuple[int, ...] = STATUSES,
    page_size: int = PAGE_SIZE,
    timeout: float = 25.0,
) -> list[dict]:
    """翻完所有页，返回本次活动列表。

    上游按状态过滤后只有几十条，通常一页就够；翻页只是防御性写法。
    """

    collected: list[dict] = []
    seen: set[str] = set()
    total = 0

    with httpx.Client(follow_redirects=False, timeout=timeout) as client:
        for page_num in range(1, MAX_PAGES + 1):
            data = fetch_page(
                token,
                page_num=page_num,
                page_size=page_size,
                statuses=statuses,
                timeout=timeout,
                client=client,
            )
            rows = data.get("rows") or []
            if not isinstance(rows, list):
                raise ErkeError("二课接口的 rows 不是数组")

            total = int(data.get("total") or 0)
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_id = str(row.get("activityId") or "").strip()
                if not raw_id or raw_id in seen:
                    continue
                seen.add(raw_id)
                collected.append(row)

            if not rows or len(collected) >= total:
                break

    return collected


def read_token(conn) -> str:
    """从 app_meta 读 token。空字符串 = 没配置。"""

    return (get_setting(conn, TOKEN_SETTING_KEY, "") or "").strip()
