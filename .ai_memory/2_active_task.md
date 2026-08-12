# 当前任务

> Updated at: 2026-08-12 CST
> Verified against: branch `master`, HEAD `f2c51b816910007fe143e14626bba5cbac7cb0de` + 未提交工作树 + 最新 RUNNING Zeabur deployment

## 已完成：模型兼容与独立搜索模型适配

- 用户在账号与并发任务闭环后另行授权模型请求兼容改动，并明确“所有支持 thinking 的模型默认开启”。当前策略为：普通兼容模型默认显式 HIGH；`gemini-3.1-flash-image` 默认 MINIMAL；`gemini-2.5-*` 与 `gemini-3-pro-image` 省略不兼容的可配置 thinking-level wire，由模型上游保持动态/固定 thinking 开启，并非关闭思考。
- 图片模型已切换到稳定 ID。`gemini-3.1-flash-image-preview` 与 `gemini-3-pro-image-preview` 不再列出；稳定 `gemini-3.1-flash-image`、`gemini-3-pro-image` 已分别通过 OpenAI Images 真实生图，Pro 也通过 Gemini `responseFormat.image` 原生路径。
- Flash Image 能力表为14比例×4档共56个精确像素组合；Pro Image为10比例×3档共30个。无最近邻静默转换；Pro 512、超长比例和 Image Search 均在本地返回HTTP 400。生产 AI Studio 对 Flash `21:9/512` 的实际输出为 `784x336`，因此它是 canonical size；Google 文档值 `792x168` 只保留为精确兼容输入别名，二者都选择同一比例/档位。
- 12个支持搜索的基础模型各有一个 exact `-search` 公共 ID。基础 ID 不注入且拒绝 Search/Maps/URL Context；`-search` 固定注入一次 Web Search，拒绝显式搜索开关、空 tools、`tool_choice=none` 等冲突。capture/template cache 与最终 wire 只见基础 ID；三协议同步/流式响应和统计保留公共 alias。公开目录共26个唯一 ID（14 base、12 search；live/TTS 无 alias），UI不再发送旧搜索开关，CLI `--search` 只映射到 alias。
- 最终部署 `6a7c130b408580a2d37eaba0` 已 RUNNING；7个核心 routing/wire/client 文件与本地 SHA-256 一致。真实验收为2.5 Pro文本、文本搜索 alias、Flash Image搜索 alias、Pro Image搜索 alias全部HTTP 200且结果有效；Flash `784x336` 实际输出严格为 `784x336`。部署后10并发×5轮共50/50有效HTTP 200，每轮服务端峰值严格为`in_flight=10`，结束后`ready/managed/target=10/10/10`、`in_flight=0`。
- 本次没有修改自动登录/Profile/RuntimePool。经明确授权只增加模型级 routing、thinking、图片能力与最终wire canonicalization；capture/replay/streaming 的请求次数、账号选择和重试语义保持不变。

## 已完成：控制台账号页与明文凭据清单

- 用户明确取消凭据加密：控制台必须明文显示密码与 2FA，便于人工核对账号状态。凭据以 0600 明文存于 `data/accounts/<id>/credentials.json`。
- 新增 `/admin/accounts` 控制台面（解析预览、批量导入、卡片、编辑、删除、手动登录），同时接受 `X-Management-Key` 与既有 API Key；`/management` 保持不返回明文。
- 导入默认立即排队登录（`auto_login`，可在弹窗关闭），另有 `POST /admin/accounts/login-batch` 批量补登录；并发受 `AISTUDIO_ENROLLMENT_CONCURRENCY` 限制，超出只排队。
- 冷热池口径必须分开报告：登录成功=已激活=冷库存（磁盘有 Profile）；热池只有 `AISTUDIO_RUNTIME_TARGET` 个运行时，supervisor 每 30 秒补位，热池满时新激活账号一直等待。本轮只在界面解释，未改调度。
- 按账号用量统计只观察既有租约生命周期，不参与调度、重试或账号选择；请求语义仍冻结。

## 一句话现状

