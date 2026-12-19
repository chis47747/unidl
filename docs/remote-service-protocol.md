# UniDL Remote Service Protocol (URSP v1)

[English](remote-service-protocol.md) | [简体中文](zh-CN/remote-service-protocol.md)

The **UniDL Remote Service Protocol (URSP v1)** lets any server expose streaming
service plugins to UniDL over HTTPS while keeping **all provider network
traffic, login state, geo-IP routing, and media downloads on the user's own
network**.

This follows a **Cloud Brain, Client Network** model:

* **Remote server ("Cloud Brain")**: owns API parameter construction, signing,
  catalog/manifest parsing, interactive Flow state machines, and DRM license
  request/response wrapping.
* **UniDL client ("Client Network")**: executes every outbound provider HTTP
  request through the user's own IP, proxy/VPN, and local cookie jar; stores
  tokens and cookies locally; drives local or Remote CDM; parses manifests;
  and downloads/decrypts/muxes media directly from the CDN.

Any developer can self-host a URSP v1 server in any language (Python, Go, Rust,
Node.js, Cloudflare Workers) and connect it to UniDL alongside or independently
of official Remote UniDL.

---

## 1. Transport, Versioning & Authentication

* **Transport**: JSON over HTTPS (`application/json`). Self-hosted LAN servers
  may opt in to plain HTTP in client custom-server settings; official Remote
  UniDL endpoints strictly require HTTPS and reject redirects.
* **Version**: Responses include `"protocol": "ursp/1"`. Clients send
  `X-URSP-Version: 1`, `X-UniDL-Version: <client_version>`, and
  `User-Agent: unidl/<client_version>`.
* **Authentication**:
  * Servers may be open (LAN/personal) or authenticated via
    `Authorization: Bearer <token>` or `X-Secret-Key: <token>`.
  * Official Remote UniDL reuses the user's UniDL API key and discovers the
    remote service endpoint via `GET /v1/ping` (`endpoints.services`).

---

## 2. Endpoints

| Method & Path | Purpose |
| :--- | :--- |
| `GET /v1/services` | Discover available services, URL patterns, declared hosts, permissions, and setting schemas |
| `POST /v1/services/{service_id}/sessions` | Start a service workflow (`home`, `open_url`, `search`, `live`, `library`, `login`, `logout`, `auth_status`) |
| `POST /v1/sessions/{session_id}/step` | Submit the result of an `effect` or `ask` (or `back`/`quit`) and receive the next step |
| `POST /v1/sessions/{session_id}/hook` | Run a post-selection or delivery hook (`augment_tracks`, `filter_tracks`, `prepare_drm`, `license`, `prepare_download`, `reauthorize`, `release`) |
| `DELETE /v1/sessions/{session_id}` | Terminate the session and free server memory (must remain callable even when quotas are exhausted) |

### 2.1 Discovery (`GET /v1/services`)

```json
{
  "protocol": "ursp/1",
  "server_name": "My Remote Services",
  "services": [
    {
      "id": "demo",
      "name": "Example Stream",
      "tag": "EXMP",
      "version": "1.0.0",
      "min_client_version": "2.9.2",
      "description": "Example URSP v1 service",
      "media_types": ["movie", "episode"],
      "geofence": ["US"],
      "url_patterns": ["^https?://(www\\.)?example\\.com/watch/[0-9]+"],
      "allowed_hosts": ["example.com", "*.example.com"],
      "permissions": ["http", "tokens"],
      "auth_mode": "none",
      "drm_systems": ["widevine", "playready"],
      "capabilities": ["open_url", "search", "live"],
      "hooks": ["prepare_drm", "license", "release"],
      "setting_specs": [
        {
          "key": "quality",
          "label": "Preferred quality",
          "kind": "choice",
          "default": "1080p",
          "choices": ["2160p", "1080p", "720p"],
          "help": "Requested rendition profile."
        }
      ]
    }
  ]
}
```

#### Declared `permissions`

| Permission | Meaning |
| :--- | :--- |
| `http` | Server may emit `http_fetch` / `http_batch` targeting `allowed_hosts` |
| `cookies` | Client attaches matching local cookies to outbound `http_fetch` requests (`use_cookies: true`) without revealing raw cookies to the server |
| `read_cookies` | Server may explicitly request named cookie values via `storage_op` (`cookie_read`); requires explicit user consent |
| `tokens` | Server may read/write service-scoped tokens in the client's local `TokenStore` |
| `cdm` | Server may emit `cdm_op` (`challenge`/`parse`/`close`) for custom `resolve_keys` workflows |
| `sidecars` | Server may emit `storage_op` (`save_sidecar`) for subtitles/artwork |

