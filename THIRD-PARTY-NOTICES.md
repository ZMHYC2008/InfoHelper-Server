# 第三方组件与许可声明

本项目（校园信息助手 / InfoHelper，服务端）包含第三方开源代码。按各自许可证要求，
在此保留版权与许可声明。本项目自身未声明开源许可，代码归属项目作者。

生成日期：2026-11-26

---

## 一、被内化的第三方代码（**最重要**）

### wechrss 4.2.0

- **上游项目**：https://github.com/johamwon/wechrss
- **许可证**：MIT License
- **版权**：Copyright (c) 2026 WeRSS contributors
- **内化范围**：2026-11-23（提交 `52580c7`）把上游四个能力提炼进 `app/wechat/`：
  1. 链接 → 公众号 ID（`identity.py` ← `article_identity.py`）
  2. `book_id` → 文章列表（`client.py` ← `wechat_mp_fetcher.py`）
  3. `review_id` → 单篇元信息（`client.py`）
  4. 微信读书登录与续期（`auth.py` ← `weread_auth.py` + `service.CredentialStore`）
  另含可调控速器（`limiter.py` ← 上游 `RateLimiter`）与错误语义（`errors.py`）。

- **修改说明（MIT 要求标注）**：本项目对上游代码做了大量修改——
  去掉 Playwright 兜底、去掉 DB/RSS/CLI/Web UI/Scheduler、把限速器的
  `min_interval` 控制权收归本项目、接入项目自己的配置与错误处理体系、
  错误码分类与续期策略重写。
- **MIT 许可证全文**：

```
MIT License

Copyright (c) 2026 WeRSS contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

> `external/wechrss/` 目录为上游源码副本，仅作对照用，**不参与运行**，
> 其 `LICENSE` 文件为上游原件，未改动。

---

## 二、直接依赖

### 运行依赖

| 组件 | 许可证 | 用途 |
|---|---|---|
| FastAPI | MIT | HTTP 服务框架 |
| Starlette | BSD-3-Clause | ASGI 框架（FastAPI 底层） |
| Pydantic / pydantic-core | MIT | 数据校验 |
| Uvicorn | BSD-3-Clause | ASGI 服务器 |
| HTTPX | BSD-3-Clause | HTTP 客户端（服务端出站请求） |
| httpcore / h11 | BSD-3-Clause / MIT | HTTPX 传输层 |
| Requests | Apache-2.0 | 同步 HTTP 客户端 |
| urllib3 | MIT | Requests 传输层 |
| idna | BSD-3-Clause | 国际化域名 |
| certifi | MPL-2.0 | CA 证书包 |
| BeautifulSoup4 | MIT | HTML 解析 |
| soupsieve | MIT | CSS 选择器 |
| cryptography | Apache-2.0 OR BSD-3-Clause | AES-256-GCM 地址加密 |
| qrcode | BSD | 微信扫码登录二维码 |
| Pillow | MIT-CMU | 二维码图片生成 |
| anyio | MIT | 异步兼容层 |
| click / colorama | BSD-3-Clause | CLI |
| typing_extensions | PSF-2.0 | 类型兼容 |
| opentelemetry-api | Apache-2.0 | 可观测性接口（FastAPI 传递依赖） |
| packaging | Apache-2.0 OR BSD-2-Clause | 版本解析 |

### 开发依赖

| 组件 | 许可证 |
|---|---|
| pytest | MIT |
| pluggy / iniconfig | MIT |
| Pygments | BSD-2-Clause |

---

## 三、外部服务（非代码依赖，但影响数据合法性）

| 服务 | 用途 | 说明 |
|---|---|---|
| natapp | 内网穿透，把本机服务暴露到公网 | 免费 Web 隧道；官方文档明确 TCP 隧道禁止承载 HTTP |
| Gitee | 地址公告栏（公网地址变化时下发新地址） | 公开仓库 Raw 文件，匿名可读 |
| 微信读书（weread.qq.com） | 公众号文章列表与元信息的数据来源 | **仅取公开可见的标题/链接等元数据，不抓正文、不对外分发** |
| 杭州电子科技大学官网（博达 CMS） | 部门通知的公开数据来源 | 仅取公开列表页 |
| 二课平台（erke.hdu.edu.cn） | 活动信息 | 需登录态，仅取公开活动列表 |

---

## 四、声明

1. 本项目为**课程作业 / 竞赛作品**，非商业用途，不对外提供抓取结果或 RSS 分发。
2. 抓取行为遵循：只取公开元数据、不突破验证码或加密接口、低频、风控即停、不改变身份。
3. 第三方组件的版权归各自作者所有；本项目对它们的修改部分归本项目作者。
4. 若上游作者认为本项目的内化方式不妥，可联系项目作者协商处理。
