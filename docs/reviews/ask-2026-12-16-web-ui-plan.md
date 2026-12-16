MARKER-WEBUIPLAN-1216

# carousell-monitor 网页控制台 + OIDC 多账号 + Webhook 通知 策划单

这是一张**策划 / 方案设计单**，不是代码评审单。只做方案设计与实施计划，不要写代码。请用中文回答。

## 0. 背景与已附上的资料

附件是 `carousell-monitor` 仓库的当前代码与文档（公开仓库，Python 3.11 stdlib-only 的单进程轮询程序）：

- `monitor.py` — 全部逻辑：每 tick 读 NocoDB `Settings` 表的 watch 列表，按各自 interval 抓 Carousell 搜索页，解析 Redux JSON，去重后写入 `Listings`，然后给新商品发 Telegram 通知，写 `/data/health.json`。
- `healthcheck.py` / `Dockerfile`
- `docker-compose.yml`（生产：monitor only，加入已有 `bridge_hoelee` 网络）/ `docker-compose.allinone.yml`（全新安装：NocoDB + monitor）
- `.env.example`、`AGENTS.md`、`README.md`
- `docs/ARCHITECTURE.md`、`docs/OPERATIONS.md`、`docs/NOCODB-SETUP.md`、`docs/TROUBLESHOOTING.md`、`docs/TELEGRAM-SETUP.md`
- `test_pagination.py` — stdlib 回归测试

### 当前运行事实（不在公开仓库里的部署资料，供你设计时参考）

- 部署在 Synology DSM NAS 的 Docker Compose 栈里：工作目录 `/volume1/docker/carousell-monitor`，容器名 `carousell-monitor`，网络 `bridge_hoelee`（external），命名卷 `carousell-data:/data` 存 `health.json`、`alert_state.json`、`sent_ledger.json`。
- NocoDB 不是本栈起的，是 NAS 上已有的共享实例（Portainer stack 130，MySQL/MariaDB 后端）：容器名 `nocodb`，内网地址 `http://nocodb:10380`，base 名 `Carousell`。本仓库用 env `NOCODB_URL` / `NOCODB_TOKEN` / `NOCODB_BASE_ID` 连接，绝不重建 NocoDB。
- 公网/内网域名统一走 DSM 自带 nginx 反向代理（`*.hoelee.com` 子域名 → 本机某个监听端口，SSL 通配证书）。新服务可以自己发布一个本机端口，再配一个子域名。
- 已有 authentik 单点登录实例：`https://auth.hoelee.com`。它支持创建 OIDC/OAuth2 confidential provider：
  - issuer 形如 `https://auth.hoelee.com/application/o/<slug>/`，discovery 在 `<issuer>/.well-known/openid-configuration`；
  - token endpoint 实测要求 HTTP Basic（`client_id:client_secret`）；授权码 + refresh_token。
  - 登录用户有自己的 username / email / groups（`hoelee` 即业主本人，email `me@hoelee.com`；此 email 在实施时再核对）。
  - 应用有「group 绑定」控制哪些 authentik 用户能登录该 app。
- 仓库是 public（GitHub + Gitea），铁律：secret / 主机名 / 路径不进 tracked tree，一切通过环境变量；`.env` 在部署机上。
- 本次开工前已打回滚点 tag：`pre-webui-20261216`（commit `869b75d`）。

### 当前 NocoDB 表（由 monitor.py 的 bootstrap 维护，列名就是 API 的 JSON key）

- `Listings`：`product_url`（URL，去重键）、`title`、`price`（Decimal）、`condition`（SingleSelect）、`image_url`、`image`（Attachment）、`seller_name`、`seller_url`、`search_title`、`search_url`、`listed_at`、`first_seen_at`、`notified`（Checkbox）、`skip_notify`（Checkbox）
- `Settings`：每行一个 watch：`title`、`url`、`enabled`（Checkbox）、`notify`（Checkbox）、`check_interval_minutes`（Number）、`last_checked_at`（DateTime）
- `IgnoredSellers`：`seller_name`（目前全局生效，对所有 watch）
- `IgnoredKeywords`：`keyword` + `watch`（LinkToAnotherRecord → Settings；另有自动生成物理外键列），大小写不敏感匹配标题，目前 per-watch，命中仍归档但不通知

现有通知流程要点（改多租户/多通知方式时不能破坏）：

