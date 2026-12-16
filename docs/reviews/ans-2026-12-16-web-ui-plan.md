# `carousell-monitor` 网页控制台 + OIDC 多账号 + Webhook 通知 策划单

> **说明**：本文为架构与实施策划方案（只做设计与计划，不写实现代码），严格遵循 **Python 3.11 stdlib-only**、**NocoDB REST API 持久化**、**公共仓库零敏感信息/主机名硬编码**，以及现有幂等账本与防写放大机制。
> 
> 

---

## Q1 — 总体架构与进程拓扑

### 1. 进程拓扑：独立 Web 容器（同仓库镜像构建）+ 现有 Monitor 容器

推荐将 **Web 控制台**拆分为独立服务（如 `carousell-webui`），与 `carousell-monitor` 共用同一份代码仓库与 `Dockerfile`（通过启动命令或入口参数区分 `monitor` / `webui`，或同镜像跑两个进程；**推荐独立容器 `carousell-webui**`）：

* **隔离性**：Carousell 抓取与通知循环在慢盘或外部网络抖动时可能阻塞或触发健康状态变化；Web 服务处理浏览器/OIDC 回调/API 请求，故障域独立，互不拖垮。
* **安全边界**：`carousell-monitor` 依然没有入站端口，仅做外呼；`carousell-webui` 仅暴露本机端口（如 `127.0.0.1:8088` 或映射到容器内 `8080`），由 DSM nginx 反向代理 `https://<webui-domain>` 对外提供 HTTPS。
* **兼容 `docker-compose.allinone.yml**`：all-in-one 保持“NocoDB + monitor”核心体验不变（可作为可选 profile 或独立服务追加，不破坏新手仅用 NocoDB + monitor 的默认路径）。



### 2. 状态共享与读写协调

* **单一事实源（NocoDB）**：用户账号、Watch 列表、过滤规则、通知渠道配置、通知发送日志全部存在同一 `NOCODB_BASE_ID` 的 NocoDB 表中；Web 与 Monitor 均通过 NocoDB REST v2 API（带分页 `nc_list_all` 和批量 PATCH）读写。
* **共享 `/data` 卷（只读/有限写入）**：
* `carousell-monitor` 挂载 `carousell-data:/data`，持续写入 `/data/health.json`、`/data/alert_state.json`、`/data/sent_ledger.json`。


* `carousell-webui` 可只读（`:ro`）挂载 `carousell-data:/data` 读取 `health.json`（获取 `last_run_epoch`、`ok`、`error`、`watch_count`、`new_this_tick`、`failed_watches` 等最新 tick 摘要）；**不要让 Web 容器直接写 `sent_ledger.json` 或 `alert_state.json**`，避免与 Monitor 产生文件锁或覆盖竞态。


* **Web 写 NocoDB 后 Monitor 如何感知**：
* 现有 `run_tick()` 每 `TICK_SECONDS`（默认 60s）重读 `Settings`、`IgnoredSellers`、`IgnoredKeywords`、`Listings`（待通知行）；在多账号改造下，每 tick 再重读 `Users` 与 `NotificationChannels` 即可。


* 60s 级轮询对个人/小团队监控完全足够，无需额外引入 Redis/消息队列/文件信号。


* **并发与写冲突处理**：
* **配置类表（`Settings`、`IgnoredSellers`、`IgnoredKeywords`、`NotificationChannels`）**：主要由 Web 写、Monitor 读。Monitor 只更新 `Settings.last_checked_at`（批量 PATCH）；Web 编辑 watch 时只更新用户可控字段（`title`、`url`、`enabled`、`notify`、`check_interval_minutes`），不覆盖 `last_checked_at`，减少字段级冲突。
* **状态类表（`Listings`、`NotificationLogs`）**：Monitor 独占写入新商品与通知状态/日志；Web 仅做查询与少量运营动作（如管理员允许重发/标记已读，若开放）。
* **内存缓存与去重**：Monitor 进程内维护 `seen` 集合与 `last_run` 字典（按 `watch_id` 索引，避免重名 `title` 冲突）。若 Web 删除某 watch，Monitor 下一 tick 读不到该 `watch_id` 即停止抓取；若 Web 新增 watch，`last_checked_at` 为空，Monitor 首次抓取自动执行静默 seed（`notified=true`），符合既有约定。





### 3. 推荐 Compose 服务、端口、网络、卷与环境变量清单

* **生产栈（`docker-compose.yml`）**：
* 服务 1：`carousell-monitor`（现有服务，保留 `bridge_hoelee` external 网络与 `carousell-data:/data` 卷）。


* 服务 2：`carousell-webui`（新增服务，同目录 `build: .`，启动 web 入口，加入 `bridge_hoelee` 网络，挂载 `carousell-data:/data:ro`，发布 `${WEBUI_BIND:-127.0.0.1}:${WEBUI_PORT:-10381}:8080`）。


* **All-in-One 栈（`docker-compose.allinone.yml`）**：
* 保留 `nocodb` 与 `carousell-monitor` 默认启动行为；可增加 `carousell-webui`（默认 `profiles: ["webui"]` 或独立可选服务，文档说明启用方式），保证不破坏现有一键启动体验。




* **环境变量清单（新增/调整）**：
* `WEBUI_HOST`（默认 `0.0.0.0`）、`WEBUI_PORT`（容器内默认 `8080`，compose 映射宿主机端口）
* `WEBUI_BASE_URL`（对外完整 HTTPS URL，如 `[https://carousell-ui.example.invalid](https://carousell-ui.example.invalid)`，用于拼接 OIDC `redirect_uri`）
* `SESSION_SECRET`（强随机密钥，用于签名 Session Cookie 与 state/nonce）
* `SESSION_TTL_SECONDS`（默认如 `604800` 即 7 天）
* `OIDC_ISSUER`（如 `[https://auth.example.invalid/application/o/](https://auth.example.invalid/application/o/)<slug>/`）
* `OIDC_CLIENT_ID`、`OIDC_CLIENT_SECRET`
* `OIDC_SCOPES`（默认 `openid profile email`）
* `ADMIN_EMAIL` / `ADMIN_SUBJECT`（用于首次/管理员账号匹配与提权规则，见 Q3）
* `WEBHOOK_ALLOW_PRIVATE_IP`（默认 `false`，安全控制开关，见 Q7）
* `WEBHOOK_TIMEOUT_SECONDS`（默认 `10`）、`WEBHOOK_MAX_RETRIES`（默认 `2`）
* `LOG_RETENTION_DAYS`（默认如 `30`，通知日志清理策略，见 Q5）