原版账号/Profile请求生命周期保持冻结；模型兼容和独立 `-search` 公共模型已上线，基础 ID 默认离线，alias 固定 Web Search，并已通过2.5 Pro、两种搜索图片、文本搜索及10并发门禁。生产维持 `ready/managed/target=10`。`ais` 130 个源账号已全部形成远端 generation：75 active、55 candidate-only、no-generation=0；119/130 已完成自动登录并保存非空认证状态，其中75 active、44 candidate-only。其余11个均为candidate-only：用户已明确允许跳过其中10个需要人机/人工验证的enabled账号，另1个源账号disabled。正式 coordinator 已停止并禁用。

## 当前目标与硬边界

- 最终目标：`ais` 文件夹 130 个账号形成可审计 persistent Profile 库；服务保持 10 个 hot runtime 并接受真实 10 并发。
- 当前无进行中的生产改动；后续自动上号工作只改账号固定代理、persistent Profile、candidate/active 生命周期、补号队列、失败重试、Runtime 容量外围与 Profile readiness 的安全诊断。
- 默认冻结：`gateway capture/replay/streaming`、三协议 handler、模型请求次数与重试语义。本轮用户明确授权的 model routing/thinking/image/wire canonicalization 例外已完成；后续再改仍须重新授权。
- 禁止：创建/导入/选择 Google Project/API key；禁止把账号、密码、TOTP、恢复邮箱、代理、Cookie 或 key 写入日志、Git、记忆或报告。

## 已完成并实测

### 原版请求语义与 10 并发

- capture/replay/streaming、domain errors及三协议请求生命周期保持上游HEAD行为；wire与OpenAI/Gemini规范化仅包含本轮明确授权的thinking、图片模型能力及上游400映射。
- Runtime binding 只负责租约；只有上游原本的 429 路径可换账号，Auth/5xx/普通异常不会跨账号重试。
- 最新部署最终验收：10 并发 × 5 轮，50/50 HTTP 200 且非空；每轮服务端峰值 `in_flight=10`，每轮前后均为 ready10。
- 当前生产 `/ready=200`，`ready_runtimes=managed_runtimes=target_runtimes=10`，无 OOM/session-limit 证据。

### 批量补号与库存

- 源账号 130/130 identity 唯一、凭据/TOTP/恢复邮箱结构有效、代理精确独占绑定；100 HTTP、30 SOCKS5。
- durable coordinator 已实现 retry exhaustion、从未出现账号优先、phase-local proxy scheme/inflight，以及 `remote_unseen_only` 稳定 inventory 护栏。
- 最新远端聚合：130 accounts = 75 active + 55 candidate-only；全部 generation Profile 目录非空，no-generation=0。
- generation 专属认证状态审计：active 75/75 有合法对象、非空 cookies/origins；candidate-only 44/55 有合法对象、非空 cookies/origins；剩余 11/55 auth 缺失。原 5 个 rotation-proven/manual 账号已通过本地目标 Linux builder 的 Cookie seed、结构化身份核验、完整重启探针、schema2 加密 bundle 导入与远端 CAS 激活，不能再计入未登录集合。
- 正式 coordinator 已停止；本机配置为 `enabled=false`、`remote_unseen_only=true`、`allowed_proxy_schemes=[]`，本机无残留 coordinator 进程。

### 自动登录与 Profile builder 收口

- 自动登录已对齐 Aistudio 的 Google hydration、`#identifierId`、70ms 顺序输入、page-level Enter、4.5s settle，并处理 stale identifier URL、DOM successor 与一次有界 Next fallback。
- Cookie refresh、builder CLI、persistent login 与 ProfileProbe 只输出固定安全阶段码；账号/DOM/URL/异常正文不进入日志。
- 不同 HTTP 样本已证明 fresh Cookie、自动登录、persistent Profile、storage state 与完整重启均可完成。
- 未晋升候选的最终安全分类细化到 `restarted_profile_probe_generate_botguard_failed`。该失败落在冻结的原版 BotGuard/capture 请求路径；本轮未修改请求实现。
- 所有失败后的 Docker container、volume 和临时目录均已清零；未上传失败 bundle，生产 hot10 不受影响。

