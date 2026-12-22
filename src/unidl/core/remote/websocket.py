"""Session-owned WebSocket operations and connection lifetime."""

from __future__ import annotations

import base64
import logging
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import requests

from ..network import _build_base_ssl_context
from ..remote_service_protocol import (
    UrspProtocolError,
    UrspSandboxError,
    check_host_public_ips,
    validate_ca_bundle_pem,
    validate_ws_url,
)
from .transport import _setting_bool, _ssl_context_with_extra_ca

# Suppress wire-level logging on client WebSocket connections so auth frames never leak.
_WS_SILENT_LOGGER = logging.getLogger("unidl.core.remote_service.ws_silent")
_WS_SILENT_LOGGER.addHandler(logging.NullHandler())
_WS_SILENT_LOGGER.setLevel(logging.WARNING)
_WS_SILENT_LOGGER.propagate = False
_MAX_WS_HANDLES = 4
_MAX_WS_OUTGOING_BYTES = 256 * 1024
_MAX_WS_RECV_BYTES = 2 * 1024 * 1024


@dataclass
class _WsHandle:
    conn: Any
    close_frames: list[str | bytes] = field(default_factory=list)
    auto_replies: list[dict[str, Any]] = field(default_factory=list)
    subprotocol: str = ""

    def finish(self, code=1000, reason="", frames=None) -> None:
        """Only the owner that removed this handle may close the connection."""
        try:
            for frame in self.close_frames if frames is None else frames:
                self.conn.send(frame)
        except Exception:
            pass
        finally:
            try:
                self.conn.close(code=code, reason=reason)
            except Exception:
                try:
                    self.conn.close()
                except Exception:
                    pass


def _ws_library_available() -> bool:
    try:
        import websockets.sync.client  # noqa: F401

        return True
    except Exception:
        return False


def _decode_ws_outgoing_frame(spec: Any) -> str | bytes:
    if isinstance(spec, Mapping):
        ftype = str(spec.get("type") or "text").strip().lower()
        if ftype == "binary":
            raw = base64.b64decode(str(spec.get("data_b64") or ""), validate=False)
            if len(raw) > _MAX_WS_OUTGOING_BYTES:
                raise UrspSandboxError("WebSocket outgoing binary frame exceeds 256 KiB limit")
            return raw
        txt = str(spec.get("text") or "")
        if len(txt.encode("utf-8")) > _MAX_WS_OUTGOING_BYTES:
            raise UrspSandboxError("WebSocket outgoing text frame exceeds 256 KiB limit")
        return txt
    txt = str(spec)
    if len(txt.encode("utf-8")) > _MAX_WS_OUTGOING_BYTES:
        raise UrspSandboxError("WebSocket outgoing text frame exceeds 256 KiB limit")
    return txt


def _frames(items) -> list[str | bytes]:
    """Validate a whole batch before writing even its first frame."""
    if items is None:
        return []
    if not isinstance(items, (list, tuple)) or len(items) > 256:
        raise UrspProtocolError("Expected at most 256 WebSocket frames")
    result = []
    total = 0
    for item in items:
        frame = _decode_ws_outgoing_frame(item)
        total += len(frame.encode() if isinstance(frame, str) else frame)
        if total > _MAX_WS_RECV_BYTES:
            raise UrspSandboxError("WebSocket frame batch exceeds 2 MiB limit")
        result.append(frame)
    return result


def _encode_ws_incoming_frame(raw: str | bytes | bytearray) -> tuple[dict[str, Any], int]:
    if isinstance(raw, (bytes, bytearray)):
        buf = bytes(raw)
        return {"type": "binary", "data_b64": base64.b64encode(buf).decode("ascii")}, len(buf)
    txt = str(raw)
    return {"type": "text", "text": txt}, len(txt.encode("utf-8"))


def _parse_ws_auto_replies(raw_rules: Any) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    if not isinstance(raw_rules, list):
        return rules
    for item in raw_rules[:16]:
        if not isinstance(item, Mapping) or not item.get("match") or "reply" not in item:
            continue
        rules.append(
            {
                "match": str(item["match"]),
                "exact": _setting_bool(item.get("exact"), False),
                "suppress": _setting_bool(item.get("suppress"), True),
                "reply": _decode_ws_outgoing_frame(item["reply"]),
            }
        )
    return rules