---

## Q2 — 数据模型与迁移

沿用现有 NocoDB v2 REST meta/records 约定（列名即 API JSON key，由 `bootstrap()` 幂等建表/补列）。为避免 NocoDB Link 列在 records API 中结构不稳定，**多账号归属建议优先使用显式外键/关联列 + 同步冗余/索引字段（如 `owner_id` 或 `owner_email`）**，具体如下：

### 1. 完整表结构设计

1. **`Users`（新建表：账号与角色）**
* `oidc_sub` (`SingleLineText`)：OIDC `sub`（唯一主体标识，核心绑定键）
* `email` (`SingleLineText`)：登录邮箱（规范化小写）
* `username` (`SingleLineText`)：显示名/用户名
* `role` (`SingleSelect`：`admin` / `user`，默认 `user`)
* `active` (`Checkbox`，默认 `true`)
* `created_at` (`DateTime`)、`last_login_at` (`DateTime`)


2. **`Settings`（现有表扩展列：Watch 列表）**
* 既有列：`title` (`SingleLineText`)、`url` (`URL`)、`enabled` (`Checkbox`)、`notify` (`Checkbox`)、`check_interval_minutes` (`Number`)、`last_checked_at` (`DateTime`)


* 新增列：
* `owner_sub` (`SingleLineText`)：所属用户 `oidc_sub`（查询过滤主索引，避免 Link 列跨表拉取复杂性；亦可在 NocoDB UI 建 Link 辅助查看，但程序过滤以 `owner_sub` 为准）
* `owner_email` (`SingleLineText`)：所属用户邮箱（便于 UI 展示与排查）




3. **`IgnoredSellers`（现有表扩展列：忽略卖家）**
* 既有列：`seller_name` (`SingleLineText`)


* 新增列：
* `owner_sub` (`SingleLineText`)：所属账号；**若为空/全局规则**，可约定仅管理员或迁移期兼容，但按多账号隔离要求，新建规则均归属当前用户 `owner_sub`。
* `note` (`SingleLineText`，可选备注)




4. **`IgnoredKeywords`（现有表扩展列：忽略关键词）**
* 既有列：`keyword` (`SingleLineText`) + `watch` (`LinkToAnotherRecord` → `Settings`)


* 新增列：
* `owner_sub` (`SingleLineText`)：所属账号（须与关联 `watch` 的 `owner_sub` 一致，服务端强校验）




5. **`IgnoredListings`（新建表：按账号忽略指定商品）**
* 满足“无视哪些产品”中的**指定商品**需求：
* `owner_sub` (`SingleLineText`)：所属账号
* `product_url` (`URL`)：规范化后的商品 URL（如 `[https://www.carousell.com.my/p/](https://www.carousell.com.my/p/)<id>/`）
* `reason` (`SingleLineText`，可选)
* `created_at` (`DateTime`)


6. **`NotificationChannels`（新建表：每账号多通知渠道）**
* `owner_sub` (`SingleLineText`)：所属账号
* `channel_type` (`SingleSelect`：`telegram` / `webhook`)
* `name` (`SingleLineText`)：渠道别名（如“主 Telegram”、“企业微信/飞书/自建 Webhook”）
* `enabled` (`Checkbox`，默认 `true`)
* `config_json` (`LongText` / `SingleLineText`)：渠道配置 JSON（见 Q4；例如 Telegram 存 `{"chat_id": "..."}` 或可选覆写 token；Webhook 存 `{"url": "https://...", "secret": "...", "headers": {...}}`）
* `created_at` (`DateTime`)、`updated_at` (`DateTime`)


7. **`NotificationLogs`（新建表：通知发送日志，仅管理员可见）**
* `event_id` (`SingleLineText`)：单次投递事件唯一 ID
* `listing_url` (`URL`)：商品链接
* `listing_title` (`SingleLineText`)：商品标题
* `owner_sub` (`SingleLineText`)：接收通知的账号 `sub`
* `channel_id` (`SingleLineText` / `Number`)：渠道标识
* `channel_type` (`SingleSelect`：`telegram` / `webhook`)
* `channel_label` (`SingleLineText`)：脱敏后的渠道名/目标摘要
* `status` (`SingleSelect`：`sent` / `assumed_sent` / `failed` / `skipped`)
* `http_status` (`Number`，可选)
* `error_detail` (`LongText`，脱敏后的错误信息)
* `sent_at` (`DateTime`)


8. **`Listings`（现有表扩展/调整去重与归属）**
* 既有列：`product_url`、`title`、`price`、`condition`、`image_url`、`image`、`seller_name`、`seller_url`、`search_title`、`search_url`、`listed_at`、`first_seen_at`、`notified`、`skip_notify`。





### 2. 关键数据迁移与多租户隔离设计

* **现有 `Settings` / `IgnoredSellers` / `IgnoredKeywords` 归属迁移（一次性 + 幂等）**：
* 启动/迁移脚本（或 `bootstrap()` 中受控幂等步骤）先确保 `Users` 表存在，并为 `hoelee` 管理员创建/确认 `Users` 记录（记录其 `oidc_sub` 与 `email`）。
* 对 `Settings`、`IgnoredSellers`、`IgnoredKeywords` 分页拉取所有行：凡 `owner_sub` 为空（`None` 或 `""`）的行，批量 PATCH 填入管理员的 `oidc_sub` 与 `owner_email`。
* **保留既有字段**：`last_checked_at`、`enabled`、`notify`、`check_interval_minutes`、`title`、`url` 原样不动；若 `last_checked_at` 非空，继续视为已 seed，不会误触发海量历史补发。