### 未保存认证状态账号的分层恢复结果

- 部署安全 `error_detail_code` 传播后，对 15 个 enabled/missing-auth 账号做最多 2 并发、每账号 18 分钟、波间双读复核的真实重试。
- 首轮精确结果：`manual_challenge=10`、`captcha=1`、`one_time_code_required=1`、`login_timeout=2`、`login_navigation_failed=1`；成功 0。
- 对 3 个 retryable 账号再次重试，仍精确复现两个 timeout 与一个 navigation failure；不再盲目消耗登录尝试。
- 对照 Aistudio 补齐葡语 Try-another/recovery 与逐 selector 可见性后，只重试对应 held cohort，结果仍为 10 个 manual challenge、2 个 timeout、1 个 navigation failure，成功 0；因此 locale/隐藏首 selector 不是根因。
- 第 16 个源账号为 disabled，自动流程从未绕过该状态。
- 重试 runner、armed control 文件和远端 queued/running job 均已清零；最新只读复核仍为 ready10。
- Bundle schema 已升级到2，并把 exact build readiness 放入 AES-GCM 认证 manifest；在线 import 拒绝 schema1。blocked bundle 只能保留 candidate，AccountStore 激活入口再次 fail-closed。
- 5 个具有 Aistudio rotation 成功证据的 manual cohort 已严格逐号执行；5/5 登录、导出、远端 fresh probe、激活成功。生产因此从 70 active / 114 authenticated 推进到 75 active / 119 authenticated。
- 剩余 11 个：5 个保留了本地0600 `manual_challenge` 证据；另5个 enabled 历史总类为 captcha1、非TOTP one-time-code1、login-timeout2、navigation-failed1（部署重启后逐IDjob历史不可恢复）；另1个 disabled。
- 剩余11中仅2个有可严格解析的历史 Cookie；已严格逐号实测并分别稳定落为 `manual_challenge`、`login_timeout`，均在本地builder阶段停止、未上传。两者已写入本机0600 opaque尝试账本，不再重复消耗。

## 当前阻塞与判断

- 44 个 candidate-only 已保存认证状态，但原版重启探针在 BotGuard generate 阶段失败；不能在用户明确边界下通过修改 gateway/capture/replay 来强行激活。
- 11 个 candidate-only 尚未保存认证状态；其中1个disabled不可绕过。剩余10个不能再用相同 remote-credentials 路径盲重试。
- 两个历史Cookie账号已完成隔离canary但未恢复；其中一个再次确认manual challenge，另一个再次确认login timeout。历史逐ID证据不足使纯no-submit retryable preflight安全关闭，不能猜账号。
- 用户明确“人机号直接跳过”。本机headed/VNC会话已中止并彻底清理；10个enabled missing-auth账号已写入ignored、0600、仅opaque身份的原子账本，状态为 `skipped_human_verification`，不会再被私有headed selector选中。第11个仍是源账号disabled。
- candidate-only 不是 serving readiness；交付时必须分别报告 generation、认证状态和 active 三个口径。

## 下一步

1. 当前库存维持130 generation、119 authenticated、75 active三口径；10个人机验证账号按用户授权跳过，1个disabled，不得误报为已登录。
2. coordinator继续disabled且`remote_unseen_only=true`；恢复任何批处理前必须重新做稳定inventory审计。
3. 生产deployment `6a7c130b408580a2d37eaba0`已通过模型真实调用、ready10和10并发×5轮验收；后续变更需重复同一门禁。
4. 不创建Project/API key，不修改gateway/capture/replay/协议请求语义。

## 已排除

| 路径 | 结论 |
|---|---|
| 修改 Hook/capture/replay/协议重试 | 越界且无必要；始终保持上游原版语义。 |
| 创建/导入 Project/API key | 未授权，且 headed 真人生成成功已否定其为统一前提。 |
| 130 浏览器常驻 | 错误；130 是磁盘 Profile 库，hot runtime 固定 10。 |
| 直接复制 Windows/Roxy Profile | 浏览器/OS/指纹不兼容；只允许目标 Linux runtime 内创建 Profile。 |