#### Minimum Client Version (`min_client_version`)

A service descriptor may optionally declare `"min_client_version"` (e.g. `"2.9.2"`).
* **Client-side check**: Compliant clients compare their own version against `min_client_version` before opening or invoking the service and block older builds with an upgrade prompt.
* **Server-side enforcement**: On `POST /v1/services/{service_id}/sessions`, servers should also validate `client_capabilities.client_version` (falling back to `X-UniDL-Version` / `User-Agent: unidl/<version>`). Missing or lower versions must be rejected with HTTP `426 Upgrade Required` and error code `"client_version_too_old"` (`{"protocol": "ursp/1", "state": "error", "error": {"code": "client_version_too_old", "min_client_version": "2.9.2", "message": "..."}}`).

#### `auth_mode`

One of `"none"`, `"optional"`, `"cookies"`, `"credentials"`, `"device_code"`, or `"token"`.

---

## 3. Session Lifecycle & Step Envelope

### 3.1 Start Session (`POST /v1/services/{service_id}/sessions`)

```json
{
  "action": "open_url",
  "input": "https://example.com/watch/42",
  "settings": {"quality": "1080p"},
  "locale": "en",
  "profile": "",
  "client_capabilities": {
    "client_version": "2.9.2",
    "http_batch": true,
    "cdm_op": true,
    "gzip_body": true,
    "max_response_bytes": 8388608
  }
}
```

### 3.2 Unified Step Envelope

Every response from `/sessions`, `/step`, and `/hook` uses the same envelope:

```json
{
  "protocol": "ursp/1",
  "session_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
  "step_id": "st_1",
  "state": "effect",
  "notices": ["Fetching title metadata..."],
  "effect": { ... }
}
```

Valid `state` values:

| `state` | Populated Field | Meaning |
| :--- | :--- | :--- |
| `effect` | `effect` | Client must execute the effect (`http_fetch`, `http_batch`, `cdm_op`, `storage_op`) and POST its result to `/step` |
| `ask` | `ask` | Client must present the UI ask (`pick`, `prompt`, `confirm`, `form`, `manual`, `poll`, `notice`, `panel`) and POST the answer to `/step` |
| `playback` | `playback` | Server emitted a `Playback` payload; client hands it to the download engine and may invoke `/hook` before closing or continuing the flow |
| `hook_result` | `hook_result` | Completion payload for a `/hook` invocation |
| `auth_status` | `auth_status` | Result of `action: "auth_status"` (`{logged_in, label, detail, anonymous_ok, logout_available}`) |
| `done` | *(none)* | Workflow completed normally |
| `error` | `error` | Recoverable or terminal error (`{code, message}`) |

### 3.3 Advance Session (`POST /v1/sessions/{session_id}/step`)

```json
{
  "step_id": "st_1",
  "event": "http_result",
  "data": { ... }
}
```

Valid `event` values: `"http_result"`, `"http_batch_result"`, `"ask_answer"`,
`"cdm_result"`, `"storage_result"`, `"playback_ack"`, `"back"`, `"quit"`,
`"effect_error"`.

---

## 4. Effects Reference

### 4.1 `http_fetch` & `http_batch`

Server emits:

```json
{
  "type": "http_fetch",
  "method": "POST",
  "url": "https://api.example.com/v2/playback",
  "headers": {"X-Signature": "abc123", "Content-Type": "application/json"},
  "params": {"id": "42"},
  "body_b64": "eyJxdWFsaXR5IjoiMTA4MHAifQ==",
  "use_cookies": true,
  "cookie_profile": "",
  "follow_redirects": true,
  "timeout": 30,
  "impersonate": ""
}
```

Client executes the request over the user's configured network/proxy and
responds to `/step` with `event: "http_result"`:

```json
{
  "status_code": 200,
  "url": "https://api.example.com/v2/playback?id=42",
  "headers": {"content-type": "application/json"},
  "body_b64": "H4sI...",
  "body_encoding": "gzip",
  "error": ""
}
```

`body_encoding` is `"raw"` or `"gzip"` (gzip-compressed bytes encoded as base64).

For `http_batch`, the server sends:

```json
{
  "type": "http_batch",
  "max_concurrency": 4,
  "requests": [
    {"id": "r1", "method": "GET", "url": "https://api.example.com/season/1"},
    {"id": "r2", "method": "GET", "url": "https://api.example.com/season/2"}
  ]
}
```

Client responds with `event: "http_batch_result"` and
`data: {"results": [{"id": "r1", ...}, {"id": "r2", ...}]}`.

### 4.2 `cdm_op`

Used when a service requires custom key resolution (`resolve_keys` /
`get_keys`) while keeping the CDM on the client side (local CDM or user's
Remote CDM):

* **Challenge**: `{"type": "cdm_op", "op": "challenge", "system": "widevine", "pssh": "<b64>", "service_certificate_b64": "", "license_type": "STREAMING", "privacy_mode": false}`
  Client replies `event: "cdm_result"`: `{"session_ref": "c1", "challenge_b64": "..."}` (or `"challenge_soap"` for PlayReady).
* **Parse**: `{"type": "cdm_op", "op": "parse", "session_ref": "c1", "system": "widevine", "license_b64": "..."}`
  Client replies `event: "cdm_result"`: `{"keys": ["00112233445566778899aabbccddeeff:0123456789abcdef0123456789abcdef"]}`.
* **Close**: `{"type": "cdm_op", "op": "close", "session_ref": "c1"}`
  Client replies `event: "cdm_result"`: `{"closed": true}`.

### 4.3 `storage_op`

Remote tokens are isolated by server, account, service, and sign-in profile.
A remote logout clears only this namespace. Existing local service credentials
are neither migrated nor deleted; users may need to sign in again remotely.
Changing servers requires separate credentials and a fresh permission review.

* `token_get`: `{"type": "storage_op", "op": "token_get", "key": "session"}` → `{"value": <json|null>}`
* `token_set`: `{"type": "storage_op", "op": "token_set", "key": "session", "value": <json>, "ttl_seconds": 3600}` → `{"ok": true}`
* `token_delete`: `{"type": "storage_op", "op": "token_delete", "key": "session"}` → `{"ok": true}`
* `cookie_read` *(requires `read_cookies` permission & user consent)*: `{"type": "storage_op", "op": "cookie_read", "domain": "example.com", "names": ["auth_id"]}` → `{"cookies": {"auth_id": "..."}}`
* `save_sidecar` *(requires `sidecars` permission)*: `{"type": "storage_op", "op": "save_sidecar", "filename": "en.vtt", "content_b64": "...", "kind": "normal", "language": "en", "name": "English"}` → `{"sidecar_id": "sc_1"}`

---

## 5. Interactive `ask` Shapes

All `ask` payloads mirror UniDL's `Flow` primitives. Server keeps internal
choice values in memory and sends only display metadata + integer `index`.

* `pick`: `{type: "pick", title, scope, multi, hint, cursor, preselected, choices: [{index, label, detail, tags, style, disabled, navigates, highlights}]}` → `ask_answer`: `{"value": 0}` or `{"value": [0, 2]}`
* `prompt`: `{type: "prompt", title, scope, hint, default, secret, placeholder}` → `{"value": "text"}`
* `confirm`: `{type: "confirm", title, scope, hint, default}` → `{"value": true}`
* `form`: `{type: "form", title, scope, hint, fields: [{name, label, default, secret, required, placeholder}]}` → `{"value": {"email": "...", "password": "..."}}`
* `manual`: `{type: "manual", title, scope, hint, lines, qr, prompt_label}` → `{"value": "code"}`
* `poll`: `{type: "poll", title, scope, hint, lines, qr, interval_seconds}` → client sends `{"value": "tick"}` every `interval_seconds` until the server moves on or the user presses Back/Quit.
* `notice` / `panel`: `{type: "notice"|"panel", title, scope, lines, hint}` → `{"value": true}`

---

## 6. `playback` Payload & Delivery Hooks (`/hook`)

### 6.1 `playback` Object

```json
{
  "playback_handle": "pb_1",
  "save_name": "Example.Movie.2026",
  "title": {
    "id": "42",
    "kind": "movie",
    "name": "Example Movie",
    "year": "2026",
    "service": "demo"
  },
  "manifest_url": "https://cdn.example.com/42/master.mpd",
  "manifest_base_url": null,
  "inline_manifest": null,
  "alternate_manifest_urls": [],
  "json_manifest": null,
  "headers": {"Referer": "https://example.com/"},
  "is_live": false,
  "audio_only": false,
  "drm": {
    "system": "widevine",
    "pssh": null,
    "wrm_header": null,
    "init_data": null,
    "service_certificate_b64": null,
    "playready_custom_data": null,
    "clear": false,
    "hls_key": null,
    "hls_iv": null,
    "hls_method": null,
    "license_handle": "lic_1",
    "headers": {}
  },
  "keys": [],
  "subtitle_references": [],
  "chapters": [],
  "attachments": [],
  "lyrics": null,
  "note": ""
}
```