* 迁移前建议在 NocoDB 导出 base 备份，且迁移逻辑可重复执行而不重复改写已归属记录。


* **`Listings` 多账号隔离与 `(owner_sub, product_url)` 去重兼容**：
* 现状：`load_seen()` 读全表 `product_url` 作为全局 set；`build_row()` 写入 `search_title` 与 `search_url`。若账号 A 和账号 B 都监控同一搜索或同一商品，全局去重会导致后抓到的账号拿不到新商品或丢掉其 `search_url` 归属。


* **方案**：
* 给 `Listings` 增加 `owner_sub`（`SingleLineText`）与 `watch_id`（`SingleLineText` 或 `Number`，辅助定位 watch；同时保留 `search_url`、`search_title` 兼容现有视图）。
* 存量 `Listings` 行 `owner_sub` 为空时，迁移归属给管理员 `oidc_sub`。
* 去重键升级为 **`(owner_sub, normalized_product_url)`**（同一账号下同一商品不重复入库；不同账号各自独立拥有自己的商品记录与各自的 `notified` 状态，互不干扰）。
* `load_seen()` 改为加载 `{(r.get("owner_sub") or admin_sub, normalize_product_url(r.get("product_url")))}`；若某 watch 被删除或账号新增 watch，各自按 `(owner_sub, product_url)` 判断是否已见过。




* **删除 Watch 时关联数据的处理**：
* **关联 `IgnoredKeywords**`：删除某 watch 前，先查询 `IgnoredKeywords` 中关联该 `watch`（通过 `kw_fk_col` 或 `watch` Link 匹配）的记录，一并删除（或解除关联后清理），避免产生孤儿关键词规则。
* **历史 `Listings**`：**保留不删**（遵循“归档历史不轻易删”的原则），仅将该 watch 停用/删除；已归档商品仍可在历史库中检索或审计，且不会因 watch 删除而产生悬空引用（`Listings` 用 `search_title` / `search_url` / `owner_sub` 字符串保存快照）。


* **管理员查看其他账号设定的查询设计**：
* 后端所有账号级读接口（`GET /api/watches`、`GET /api/filters/...`、`GET /api/channels`）统一接收可选查询参数 `?owner_sub=<sub_or_all>`。
* **普通用户**：忽略或拒绝非本人 `owner_sub`，强制限定 `effective_owner_sub = current_user.sub`。
* **管理员**：默认 `effective_owner_sub = current_user.sub`（自己的账号）；当传入合法 `owner_sub`（且该用户在 `Users` 中存在）时，按该 `owner_sub` 过滤返回对应账号的 watches/filters/channels；**默认只读**（见 Q3 权限矩阵）。



---

## Q3 — OIDC 登录与会话/权限设计（stdlib）

### 1. 纯 stdlib 实现 Authentik OIDC 授权码流程

* **Discovery**：启动时或按 TTL 缓存请求 `<OIDC_ISSUER>/.well-known/openid-configuration`，提取 `authorization_endpoint`、`token_endpoint`、`userinfo_endpoint`、`jwks_uri`（若校验 ID Token 签名；若走 confidential client + `userinfo_endpoint` + 校验 `iss`/`aud`/`nonce`，可结合 stdlib 校验 JWT payload 或优先信任 `userinfo_endpoint` 响应，视安全要求而定）。
* **State & Nonce**：
* 发起 `/auth/login` 时，用 `secrets.token_urlsafe(32)` 生成高熵 `state` 与 `nonce`。
* 将 `state`（绑定 `nonce`、可选 `next` 跳转路径、创建时间戳）存入短期签名 Cookie 或服务端内存/文件态短期 Map（TTL 5 分钟，用完即焚防重放）。
* **PKCE**：Confidential client 已有 `client_secret`，但增加 `code_verifier` + `S256` `code_challenge`（用 `hashlib.sha256` + `base64.urlsafe_b64encode`）在 stdlib 中仅需 ~15 行，建议一并启用，进一步强化授权码拦截防护。


* **Token 交换（HTTP Basic）**：
* 回调 `/auth/callback` 校验 `state` 一致性及未过期后，向 `token_endpoint` 发送 `application/x-www-form-urlencoded` 的 `POST`（`grant_type=authorization_code`、`code`、`redirect_uri`、`code_verifier`）。
* 请求头携带 `Authorization: Basic <base64(f"{client_id}:{client_secret}")>`（匹配 Authentik token endpoint 要求 HTTP Basic 的实测行为）。


* **UserInfo 与 Claims 提取**：
* 拿到 `access_token` 后调用 `userinfo_endpoint`（`Authorization: Bearer <access_token>`），提取 `sub`、`email`、`preferred_username` / `name`、`groups`。



### 2. 管理员绑定与首次登录自动建账号

* **首次登录自动建账号**：用户首次通过 OIDC 回调验证成功后，在 `Users` 表按 `oidc_sub` 查找；若不存在，自动创建一条 `Users` 记录（`role="user"` 或满足管理员条件时设为 `"admin"`），更新 `last_login_at`。
* **管理员判定与绑定规则**：
* 建议通过环境变量显式指定管理员匹配条件（支持 `ADMIN_SUB` 或 `ADMIN_EMAIL`，大小写不敏感匹配 `email`，**不要把真实邮箱写死进公开仓库代码**）。
* 迁移阶段将现有 `Settings` / `IgnoredSellers` / `IgnoredKeywords` / `Listings` 归属给匹配到的管理员账号（若管理员尚未登录过，可先按配置的 `ADMIN_EMAIL` 预建或首次登录时完成归属绑定，保证幂等）。
* 同时，Authentik 侧的应用「group 绑定」负责控制谁能登录该 OIDC 应用；应用层再结合 `Users.role` 控制是否为 `admin`（仅 `role == "admin"` 可访问管理员视图与通知日志）。



### 3. Cookie Session、CSRF 防护与密钥存放

