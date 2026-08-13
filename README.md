# AI Studio API

Google AIStudio Playgroud 反代，支持 Google 会员（Pro/Ultra），支持 Gemini 原生协议格式，包含生图、工具调用、Google搜索。

[English](./README_EN.md)

## 目录

- [AI Studio API](#ai-studio-api)
  - [目录](#目录)
  - [功能](#功能)
  - [快速开始](#快速开始)
    - [直接启动](#直接启动)
    - [Docker 部署](#docker-部署)
    - [持久 Profile 入池](#持久-profile-入池)
  - [使用示例](#使用示例)
    - [OpenAI 兼容接口](#openai-兼容接口)
    - [Gemini 原生接口](#gemini-原生接口)
    - [Python（OpenAI SDK）](#pythonopenai-sdk)
    - [命令行客户端](#命令行客户端)
  - [支持的模型](#支持的模型)
  - [配置](#配置)
    - [模型配置](#模型配置)
    - [安全设置](#安全设置)
  - [架构](#架构)
  - [BotGuard 原理](#botguard-原理)
  - [TODO](#todo)
  - [致谢](#致谢)
  - [License](#license)

## 功能

- **OpenAI/Anthropic 兼容** — 支持 `/v1/chat/completions`、`/v1/images/generations`、`/v1/messages`
- **Gemini 原生 API** — 支持 `GET /v1beta/models`、`/v1beta/models/{model}:generateContent` 与 `:streamGenerateContent`
- **流式输出** — SSE 流式返回
- **多轮对话** — 正确的 user/model 交替结构
- **图片输入** — 支持 base64 内联和 HTTP URL，单图/多图
- **Google 搜索** — 选择同名 `-search` 模型变体实时联网；基础模型默认不联网
- **Thinking** — 返回模型思考过程（`thinking` 字段）
- **图片生成** — 通过 Gemini 图片模型生成图片
- **反检测** — 支持 Camoufox/CloakBrowser(默认)
- **BotGuard** — 自动特征匹配定位 snapshot 函数
- **隔离式多账号池** — 每个账号/代次独立 persistent Profile 和浏览器 runtime；单槽单请求
- **请求级故障转移** — 429、鉴权失败和瞬态网络错误按不同策略冷却或换槽
- **安全补号** — 候选 Profile 登录、关闭、重启双探针通过后才以 CAS 激活
![alt text](image/chat.png)
## 快速开始
### 直接启动
```bash
# 克隆项目
git clone https://github.com/Youkies/aistudio-api.git
cd aistudio-api

# 安装依赖
pip install -r requirements.txt

# 启动服务
python3 main.py server --port 8080
```

### Docker 部署


```bash
docker run -d \
  --name aistudio-api \
  --restart unless-stopped \
  -p 8080:8080 \
  -v aistudio-api-data:/app/data \
  -e AISTUDIO_API_KEY='replace-with-a-random-inference-key' \
  -e AISTUDIO_MANAGEMENT_KEY='replace-with-a-different-32+-char-key' \
  -e AISTUDIO_IDENTITY_KEY='base64-of-the-same-32-byte-producer-key' \
  -e AISTUDIO_PROXY_VAULT_KEY='base64-of-exactly-32-random-bytes' \
  -e AISTUDIO_PROFILE_BUNDLE_KEY='base64-of-a-separate-32-byte-key' \
  -e AISTUDIO_RUNTIME_TARGET=1 \
  aistudio-playground:latest
```

镜像仅暴露 `8080`，健康检查使用公开的 `/health`。账号、Profile、generation registry 和加密代理 vault 都必须位于持久卷 `/app/data`。容器以 UID/GID `10001` 运行应用；入口只在启动阶段用 root 修复卷权限。

每个 serving runtime 是一个常驻的 CloakBrowser 持久上下文，实测约占 0.5GB 内存，并且需要一个已激活账号，因此 `AISTUDIO_RUNTIME_TARGET` 受节点内存与账号库存双重限制。初次批量入池建议保持 target 为 1、登录并发为 1，账号准备完毕后再逐档提升。

若配置了 `CLOAKBROWSER_LICENSE_KEY`，会改用 Pro 二进制，届时并发会话数受该许可的席位限制：N 个常驻 runtime 至少占用 N 个席位，enrollment 同时运行还要再加上 `AISTUDIO_ENROLLMENT_CONCURRENCY`，超出席位时浏览器会以许可错误拒绝启动。未配置该 key 时使用免费版二进制，不做席位强制。技术上能启动额外进程不等于获得相应许可，请以 CloakBrowser 当前授权为准。

挂载 `/app/data` 的生产服务必须保持单副本。Profile/runtime/job 的生命周期所有权是进程级的，不支持两个实例同时挂载同一账号卷；Zeabur 上应保留卷触发的 Recreate 更新方式，不要复制服务做水平扩容。

账号准备完成后，可运行显式的远端并发验收工具。它不会作为普通 pytest 自动访问生产；只有同时观测到 10 个有效响应、共同客户端时间交集以及服务端 `/ready.in_flight == 10` 才通过，普通排队串行成功会失败：

```bash
AISPLAYGROUND_BASE_URL='https://your-playground.example' \
AISPLAYGROUND_API_KEY='read-from-a-secret-store' \
.venv/bin/python tests/acceptance/verify_remote_concurrency.py \
  --concurrency 10 --rounds 3 --timeout 120
```

### 持久 Profile 入池

旧的临时 context、Cookie 字符串导入和 process-global 切号接口已经返回 HTTP 410。正式路径是独立管理面：凭据只进入当前 enrollment 协程，代理 URL 以 AES-256-GCM 加密，服务端磁盘只保留 opaque account ID、Profile 和 generation 元数据。producer 的 `AISPLAYGROUND_IDENTITY_KEY`（或本机 Keychain 项）与服务端 `AISTUDIO_IDENTITY_KEY` 必须是同一份 base64 密钥：账号 ID 是规范化邮箱的 HMAC，浏览器会用实际登录身份重新计算并校验，不需要持久化明文邮箱。该密钥会绑定到持久卷；已有账号后不要轮换，否则服务会 fail-closed。

```bash
curl http://localhost:8080/management/enrollments \
  -H 'X-Management-Key: replace-with-management-key' \
  -H 'Idempotency-Key: one-stable-attempt-id' \
  -H 'Content-Type: application/json' \
  -d '{
    "account_id": "acc_<64-hex-HMAC-produced-locally>",
    "credentials": {
      "email": "account@example.com",
      "password": "account-password",
      "totp_secret": "BASE32TOTP",
      "recovery_email": "recovery@example.com"
    },
    "proxy_url": "http://user:password@proxy.example:8080"
  }'
```

提交返回 `202` 和 `job_id`；通过 `GET /management/enrollments/{job_id}` 查询。只有 persistent login 完成、浏览器完全关闭、随后两个全新 runtime 都完成低 token 真实生成时，candidate generation 才会激活。`GET /management/accounts` 只返回 opaque ID、generation revision 和安全的 runtime 状态，不返回邮箱或凭据。

UI 能打开或某一次自动探针失败，都不能单独证明账号授权状态；自动补号只按固定安全阶段码记录失败，不会据此创建、导入或选择 Cloud Project/API key。

需要在本地或 Windows 生产 Profile 时，必须在与服务端完全匹配的 `linux/amd64` CloakBrowser 镜像内运行 `profile-build --stdin --output ...`；密码、TOTP、代理和两个 32-byte key 只能通过标准输入传入。命令会在浏览器关闭后输出 AES-GCM 加密 bundle；Windows/Roxy 原生 user-data-dir 不是可支持的交换格式。上传前可用 `GET /management/profile-bundles/capabilities` 比对 schema、platform、browser 和 wrapper 版本，然后使用 `PUT /management/profile-bundles/{account_id}` 以 `application/octet-stream`、`Digest: sha-256=<base64>` 和稳定 `Idempotency-Key` 流式上传。schema 2 把 build readiness 放进 AES-GCM 认证 manifest；`project_api_key_required` 或精确 `restarted_profile_probe_generate_botguard_failed` 只能形成 blocked candidate，AccountStore 会拒绝激活。服务端仍会在全新 runtime 中做真实探针，不会因为 bundle 解密成功而直接激活。
## 使用示例

### OpenAI 兼容接口

```bash
# 对话（流式）
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemma-4-31b-it",
    "messages": [{"role": "user", "content": "你好！"}],
    "stream": true
  }'

# 图片理解
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-3-flash-preview",
    "messages": [{
      "role": "user",
      "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBOR..."}},
        {"type": "text", "text": "这是什么？"}
      ]
    }]
  }'

# 查看模型列表
curl http://localhost:8080/v1/models \
  -H "Authorization: Bearer your-secret-token"

# OpenAI 风格生图；size 必须是所选模型支持的官方像素尺寸或兼容别名
curl http://localhost:8080/v1/images/generations \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-3-pro-image",
    "prompt": "白色背景中央的蓝色方块",
    "n": 1,
    "size": "1376x768"
  }'
```

### Gemini 原生接口

原生客户端的三种 key 写法都支持：`x-goog-api-key` 请求头、`?key=` 查询参数，或 `Authorization: Bearer`。`?key=` 会在访问日志里被脱敏成 `key=[redacted]`。

```bash
# 模型列表：原生客户端用它发现模型
curl "http://localhost:8080/v1beta/models?key=your-secret-token"

# 联网搜索：只需选择同名 -search 模型，不再显式传搜索工具
curl http://localhost:8080/v1beta/models/gemini-3-flash-preview-search:generateContent \
  -H "x-goog-api-key: your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "今天上海天气怎么样？"}]}]
  }'

# Pro Image 使用模型内置 thinking；不发送显式 thinkingLevel
curl http://localhost:8080/v1beta/models/gemini-3-pro-image:generateContent \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "生成一张蓝色方块图片"}]}],
    "tools": [],
    "generationConfig": {
      "responseModalities": ["TEXT", "IMAGE"],
      "responseFormat": {"image": {"aspectRatio": "16:9", "imageSize": "2K"}}
    }
  }'
```

图片参数按模型严格校验，不会把任意像素静默近似到相邻比例：

- `gemini-3.1-flash-image`：`512`、`1K`、`2K`、`4K`；支持 `1:1`、`1:4`、`1:8`、`2:3`、`3:2`、`3:4`、`4:1`、`4:3`、`4:5`、`5:4`、`8:1`、`9:16`、`16:9`、`21:9`。
- `gemini-3-pro-image`：`1K`、`2K`、`4K`；支持 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`4:5`、`5:4`、`9:16`、`16:9`、`21:9`。Pro 不支持 `512` 或 Image Search。
- Gemini 原生接口可使用 `generationConfig.responseFormat.image` 或 `generationConfig.imageConfig`；两者同时出现时必须完全一致。
- OpenAI `size` 可传官方实际像素值。旧版 `1792x1024`、`1024x1792`、`1365x1024`、`1024x1365`、`1536x1024`、`1024x1536` 仅作为比例/档位兼容别名，实际输出尺寸由模型决定。
- Flash 的 `21:9 / 512` 在当前 AI Studio 实测输出为 `784x336`；Google 文档当前写作 `792x168`。两种 `size` 输入都接受并映射到同一选择器，返回图片以实测的 `784x336` 为准。

### Python（OpenAI SDK）

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="your-secret-token")

# 流式对话
response = client.chat.completions.create(
    model="gemini-3-flash-preview",
    messages=[{"role": "user", "content": "你好！"}],
    stream=True,
)
for chunk in response:
    print(chunk.choices[0].delta.content or "", end="")
```

### 命令行客户端

```bash
# 快速对话
python3 main.py client "今天天气怎么样？" --search

# 附带图片
python3 main.py client "这张图是什么？" -a photo.jpg

# 生图
python3 main.py client "画一只猫" --image --save cat.png
```

`--search` 是兼容选项，会把所选基础模型映射为同名 `-search` 变体；也可以直接传 `--model gemini-3-flash-preview-search`。不要把 `--search` 与已经带 `-search` 的模型重复组合。

## 支持的模型

| 模型 | 基础 ID（不联网） | 联网 ID | 说明 |
|------|------------------|---------|------|
| Gemma 4 31B | `gemma-4-31b-it` | `gemma-4-31b-it-search` | 默认文本模型 |
| Gemma 4 26B A4B | `gemma-4-26b-a4b-it` | `gemma-4-26b-a4b-it-search` | MoE，4B 激活 |
| Gemini 3 Flash | `gemini-3-flash-preview` | `gemini-3-flash-preview-search` | 快速 |
| Gemini 3.6 Flash | `gemini-3.6-flash` | `gemini-3.6-flash-search` | 当前 Flash 主力 |
| Gemini 3.5 Flash | `gemini-3.5-flash` | `gemini-3.5-flash-search` | |
| Gemini 3.1 Pro | `gemini-3.1-pro-preview` | `gemini-3.1-pro-preview-search` | |
| Gemini 3.1 Flash Lite | `gemini-3.1-flash-lite` | `gemini-3.1-flash-lite-search` | |
| Gemini 2.5 Pro | `gemini-2.5-pro` | `gemini-2.5-pro-search` | 使用上游动态 thinking |
| Gemini Pro Latest | `gemini-pro-latest` | `gemini-pro-latest-search` | 跟随上游 latest 别名 |
| Gemini Flash Latest | `gemini-flash-latest` | `gemini-flash-latest-search` | 跟随上游 latest 别名 |
| Gemini Flash Lite Latest | `gemini-flash-lite-latest` | `gemini-flash-lite-latest-search` | 跟随上游 latest 别名 |
| Gemini 3.1 Flash Image | `gemini-3.1-flash-image` | `gemini-3.1-flash-image-search` | 默认图片模型；MINIMAL thinking；联网变体仅启用网页搜索 |
| Gemini 3 Pro Image | `gemini-3-pro-image` | `gemini-3-pro-image-search` | text-and-image；联网变体仅启用网页搜索 |

`gemini-3.1-flash-live-preview` 与 `gemini-3.1-flash-tts-preview` 不提供 `-search` 变体。所有基础 ID 都不会联网；Google Search、`googleSearchRetrieval` 以及 OpenAI 的搜索 flags 不能替代模型后缀。图片模型的 `-search` 当前也只启用网页搜索，不启用 Image Search，因为响应尚未透传图片搜索要求的归因元数据。

支持思考的模型默认全部开启：支持可调 level 的普通 Gemini 模型使用 `HIGH`，Flash Image 使用 `MINIMAL`；Gemini 2.5 和 Pro Image 不接受相同的 level wire，因此省略该字段并使用模型自身默认开启的动态/固定 thinking，而不是关闭思考。


## 配置

通过环境变量或 `.env` 文件配置：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `AISTUDIO_PORT` | `8080` | API 服务端口 |
| `AISTUDIO_BROWSER` | `chromium` | 浏览器后端；生产使用 CloakBrowser Chromium |
| `AISTUDIO_CAMOUFOX_LAUNCH_MODE` | `wrapper` | Camoufox persistent 启动契约；`plain` 仅用于复刻 Aistudio 的 Playwright + 固定 binary A/B；新 generation 会与 wrapper Profile 双向隔离 |
| `AISTUDIO_BROWSER_HEADLESS` | `1` | 无头模式 |
| `AISTUDIO_ACCOUNTS_DIR` | `data/accounts` | 账号 registry/Profile 根目录；批量切换浏览器契约时建议使用独立目录 |
| `AISTUDIO_PROXY` | 空 | 浏览器代理地址 |
| `AISTUDIO_API_KEY` | 空 | API 鉴权 key，配置后启用 Bearer / `X-API-Key` / `x-goog-api-key` / `?key=` 鉴权 |
| `AISTUDIO_FORCE_SAFETY_OFF` | `1` | 四类安全过滤强制为 OFF（阈值 5），忽略客户端传入的更严格 `safetySettings`；设 `0` 时改为遵循客户端 |
| `AISTUDIO_REQUEST_LOG_SIZE` | `500` | 内存请求记录条数，控制台"请求日志"页读取 |
| `AISTUDIO_REQUEST_LOG_DIR` | 空 | 设置后把请求记录追加为 0600 的 JSONL；留空则只保留在内存 |
| `AISTUDIO_REQUEST_LOG_BODIES` | `0` | 仅排错时开启：把被上游拒绝的 wire 请求体写入 `<DIR>/bodies`，其中含对话内容 |
| `AISTUDIO_MANAGEMENT_KEY` | 空（管理面禁用） | 独立管理 key，32–256 个可见 ASCII 字符 |
| `AISTUDIO_IDENTITY_KEY` | 空 | 匿名账号 ID 的 32-byte HMAC key（严格 base64）；启用管理面时必需 |
| `AISTUDIO_IDENTITY_KEY_MARKER_PATH` | `data/identity-key.marker` | 持久卷上的非秘密 key 绑定标记；防止误轮换 |
| `AISTUDIO_PROXY_VAULT_KEY` | 空 | 代理 vault 的 32-byte key（严格 base64）；有代理账号时必需 |
| `AISTUDIO_PROXY_VAULT_PATH` | `data/proxy-vault.json` | 加密代理 vault 路径 |
| `AISTUDIO_PROFILE_BUNDLE_KEY` | 空（bundle 导入禁用） | 本地 builder/远端 importer 共享的独立 32-byte AES key（严格 base64） |
| `AISTUDIO_PROFILE_BUNDLE_MAX_BYTES` | `536870912` | 加密 Profile bundle 的最大上传字节数 |
| `AISTUDIO_RUNTIME_TARGET` | `1` | serving runtime 数，范围 1–32；每个约占 0.5GB 节点内存，且需要同样数量的已激活账号 |
| `AISTUDIO_RUNTIME_MIN_READY` | `1` | `/ready` 成功所需最少 runtime 数；小于 target 时服务会在池填满前就先可用 |
| `AISTUDIO_RUNTIME_ACQUIRE_TIMEOUT` | `0` | 等待空闲 runtime 的秒数；默认立即返回原版 429 busy 响应 |
| `AISTUDIO_RUNTIME_SHUTDOWN_TIMEOUT` | `30` | drain/shutdown 超时 |
| `AISTUDIO_ENROLLMENT_CONCURRENCY` | `1` | Profile 登录并发，范围 1–5；与推理并发分开 |
| `AISTUDIO_CHROMIUM_SANDBOX` | Linux 默认 `0` | 主机允许 user namespace/SUID sandbox 时可设 `1` |
| `AISTUDIO_DEFAULT_TEXT_MODEL` | `gemma-4-31b-it` | 默认对话模型 |
| `AISTUDIO_PLAYGROUND_BOOTSTRAP_MODEL` | 与 `AISTUDIO_DEFAULT_TEXT_MODEL` 相同 | Profile 登录引导、重启探针与 Runtime readiness 专用模型；默认保持上游请求模型一致 |
| `AISTUDIO_DEFAULT_IMAGE_MODEL` | `gemini-3.1-flash-image` | 默认图片模型 |
| `AISTUDIO_TIMEOUT_REPLAY` | `120` | 请求超时（秒） |
| `AISTUDIO_TIMEOUT_STREAM` | `120` | 流式超时（秒） |
| `AISTUDIO_SNAPSHOT_CACHE_TTL` | `3600` | BotGuard snapshot 缓存时间 |
| `AISTUDIO_ACCOUNT_COOLDOWN_SECONDS` | `60` | 限流后冷却时间 |
| `AISTUDIO_DUMP_RAW_RESPONSE` | `0` | 保存原始响应到磁盘（调试） |

`plain` Camoufox 目前只在镜像内固定版本的 Linux Docker/Zeabur 环境完成真实首启、关闭和同 Profile 重启验证；原生 Windows/macOS 启动尚未验收，不属于当前生产支持范围。

### 模型配置

项目根目录支持一个额外的 `config.yaml`，用于给不同模型族补默认参数。默认读取项目根目录的 `config.yaml`，也可以用 `AISTUDIO_CONFIG_FILE` 指向别的配置文件。

当前主要用于这几类场景：

- 给 `gemma` / `gemini` / 生图模型分别设置默认行为
- 给特定模型补 `generation_config` 默认值
- 控制某些生图模型需要清空哪些 wire 下标
- 配置非联网的模型默认行为；联网搜索由公开的 `-search` 模型变体控制
- 配置安全设置 `safety_settings`

当前仓库内置的示例：

```yaml
model_defaults:
  profiles:
    - name: image_models
      match:
        contains:
          - image
      is_image_model: true
      clear_generation_config_indexes:
        - 7
        - 13
        - 17
      disable_safety_settings: true

    - name: gemma_models
      match:
        prefixes:
          - gemma-
      safety_settings:
        Harassment: 5
        Hate: 5
        Sexually Explicit: 5
        Dangerous Content: 5

    - name: gemini_models
      match:
        prefixes:
          - gemini-
      safety_settings:
        Harassment: 5
        Hate: 5
        Sexually Explicit: 5
        Dangerous Content: 5

  models:
    gemini-3.1-flash-image:
      default_tools: []
      generation_config_defaults:
        response_mime_type: null
        image_output_mode: image_only
        thinking_config:
          level: MINIMAL
          mode: 1

    gemini-3-pro-image:
      default_tools: []
      generation_config_defaults:
        response_mime_type: null
        image_output_mode: text_and_image
      use_upstream_default_thinking: true
```

`match` 支持三种方式：

- `exact`: 精确命中模型名
- `prefixes`: 前缀命中，适合 `gemma-`、`gemini-`
- `contains`: 模型名包含指定片段时命中

`generation_config_defaults` 目前支持这些常用字段：

- `response_mime_type`
- `thinking_config`
- `image_output_mode`
- `media_resolution`

其中几个字段已经做了可读化转换：

- `thinking_config.level`: `LOW` / `MEDIUM` / `HIGH` / `MINIMAL`
- `image_output_mode`: `image_only` 或 `text_and_image`
- `media_resolution`: `LOW` / `MEDIUM` / `HIGH`

也可以对单个模型单独覆盖：

```yaml
model_defaults:
  models:
    gemini-3.1-flash-image:
      generation_config_defaults:
        image_output_mode: text_and_image
        media_resolution: HIGH
```

### 安全设置

`safety_settings` 目前支持这四类：

- `Harassment`
- `Hate`
- `Sexually Explicit`
- `Dangerous Content`

值范围是 `1` 到 `5`：

- `1` 表示最严格，尽量完全拦截
- `5` 表示关闭

示例：

```yaml
safety_settings:
  Harassment: 1
  Hate: 2
  Sexually Explicit: 3
  Dangerous Content: 5
```

说明：

- 文本模型会把这组配置下发到 AI Studio wire 请求
- `safety_off=true` 会直接把这四项都设为 `5`
- `AISTUDIO_FORCE_SAFETY_OFF` 默认 `1`，会在客户端传入更严格 `safetySettings` 时仍然强制四项为 `5`（OFF）；设为 `0` 才遵循客户端取值
- 当前默认的图片模型配置里 `disable_safety_settings: true`，所以生图模型会直接清空安全设置字段

## 架构

```
客户端（OpenAI SDK / curl）
    │
    ▼
┌──────────────────────────┐
│ FastAPI + request binding │  ← 每个 HTTP/SSE 请求持有一个独占 lease
└────────────┬─────────────┘
          │
          ▼
┌──────────────────────────┐
│ RuntimePool / Manager     │  ← account + generation 隔离、冷却、补槽
└────────────┬─────────────┘
          │
          ▼
┌──────────────────────────┐
│ CloakBrowser persistent   │  ← 每槽独立 Profile / snapshot cache / proxy
│ context + Wire + BotGuard │
└────────────┬─────────────┘
          │
          ▼
    Google AI Studio
```

**工作原理：**
1. 中间件为推理请求建立 lazy binding；健康、静态和管理请求不占浏览器槽。
2. FastAPI dependency 从 RuntimePool 租用一个健康 account/generation，单槽最多一个在途请求。
3. 请求转换为 AI Studio wire，使用该 client 私有的 capture template 与 BotGuard snapshot。
4. 429 进入 cooldown；鉴权失败把 generation 标记为 failed；安全的瞬态故障短冷却后跨槽重试。
5. SSE 完整结束或取消后 lease 一定释放；后台 supervisor 持续退休 failed slot，并从冷池真实探针补足 target。
6. 补号先写 candidate Profile，登录 context 关闭后再以两个新进程真实调用；成功才原子激活，旧 generation 可回滚。

## BotGuard 原理

Google 每次请求都要求一个 BotGuard "snapshot" —— 证明请求来自真实浏览器的加密凭证。本项目：

1. 在运行时 hook 前端的 snapshot 生成函数
2. 通过特征匹配自动定位（`.snapshot({` + `content` + `yield`），无惧 Google 更新
3. 为每个请求生成合法的 snapshot

snapshot 函数名随 Google bundle 更新持续变化（Mv → Ov → Sv → ...），但特征模式保持不变。

## TODO
- [ ] 完整 webui 支持
- [ ] 完整真流式支持
- [ ] 兼容 /v1/messages

## 致谢
- https://github.com/LuanRT/BgUtils
- https://github.com/iBUHub/AIStudioToAPI
- https://linux.do

## License

MIT