1. 首次 seed：watch 的 `last_checked_at` 为空时，抓到的新商品以 `notified=true` 静默归档，以后才发通知。
2. `load_seen()` 一次性从整张 `Listings` 读所有 `product_url` 作为全局去重集合（注意：目前是全局去重，不区分账号）。
3. `send_pending_notifications()` 读取所有 `notified=false` 的行；先查 `/data/sent_ledger.json` 幂等账本（key 为 `id:<Id>` 和 `url:<normalized product_url>`，防止 Telegram 发出成功但 PATCH 超时时下一 tick 重发）；再应用忽略卖家 / 忽略关键词 / watch 的 `notify` 开关；然后逐条发 Telegram（图 + caption，失败降级 URL 再降级文本），每条发送后立即把 key 写入账本并快照落盘，最后把 `notified=true` 批量 PATCH 回 NocoDB。每 tick 最多发 `MAX_SEND_PER_TICK=15` 条，间隔 `SEND_INTERVAL_SECONDS=1.5`。
4. `alert_on_health()` 连续失败 `ERROR_ALERT_AFTER` 次后给管理员 Telegram 告警、恢复时发一条恢复通知。
5. NocoDB v2 records API 单页最多 1000 行 —— 所有表读取必须用分页 helper（`nc_list_all`），不能用单次 `limit=1000`。
6. 更新 watch 的 `last_checked_at` 和批量通知标记时走批量 PATCH（慢盘上写放大是历史事故）。
7. 监控状态目前只写容器内 `/data/health.json`；容器 HEALTHCHECK 读它。

## 1. 业主的新需求（原文要点）

1. **加一个网页控制台**：
   - 网页查看监控状态；
   - 添加、删除监控的链接（watch）；
   - 管理「无视哪些产品」之类的过滤设定等等（现有忽略卖家 / 按 watch 忽略关键词 / 可能还要能忽略指定商品等，你给完整设计）。
2. **多种通知方式**：现在只有 Telegram，要加 **webhook** 方式（可能还要支持每个账号配置多个通知渠道/多个 webhook；给设计）。
3. **登录走 OIDC，支持多个账号，账号之间隔离设定**：每个用户只能看到/操作自己的 watch、过滤规则、通知渠道与设定，不能看或改别人的。
4. **现有设定归到一个绑定 hoelee OIDC 账号的账号，这个账号是管理员**，管理员可以选择查看其他人的设定（"选择看"——请给出权限矩阵建议：只读查看还是可管理；默认建议只读，避免管理员误改）。
5. **通知发送 log**：每条通知的发送记录（哪个商品、哪个渠道、成功/失败、错误等）单独一个页面，**只有管理员能看**。
6. 现有单账号功能的默认行为与 Telegram 通知不能被破坏；现有所有 watch 和过滤设定迁移给 hoelee 的管理员账号。

## 2. 硬约束与已有工程习惯

- **Python stdlib only** 是这个仓库的明确规则（`AGENTS.md`），不要为了 Web 框架引入 pip 依赖；如你强烈认为必须引入第三方依赖，请单独一节说明理由、最小替代方案与不引入时怎么做。倾向：web 服务也用 stdlib（`http.server` / `urllib` / `hmac` / `hashlib` 等）。
- 生产 compose 是 `docker-compose.yml`（单 monitor 服务）；可新增 web 服务容器（同仓库构建，build context 同一目录），但不要破坏 `docker-compose.allinone.yml` 给新用户的安装体验。
- 不要改动 NocoDB 实例本身、不要碰 base 之外的表；schema 变更必须幂等（重启/重复执行安全），并兼容已有数据。
- 所有 NocoDB 读取必须分页；写操作尽量批量；监控主循环在慢盘上不能因为新增功能被拖死。
- 通知幂等是事故后加固过的：**绝不能因为新增渠道、重试或双写造成同一商品重复通知**。多渠道路由/部分失败要与现有 `sent_ledger.json` 和 `notified` 标记兼容，并给出清晰状态机。
- Repo 是 public：tracked 代码里不得出现真实主机名、路径、账号、secret。`SECRETS.example.md` 是模板；真实配置在部署机 `.env`。
- 网页服务部署在 DSM 上、经 DSM nginx 子域名对外（与 authentik 同机），需要 OIDC 登录回调；网页本身不直接对公网裸奔，要有会话安全设计。
- 网页控制台技术栈保持朴素可维护：服务端渲染 HTML 或轻量 JS 均可；不要求前端构建链。

## 3. 请在回答中按以下编号给出完整策划方案

**Q1 — 总体架构与进程拓扑**：web 控制台放独立容器还是合进 monitor 容器？两者怎么共享状态（NocoDB、`/data` 卷的 health.json、是否新增表）？web 写 NocoDB 后 monitor 如何感知（现有每 tick 重读 Settings，是否足够）？并发/写冲突怎么处理？给出推荐的 compose 服务、端口、网络、卷、环境变量清单。