* **Session Cookie 签名与生命周期**：
* 服务端签发 HttpOnly Cookie（如 `cm_session`），载荷包含 `sub`、`email`、`role`、`iat`、`exp`、`jti`，使用 `SESSION_SECRET` 做 `HMAC-SHA256` 签名（`payload_b64.sig_hex`），校验时用 `hmac.compare_digest`。
* Cookie 属性：`HttpOnly; SameSite=Lax; Path=/`，在 HTTPS（或反代 `X-Forwarded-Proto: https`）下加 `Secure`。
* 有效期默认 7 天（`SESSION_TTL_SECONDS`）；接近过期（如剩余不足一半）可滑动续签；`/auth/logout` 清除 Cookie（并在服务端撤销/黑名单 `jti` 若启用）。


* **CSRF 防护**：
* `SameSite=Lax` 已阻挡多数跨站 POST，但为保险起见，所有写操作（`POST`、`PUT`、`PATCH`、`DELETE`）额外要求：
1. 校验 `Origin` / `Referer` 与 `WEBUI_BASE_URL` 同源（非空且匹配）；
2. 表单或 JSON 请求携带与 session 绑定的 CSRF token（如 `X-CSRF-Token` 请求头或隐藏字段，服务端比对）。




* **权限矩阵（普通用户 vs 管理员）**：
* **普通用户（`role == "user"`）**：只能读/写/删自己的 `Settings`（watches）、过滤规则（`IgnoredSellers`、`IgnoredKeywords`、`IgnoredListings`）和 `NotificationChannels`；无权查看他人数据，无权访问通知日志（API 返回 `403 Forbidden`）。
* **管理员（`role == "admin"`）**：
* 默认以**自身账号**视角操作，也可切换“查看账号（View-As）”查看其他用户的 watches / 过滤规则 / 通知渠道。
* **默认建议“只读查看他人设定”**（管理员在切到他人账号时，只读接口可用，修改/删除他人 watch/过滤/渠道返回 `403` 或需显式开启只读保护），避免误改他人配置；管理员改自己的设定始终允许。
* **所有跨账号读/写必须在后端 API 中间件逐条校验 `target_owner_sub` 与 `current_user.role**`，绝不依赖前端隐藏按钮或禁用控件。




* **凭据与密钥存放**：
* `OIDC_CLIENT_ID`、`OIDC_CLIENT_SECRET`、`SESSION_SECRET` 全部放在部署机 `.env`（由 Compose 注入环境变量），**绝不写入代码仓库或 `SECRETS.example.md` 的真实值中**。



---

## Q4 — 通知渠道抽象与 Webhook 协议

### 1. 从单一 Telegram 升级为“每账号多渠道”

* 现状：全局 `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` 发单向通知。


* 改造后：
* **Telegram 渠道**：保留全局 `TELEGRAM_BOT_TOKEN` 作为默认 Bot 凭据（兼容现有部署与环境变量），每个账号可在 `NotificationChannels` 中配置一个或多个 `telegram` 渠道，填写各自的 `chat_id`（个人 ID 或群组 ID，亦可在 `config_json` 中可选支持独立 `bot_token` 覆写，默认走全局 `TELEGRAM_BOT_TOKEN`）。
* **Webhook 渠道**：每个账号可配置一个或多个 `webhook` 渠道，启用/停用独立开关（`enabled`），支持“测试发送”按钮调用测试接口验证连通性与签名。
* **默认行为兼容**：若某账号尚未在 `NotificationChannels` 配置任何渠道，且全局环境变量配置了 `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`（仅限迁移/默认回退时，且归属管理员），可作为兜底渠道，保证现有单账号行为不中断。





### 2. Webhook 协议设计

* **请求方法与请求头**：
* 方法：`POST`，`Content-Type: application/json; charset=utf-8`，`User-Agent: carousell-monitor-webhook/1.0`。
* 签名与元信息头（当渠道配置了 `secret` 时启用 HMAC）：
* `X-Carousell-Event`: `listing.new`（或测试事件 `channel.test`）
* `X-Carousell-Timestamp`: Unix 秒级时间戳字符串（如 `1791275045`）
* `X-Carousell-Delivery-Id`: 唯一投递 ID（UUID/随机串）
* `X-Carousell-Signature-256`: `sha256=<hex_hmac_sha256(secret, f"{timestamp}.{raw_body_utf8}")>`（接收方可用时间戳防重放 + `hmac.compare_digest` 验签）




* **请求体 JSON Schema**：
* 顶层字段：`event`、`timestamp`、`delivery_id`、`watch`（`id`、`title`、`url`）、`listing`（`product_url`、`title`、`price`、`condition`、`seller_name`、`seller_url`、`image_url`、`listed_at`、`first_seen_at`）。


* **超时、重试与成功判定**：
* 单次请求连接超时与读超时分开控制（如连接 5s，读 `WEBHOOK_TIMEOUT_SECONDS` 默认 10s），总耗时计入 tick 预算。
* **成功判定**：HTTP 状态码 `2xx`（`200`–`299`）判定为 `SENT`。
* **重试与模糊状态**：`429` 或 `5xx` 可按退避做有限次重试（默认最多 `WEBHOOK_MAX_RETRIES=2` 次，间隔短）；若连接建立后读响应超时或抛网络异常（`ASSUME_SENT` 语义），不再盲目无限重发，避免下游重复处理。`4xx`（除 `429`）通常为配置/鉴权错误，标记为 `failed` 不盲目重发。



### 3. 多渠道部分失败、`notified` 状态机与 `sent_ledger.json` 改造

* **核心原则**：绝不能因为某个渠道失败、重试或 PATCH 超时导致已成功渠道重复发送。
* **`sent_ledger.json` Key 升级**：
* 现有账本 key 为 `id:<Id>` 与 `url:<normalized product_url>`。


* 多渠道下，账本 key 必须包含**渠道维度**：`ch:<channel_id>:id:<Id>` 与 `ch:<channel_id>:url:<normalized_owner_product_url>`（注意区分 `owner_sub` 与 `channel_id`，每个渠道独立记录是否已 `SENT` 或 `ASSUME_SENT`）。
* 保留对旧格式 key 的只读兼容检查（迁移过渡期若命中旧 key 且对应管理员渠道，视作已发，不重发）。


