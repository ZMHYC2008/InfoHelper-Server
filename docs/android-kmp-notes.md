# 安卓 KMP 终端：需要提前考虑的坑

> 真实终端是安卓 APP（KMP 项目）。示例客户端只是练手，这里记录正式终端要处理的问题。
> 日期：2026-11-06
> 完整的接口契约、状态机、工程结构建议见 [android-kmp-terminal-guide.md](android-kmp-terminal-guide.md)；本文保留零散坑位。

## 1. 明文 HTTP

natapp 免费隧道是 HTTP。Android 9（API 28）起默认禁止明文流量，不做配置会直接报错。

最省事的做法：

```xml
<!-- AndroidManifest.xml -->
<application
    android:usesCleartextTraffic="true"
    ... />
```

更收敛的做法是用 network security config，只放行 natapp 的域名：

```xml
<!-- res/xml/network_security_config.xml -->
<network-security-config>
    <base-config cleartextTrafficPermitted="false" />
    <domain-config cleartextTrafficPermitted="true">
        <domain includeSubdomains="true">natappfree.cc</domain>
    </domain-config>
</network-security-config>
```

`includeSubdomains="true"` 能覆盖 `xxxx.natappfree.cc` 这种随机子域名。但如果以后 natapp 换了域名，记得同步改这里；不想维护就用第一种“全部允许”。

Gitee 是 HTTPS，不受影响。

## 2. KMP 网络层

- HTTP 客户端用 Ktor：`ktor-client-okhttp`（Android）、`ktor-client-content-negotiation`、`ktor-serialization-kotlinx-json`。
- JSON 用 `kotlinx.serialization`，`Json { ignoreUnknownKeys = true }`，这样服务端加字段不会让旧客户端崩。
- 字段名建议用 `@SerialName` 显式写死，不依赖 Kotlin 属性名和 JSON 名的自动转换。
- 超时：连接 5 秒、读 15 秒左右；免费隧道可能慢，别设太短。
- 重试：只对网络错误/5xx 重试；401/410/429 走不同分支。
- 关闭 HTTP 缓存：Gitee 地址文件要实时，Ktor 的 `HttpCache` 不要开，或请求头加 `Cache-Control: no-cache`。

## 3. 地址解析与解密

- Gitee 文件是 AES-256-GCM 密文。Android 端用 JCE：
  - `PBKDF2WithHmacSHA256`（API 26+；minSdk 更低时用 `PBKDF2WithHmacSHA1` 或换库）；
  - `AES/GCM/NoPadding`。
- KMP 的结构：
  - `commonMain`：协议模型、游标逻辑、重试状态机；
  - `androidMain`：`expect/actual` 实现解密、Base64、HTTP engine；
  - 以后加 iOS 时，再补 Darwin 的 actual。
- 口令和 API key 硬编码在客户端。APK 可以被反编译，这是演示项目接受的边界；泄露就换口令、换 key、重新发包，旧版本作废。

## 4. 游标与去重

- 每个（渠道，公众号）各存一个游标，建议用 DataStore（Preferences）或 Room。
- 单来源游标是 `feed.seq` 的数字，不用时间，不受手机时钟影响；
  跨来源（`/v1/feed`、`/v1/posts`）是 `"<sort_key>|<article_key>"` 字符串。
- **只有 `new` 一种事件**（2026-11-23 起）。没有 `updated`、没有 `removed`。
  抓到就不再更新，补全摘要/封面也不产生事件。
- **异步处理的竞态**：如果文章处理是异步的，旧任务可能在新任务之后完成，把新结果覆盖掉。用 `seq` 做版本比较，只接受更新的结果。

> 历史注记：早期版本有 `updated` / `removed` 事件，客户端需要处理。
> v3 取消了这两种事件，客户端按 `article_key`（API 里的 `id`）upsert 即可。

## 5. 后台轮询

Android 对后台限制很严：

- 最稳的是 WorkManager 周期任务，但最小间隔是 15 分钟。
- 需要更实时，用前台服务 + 通知（Android 13+ 要 `POST_NOTIFICATIONS` 权限）。
- Doze / 厂商省电策略会延迟任务；演示项目用 WorkManager + 手动刷新就够。
- 失败用 `BackoffPolicy.EXPONENTIAL`，不要自己写死循环。

> 服务端侧节奏：微信每号默认 **360 分钟**抓一次（`next_sync_at` 到期才抓），
> 官网 30 分钟一轮。所以客户端拉得比 15 分钟更频繁意义不大——
> 最多每 15~30 分钟拉一次增量就够。详见
> [`account-scheduling.md`](account-scheduling.md)。

## 6. 请求细节

- 业务请求带 `X-API-Key`、`Accept: application/json`，再加一个自己的 `User-Agent`（例如 `InfoHelper-Android/0.1`），避免隧道把它当浏览器请求处理。
- 一次 `limit` 不要太大，10~50 足够；免费隧道带宽有限。
- 时间字段是 ISO 8601（`+08:00`），用 `kotlinx-datetime` 或 `java.time.OffsetDateTime` 解析；游标不要用时间。
- 错误处理：
  - 401：提示配置错误，不要重试；
  - 410：游标失效，重新 `/latest`；
  - 429：按 `Retry-After` 等待；
  - 503：服务未就绪，退避。

## 7. 冷启动与地址回退

- 冷启动先用缓存地址；请求失败按“同地址重试 → /healthz → 读 Gitee → 退避”的顺序。
- 不要每次请求都读 Gitee；给 Gitee 查询加最小间隔（比如 30 秒）。
- 读 Gitee 时加时间戳参数绕缓存。**已实测**：不带 `?t=` 会拿到 CDN 旧内容，带 `?t=<毫秒>` 才正确；Gitee raw 可能返回 3xx，Ktor 要跟随重定向。
- Gitee 返回 HTML 错误页时要能识别，不要直接当 JSON 解析。
- 切换地址前先请求 `/healthz`，比较 `service_id`；不一致就重新读 Gitee，避免把 API key 发给被回收域名后面的陌生服务。

## 8. 本地数据

- 建议 Room：
  - `article` 表以 `id`（= API 里的 `article_key`）为唯一键；
  - `cursor` 表以 `channel + account_key` 为唯一键；
  - 处理结果表按需设计。
- 写入用事务，避免半新半旧。
- 清理策略：文章太多时按时间/数量裁剪，但不要删游标。

## 9. 兼容性

- 服务端 `/healthz` 和地址文件都带版本字段；客户端遇到不认识的版本，给出明确提示，不要瞎猜。
- 服务端加字段时保持向后兼容；删字段/改语义要升 `/v2`。
- APK 更新后如果口令变了，旧版本会解密失败；错误提示要写“请更新客户端”，而不是“网络错误”。

## 10. 测试

- 用 Ktor `MockEngine` 模拟 `/healthz`、`/latest`、增量接口、401/410/429。
- 用固定的密文 + 口令做解密测试向量，确保服务端和客户端算法一致。
- 测游标推进、空结果、`has_more`、重复事件、异步竞态。