**Q2 — 数据模型与迁移**：给出每张表（新建或给现有表加列）的完整定义：字段名、NocoDB 类型、关系。至少覆盖：账号/用户表、watch 的归属、忽略卖家/关键词/指定商品、通知渠道（Telegram chat_id / webhook URL / secret 等）、通知发送日志。重点回答：
- 现有 `Settings` 行如何一次性、幂等地归属给 hoelee 的管理员账号（`last_checked_at` 等既有字段不能丢）；
- `Listings` 的 `search_url`/`search_title`/全局 seen 目前不区分账号，多账号后两个用户监控同一搜索或同一商品怎么隔离？给出 (owner, product_url) 这类去重与现有数据的兼容方案；
- 删除 watch 时关联的 ignored keywords / 历史 listings 怎么处理；
- 管理员查看其他账号设定时数据怎么查（按 owner 过滤的 API 设计）。

**Q3 — OIDC 登录与会话/权限设计（stdlib）**：arthentik OIDC 的授权码流程怎么用纯 stdlib 实现（discovery、state/nonce、PKCE 是否必要、token 交换 HTTP Basic、userinfo 取 claims）；第一个用户/管理员如何绑定（环境变量指定 admin email 还是 sub？OIDC 账号首次登录自动建账号？）；cookie session 用什么签名方案（HMAC? 有效期/刷新/logout?）；CSRF 防护；权限矩阵（普通用户 vs 管理员，管理员 view-as/切换账号怎么在 API 层强制校验，绝不能靠前端隐藏）；OIDC 客户端凭据和 session key 放哪里。

**Q4 — 通知渠道抽象与 Webhook 协议**：如何把现有 Telegram（目前 token/chat_id 走 env）升级为「每个账号可配多个渠道」；Telegram 渠道是继续用全局 bot token + 每账号自己的 chat_id，还是如何；webhook 的请求体 JSON schema、请求头（签名算法/HMAC、时间戳、事件类型、重试与超时）、成功判定、是否支持多个 webhook / 启用停用 / 测试发送；多个渠道部分失败时 `notified` 标记和 `sent_ledger.json` 怎么改（例如 key 加 channel id），如何保持不重发；`MAX_SEND_PER_TICK` 与发送节流怎么分配；健康告警是否也走渠道/或只保留管理员 Telegram。

**Q5 — 通知日志**：日志表字段、写入时机（成功/失败/跳过/assumed-sent 都记吗）、保留策略/清理、管理员页面的筛选/分页设计；敏感信息（webhook URL/secret、chat_id）在日志里如何脱敏；与现有 `sent_ledger.json` 的关系。

**Q6 — 网页 UI 页面与后端 API**：列出一份完整的页面清单和 REST/JSON API 端点清单（方法 + 路径 + 权限 + 请求/响应要点）：登录/登出/回调、监控状态页（health.json 字段、每 watch last_checked_at、最近错误等）、watch 增删改（URL/标题/interval/enabled/notify 的校验规则，如必须 Carousell 搜索 URL、interval 最小值）、过滤规则管理、通知渠道管理与测试、通知日志页（管理员）、管理员查看其他账号设定的切换方式。页面风格要求简洁、移动端可用、中文界面（或说明是否需要 i18n）。

**Q7 — 安全审查点**：列出此设计里必须处理的威胁与控制点：webhook URL 导致的 SSRF（内网地址限制？）、secret 存储与回显、CSRF/XSS/点击劫持、OIDC state/nonce/replay、cookie 属性、会话固定、越权访问（IDOR：普通用户改 watch/channel Id 访问别人的数据）、管理员 view-as 的审计、暴力/速率限制、TLS 终止在 DSM nginx 时的转发头信任、日志脱敏等。给出每项的具体做法。

**Q8 — 实施计划、测试与部署**：分阶段任务（每阶段改哪些文件、新增哪些文件，先做什么后做什么）；新增环境变量（名字、默认值、进 `.env.example` / compose / README / ARCHITECTURE 的同步清单）；对现有 `test_pagination.py` 的风格要新增哪些 stdlib 测试（多租户隔离、OIDC mock、webhook 签名、幂等/不重发、分页、迁移幂等），如何做 mutation-check；本机验证步骤（无 Docker 时/有 Docker 时）；DSM 上部署步骤概述（同步工作副本文件、compose rebuild、DSM nginx 子域名、authentik 创建 OIDC provider + group 绑定 + redirect URI、首次登录管理员绑定、现有数据迁移验收）；回滚方案（tag `pre-webui-20261216`）。

**Q9 — 风险、取舍与需要业主拍板的问题**：列出你认为最容易出问题的 5 个点与缓解手段；任何需要业主决定的产品问题（例如管理员能否改别人数据、一个账号能否有多个 webhook、Telegram 是否只给管理员、UI 语言、域名等）；以及你认为不应做的过度设计。

**Q10 — 明确假设与冲突检查**：指出我在上面描述中与附件代码不一致或需要实测确认的地方（如果有）。

请给出一份可以直接照着实施的具体方案：命名、字段、端点、状态机都写清楚，避免只给抽象原则。再次强调：只做策划，不写实现代码。