* **商品级 `notified` 状态机**：
* 某条商品记录在过滤规则（忽略卖家 / 忽略关键词 / 忽略商品 / watch `notify=false`）命中时：直接标记 `skip_notify=true, notified=true`，记日志 `skipped`。
* 某条商品若关联账号有 `N` 个启用的渠道：
* 每个渠道独立投递、独立记账本、独立写 `NotificationLogs`。
* **全部启用渠道均已投递成功（或 `assumed_sent`）**：该商品的 `notified` 置为 `true`。
* **部分渠道成功、部分渠道失败（`failed`）**：商品暂不置 `notified=true`（或记录每渠道进度），下一 tick 仅对**尚未成功且未 `assumed_sent` 的渠道**重试投递，**已成功的渠道因命中 `ch:<channel_id>:...` 账本而跳过，绝不重发**。
* 若账号**没有任何启用的通知渠道**：记一条 `skipped` 日志（原因如 `no_enabled_channel`），`notified` 置 `true` 避免死循环积压，同时在 UI 给出明显提示。





### 4. 发送节流与健康告警归属

* **节流分配**：`MAX_SEND_PER_TICK`（默认 15）按**单次渠道投递动作**计数（而非仅按商品数），每发送一次间隔 `SEND_INTERVAL_SECONDS`（默认 1.5s），超限的留待下一 tick 继续，防止单 tick 耗时过长导致 `health.json` 过期、容器被 `HEALTHCHECK` 杀掉。


* **健康告警（`alert_on_health`）**：维持向**管理员**发送的机制（使用管理员的 Telegram 渠道或全局环境变量 `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`），避免普通用户或非告警渠道被系统故障通知刷屏。

---

## Q5 — 通知日志

### 1. 日志字段与写入时机

* **字段**：见 Q2 `NotificationLogs` 表（`event_id`、`listing_url`、`listing_title`、`owner_sub`、`channel_id`、`channel_type`、`channel_label`、`status`、`http_status`、`error_detail`、`sent_at`）。
* **写入时机**：**每次投递尝试或过滤跳过均写入一条日志**，覆盖全部 4 种状态：
* `sent`：渠道明确返回成功（Telegram 200 / Webhook 2xx）。
* `assumed_sent`：连接已建立但响应超时/5xx 网关异常，为防重判定疑已发出。
* `failed`：明确失败（如 Webhook 4xx/5xx/超时、Telegram 未发出等），记录 `http_status` 与精简脱敏后的 `error_detail`。
* `skipped`：命中忽略卖家/关键词/指定商品、watch `notify=false`，或账号无可用渠道。


* **写放大控制**：同类批量日志可按 batch 写入 NocoDB（单 tick 通知量本身受 `MAX_SEND_PER_TICK` 控制），写日志失败吞掉异常记 stderr，绝不阻断主循环与 `sent_ledger.json` 落盘。

### 2. 保留策略与清理

* 由 `LOG_RETENTION_DAYS`（默认 30 天）控制。Monitor 每个 tick（或每小时一次，避免每分钟扫全量日志）检查超过保留期的 `NotificationLogs` 行，分批删除（如每次最多删 200 行），保持 NocoDB 表体积可控。

### 3. 敏感信息脱敏与账本关系

* **脱敏规则**：
* `NotificationLogs` 中**绝不存储** Webhook `secret`、Bot Token 或带查询参数/凭据的完整敏感 URL。
* `channel_label` 仅存渠道名称 + 掩码目标（如 `Telegram (***1234)` 或 `Webhook ([https://hooks.example.invalid/](https://hooks.example.invalid/)...)`）。
* `error_detail` 截断至合理长度（如 300 字符），并过滤可能出现的 token/secret 子串。


* **与 `sent_ledger.json` 的关系**：
* `sent_ledger.json` 是**本地文件态强幂等账本**（毫秒级读写、支持 `.bak` 与 `fsync`，防重发）；`NotificationLogs` 是**NocoDB 审计与排障记录**（供管理员在网页查看历史投递结果）。两者互补，不互相替代。





---

## Q6 — 网页 UI 页面与后端 API

### 1. 界面风格与语言

* **风格**：简洁、克制、高信息密度，原生 HTML5 + 轻量 CSS（响应式栅格，移动端可直接操作表单与开关），无需 Node/React/Vite 构建链，由 Python stdlib `http.server` 直接渲染或返回 JSON 配合轻量原生 JS。
* **语言**：默认**简体中文**界面（贴合业主与现有监控日志/告警习惯）；暂不做复杂多语言（i18n）框架，文案集中放在后端/前端常量中便于后续调整。

### 2. 页面清单

1. `/login`（登录页）：展示 OIDC 登录按钮（跳转 `/auth/login`），及未登录/登出提示。
2. `/` 或 `/dashboard`（监控状态与概览）：展示 `/data/health.json` 关键字段（`ok`、`last_run_epoch`、距今秒数、`watch_count`、`new_this_tick`、`failed_watches`、`error`）、当前账号的 watch 运行摘要与各 watch 的 `last_checked_at`、最近错误。
3. `/watches`（监控链接管理）：当前账号（或管理员 View-As 目标账号）的 watch 列表，支持新增、编辑、启停（`enabled`）、通知开关（`notify`）、调整间隔、删除。
4. `/filters`（过滤规则管理）：分为三个 Tab/区块——忽略卖家（`IgnoredSellers`）、按 Watch 忽略关键词（`IgnoredKeywords`）、忽略指定商品（`IgnoredListings`），支持增删。
5. `/channels`（通知渠道管理）：当前账号的 Telegram 与 Webhook 渠道列表，支持新增、编辑、启停、删除，以及**测试发送**。
6. `/admin/logs`（通知发送日志 — **仅管理员可见**）：按状态、渠道类型、账号、关键词筛选与分页查看 `NotificationLogs`。
7. 顶部导航栏包含**账号切换器（Admin View-As）**（仅 `role == "admin"` 可见）：可在“我的设定”与各已注册账号之间切换，并明确标注当前是否处于“只读查看他人设定”模式。

