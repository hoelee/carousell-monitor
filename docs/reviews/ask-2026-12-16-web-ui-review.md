MARKER-WEBUIREV-1216

你是外部代码评审。请只做代码审核，不要重写实现。请对照附件里的策划答案（ans-2026-12-16-web-ui-plan.md）和本次实现（commit 1e3057b，上一提交 b80363a），逐条回答下面的问题。

环境前提（已实测）：
- 仓库 D:\dev\carousell-monitor，Python 3.11 目标镜像 python:3.11-alpine，stdlib only（无第三方依赖、无框架）。本机 3.14 也跑过，另用 ast.parse(feature_version=(3,11)) 检查全部 .py 语法通过。
- 两个容器同一镜像：carousell-monitor（monitor.py，出站轮询）与 carousell-webui（web.py，可选，127.0.0.1:${WEBUI_PORT:-8788}->8080）；共享 NocoDB v2 REST（base poqw1zjw3hnsk37，表由 monitor bootstrap 建/补列）；web 容器把 /data 只读挂载。
- 登录用 authentik OIDC authorization code + PKCE S256 + confidential client，服务端调 discovery/token(HTTP Basic)/userinfo，不验 ID token JWT 签名，只信 TLS 下的 userinfo；state/nonce/PKCE verifier 放 10 分钟签名 cookie。Session 是 HMAC 签名 cookie（cm_session，HttpOnly/SameSite=Lax，https 时 Secure）。
- Web 页面纯 SSR 中文 HTML，无 JS（CSP script-src 'none'），状态变更全 POST 表单 + csrf 隐藏字段 + 同源 Origin/Referer 检查；角色 admin/user；管理员可只读 view-as 其他 active 账号（写操作 403），普通用户跨账号按 ID 访问返回 404。
- 通知：每账号多通道 telegram（全局 TELEGRAM_BOT_TOKEN + 每行 chat_id）/webhook（POST JSON，X-Carousell-* 头，HMAC-SHA256(secret, f"{ts}."+raw_body)），每通道独立 ledger key，永久失败/重试/assumed_sent 状态机，NotificationLogs 仅管理员可看（/logs，/admin/logs 别名），支持 status/channel_type/owner/q 筛选与分页，LOG_RETENTION_DAYS 由 monitor 清理。
- 测试（本地假 NocoDB + 假 OIDC HTTP server + 本地 webhook server，真实 HTTP 端到端）：test_pagination.py 66 checks、test_notifications.py 72 checks、test_web.py 89 checks 全 PASS，pyflakes 0 告警；手工 mutation 2 条：去掉 owner 校验 → test_web 多项 FAIL；关闭 ledger 去重 → test_notifications 4 项 FAIL；之后已还原并 hash 校验。
- 附件：web.py（1775 行）、monitor.py（约 1990 行）、test_web.py、test_notifications.py、test_pagination.py、Dockerfile、docker-compose.yml、docker-compose.allinone.yml、.env.example、README.md、docs/ARCHITECTURE.md、docs/WEBUI.md、上一轮策划答案 ans-2026-12-16-web-ui-plan.md。

