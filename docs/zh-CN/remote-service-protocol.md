# UniDL 远程服务开放协议（URSP v1）

[English](../remote-service-protocol.md) | [简体中文](remote-service-protocol.md)

**UniDL 远程服务协议（URSP v1，UniDL Remote Service Protocol）** 允许任何服务端通过 HTTPS 向 UniDL 提供流媒体服务插件，同时保证**所有流媒体网络请求、登录态、地区代理/IP 路由与视频下载均在用户本地网络执行**。

协议采用 **“云端大脑 + 本地网络”（Cloud Brain, Client Network）** 模型：

* **远程服务端（云端大脑）**：负责 API 参数构造、私有签名、目录/清单解析、交互式 Flow 状态机，以及 DRM License 请求封包与响应解包逻辑；
* **UniDL 客户端（本地网络执行器）**：使用用户自己的出口 IP、代理/VPN 和本地 CookieStore 发起所有流媒体 HTTP 请求；在本地保存 Token/Cookie；调用用户选定的本地或远程 CDM；直接从 CDN 下载、解密并混流视频。

该协议完全开放，任何开发者均可用 Python、Go、Rust、Node.js 或 Cloudflare Workers 自建兼容服务，与官方 Remote UniDL 并行或独立接入 UniDL。

---

## 1. 传输、版本与鉴权

* **传输层**：HTTPS + JSON（`application/json`）。自建局域网服务可在自定义远程服务设置中显式允许 HTTP；官方 Remote UniDL 端点严格要求 HTTPS 且拒绝重定向。
* **版本标识**：所有响应包含 `"protocol": "ursp/1"`；客户端请求携带 `X-URSP-Version: 1`、`X-UniDL-Version: <客户端版本>` 与 `User-Agent: unidl/<客户端版本>`，并在 `/sessions` 的 `client_capabilities.client_version` 中上报版本号。
* **最低客户端版本拦截（`min_client_version`）**：
  * 远程服务可在服务代码（`MIN_CLIENT_VERSION = "x.y.z"`）或服务端配置中声明 `min_client_version` 并通过 `GET /v1/services` 下发；
  * 客户端本地会校验自身版本，服务端在 `/v1/services/{service_id}/sessions` 也会校验客户端版本（缺失版本或低于设定版本均返回 HTTP `426` 与错误码 `client_version_too_old`），并提示用户升级到 UniDL 最新版本。
* **鉴权方式**：
  * 自建服务端可免鉴权或使用 `Authorization: Bearer <token>` / `X-Secret-Key: <token>`；
  * 官方 Remote UniDL 复用用户的 UniDL API Key，并通过 `GET /v1/ping` 中的 `endpoints.services` 自动发现远程服务地址。

---

## 2. 5 个标准端点

| 方法与路径 | 用途 |
| :--- | :--- |
| `GET /v1/services` | 服务发现：返回可用服务清单、`url_patterns`、`allowed_hosts`、`permissions`、`setting_specs` |
| `POST /v1/services/{service_id}/sessions` | 启动一次服务流程（`home`、`open_url`、`search`、`live`、`library`、`login`、`logout`、`auth_status`） |
| `POST /v1/sessions/{session_id}/step` | 提交上一步 `effect` / `ask` 的执行结果（或 `back` / `quit`），推进状态机并获取下一条指令 |
| `POST /v1/sessions/{session_id}/hook` | 执行选轨后/交付阶段钩子（`augment_tracks`、`filter_tracks`、`prepare_drm`、`license`、`prepare_download`、`reauthorize`、`release`） |
| `DELETE /v1/sessions/{session_id}` | 销毁云端会话并释放内存（即使配额耗尽也必须放行） |

---

## 3. 统一状态机响应信封

`/sessions`、`/step`、`/hook` 统一返回以下 JSON 结构：

```json
{
  "protocol": "ursp/1",
  "session_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
  "step_id": "st_1",
  "state": "effect",
  "notices": ["正在通过本地网络请求片源信息..."],
  "effect": { ... }
}
```

| `state` | 携带字段 | 含义 |
| :--- | :--- | :--- |
| `effect` | `effect` | 客户端执行动作指令（`http_fetch`、`http_batch`、`cdm_op`、`storage_op`），再将结果提交给 `/step` |
| `ask` | `ask` | 客户端展示 TUI 交互（`pick`/`prompt`/`confirm`/`form`/`manual`/`poll`/`notice`/`panel`），将用户输入提交给 `/step` |
| `playback` | `playback` | 服务端已产出标准 `Playback` 对象，交给本地引擎解析选轨，并按需调用 `/hook`（如 `license`） |
| `hook_result` | `hook_result` | `/hook` 调用的最终返回值（例如 `{license_b64}`） |
| `auth_status` | `auth_status` | `action: "auth_status"` 的登录态结果 |
| `done` | *(无)* | 流程正常结束 |
| `error` | `error` | 错误详情（`{code, message}`） |

---

## 4. 5 类核心指令（Effects & Ask）

1. **`http_fetch` / `http_batch`（本地代发请求）**：
   - 服务端下发 `{method, url, headers, params, body_b64, use_cookies, follow_redirects, timeout, impersonate}`（`http_batch` 支持一次并发下发多个请求减少往返）；
   - 客户端经用户本机网络/代理/CookieJar 请求后，以 `event: "http_result"`（支持 `body_encoding: "gzip"`）回传状态码、响应头与正文；
   - **License 请求同样经由 `http_fetch` 完成**：云端构造带签名的 License 请求 → 客户端本机发包 → 云端解包私有 License 响应并返回明文/标准 License 字节。