### 3. 后端 API 清单（方法 + 路径 + 权限 + 要点）

* `GET /auth/login`（公开）：生成 `state`、`nonce`、（可选 PKCE），写入短期验证 cookie，302 重定向至 Authentik `authorization_endpoint`。
* `GET /auth/callback`（公开）：校验 `state`，用 `code` 换取 token（HTTP Basic），拉取 `userinfo`，建/更新 `Users` 记录，签发签名 session cookie，302 跳转 `/dashboard`。
* `POST /auth/logout`（登录用户）：清除 session cookie，302/200 退出。
* `GET /api/me`（登录用户）：返回当前登录用户信息（`sub`、`email`、`username`、`role`）及管理员可选的账号列表。
* `GET /api/health`（登录用户）：读取 `/data/health.json` 并返回状态摘要（含计算出的 `stale` 布尔值与可读时间）。
* `GET /api/watches?owner_sub=...`（登录用户；非本人需 `admin`）：返回目标账号的 watch 列表（含 `last_checked_at`）。
* `POST /api/watches`（登录用户；若目标非本人则需 `admin` 且允许写）：校验并创建 watch。
* **校验规则**：`title` 非空；`url` 必须为合法 `http(s)` URL 且域名为 Carousell（如 `carousell.com.my` 等 Carousell 域名，且建议含搜索路径/参数提示）；`check_interval_minutes` 为整数且 `>= 1`（建议 UI 默认 `5`，最小 `1`，防止高频刷屏）。


* `PATCH /api/watches/<id>`（同上归属/权限校验）：更新 `title`、`url`、`enabled`、`notify`、`check_interval_minutes`。
* `DELETE /api/watches/<id>`（同上归属/权限校验）：删除 watch 及其关联的 `IgnoredKeywords`。
* `GET /api/filters`（登录用户）：返回当前/指定账号的 `ignored_sellers`、`ignored_keywords`、`ignored_listings`。
* `POST /api/filters/sellers` & `DELETE /api/filters/sellers/<id>`（登录用户）：增删忽略卖家（去重、去空白）。
* `POST /api/filters/keywords` & `DELETE /api/filters/keywords/<id>`（登录用户）：增删按 watch 忽略的关键词（校验 `watch_id` 归属同一 `owner_sub`）。
* `POST /api/filters/listings` & `DELETE /api/filters/listings/<id>`（登录用户）：增删忽略指定商品（规范化 `product_url`）。
* `GET /api/channels`（登录用户）：返回渠道列表（敏感字段如 `secret` 脱敏，仅返回 `has_secret: bool`）。
* `POST /api/channels`、`PATCH /api/channels/<id>`、`DELETE /api/channels/<id>`（登录用户）：管理 Telegram / Webhook 渠道，校验 URL scheme 与目标地址合法性。
* `POST /api/channels/<id>/test`（登录用户）：向该渠道发送一条测试通知，写入日志并返回投递结果。
* `GET /api/admin/logs`（**仅 `role == "admin"**`，否则 `403`）：支持 `status`、`channel_type`、`owner_sub`、`q`、`limit`、`offset` 分页查询 `NotificationLogs`。

---

## Q7 — 安全审查点

1. **Webhook URL 导致的 SSRF（内网地址限制）**：
* 仅允许 `https://`（或明确配置允许的 `http://`），禁止 `file://`、`gopher://` 等 scheme。
* 保存与发送前解析目标域名/IP：默认（`WEBHOOK_ALLOW_PRIVATE_IP=false`）拒绝环回（`127.0.0.0/8`、`::1`）、RFC1918 内网（`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`）、链路本地/云元数据（`169.254.0.0/16`、`fe80::/10`）及多播/保留地址；发送时禁用自动跟随重定向到内网 IP（或每次跳转重新校验目标 IP）。


2. **Secret 存储与回显**：
* Webhook `secret` 存于 NocoDB `config_json`（部署环境建议配合 NocoDB 访问控制与最小权限 token）；API 响应中**绝不回显明文 `secret**`，仅返回 `has_secret: true/false`；仅在用户主动输入新 `secret` 时覆盖更新。


3. **CSRF / XSS / 点击劫持**：
* 写请求校验 `Origin`/`Referer` 同源 + CSRF token。
* 服务端渲染与前端 DOM 渲染全部做 HTML 转义（避免商品标题或关键词里的 `<script>` 触发 XSS）。
* 响应头加上 `X-Frame-Options: DENY`（或 `Content-Security-Policy: frame-ancestors 'none'`）、`X-Content-Type-Options: nosniff`。


4. **OIDC State / Nonce / Replay**：
* 每次登录生成随机 `state` 与 `nonce`，短期有效且单次消费；回调校验 `state` 匹配并清理验证 cookie，防止登录 CSRF 与授权码重放。


5. **Cookie 属性与会话固定**：
* Session Cookie 设 `HttpOnly; SameSite=Lax; Secure`（HTTPS 下）；登录成功后签发全新随机 session ID，丢弃登录前状态，防止会话固定。


6. **越权访问（IDOR）**：
* 所有按 ID 操作 watch、filter、channel 的接口，必须先查出记录，核对 `record.owner_sub == current_user.sub`（或管理员且符合只读/写策略），不符一律返回 `403`/`404`（不泄露他人资源存在性）。


7. **管理员 View-As 审计**：
* 管理员切换查看其他账号或查询 `/api/admin/logs` 时，在 Web 控制台日志中记录操作者 `admin_sub`、目标 `target_owner_sub`、动作与时间戳。


8. **暴力/速率限制**：
* 在 DSM nginx 层或 Web 服务端对 `/auth/login`、`/auth/callback`、测试发送接口施加基础速率限制，防止异常流量打爆服务。


9. **TLS 终止在 DSM nginx 时的转发头信任**：
* DSM nginx 终止 TLS 后向容器转发时，设置 `X-Forwarded-Proto: https`、`X-Forwarded-Host`；Web 服务仅在来自可信内网反代时信任 `X-Forwarded-Proto`，否则以 `WEBUI_BASE_URL` 为准构造 `redirect_uri` 与 `Secure` 判断，防止 Host/协议头伪造。


