# 项目核心记忆

> Memory schema: 2
>
> 本文件只保存高优先级规则、稳定边界和记忆索引。详细记忆按 `.ai_memory/docs/README.md` 查阅。

## !RULES

- [认证材料] 任何记忆、日志摘要和提交中都不得保存真实 Cookie、Profile 凭据、API Key、密码或账号映射；否则会把可登录材料扩散进 Git。只写 `[REDACTED]` 或匿名别名，详细设计见后续账号自动化专题。
- [项目隔离] 本仓库是 AI Studio **Playground** 反代；不得把同服务器上的 Build 反代项目、服务 ID、域名或运行配置当成本项目复用，否则会覆盖错误服务。部署身份记录见 `CLAUDE.md`。
- [补号判定] 文件存在、上传 200、`/health` 200、`/v1/models` 200 或 Cookie 尚未到期都不能标记补号成功；必须完成结构化身份校验、Playground Hook/BotGuard 和低成本真实推理，并在 Profile 重启后复验。
- [Profile 安全] 不得用本地 Mac/Roxy Profile 或新 auth 直接覆盖生产 active Profile；任何迁移或重登只能进入隔离 candidate generation，验证后原子激活并保留回滚点。
- [请求层默认冻结] 上号、自动登录与 Profile 任务不得顺带改写请求语义。本轮经用户单独明确授权的模型 routing 例外已完成：基础模型 ID 永不默认联网；联网只能使用 exact allowlist 的 `-search` 公共 ID；alias 只启用 Web Search，最终 AI Studio wire 必须发送基础 ID。以后再改 capture/replay/streaming/wire 或协议语义仍须重新获得明确授权。详情：`.ai_memory/2_active_task.md`。

## 接手顺序

1. 读 `.ai_memory/2_active_task.md`。
2. 读本文件。
3. 按 `.ai_memory/docs/README.md` 进入相关专题。
4. 需要历史原因时再查 archive context、work log 和归档索引。

## 记忆地图

- 详细记忆入口：`.ai_memory/docs/README.md`
- 当前架构与真实请求链：`.ai_memory/docs/topics/project-architecture-and-flow.md`
- README 逐节复述与运维差异：`.ai_memory/docs/topics/readme-and-operations.md`
- 自动登录、Profile 与自动补号设计：`.ai_memory/docs/topics/automatic-account-replenishment.md`
- 历史归档：`.ai_memory/docs/archive/README.md`

## 项目形态

- 项目定位：将 Google AI Studio Playground 的已登录浏览器请求转换为 OpenAI、Gemini 与 Anthropic 兼容 API。
- 主要仓库或目录：当前仓库根目录；对照项目位于同级 `谷歌自动上号` 与 `Aistudio` 目录。
- 当前运行环境：本地 macOS 工作区；生产部署在 Zeabur 独立项目 `aisplayground`。

## 稳定边界

- 运行需要真实浏览器会话与 Google 登录态，普通 API Key 不能替代浏览器认证材料。
- 生产账号状态必须持久化在 `/app/data`；Zeabur 部署身份与重部署命令以 `CLAUDE.md` 为准。
- 当前代码与运行状态是最终事实；跨项目方案只作为候选，必须按本仓库的数据模型和生命周期重新验证。
- 默认 Runtime 是 CloakBrowser Chromium persistent context；非空 `profile/` 是认证事实源，`auth.json` 只给空 Profile 做一次播种。
- 新补号路径已经接入独立 management plane：凭据只在 enrollment job 生命周期内短暂存在，登录直接写入 candidate persistent Profile；通过两轮 fresh-runtime 真实生成探针后才 CAS 激活，失败保留 active/previous 回滚点。
- 本地“谷歌自动上号”可复用账号池、代理/TOTP、登录挑战和任务编排；Roxy `dir_id` 不是可上传的 Profile 目录。
- 登录、持久 Profile、稳定指纹、sticky 代理、探针与推理应发生在同一最终消费环境；Cookie/storageState 只能作为过渡 cold seed。
- serving 数据面已改为 RuntimePool：每个槽拥有独立 AIStudioClient、BrowserSession、persistent context、executor 和代理 forwarder；请求通过 ASGI/ContextVar 租约固定到单槽，generation 热替换先探针、再原子 admission、最后 drain 旧槽。
- `/health` 只表示进程 liveness；账号 readiness 必须验证身份、页面、Hook、BotGuard、真实 replay 和重启后复验。
- 匿名账号 ID 由本地与远端共享的 32-byte identity key 对 canonical Gmail 做 HMAC；远端账号元数据不保存邮箱。identity marker 会拒绝在已有未知账号卷上静默换 Key。
- 每个账号必须使用自己绑定的 sticky 代理；带认证 HTTP/SOCKS5 通过仅监听 loopback 的 forwarder 转换，禁止在 Zeabur 直出作为缺省回退。
- 130 个账号是冷/热库存，不是 130 个常驻浏览器。10 个真实并发至少需要 10 个 serving 会话；若补号同时运行，建议许可证覆盖 11 个 CloakBrowser 会话，并保持 Zeabur 单副本。

## 高风险排障索引

- 自动登录、Profile/Cookie 生命周期：`docs/topics/automatic-account-replenishment.md`
- Playground 请求、账号切换和双层模板缓存：`docs/topics/project-architecture-and-flow.md`
- README 与源码/Zeabur 运维差异：`docs/topics/readme-and-operations.md`
- Playground 与 Build 反代适配边界：`docs/topics/automatic-account-replenishment.md` 的“已有骨架”和“必须先修”章节。

## 协作偏好

- 自动化方案优先形成可验证、可回滚的分阶段实施计划，不直接搬运另一个项目的认证材料。
- 设计稿必须显式标记 `proposed`，不得把未实现的 generation、probe 或 job API 写成当前能力。
- 跨项目调研默认只读，不查看真实 `data/`、auth/Profile、Cookie、`.env` 或密钥文件。