上一轮策划已落地清单：
- 已做：独立 web 容器 + 同 NocoDB 单一事实源；Users/IgnoredListings/NotificationChannels/NotificationLogs 表 + owner_id 迁移/回填；ADMIN_EMAIL 管理员绑定（未做 ADMIN_SUBJECT）；OIDC PKCE + signed cookie session + CSRF；管理员只读 view-as；多渠道 fanout + 渠道维度 ledger key + 部分失败/pending/日志/清理；webhook SSRF 校验 + HMAC 签名 + 测试发送；SSR 中文 UI（未做 /api/* JSON 接口、未做管理员操作审计落盘、未做 config_json 存渠道配置、未做 ID token JWT 验签）；日志筛选与 /admin/logs 别名是评审前补的。
- 未做/偏差：web.py 尚未在真实 authentik/Portainer 跑过（本地无 authentik 应用，NocoDB PAT 401 无法核 live schema）；compose 改动未部署；webhook 验证时 DNS 解析一次、实际 urlopen 再解析一次（可能存在 DNS rebinding TOCTOU）；ID token nonce 未校验（nonce 只在 authorize URL 和 cookie 里）；没有 rate limit / 登录失败计数；没有管理员操作审计；Telegram 仍是全局 token（每账号只能不同 chat_id）。

请逐条判断，一条一段，不要合并、不要为省篇幅少答（每条可长，尽量给具体文件/行号）：

Q1. 账号隔离与权限：逐条检查 web.py 的 GET/POST 路由、get_owned_record、ignored keywords（通过 watch 归属）、channel test/delete、admin view-as、/logs 管理员检查。是否还存在任何读/写/删他人 watch、过滤、关键词、渠道或日志的路径？普通用户能否通过参数篡改（owner_id/watch_id/account/page/query）越权？管理员 view-as 是否真正只读且退出逻辑正确？

Q2. OIDC / Session / CSRF 安全：检查 discovery 缓存、state/PKCE/authorize/callback、token exchange、userinfo、upsert_oidc_user（sub/email/role/active 匹配）、cookie 签名与过期、session 固定、open redirect、登录 CSRF、Origin/Referer 检查在反代（Host/X-Forwarded-Proto）下是否可靠；不验 ID token 只信 userinfo + TLS 对这种 confidential code flow 是否可接受，有什么必须补的？错误页/日志/重定向是否会泄漏 code、token、secret 或站内敏感信息？

Q3. NocoDB 数据模型与升级：检查 monitor.py 的 bootstrap（新表创建、旧表补 owner_id/watch_id、admin 行 seed、legacy rows 回填、legacy Telegram channel seed 只做一次、keyword watch FK 解析、nc_list_all 分页）。这些在已有生产 base（已有 Settings/Listings/IgnoredSellers/IgnoredKeywords）上重复启动是否幂等、顺序是否正确？NocoDB v2 API 的建表/列/单条/批量 PATCH/POST/DELETE 用法有无风险（null、类型、SingleSelect、Link 列、分页 >1000）？web.py 只读 schema 缓存、找不到表返回 503 的处理是否稳？

Q4. 多渠道投递状态机：检查 send_pending_notifications / channel_ledger_keys / channel_fail_key / channel_perm_fail_key / is_channel_delivered / dispatch_channel / send_webhook。是否存在重复发送、丢通知、卡死 pending、永久失败误判、部分成功后重发已成功渠道、MAX_SEND_PER_TICK defer 后重复、webhook 非幂等重试（assumed_sent）等问题？日志行是否完整、会不会把 secrets/full URL 写进去？清理旧日志是否安全（大批量、时区、0 天）？

Q5. Webhook 安全与 SSRF：validate_webhook_url 只解析一次 DNS 校验 IP，随后 send_webhook 用 urlopen 再次解析——若校验与连接之间 DNS rebinding 到 127.0.0.1/内网，是否有实际可利用窗口？HTTP 重定向是否会绕过？默认私网限制、WEBHOOK_ALLOW_PRIVATE_IP、userinfo/端口/非 http scheme 检查是否够？HMAC 签名输入和比较、timestamp 是否有 replay 风险？请给加固排序。

Q6. 部署/运维：docker-compose.yml 新增 carousell-webui（build、command、healthcheck、/data:ro、127.0.0.1 端口、env）与 docker-compose.allinone.yml 的 profile 设计是否能在 DSM/Portainer 安全上线？web 依赖 monitor 先建 schema、缺 env 退出、NocoDB/authentik 挂掉时的行为、Nginx 反代下 Host/Origin/cookie 的坑、健康检查（/healthz）是否合理？还有哪些上线前必须验证或修正的项？

Q7. 测试与漏项：这 227 条检查覆盖了什么、还缺哪些会真出事的断言（OIDC nonce/过期、CSRF Origin、日志筛选、迁移幂等、真实 NocoDB 语义、并发 web 请求、cookie 固定、删除 cascade、webhook DNS）？从 attachments 看不出来的地方告诉我该 grep 什么。

结尾请给一行：`必改: <只列会导致故障/安全漏洞的项，没有就写「无」>`，其余按 `建议:` / `不成立:` 标注。