10. **日志脱敏**：
* 控制台标准输出、错误响应与 `NotificationLogs` 均过滤敏感字段（`secret`、bot token、查询串中的 token），避免泄露凭据。



---

## Q8 — 实施计划、测试与部署

### 1. 分阶段实施计划

* **阶段 1：数据模型扩展、幂等迁移与多租户隔离基础**
* 涉及文件：`monitor.py`（或拆分为 `storage.py` / `notifier.py` / `webui.py` 等 stdlib 模块，保持单镜像打包；此处以 `monitor.py` 及新增模块说明）。
* 先完成 `Users`、`IgnoredListings`、`NotificationChannels`、`NotificationLogs` 建表与 `Settings` / `IgnoredSellers` / `IgnoredKeywords` / `Listings` 补列（全量幂等），实现现有数据归属给 `hoelee` 管理员与 `(owner_sub, product_url)` 去重。


* **阶段 2：多渠道通知引擎（Telegram 多目标 + Webhook 签名与重试）与 `sent_ledger.json` 升级**
* 涉及文件：通知发送模块、`monitor.py`。
* 实现渠道解析、HMAC-SHA256 签名 Webhook 发送、SSRF 校验、按渠道维度升级 `sent_ledger.json` key、部分失败不丢/不重发状态机、单 tick 节流分配与 `NotificationLogs` 写入/清理。


* **阶段 3：OIDC 认证、Session/CSRF 与 RBAC / Admin View-As**
* 涉及文件：认证与会话模块、配置加载。
* 实现 stdlib OIDC discovery、授权码 + HTTP Basic token 交换、userinfo 映射、首次登录自动建账号与管理员绑定、HMAC cookie session、CSRF 校验、严格越权检查与管理员只读查看切换。


* **阶段 4：Web 控制台 UI、REST API 与 Compose / 文档同步**
* 涉及文件：`webui.py`（或同级模块）、`Dockerfile`、`docker-compose.yml`、`docker-compose.allinone.yml`、`.env.example`、`SECRETS.example.md`、`README.md`、`docs/ARCHITECTURE.md`、`AGENTS.md`。
* 完成 7 个页面与对应 API、SSR/轻量交互、DSM 部署配置与文档同步。



### 2. 环境变量与文档同步清单

新增环境变量（`WEBUI_PORT`、`WEBUI_BASE_URL`、`SESSION_SECRET`、`SESSION_TTL_SECONDS`、`OIDC_ISSUER`、`OIDC_CLIENT_ID`、`OIDC_CLIENT_SECRET`、`OIDC_SCOPES`、`ADMIN_EMAIL`、`ADMIN_SUBJECT`、`WEBHOOK_ALLOW_PRIVATE_IP`、`WEBHOOK_TIMEOUT_SECONDS`、`WEBHOOK_MAX_RETRIES`、`LOG_RETENTION_DAYS`）必须在同一提交中同步至：

1. 代码配置读取处
2. `docker-compose.yml` 与 `docker-compose.allinone.yml`
3. `.env.example`
4. `README.md` 与 `docs/ARCHITECTURE.md`（及 `AGENTS.md` 变更说明）



### 3. Stdlib 测试与 Mutation-Check

参考现有 `test_pagination.py`（纯 stdlib、无需外网、退出码 `0` 表示通过），新增测试覆盖：

* **分页与批量写**：超过 1000 行记录的多页拉取、批量 PATCH 合并；
* **多租户隔离与越权**：账号 A 无法读/改/删账号 B 的 watch/filter/channel，普通用户访问 `/api/admin/logs` 返回 `403`；
* **OIDC 流程（本地 mock HTTP server）**：`state`/`nonce` 校验、HTTP Basic token 交换、首次登录建用户、管理员角色绑定；
* **Webhook 签名与协议**：`X-Carousell-Signature-256` HMAC 计算与验签、SSRF 内网 IP 拦截、2xx/4xx/5xx/超时状态分类；
* **通知幂等与部分失败不重发**：渠道 1 成功、渠道 2 失败时，下一 tick 仅重试渠道 2，渠道 1 命中账本不重发；`ASSUME_SENT` 不重发；
* **迁移幂等**：重复执行归属迁移不丢失 `last_checked_at`、不重复修改已归属行。
* **Mutation-check**：每条关键断言先故意破坏对应逻辑（如去掉 `owner_sub` 过滤、改坏 HMAC 拼接串、删掉账本渠道前缀），确认测试失败后再恢复，确保测试不流于形式。



### 4. 本机验证步骤

* **无 Docker 环境**：直接用 Python 3.11 运行 stdlib 单元测试套件（使用 `unittest.mock` 与本地临时 `http.server` 模拟 NocoDB REST API、Authentik OIDC 端点与 Webhook 接收端），并跑 `python -m pyflakes`（或语法/静态检查）。


* **有 Docker 环境**：本地 `docker compose build` 验证镜像构建成功、无 pip 依赖拉取，启动临时测试栈验证健康检查与 API 连通性。

### 5. DSM 部署步骤概述与回滚方案

* **部署步骤**：
1. 同步最新工作副本文件到 DSM 部署目录（注意构建上下文为实际目录文件，需同步后再 `--build`）。


2. 更新部署机 `.env`（填入 OIDC 客户端凭据、强随机 `SESSION_SECRET`、`WEBUI_BASE_URL`、管理员匹配配置等）。
3. 在 Authentik（`[https://auth.hoelee.com](https://auth.hoelee.com)`）创建 OIDC/OAuth2 confidential provider 与 application，配置回调 URI `https://<webui-domain>/auth/callback`，并做好用户/group 绑定。
4. 在 DSM 配置 nginx 反向代理将 `<webui-domain>` 指向 WebUI 监听端口（保留通配 SSL 与 `X-Forwarded-Proto: https`）。
5. 执行 `docker compose -f docker-compose.yml up -d --build`，观察 `carousell-monitor` 与 `carousell-webui` 健康状态；管理员首次 OIDC 登录后核对现有 watches / 过滤规则已完整归属且通知正常。


