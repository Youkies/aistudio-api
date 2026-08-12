# 阶段认知归档

> 本文件记录阶段性认知演变、关键决策和必要因果证据。完整排查流水在 `3_work_log.md`，详细记忆在 `docs/`。

<!--
建议记录块：

## YYYY-MM-DD — <阶段或决策标题>

- 起点：最初目标、约束或判断。
- 演变：哪些关键证据改变了方向；只保留解释决策所需的失败证据。
- 决定：最终选择及原因。
- 验证：如何确认结果。
- 通用模式：换个场景仍可识别的教训。
- 详细指针：work log、topic、commit 或日志路径。
-->

## 2026-08-10 — 从“本地 Profile/Cookie 上传”转向同环境持久 Profile

- 起点：用户希望本地自动登录后获取 Profile 上传到 Zeabur，并指出 Cookie 已确认会很快失效。
- 演变：源码审计确认 Roxy 只暴露 `dir_id` 和调试连接，没有可给 CloakBrowser 使用的 Profile 导出；Mac/Roxy 与 Linux/CloakBrowser 的 OS、浏览器、指纹、加密和代理出口也不一致。当前 Playground 虽已有 persistent Profile，但登录仍在临时 Context，只导出 storageState；非空旧 Profile 又会忽略新 auth。
- 决定：生产主链路采用“最终 Zeabur 环境内直接登录 candidate persistent Profile → 结构化身份与真实推理探针 → 重启复验 → staged 激活与回滚”。本地自动上号只做账号池、代理/TOTP、挑战 UI 和 durable 任务控制；结构化 auth state 推送仅保留为短期 cold seed。
- 验证：逐项对照 AISPlayGround、`谷歌自动上号` 和 Aistudio Build 方案的登录、Profile、Cookie、轮换和 readiness 代码/文档。
- 通用模式：浏览器认证迁移中，认证产物“能复制”不等于生命周期可持续；成功判据必须落在最终消费环境的真实业务探针上。
- 详细指针：`.ai_memory/docs/topics/automatic-account-replenishment.md`、`.ai_memory/3_work_log.md`。

## 2026-08-11 — 从“强化请求探针”收回到“只改上号/Profile”

- 起点：为确保 candidate Profile 真实可用，工作树开始强化 capture/replay、要求 native bootstrap 200、增加 403 分类，并进一步改造协议与 Runtime 请求路径。
- 演变：远端自动 probe 反复 403，一度错误归因为 Project/API Key；随后同账号在重启后的 Camoufox plain headed Profile 中通过 VNC 手工生成成功。严格 A/B 又证明 Playwright 自动触发无论有无 hook 都 403，而用户在有无 hook 的页面均可 200。审阅上游 HEAD 后确认原版 bootstrap 只为取得 BotGuard service/请求模板，不要求引导请求 200。
- 决定：用户明确要求只改上号和自动登录。请求层改动被认定为越界，必须精确恢复上游原版语义；登录/Profile/补号只作为外围生产者，最终用原版 API 黑盒验收。
- 验证：VNC 两次手工 200、三种 Playwright 自动触发 403；上游 HEAD 静态调用链确认 bootstrap 不校验响应状态。未执行任何 Project/Key 外部变更。
- 通用模式：为认证生命周期增加 readiness 时，不能顺手重写消费者协议；先保持消费者为黑盒，否则会把新校验制造的失败误当成账号失败。
- 详细指针：`.ai_memory/3_work_log.md`、`.ai_memory/2_active_task.md`。

## 2026-08-12 — 补齐 Profile 库并完成最终并发验收

- 结果：远端 130 个账号记录全部具备 generation，其中 70 active、60 candidate-only；generation auth 聚合证明 114 个已完成登录并保存认证状态，16 个尚未完成登录。最新部署 10 并发五轮 50/50 成功，ready10 保持稳定。
- 判断：generation 存在不等于登录完成，保存 auth 也不等于 serving readiness；candidate 不得表述为“已可用”。
- 决定：coordinator 停止并禁用；44 个已认证 candidate 的失败定位到冻结请求层 BotGuard generate probe，不修改原版请求语义；16 个未认证 candidate 只在登录/Profile 范围重试。
- 验证：管理 inventory、容器内 generation/auth 聚合、最终 10×5 黑盒并发；所有输出仅为计数和静态分类。
- 详细指针：`.ai_memory/docs/archive/work-log/2026-08-12-batch-profile-enrollment.md`、`.ai_memory/2_active_task.md`。