def _ws_close_code(exc_or_conn: Any) -> int | None:
    rcvd = getattr(exc_or_conn, "rcvd", None)
    if rcvd is not None and getattr(rcvd, "code", None) is not None:
        return int(rcvd.code)
    code = getattr(exc_or_conn, "close_code", None)
    if code is not None:
        return int(code)
    code = getattr(exc_or_conn, "code", None)
    if isinstance(code, int):
        return code
    return None


class WebSocketTransport:
    """WebSocket operations share the client's permission and cookie scopes."""

    def _init_ws(self) -> None:
        self._ws_handles: dict[str, _WsHandle] = {}
        self._ws_lock = threading.Lock()
        self._ws_closed = False

    def _own_ws(self, conn, close_frames, auto_replies) -> str:
        handle = _WsHandle(conn=conn, close_frames=close_frames, auto_replies=auto_replies)
        registered = False
        try:
            handle.subprotocol = str(getattr(conn, "subprotocol", None) or "")
            with self._ws_lock:
                if self._ws_closed or len(self._ws_handles) >= _MAX_WS_HANDLES:
                    raise UrspSandboxError("WebSocket session closed or at capacity")
                ref = f"ws_{uuid.uuid4().hex}"
                self._ws_handles[ref] = handle
                registered = True
                return ref
        finally:
            if not registered:
                handle.finish(frames=[])

    def _take_ws(self, ref):
        with self._ws_lock:
            return self._ws_handles.pop(ref, None)

    def _discard_ws(self, ref):
        if handle := self._take_ws(ref):
            handle.finish(frames=[])

    def _require_ws_permission(self) -> None:
        if self._ws_closed:
            raise UrspProtocolError("WebSocket session is closed", code="no_session")
        if "ws" not in self.descriptor.permissions:
            raise UrspSandboxError("Service did not declare 'ws' permission")
        if self.server.needs_permission_review(self.descriptor):
            raise UrspSandboxError(
                "Custom remote service requires permission approval before WebSocket access",
                code="permission_review_required",
            )

    def _open_ws_connection(
        self,
        effect: Mapping[str, Any],
        *,
        open_timeout: float,
        ping_interval: float | None,
        ping_timeout: float | None,
    ) -> Any:
        self._require_ws_permission()
        raw_url = str(effect.get("url") or "").strip()
        safe_url, host, port = validate_ws_url(raw_url, self.descriptor.allowed_hosts)
        if not self._skip_dns_check:
            check_host_public_ips(host, port, via_proxy=bool(self.service.ctx.proxy))

        raw_headers = effect.get("headers") if isinstance(effect.get("headers"), Mapping) else {}
        extra_headers: dict[str, str] = {}
        origin_val: str | None = None
        ua_val: str | None = None
        for k, v in raw_headers.items():
            key = str(k).strip()
            if not key:
                continue
            low = key.lower()
            if low == "origin":
                origin_val = str(v)
            elif low == "user-agent":
                ua_val = str(v)
            elif low not in {"cookie", "sec-websocket-protocol"}:
                extra_headers[key] = str(v)
        if "origin" in effect:
            origin_val = str(effect.get("origin") or "")
        if "user_agent" in effect:
            ua_val = str(effect.get("user_agent") or "")

        use_cookies = _setting_bool(effect.get("use_cookies"), False)
        cookie_profile = str(effect.get("cookie_profile") or "").strip()
        if use_cookies and self._can_use_cookies():
            cookie_svc_id = self.service._cookie_service_id()
            if cookie_svc_id:
                jar = self.service.ctx.cookie_store.jar_for(
                    cookie_svc_id,
                    cookie_profile or self.service.ctx.cookie_profile(),
                )
                if jar is not None:
                    req_stub = requests.Request("GET", safe_url.replace("wss://", "https://", 1))
                    prepared = req_stub.prepare()
                    prepared.prepare_cookies(jar)
                    cookie_hdr = prepared.headers.get("Cookie")
                    if cookie_hdr:
                        extra_headers["Cookie"] = str(cookie_hdr)

        ca_bundle_pem = validate_ca_bundle_pem(effect.get("ca_bundle_pem"))
        ssl_ctx = None
        if ca_bundle_pem:
            if not self.server.is_official and "tls_ca" not in self.descriptor.permissions:
                raise UrspSandboxError(
                    "Custom remote service must declare 'tls_ca' permission to supply extra CA certificates",
                    code="tls_ca_not_allowed",
                )
            ssl_ctx = _ssl_context_with_extra_ca(ca_bundle_pem)
        elif safe_url.lower().startswith("wss://"):
            # Load both OS trust roots and certifi (matching HTTP/httpx TLS) to avoid
            # Windows/frozen SSLCertVerificationError on wss:// hosts like pubby.indazn.com.
            ssl_ctx = _build_base_ssl_context(True)

        raw_subprotos = effect.get("subprotocols")
        subprotocols = (
            [str(p).strip() for p in raw_subprotos if str(p).strip()]
            if isinstance(raw_subprotos, (list, tuple))
            else None
        )
        kwargs: dict[str, Any] = {
            "proxy": self.service.ctx.proxy or None,
            "open_timeout": open_timeout,
            "close_timeout": 2.0,
            "ping_interval": ping_interval,
            "ping_timeout": ping_timeout,
            "max_size": _MAX_WS_RECV_BYTES,
            "logger": _WS_SILENT_LOGGER,
        }
        if origin_val:
            kwargs["origin"] = origin_val
        if ua_val is not None:
            kwargs["user_agent_header"] = ua_val or None
        if extra_headers:
            kwargs["additional_headers"] = extra_headers
        if subprotocols:
            kwargs["subprotocols"] = subprotocols
        if ssl_ctx is not None:
            kwargs["ssl"] = ssl_ctx

        if self._ws_factory is not None:
            return self._ws_factory(safe_url, **kwargs)
        try:
            from websockets.exceptions import InvalidStatus
            from websockets.sync.client import ClientConnection, connect
        except ImportError as exc:
            raise UrspProtocolError(
                "WebSocket support requires the 'websockets' package", code="ws_unavailable"
            ) from exc
        class SandboxConnection(ClientConnection):
            def handshake(self, *args, **handshake_kwargs):
                try:
                    return super().handshake(*args, **handshake_kwargs)
                except InvalidStatus as exc:
                    # Some versions of websockets automatically follow redirects.
                    # A new destination must never bypass the URSP host sandbox.
                    if 300 <= exc.response.status_code < 400:
                        raise UrspSandboxError(
                            "WebSocket redirects are not allowed", code="redirect_refused",
                        ) from exc
                    raise

        return connect(safe_url, create_connection=SandboxConnection, **kwargs)

    @staticmethod
    def _send_ws_frames(conn: Any, frames: list[str | bytes]) -> int:
        sent = 0
        for frame in frames:
            conn.send(frame)
            sent += 1
        return sent

    @staticmethod
    def _apply_ws_auto_replies(conn: Any, raw: Any, rules: list[dict[str, Any]]) -> bool:
        if not rules or not isinstance(raw, str):
            return False
        for rule in rules:
            matched = raw == rule["match"] if rule["exact"] else (rule["match"] in raw)
            if matched:
                conn.send(rule["reply"])
                return bool(rule.get("suppress", True))
        return False

    @staticmethod
    def _is_ws_closed_exc(exc: BaseException) -> bool:
        try:
            from websockets.exceptions import ConnectionClosed

            if isinstance(exc, ConnectionClosed):
                return True
        except ImportError:
            pass
        return type(exc).__name__ in {"ConnectionClosed", "ConnectionClosedOK", "ConnectionClosedError"}

    def _exec_ws_op(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        op = str(effect.get("op") or "").strip().lower()
        if op == "snapshot":
            return self._exec_ws_snapshot(effect)
        if op == "open":
            return self._exec_ws_open(effect)
        if op == "send":
            return self._exec_ws_send(effect)
        if op == "recv":
            return self._exec_ws_recv(effect)
        if op == "close":
            return self._exec_ws_close(effect)
        raise UrspSandboxError(f"Unsupported ws_op '{op}'")

    def _exec_ws_snapshot(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        timeout = max(0.5, min(15.0, float(effect.get("timeout") or 5.0)))
        quiet_raw = effect.get("quiet_timeout")
        quiet_timeout = (
            max(0.05, min(5.0, float(quiet_raw))) if quiet_raw is not None else None
        )
        max_frames = max(1, min(2000, int(effect.get("max_frames") or 500)))
        max_bytes = max(1024, min(_MAX_WS_RECV_BYTES, int(effect.get("max_bytes") or 1_048_576)))
        quiet_after = [
            str(s) for s in (effect.get("quiet_after_substrings") or ()) if str(s)
        ][:16]
        stop_after = [
            str(s) for s in (effect.get("stop_after_substrings") or ()) if str(s)
        ][:16]
        initial_frames = _frames(effect.get("initial_frames"))
        close_frames = _frames(effect.get("close_frames"))
        auto_replies = _parse_ws_auto_replies(effect.get("auto_replies"))

        frames: list[dict[str, Any]] = []
        total_bytes = 0
        truncated = False
        timed_out = False
        close_code: int | None = None
        subprotocol = ""
        seen_quiet: set[str] = set()
        seen_stop: set[str] = set()
        try:
            conn = self._open_ws_connection(
                effect, open_timeout=timeout, ping_interval=None, ping_timeout=None
            )
            ref = self._own_ws(conn, close_frames, auto_replies)
            try:
                subprotocol = self._ws_handles[ref].subprotocol
                if initial_frames:
                    self._send_ws_frames(conn, initial_frames)
                deadline = time.monotonic() + timeout
                while len(frames) < max_frames:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    use_quiet = quiet_timeout is not None and (
                        not quiet_after or len(seen_quiet) >= len(quiet_after)
                    )
                    wait_sec = min(remaining, quiet_timeout) if use_quiet and quiet_timeout else remaining
                    try:
                        raw = conn.recv(timeout=wait_sec)
                    except TimeoutError:
                        timed_out = True
                        break
                    except Exception as exc:
                        if self._is_ws_closed_exc(exc):
                            close_code = _ws_close_code(exc)
                            break
                        raise
                    if self._apply_ws_auto_replies(conn, raw, auto_replies):
                        continue
                    encoded, size = _encode_ws_incoming_frame(raw)
                    if total_bytes + size > max_bytes:
                        truncated = True
                        break
                    total_bytes += size
                    frames.append(encoded)
                    if isinstance(raw, str):
                        for needle in quiet_after:
                            if needle in raw:
                                seen_quiet.add(needle)
                        if stop_after:
                            for needle in stop_after:
                                if needle in raw:
                                    seen_stop.add(needle)
                            if len(seen_stop) >= len(stop_after):
                                break
                else:
                    truncated = True
            finally:
                if handle := self._take_ws(ref):
                    handle.finish()
                if close_code is None:
                    close_code = _ws_close_code(conn)
        except UrspSandboxError:
            raise
        except Exception as exc:
            raise UrspProtocolError(
                f"WebSocket snapshot failed ({type(exc).__name__})", code="ws_error"
            ) from exc
        return {
            "ok": True,
            "frames": frames,
            "closed": True,
            "close_code": close_code,
            "subprotocol": subprotocol,
            "truncated": truncated,
            "timed_out": timed_out,
        }

    def _exec_ws_open(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        self._require_ws_permission()
        if len(self._ws_handles) >= _MAX_WS_HANDLES:
            raise UrspSandboxError(f"Too many open WebSocket connections (maximum {_MAX_WS_HANDLES})")
        open_timeout = max(1.0, min(20.0, float(effect.get("open_timeout") or 10.0)))
        raw_pi = effect.get("ping_interval", 20.0)
        ping_interval = None if raw_pi is None else max(5.0, min(60.0, float(raw_pi)))
        raw_pt = effect.get("ping_timeout", 10.0)
        ping_timeout = None if raw_pt is None else max(2.0, min(30.0, float(raw_pt)))
        initial_frames = _frames(effect.get("initial_frames"))
        close_frames = _frames(effect.get("close_frames"))
        auto_replies = _parse_ws_auto_replies(effect.get("auto_replies"))
        try:
            conn = self._open_ws_connection(
                effect,
                open_timeout=open_timeout,
                ping_interval=ping_interval,
                ping_timeout=ping_timeout,
            )
            ref = self._own_ws(conn, close_frames, auto_replies)
            try:
                self._send_ws_frames(conn, initial_frames)
                return {"ok": True, "ws_ref": ref, "subprotocol": self._ws_handles[ref].subprotocol}
            except BaseException:
                self._discard_ws(ref)
                raise
        except UrspSandboxError:
            raise
        except Exception as exc:
            raise UrspProtocolError(
                f"WebSocket open failed ({type(exc).__name__})", code="ws_error"
            ) from exc

    def _exec_ws_send(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        self._require_ws_permission()
        ws_ref = str(effect.get("ws_ref") or "").strip()
        handle = self._ws_handles.get(ws_ref)
        if handle is None:
            raise UrspProtocolError("Unknown or closed WebSocket handle", code="unknown_ws")
        raw_frames = effect.get("frames")
        if raw_frames is None and "frame" in effect:
            raw_frames = [effect["frame"]]
        if not isinstance(raw_frames, list) or not raw_frames:
            raise UrspProtocolError("ws_op send requires non-empty frames")
        frames = _frames(raw_frames)
        try:
            sent = self._send_ws_frames(handle.conn, frames)
        except Exception as exc:
            self._discard_ws(ws_ref)
            raise UrspProtocolError(
                f"WebSocket send failed ({type(exc).__name__})", code="ws_error"
            ) from exc
        return {"ok": True, "sent": sent}

    def _exec_ws_recv(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        self._require_ws_permission()
        ws_ref = str(effect.get("ws_ref") or "").strip()
        handle = self._ws_handles.get(ws_ref)
        if handle is None:
            return {"ok": True, "frames": [], "timed_out": False, "closed": True, "close_code": None}
        timeout = max(0.05, min(15.0, float(effect.get("timeout") or 5.0)))
        max_frames = max(1, min(200, int(effect.get("max_frames") or 1)))
        quiet_raw = effect.get("quiet_timeout")
        quiet_timeout = (
            max(0.05, min(5.0, float(quiet_raw))) if quiet_raw is not None else None
        )
        max_bytes = max(1024, min(_MAX_WS_RECV_BYTES, int(effect.get("max_bytes") or 1_048_576)))

        frames: list[dict[str, Any]] = []
        total_bytes = 0
        truncated = False
        timed_out = False
        closed = False
        close_code: int | None = None
        deadline = time.monotonic() + timeout
        try:
            while len(frames) < max_frames:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                wait_sec = (
                    min(remaining, quiet_timeout)
                    if frames and quiet_timeout is not None
                    else remaining
                )
                try:
                    raw = handle.conn.recv(timeout=wait_sec)
                except TimeoutError:
                    timed_out = True
                    break
                except Exception as exc:
                    if self._is_ws_closed_exc(exc):
                        closed = True
                        close_code = _ws_close_code(exc)
                        self._discard_ws(ws_ref)
                        break
                    raise
                if self._apply_ws_auto_replies(handle.conn, raw, handle.auto_replies):
                    continue
                encoded, size = _encode_ws_incoming_frame(raw)
                if total_bytes + size > max_bytes:
                    truncated = True
                    break
                total_bytes += size
                frames.append(encoded)
        except Exception as exc:
            self._discard_ws(ws_ref)
            raise UrspProtocolError(
                f"WebSocket recv failed ({type(exc).__name__})", code="ws_error"
            ) from exc
        return {
            "ok": True,
            "frames": frames,
            "timed_out": timed_out,
            "closed": closed,
            "close_code": close_code,
            "subprotocol": handle.subprotocol,
            "truncated": truncated,
        }

    def _exec_ws_close(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        ws_ref = str(effect.get("ws_ref") or "").strip()
        handle = self._take_ws(ws_ref)
        if handle is None:
            return {"ok": True, "closed": True}
        try:
            code = int(effect.get("code", 1000))
            if code not in {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014} and not 3000 <= code < 5000:
                raise ValueError
            reason = str(effect.get("reason") or "").encode()[:123].decode(errors="ignore")
            frames = _frames(effect.get("close_frames")) or handle.close_frames
        except (TypeError, ValueError, OverflowError) as exc:
            handle.finish()
            raise UrspProtocolError("Invalid WebSocket close parameters") from exc
        except BaseException:
            handle.finish()
            raise
        handle.finish(code, reason, frames)
        return {"ok": True, "closed": True}

    def _close_all_ws(self) -> None:
        with self._ws_lock:
            self._ws_closed = True
            handles = list(self._ws_handles.values())
            self._ws_handles.clear()
        for handle in handles:
            handle.finish()