* **回滚方案**：
* 若出现严重问题，将工作副本与镜像切回 tag `pre-webui-20261216`（commit `869b75d`），停用/移除新增的 WebUI 容器与反代规则，恢复原 `carousell-monitor` 容器运行；已有 `Listings`、`Settings`、`IgnoredSellers`、`IgnoredKeywords` 数据与 `/data/sent_ledger.json` 均向前兼容，无需丢弃历史商品归档。



---

## Q9 — 风险、取舍与需要业主拍板的问题

### 1. 最容易出问题的 5 个风险点与缓解手段

1. **NocoDB 慢盘/锁等待导致 Web 请求或 Monitor tick 变慢**：
* 缓解：Web 读接口避免每次请求都全表扫描所有大表，必要处加短 TTL 内存缓存（写操作后主动失效）；Monitor 维持批量 PATCH 与现有超时预算，绝不让 Web 拖慢 `run_tick()`。




2. **多渠道引入后 `MAX_SEND_PER_TICK` 耗尽导致新商品积压延迟**：
* 缓解：按单次渠道发送计数的同时，合理设置 `MAX_SEND_PER_TICK` 与 `SEND_INTERVAL_SECONDS`，并在 `/dashboard` 展示待发队列长度。


3. **OIDC 回调与反代 HTTPS 协议不一致导致 Cookie 不下发或 `redirect_uri` 报错**：
* 缓解：强制以显式配置的 `WEBUI_BASE_URL` 拼接 `redirect_uri`，在 Authentik 精确登记该 URL，并核对 DSM nginx 转发头。


4. **多账号 `(owner_sub, product_url)` 去重改造时误判旧数据为新商品或漏抓**：
* 缓解：存量 `Listings` 统一迁移归属给管理员 `oidc_sub`；`load_seen()` 明确兼容 `(owner_sub, normalized_url)`，上线前先在测试/演练库验证。


5. **Webhook 目标地址误填内网服务地址引发 SSRF**：
* 缓解：默认开启私有/环回/元数据 IP 拦截，仅在显式开启 `WEBHOOK_ALLOW_PRIVATE_IP=true` 且明确知晓风险时放行。



### 2. 需要业主拍板的产品问题

1. **管理员查看他人设定的权限**：默认建议**只读查看**，确认是否完全只读，还是允许管理员在特定场景下代为修改/删除他人设定？
2. **每账号通知渠道数量与形态**：每个账号是否允许配置**多个** Webhook（以及多个 Telegram chat_id）？Webhook 是否需要支持自定义请求头（如 Bearer token）或仅需标准 HMAC 签名？
3. **Telegram Bot Token 归属**：是否继续使用全局一个 `TELEGRAM_BOT_TOKEN`（各用户填自己的 `chat_id`），还是允许个别用户自带 Bot Token？
4. **WebUI 子域名与端口**：对外使用的子域名（如 `carousell.hoelee.com` 或其他子域名）及 NAS 本机映射端口由业主指定。
5. **管理员识别方式**：以 `hoelee` 对应的 OIDC `email`（如 `me@hoelee.com`，实施时核对）还是 `sub` 作为管理员绑定依据？

### 3. 不应做的过度设计

* **不要引入第三方 Web 框架（如 FastAPI / Flask / Django）或前端打包工具链（Vite / React / Tailwind）**：违背仓库 `Python stdlib only` 规则，增加镜像体积、依赖供应链风险与维护成本。


* **不要在 Web 控制台里重做 NocoDB 的 Grid 表格编辑器**：`Listings` 浏览与复杂表操作已有 NocoDB 现成界面，Web 控制台聚焦“状态监控、Watch 管理、过滤规则、通知渠道、管理员日志”。


* **不要引入外部消息队列、Redis 或独立数据库**：现有 NocoDB + 本地 `/data` 文件已能满足规模与幂等需求，引入新中间件只会增加 NAS 运维负担。

---

## Q10 — 明确假设与冲突检查

以下为结合附件代码与部署描述核对后的关键不一致与需实测确认点：

1. **`monitor.py` 现有去重与 `search_title` 匹配细节**：
* 附件 `monitor.py` 中，`load_seen()` 目前是全表加载 `product_url` 去重，且 `send_pending_notifications()` 中判断 watch `notify` 开关时用的是 `notify_by_title.get(rec.get("search_title") or "", True)`。


* 在多账号下，若不同账号可能建同名 watch `title`，按 `watch_id`（或 `(owner_sub, url)`）匹配比仅按 `search_title` 更稳妥，改造时需一并对齐。


2. **NocoDB v2 API 批量更新与新增列行为**：
* 代码里使用了 `/api/v2/meta/...` 建表/建列与 `/api/v2/tables/{tid}/records` 批量 `PATCH`。实施时需在现有共享 NocoDB 实例上实测新增列（尤其是 `SingleSelect` 与 `LongText`）的读写字段名与返回结构，确保与现有 `bootstrap()` 风格一致。




3. **`docker-compose.yml` 中 `api.telegram.org` 的 `extra_hosts` IP**：
* 现有 `docker-compose.yml` 写了 `api.telegram.org:149.154.166.110`。若新增的 `carousell-webui` 容器也需要调用 Telegram 发送测试消息，应同样考虑网络与 IPv6/DNS 表现，避免超时。




4. **Authentik OIDC 具体配置细节（需实施时核对）**：
* 描述提到 Authentik issuer 形如 `[https://auth.hoelee.com/application/o/](https://auth.hoelee.com/application/o/)<slug>/`、token endpoint 要求 HTTP Basic、`hoelee` 对应 `me@hoelee.com`（实施时再核对）。实施阶段需核对实际 `client_id`、`client_secret`、claims 中是否包含 `email_verified` 与 `groups` 字段名称，以及 `redirect_uri` 在 Authentik 中的精确匹配规则。


5. **公开仓库合规检查**：
* 描述中提到的具体域名、邮箱、路径、容器名等仅作部署背景参考；写入公开仓库的代码、示例配置与文档中应全部使用占位符/环境变量，不硬编码真实主机名、个人邮箱或密钥。