### 6.2 Delivery Hooks (`POST /v1/sessions/{session_id}/hook`)

Any hook may emit `http_fetch` / `cdm_op` / `storage_op` effects before
returning `state: "hook_result"`:

* `license`: `{"hook": "license", "payload": {"playback_handle": "pb_1", "license_handle": "lic_1", "system": "widevine", "challenge_b64": "...", "challenge_soap": ""}}`
  Returns `hook_result`: `{"license_b64": "...", "license_soap": ""}`.
* `prepare_drm`: passes selected track KIDs/PSSHs → returns updated `drm` overrides.
* `augment_tracks`: receives `tracks` (metadata only); return `{"tracks":[{"id":"sub1","media_type":"subtitle","language":"en","url":"https://cdn.example.com/1.vtt"}]}`. URLs must use an approved HTTPS host.
* `filter_tracks`: return `{"keep_track_ids":["v1","sub1"]}` using the unique `track_id` in each summary. Omitting this field preserves all tracks.
* `prepare_download`: passes selected `subtitle_references` → server fetches via `http_fetch` and writes via `save_sidecar` or returns inline subtitle documents.
* `reauthorize`: renew an expired stream with `manifest_url` or `manifest_urls` and optional replacement headers. For VOD, set `vod_asset_id` on playback and confirm the same `asset_id` on renewal.
* `release`: release only the identified playback slot. In a batch the client can send `playback_ack` after release and receive another title in the same session. End the session on DELETE, not on the first release.

---

## 7. Mandatory Client Security Sandbox

Because URSP v1 is open to third-party self-hosted servers, compliant UniDL
clients MUST enforce all of the following rules on every remote session:

1. **Strict `allowed_hosts` enforcement**: Every `http_fetch` URL MUST use
   `https://` and match one of the service's approved `allowed_hosts` patterns
   (exact match or `*.domain.tld` suffix). Redirects outside `allowed_hosts` or
   downgrades to `http://` MUST be rejected.
2. **Private/loopback IP blocking (anti-SSRF & DNS rebinding)**: Before
   connecting, resolve the target hostname and reject loopback (`127.0.0.0/8`,
   `::1`), RFC1918 private ranges (`10.0.0.0/8`, `172.16.0.0/12`,
   `192.168.0.0/16`), link-local/cloud metadata (`169.254.0.0/16`, `fe80::/10`),
   and IPv6 ULA (`fc00::/7`).
3. **Consent on first activation & permission expansion**: When enabling a
   third-party URSP server — or when an already-enabled service adds new
   `allowed_hosts` or sensitive permissions (`read_cookies`, `cdm`) — display
   the declared hosts and permissions and require explicit user approval.
4. **Cookie & credential isolation**:
   * Never forward UniDL's own API keys or another service's tokens/cookies.
   * When `use_cookies: true`, attach only cookies matching the target host and
     strip `Set-Cookie` headers from the response metadata returned to the
     server unless `read_cookies` was approved.
5. **Bounded payloads & safe sidecars**: Cap response bodies returned to the
   remote server (default 8 MiB) so media segments cannot be exfiltrated; allow
   `save_sidecar` only for subtitle/artwork extensions (`.srt`, `.vtt`,
   `.ttml`, `.dfxp`, `.ass`, `.ssa`, `.jpg`, `.jpeg`, `.png`, `.webp`) inside
   UniDL's managed subtitle directory with sanitized basenames.

---

## 8. Minimal Self-Hosted Reference Server (Python / FastAPI)

Any developer can expose a URSP v1 service with a tiny HTTP server:

```python
import base64
import json
import uuid
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Minimal URSP v1 Server")
SESSIONS: dict[str, dict] = {}


class StartReq(BaseModel):
    action: str = "open_url"
    input: str = ""
    settings: dict = {}


class StepReq(BaseModel):
    step_id: str = ""
    event: str
    data: dict = {}


@app.get("/v1/services")
def list_services():
    return {
        "protocol": "ursp/1",
        "server_name": "Self-Hosted Demo",
        "services": [
            {
                "id": "demo",
                "name": "Demo Service",
                "tag": "DEMO",
                "version": "1.0.0",
                "media_types": ["movie"],
                "url_patterns": [r"^https://httpbin\.org/.*$"],
                "allowed_hosts": ["httpbin.org"],
                "permissions": ["http"],
                "auth_mode": "none",
                "drm_systems": [],
                "capabilities": ["open_url"],
                "hooks": ["release"],
                "setting_specs": [],
            }
        ],
    }


@app.post("/v1/services/{service_id}/sessions")
def start_session(service_id: str, req: StartReq):
    if service_id != "demo":
        raise HTTPException(404, "unknown service")
    sid = uuid.uuid4().hex
    SESSIONS[sid] = {"stage": "await_fetch", "input": req.input}
    return {
        "protocol": "ursp/1",
        "session_id": sid,
        "step_id": "st_1",
        "state": "effect",
        "notices": ["Requesting metadata via client network..."],
        "effect": {
            "type": "http_fetch",
            "method": "GET",
            "url": "https://httpbin.org/json",
            "headers": {"Accept": "application/json"},
            "use_cookies": False,
            "follow_redirects": True,
            "timeout": 20,
        },
    }


@app.post("/v1/sessions/{session_id}/step")
def step_session(session_id: str, req: StepReq):
    sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(404, "session not found")
    if req.event == "quit":
        SESSIONS.pop(session_id, None)
        return {"protocol": "ursp/1", "session_id": session_id, "step_id": "st_end", "state": "done"}
    if sess["stage"] == "await_fetch" and req.event == "http_result":
        raw = base64.b64decode(req.data.get("body_b64") or "")
        doc = json.loads(raw.decode("utf-8"))
        title = doc.get("slideshow", {}).get("title") or "Demo Title"
        sess["stage"] = "done"
        return {
            "protocol": "ursp/1",
            "session_id": session_id,
            "step_id": "st_2",
            "state": "playback",
            "playback": {
                "playback_handle": "pb_1",
                "save_name": "Demo.Title.2026",
                "title": {"id": "demo-1", "kind": "movie", "name": title, "year": "2026", "service": "demo"},
                "manifest_url": "https://example.com/demo/master.m3u8",
                "headers": {},
                "drm": {"clear": True},
            },
        }
    return {"protocol": "ursp/1", "session_id": session_id, "step_id": "st_done", "state": "done"}


@app.delete("/v1/sessions/{session_id}")
def close_session(session_id: str):
    SESSIONS.pop(session_id, None)
    return {"protocol": "ursp/1", "session_id": session_id, "closed": True}
```

## Local HLS Probe Plans (UniDL 2.9.6)

Clients advertise `hls_drm_probe_selection`, `hls_metadata_probe` and
`license_init_data` alongside `prepare_drm_probe`.

- `prepare_drm.tracks` includes stable `track_id`, resolution, range, bandwidth,
  encryption and playlist URL metadata. In selected mode this is the final
  encrypted inventory, not a request to select output tracks again.
- A hook may return `{"hls_probe_track_ids": ["track-id"]}`. Once per preparation,
  the client validates those IDs against the input (audio/video only, at most
  1024), probes only their media playlists locally, and calls `prepare_drm`
  again with `hls_probed_track_ids`. Rows include all native `hls_keys`, their
  key formats and complete URIs. No playlist body or media data is uploaded.
  A second probe request in the same preparation is a protocol error.
- After satisfying its entire probe plan, a service may return DRM init data
  with `init_data_complete: true`. Core retains its vault/CDM loop but does not
  rescan the ladder. The service must not mark incomplete or guessed init data
  complete. The returned `license_track_kids` defines that license inventory.
- `license` includes the current `pssh` and `wrm_header` in addition to its
  challenge and opaque handles. Services can bind an exchange to its exact
  authorization without selecting the first header. A result containing
  `fatal_error` stops subsequent WV/PR license attempts for terminal failures.
- For optional VOD metadata, `filter_tracks` may return
  `{"hls_metadata_probe": true}`. The client probes the master locally and
  repeats the hook with `hls_metadata_probed: true` and bounded structured
  `hls_session_data` attributes, not the manifest text. Live is never probed
  through this metadata path. A hook can return standard millisecond `chapters`
  and bounded JSON `track_annotations[track_id].extra` parser metadata. All
  provider-specific identifiers, interpretation and metadata API calls remain
  in the remote plugin. Services must respect client output preferences before
  requesting optional metadata.