2. **`ask`（TUI 交互）**：完整对齐 UniDL `Flow` 交互原语；`pick` 的内部对象仅留在服务端内存，客户端只拿到索引与展示字段。
3. **`cdm_op`（CDM 密码学回调）**：面向自定义 `resolve_keys` / `get_keys` 服务，支持 `challenge` / `parse` / `close`，全程由客户端选定的本地或远程 CDM 执行，服务端不接触本地 CDM 文件。
4. **`storage_op`（隔离的本地存储）**：严格限定在当前 `service_id` 命名空间内的 `token_get` / `token_set` / `token_delete`、显式授权后的 `cookie_read`，以及仅限字幕/封面后缀的 `save_sidecar`。
5. **`playback` & `/hook`**：产出完整 `Playback` JSON，并在选轨后通过 `/hook` 执行 `prepare_drm`、`license`、`augment_tracks`、`filter_tracks`、`prepare_download`、`reauthorize`、`release`。

---

### 账号与批量交付约定

- 远程 Token 按服务器、账号、服务和登录配置分别存放。退出只清理当前远程登录，不迁移或删除同名本地凭证。升级后远程服务可能需要重新登录。更换服务器须重新配置凭证及授权。
- `augment_tracks` 接收轨道摘要，返回 `tracks` 数组；新增轨道地址必须使用已批准的 HTTPS 主机。`filter_tracks` 返回 `keep_track_ids`，取值对应摘要中的 `track_id`；省略该字段表示保留全部轨道。
- `reauthorize` 返回 `manifest_url` 或 `manifest_urls`，可附替换请求头。点播须在播放数据声明 `vod_asset_id`，续期时返回同一资源的 `asset_id`。
- `release` 只释放指定播放项。批量任务可在释放后通过 `playback_ack` 继续获取下一集，收到 DELETE 后才结束整个会话。

## 5. 客户端强制安全沙箱（开放生态底线）

所有兼容 URSP v1 的 UniDL 客户端必须在本地强制执行以下 5 条安全边界：

1. **域名白名单校验（`allowed_hosts`）**：每次 `http_fetch` 必须走 `https://` 且命中该服务声明并获批准的 `allowed_hosts`，禁止跨白名单重定向或降级 HTTP。
2. **禁止访问内网与本机 IP（防 SSRF / DNS Rebinding）**：发起请求前解析 DNS，拒绝回环（`127.0.0.0/8`, `::1`）、RFC1918 私网、链路本地/云元数据（`169.254.0.0/16`）与 IPv6 ULA 地址。
3. **首次授权与权限变更确认**：接入第三方自建 URSP 服务或该服务新增 `allowed_hosts` / `read_cookies` / `cdm` 权限时，必须在界面明确展示并经用户确认。
4. **凭据与 Cookie 隔离**：绝不向远端泄露 UniDL API Key 或其他服务的 Cookie/Token；`use_cookies: true` 默认仅在本地与目标站点间收发，不把 `Set-Cookie` 回传服务端（除非 `read_cookies` 获显式授权）。
5. **体积与文件白名单硬上限**：单次 `http_fetch` 回传正文默认上限 8 MiB；`save_sidecar` 仅允许字幕与图片扩展名（`.srt`/`.vtt`/`.ttml`/`.dfxp`/`.ass`/`.ssa`/`.jpg`/`.png`/`.webp`）写入受管字幕目录，严禁路径穿越或执行外部命令。

完整的请求/响应 JSON 示例与 FastAPI 最小自建参考实现见英文主规范 [remote-service-protocol.md](../remote-service-protocol.md)。

## 本地 HLS 探针计划（UniDL 2.9.6）

客户端新增声明 `hls_drm_probe_selection`、`hls_metadata_probe`、
`license_init_data`，保留 `prepare_drm_probe`。

- `prepare_drm.tracks` 带稳定 `track_id`、分辨率、色域、码率、加密状态和播放列表地址；
  selected 模式只提供最终加密轨道，不允许重新按公共画质、语言设置选轨。
- 服务可返回 `{"hls_probe_track_ids": ["track-id"]}`。客户端核对输入 ID，
  只允许音视频且不超过 1024 条，仅在本地读取指定 media playlist，再以
  `hls_probed_track_ids` 调用一次 `prepare_drm`，轨道行带完整 `hls_keys`、key format
  和 URI。不上传清单正文或媒体。单次准备中再次索要探针属于协议错误。
- 全部计划完成后，服务可随 DRM init data 返回 `init_data_complete: true`，
  Core 继续管理 vault/CDM，但不再次遍历完整 ladder。不得将猜测或不完整的 init data
  标为完成；`license_track_kids` 描述本次授权的 key inventory。
- `license` 传递当前 `pssh` 和 `wrm_header`，服务应绑定准确的授权来源，不能取第一条兜底。
  返回 `fatal_error` 会立即终止后续 WV/PR license 尝试。
- `filter_tracks` 可返回 `{"hls_metadata_probe": true}` 请求可选 VOD 元数据。
  客户端本地探测 master 后，仅回传有界的 `hls_session_data` 属性和
  `hls_metadata_probed: true`，不回传清单正文；Live 不走该元数据探针。
  服务可返回毫秒单位 `chapters` 和有界 JSON `track_annotations[track_id].extra`
  解析提示。站点标识、解释规则和元数据 API 始终留在私有插件；请求前须尊重客户端输出偏好。
