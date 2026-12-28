"""Provider HTTP sessions, request budgets, redirects, TLS and deferred cleanup."""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import os
import re
import ssl
import threading
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

from ...downloader.http_client import HttpClientError, redirect_headers, same_origin
from ..diagnostics import activate, current_recorder, should_trace_url
from ..network import (
    NetworkSession,
    _build_base_ssl_context,
    _wrap_adapter_with_ssl_context,
    current_cleanup_remaining,
    request_with_aia_fallback,
    retry_transient_http_call,
)
from ..remote_service_protocol import (
    DEFAULT_MAX_RESPONSE_BYTES,
    UrspProtocolError,
    UrspSandboxError,
    check_host_public_ips,
    encode_http_body,
    strip_sensitive_response_headers,
    validate_ca_bundle_pem,
    validate_client_cert_pair,
    validate_fetch_url,
)

LOG = logging.getLogger(__name__)
_EXTRA_CA_LOCK = threading.Lock()
_EXTRA_CA_CACHE: dict[str, ssl.SSLContext] = {}


def _write_private_temp_pem(path: Path, text: str) -> str:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    return str(path)


def _ssl_context_with_tls(
    *,
    ca_bundle_pem: str = "",
    client_cert_pem: str = "",
    client_key_pem: str = "",
) -> ssl.SSLContext:
    """Build (and cache) a strict TLS SSLContext with optional extra CA and/or mTLS client cert."""
    key_material = json.dumps(
        [ca_bundle_pem, client_cert_pem, client_key_pem], separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()
    with _EXTRA_CA_LOCK:
        cached = _EXTRA_CA_CACHE.get(digest)
        if cached is not None:
            return cached
    context = _build_base_ssl_context(True)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    if ca_bundle_pem:
        try:
            context.load_verify_locations(cadata=ca_bundle_pem)
        except (ssl.SSLError, ValueError) as exc:
            raise UrspSandboxError(
                f"Invalid ca_bundle_pem in http_fetch: {exc}",
                code="invalid_ca_bundle",
            ) from exc
    if client_cert_pem and client_key_pem:
        try:
            with TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                cert_file = _write_private_temp_pem(root / "cert.pem", client_cert_pem)
                key_file = _write_private_temp_pem(root / "key.pem", client_key_pem)
                context.load_cert_chain(certfile=cert_file, keyfile=key_file)
        except (ssl.SSLError, ValueError, OSError) as exc:
            raise UrspSandboxError(
                f"Invalid client_cert_pem/client_key_pem in http_fetch: {exc}",
                code="invalid_client_cert",
            ) from exc
    with _EXTRA_CA_LOCK:
        if len(_EXTRA_CA_CACHE) >= 16:
            _EXTRA_CA_CACHE.clear()
        _EXTRA_CA_CACHE[digest] = context
    return context


def _ssl_context_with_extra_ca(ca_bundle_pem: str) -> ssl.SSLContext:
    """Build (and cache) a strict TLS SSLContext combining default/certifi roots and extra CA PEMs."""
    return _ssl_context_with_tls(ca_bundle_pem=ca_bundle_pem)


def _apply_extra_ca_context(session: requests.Session, context: ssl.SSLContext) -> None:
    """Mount a scoped SSLContext adapter on ``session`` for ``https://`` requests only."""
    previous = session.adapters.get("https://")
    base_adapter = previous if isinstance(previous, HTTPAdapter) else HTTPAdapter()
    replacement = _wrap_adapter_with_ssl_context(base_adapter, context)
    session.mount("https://", replacement)
    if isinstance(previous, HTTPAdapter):
        try:
            previous.close()
        except Exception:
            pass


def _setting_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _curl_cffi_available() -> bool:
    try:
        import curl_cffi.requests  # noqa: F401

        return True
    except Exception:
        return False


def _httpx_available() -> bool:
    try:
        import httpx  # noqa: F401

        return True
    except Exception:
        return False


def _httpx_http2_available() -> bool:
    if not _httpx_available():
        return False
    try:
        import h2  # noqa: F401

        return True
    except Exception:
        return False


def _http_transport_errors() -> tuple[type[BaseException], ...]:
    errors: list[type[BaseException]] = [requests.RequestException]
    try:
        from curl_cffi.requests import exceptions as curl_exc

        req_exc = getattr(curl_exc, "RequestException", None)
        if isinstance(req_exc, type) and issubclass(req_exc, BaseException):
            errors.append(req_exc)
    except Exception:
        pass
    try:
        import httpx

        errors.append(httpx.HTTPError)
    except Exception:
        pass
    try:
        from rnet import exceptions as rnet_exc

        for name in (
            "TimeoutError",
            "RequestError",
            "ConnectionError",
            "ConnectionResetError",
            "DNSResolverError",
            "BodyError",
            "DecodingError",
            "RedirectError",
            "StatusError",
            "UpgradeError",
            "MIMEParseError",
            "URLParseError",
            "BuilderError",
        ):
            cls = getattr(rnet_exc, name, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                errors.append(cls)
    except Exception:
        pass
    return tuple(errors)


def _rnet_available() -> bool:
    try:
        import rnet  # noqa: F401

        return True
    except Exception:
        return False


_RNET_DNS_CONNECT_MARKERS: tuple[str, ...] = (
    "resolveerror",
    "noconnections",
    "dns error",
    "dnsresolvererror",
    'connecterror("dns error"',
    "is_builder error",
)


def _is_rnet_dns_connect_error(exc: BaseException) -> bool:
    """Detect rnet/hickory-dns pre-send resolver failures that OS getaddrinfo handles cleanly."""
    try:
        from rnet import exceptions as rnet_exc

        dns_cls = getattr(rnet_exc, "DNSResolverError", None)
        if isinstance(dns_cls, type) and isinstance(exc, dns_cls):
            return True
    except Exception:
        pass
    text = str(exc or "").lower()
    if (
        not text
        or "certificate_verify_failed" in text
        or "certificate verify failed" in text
        or "timed out" in text
        or "timeout" in text
    ):
        return False
    return any(marker in text for marker in _RNET_DNS_CONNECT_MARKERS)


def _resolve_rnet_impersonate_target(requested: str) -> Any:
    """Resolve an OkHttp / rnet TLS impersonation target if requested."""
    raw = str(requested or "").strip().lower()
    if not raw:
        return None
    # Prefer rnet explicitly for OkHttp profiles or explicit ``rnet:<profile>`` syntax.
    explicit = False
    if raw.startswith("rnet:"):
        raw = raw[5:].strip()
        explicit = True
    if not raw or not re.fullmatch(r"[a-z0-9_.-]{2,40}", raw):
        return None
    if not explicit and not raw.startswith("okhttp"):
        return None
    try:
        from rnet import Impersonate
    except Exception:
        return None
    normalized = raw.replace("-", "_").replace(".", "_")
    by_lower = {
        name.lower(): getattr(Impersonate, name)
        for name in dir(Impersonate)
        if not name.startswith("_")
    }
    if normalized in by_lower:
        return by_lower[normalized]
    no_sep = normalized.replace("_", "")
    for key, val in by_lower.items():
        if key.replace("_", "") == no_sep:
            return val
    return None


def _resolve_impersonate_target(requested: str) -> str:
    """Resolve a requested browser impersonation profile against installed curl_cffi targets."""
    raw = str(requested or "").strip().lower()
    if not raw or not re.fullmatch(r"[a-z0-9_.-]{2,40}", raw):
        return ""
    try:
        from curl_cffi.requests import BrowserType

        supported = {str(item.value).lower() for item in BrowserType}
    except Exception:
        return ""
    if raw in supported:
        return raw
    for family in ("firefox", "chrome", "safari", "edge"):
        if re.fullmatch(family + r"(?:\d+[a-z]?)?", raw):
            if family in supported:
                return family
            versions = [
                (int(match[1]), target) for target in supported
                if (match := re.fullmatch(family + r"(\d+)[a-z]?", target))
            ]
            if versions:
                if requested_version := re.search(r"\d+", raw):
                    requested_number = int(requested_version[0])
                    return min(versions, key=lambda pair: (abs(pair[0] - requested_number), pair))[1]
                return max(versions)[1]
    return ""


class _ProviderSession(NetworkSession):
    def resolve_redirects(self, *args, **kwargs):
        # Requests otherwise drains even a streamed redirect to prepare Response.next.
        # Only _provider_response may follow a redirect after validating each hop.
        return iter(())


def _merge_url_params(url: str, params: Mapping[str, Any] | None) -> str:
    """Append ``params`` onto ``url`` like ``requests`` without wiping existing query parameters."""
    if not params:
        return url
    pairs: list[tuple[str, str]] = []
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            for item in v:
                if item is not None:
                    pairs.append((str(k), str(item)))
        else:
            pairs.append((str(k), str(v)))
    if not pairs:
        return url
    parts = urlsplit(url)
    extra_q = urlencode(pairs)
    new_q = f"{parts.query}&{extra_q}" if parts.query else extra_q
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_q, parts.fragment))


class _HttpxResponseAdapter:
    """Expose the bounded streaming response surface expected by ``ProviderTransport``."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self.status_code = int(response.status_code)
        self.url = str(response.url)
        self.headers = response.headers
        jar = getattr(response.cookies, "jar", None)
        if jar is not None:
            # Avoid httpx.CookieConflict when Set-Cookie repeats a name across paths/domains.
            self.cookies: Any = {
                str(cookie.name): str(cookie.value)
                for cookie in jar
                if getattr(cookie, "name", None) and cookie.value is not None
            }
        else:
            self.cookies = response.cookies

    def iter_content(self, chunk_size: int = 16384) -> Iterator[bytes]:
        return self._response.iter_bytes(chunk_size=chunk_size)

    @property
    def content(self) -> bytes:
        return self._response.read()

    def close(self) -> None:
        self._response.close()


class _HttpxSessionAdapter:
    """Wrap ``httpx.Client`` behind the same ``request()`` / ``close()`` contract."""

    _unidl_stream_capable = True

    def __init__(self, client: Any) -> None:
        self._client = client

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float = 30.0,
        allow_redirects: bool = False,
        data: Any = None,
        json: Any = None,
        stream: bool = True,
    ) -> _HttpxResponseAdapter:
        target_url = _merge_url_params(url, params)
        req_kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": timeout,
        }
        if json is not None:
            req_kwargs["json"] = json
        elif data is not None:
            if isinstance(data, (bytes, bytearray)):
                req_kwargs["content"] = bytes(data)
            elif isinstance(data, str):
                req_kwargs["content"] = data.encode("utf-8")
            elif isinstance(data, Mapping):
                req_kwargs["data"] = data
            else:
                req_kwargs["content"] = str(data).encode("utf-8")
        req = self._client.build_request(method, target_url, **req_kwargs)
        resp = self._client.send(req, stream=bool(stream), follow_redirects=bool(allow_redirects))
        return _HttpxResponseAdapter(resp)

    def close(self) -> None:
        self._client.close()


class _RnetResponseAdapter:
    """Expose the bounded response surface expected by ``ProviderTransport`` for rnet."""

    def __init__(self, reply: Any) -> None:
        from requests.structures import CaseInsensitiveDict

        self.status_code = int(reply.status)
        self.url = str(reply.url)
        self.headers = CaseInsensitiveDict()
        raw_set_cookies: list[str] = []
        for key, val in reply.headers.items():
            if val is None:
                continue
            k_str = key.decode("ascii", errors="ignore") if isinstance(key, bytes) else str(key)
            v_str = val.decode("latin-1", errors="ignore") if isinstance(val, bytes) else str(val)
            if k_str.lower() == "set-cookie":
                raw_set_cookies.append(v_str)
            self.headers[k_str] = v_str
        self._raw_set_cookies = raw_set_cookies
        self.cookies: dict[str, str] = {}
        self._content = bytes(reply.bytes())

    def iter_content(self, chunk_size: int = 16384) -> Iterator[bytes]:
        mv = memoryview(self._content)
        for pos in range(0, len(mv), max(1, int(chunk_size))):
            yield bytes(mv[pos : pos + chunk_size])

    @property
    def content(self) -> bytes:
        return self._content

    @property
    def text(self) -> str:
        from requests.utils import get_encoding_from_headers

        encoding = get_encoding_from_headers(self.headers) or "utf-8"
        return self._content.decode(encoding, errors="replace")

    def close(self) -> None:
        return None


class _RnetSessionAdapter:
    """Wrap ``rnet.BlockingClient`` behind the same ``request()`` / ``close()`` contract."""

    _unidl_stream_capable = True

    def __init__(self, target: Any, *, proxy: str | None = None, cookie_header: str = "") -> None:
        from rnet import BlockingClient, Proxy

        self._client = BlockingClient(
            impersonate=target,
            proxies=[Proxy.all(proxy)] if proxy else [],
            no_proxy=not bool(proxy),
            verify=True,
            timeout=30,
            allow_redirects=False,
            cookie_store=False,
        )
        self._cookie_header = cookie_header

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float = 30.0,
        allow_redirects: bool = False,
        data: Any = None,
        json: Any = None,
        stream: bool = True,
    ) -> _RnetResponseAdapter:
        import json as _json
        import math

        from rnet import Method

        del allow_redirects, stream
        target_url = _merge_url_params(url, params)
        req_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        if self._cookie_header and not any(k.lower() == "cookie" for k in req_headers):
            req_headers["Cookie"] = self._cookie_header
        body: bytes | str | None = None
        if json is not None:
            body = _json.dumps(json, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["Content-Type"] = "application/json; charset=UTF-8"
        elif data is not None:
            if isinstance(data, (bytes, bytearray)):
                body = bytes(data)
            elif isinstance(data, str):
                body = data.encode("utf-8")
            elif isinstance(data, Mapping):
                body = urlencode(list(data.items())).encode("utf-8")
                if not any(k.lower() == "content-type" for k in req_headers):
                    req_headers["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                body = str(data).encode("utf-8")
        seconds = max(1, math.ceil(float(timeout or 30.0)))
        rnet_method = getattr(Method, str(method or "GET").upper())
        with self._client.request(
            rnet_method,
            target_url,
            headers=req_headers,
            body=body,
            timeout=seconds,
        ) as reply:
            return _RnetResponseAdapter(reply)

    def close(self) -> None:
        self._client = None


def _resource_headers(origin: str | None, target: str, headers: Mapping[str, str]) -> dict[str, str]:
    try:
        return redirect_headers(origin or "", target, dict(headers))
    except (HttpClientError, ValueError, AttributeError):
        # No trusted base (e.g. inline JSON). Target validation still runs
        # inside the optional fetch, where malformed resources can be skipped.
        return redirect_headers("", target, dict(headers), crossed_origin=True)


def _gzip_unsupported(response: requests.Response) -> bool:
    if response.status_code == 415:
        return True
    if response.status_code != 400:
        return False
    try:
        data = response.json()
    except ValueError:
        return False
    error = data.get("error") if isinstance(data, Mapping) else None
    return isinstance(error, Mapping) and error.get("code") in (
        "unsupported_content_encoding", "unsupported_gzip", "gzip_not_supported",
    )


def _read_provider_body(
    response: requests.Response, limit: int, byte_range: tuple[int, int] | None = None,
    *, allow_short: bool = False,
) -> bytes:
    """Bound decoded data, including when a server ignores Range."""
    start = 0
    expected = None
    if byte_range and response.status_code < 400:
        first, last = byte_range
        expected = last - first + 1
        if response.status_code == 206:
            match = re.fullmatch(
                r"bytes\s+(\d+)-(\d+)/(\d+|\*)", (response.headers.get("Content-Range") or "").strip(), re.I
            )
            if not match or int(match[1]) != first:
                raise UrspSandboxError("Incorrect Content-Range start")
            end = int(match[2])
            size = None if match[3] == "*" else int(match[3])
            if end < first or (size is not None and end >= size) or (
                end != last and not (allow_short and end < last and size == end + 1)
            ):
                raise UrspSandboxError("Incorrect Content-Range end")
            expected = end - first + 1
        elif response.status_code == 200 and last < limit:
            start = first
        else:
            raise UrspSandboxError("Provider did not honor requested byte range")
    chunks = response.iter_content(chunk_size=16384) if hasattr(response, "iter_content") else (response.content,)
    data = bytearray()
    for chunk in chunks:
        if expected is not None and response.status_code == 200:
            data.extend(chunk[:start + expected - len(data)])
            if len(data) == start + expected:
                break
        else:
            if len(data) + len(chunk) > limit:
                raise UrspSandboxError("HTTP response exceeds max limit", code="body_too_large")
            data.extend(chunk)
    if expected is not None and len(data) - start != expected and not (
        allow_short and response.status_code == 200 and len(data) > start
    ):
        raise UrspSandboxError("Incorrect byte range length")
    return bytes(data[start:])


class ProviderTransport:
    """Provider operations on the owning RemoteServiceSessionClient."""

    def _exec_cleanup_op(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        op = str(effect.get("op") or "").strip().lower()
        cid = str(effect.get("id") or "").strip()
        if len(cid) > 64:
            raise UrspProtocolError("cleanup_op id exceeds 64 characters")
        if not cid:
            raise UrspProtocolError("cleanup_op missing id")
        if op == "clear":
            self._pending_cleanups.pop(cid, None)
            return {"ok": True}
        if op == "register":
            if "http" not in self.descriptor.permissions:
                raise UrspSandboxError("Service did not declare 'http' permission")
            if self.server.needs_permission_review(self.descriptor):
                raise UrspSandboxError("Custom remote service requires permission approval")
            req = effect.get("request")
            if not isinstance(req, Mapping):
                raise UrspProtocolError("cleanup_op register missing request")
            url, host, port = validate_fetch_url(
                str(req.get("url") or ""), self.descriptor.allowed_hosts
            )
            if not self._skip_dns_check:
                check_host_public_ips(host, port, via_proxy=bool(self.service.ctx.proxy))
            if len(self._pending_cleanups) >= 16 and cid not in self._pending_cleanups:
                raise UrspProtocolError("Too many pending cleanups (maximum 16)")
            ca_bundle_pem = validate_ca_bundle_pem(req.get("ca_bundle_pem"))
            if ca_bundle_pem and not self.server.is_official and "tls_ca" not in self.descriptor.permissions:
                raise UrspSandboxError(
                    "Custom remote service must declare 'tls_ca' permission to supply extra CA certificates",
                    code="tls_ca_not_allowed",
                )
            client_cert_pem, client_key_pem = validate_client_cert_pair(
                req.get("client_cert_pem"), req.get("client_key_pem")
            )
            if (
                client_cert_pem
                and not self.server.is_official
                and "tls_client_cert" not in self.descriptor.permissions
            ):
                raise UrspSandboxError(
                    "Custom remote service must declare 'tls_client_cert' permission to supply client TLS certificates",
                    code="tls_client_cert_not_allowed",
                )
            cleanup_spec = {
                "method": str(req.get("method") or "POST").upper(),
                "url": url,
                "params": dict(req.get("params") or {}) if isinstance(req.get("params"), Mapping) else {},
                "headers": dict(req.get("headers") or {}) if isinstance(req.get("headers"), Mapping) else {},
                "body_b64": str(req.get("body_b64") or ""),
                "use_cookies": _setting_bool(req.get("use_cookies"), False),
                "cookie_profile": str(req.get("cookie_profile") or ""),
                "timeout": max(1.0, min(10.0, float(req.get("timeout") or 5.0))),
            }
            if ca_bundle_pem:
                cleanup_spec["ca_bundle_pem"] = ca_bundle_pem
            if client_cert_pem:
                cleanup_spec["client_cert_pem"] = client_cert_pem
                cleanup_spec["client_key_pem"] = client_key_pem
            self._pending_cleanups[cid] = cleanup_spec
            return {"ok": True}
        raise UrspSandboxError(f"Unsupported cleanup_op '{op}'")

    def _run_pending_cleanups(self) -> None:
        if not self._pending_cleanups:
            return
        items = list(self._pending_cleanups.values())
        self._pending_cleanups.clear()

        def release(spec):
            try:
                self._exec_http_fetch({
                    **spec, "follow_redirects": False, "body_mode": "none",
                    "timeout": min(5.0, spec["timeout"]),
                })
            except Exception:
                LOG.debug("Deferred remote cleanup request failed")

        # Retain the caller's cancellation and cleanup deadline on worker threads.
        if len(items) == 1:
            release(items[0])
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for spec in items:
                    pool.submit(copy_context().run, release, spec)

    def _get_rnet_lock(self) -> threading.Lock:
        lock = getattr(self, "_rnet_pool_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._rnet_pool_lock = lock
        return lock

    def _get_rnet_pool(self) -> dict[tuple[str, str, str], _RnetSessionAdapter]:
        pool = getattr(self, "_rnet_pool", None)
        if pool is None:
            pool = {}
            self._rnet_pool = pool
        return pool

    def _get_rnet_disabled_proxies(self) -> set[str]:
        disabled = getattr(self, "_rnet_disabled_proxies", None)
        if disabled is None:
            disabled = set()
            self._rnet_disabled_proxies = disabled
        return disabled

    def _mark_rnet_dns_broken(self, proxy_url: str | None) -> None:
        with self._get_rnet_lock():
            self._get_rnet_disabled_proxies().add(str(proxy_url or "").strip())

    def _evict_rnet_session(self, session: Any) -> None:
        pool_key = getattr(session, "_unidl_pool_key", None)
        if not pool_key:
            return
        with self._get_rnet_lock():
            existing = self._get_rnet_pool().get(pool_key)
            if existing is session:
                self._get_rnet_pool().pop(pool_key, None)

    def _close_rnet_sessions(self) -> None:
        pool = getattr(self, "_rnet_pool", None)
        if not pool:
            return
        with self._get_rnet_lock():
            adapters = list(pool.values())
            pool.clear()
        for adapter in adapters:
            try:
                adapter.close()
            except Exception:
                pass

    def _can_use_cookies(self) -> bool:
        return self.server.permits_cookie_use(self.descriptor)

    def _can_read_cookies(self) -> bool:
        return self.server.permits_cookie_read(self.descriptor)

    def _build_provider_session(
        self,
        *,
        use_cookies: bool,
        cookie_profile: str,
        impersonate: str = "",
        http_client: str = "",
        http2: bool | None = None,
        extra_ssl_ctx: ssl.SSLContext | None = None,
        allow_rnet: bool = True,
    ) -> Any:
        if self._provider_factory is not None:
            return self._provider_factory()
        cookie_svc_id = self.service._cookie_service_id()
        jar = None
        if use_cookies and self._can_use_cookies() and cookie_svc_id:
            jar = self.service.ctx.cookie_store.jar_for(
                cookie_svc_id,
                cookie_profile or self.service.ctx.cookie_profile(),
            )
        proxy_url = str(self.service.ctx.proxy or "").strip() or None
        rnet_target = _resolve_rnet_impersonate_target(impersonate) if impersonate else None
        rnet_skipped_for_dns = False
        if rnet_target is not None:
            with self._get_rnet_lock():
                rnet_disabled = (proxy_url or "") in self._get_rnet_disabled_proxies()
            if not allow_rnet or rnet_disabled:
                rnet_skipped_for_dns = True
            else:
                try:
                    cookie_hdr = ""
                    if jar is not None:
                        cookie_hdr = "; ".join(f"{c.name}={c.value}" for c in jar if c.name)
                    pool_key = (str(rnet_target), proxy_url or "", cookie_hdr)
                    with self._get_rnet_lock():
                        pool = self._get_rnet_pool()
                        adapter = pool.get(pool_key)
                        if adapter is None:
                            adapter = _RnetSessionAdapter(
                                rnet_target, proxy=proxy_url, cookie_header=cookie_hdr
                            )
                            adapter._unidl_pool_key = pool_key  # type: ignore[attr-defined]
                            if len(pool) >= 8:
                                pool.clear()
                            pool[pool_key] = adapter
                        return adapter
                except Exception:
                    LOG.debug("rnet impersonate=%s unavailable; falling back", impersonate)
        target = _resolve_impersonate_target(impersonate) if impersonate else ""
        if not target and rnet_skipped_for_dns:
            target = _resolve_impersonate_target("chrome")
        if target:
            try:
                from curl_cffi import CurlHttpVersion
                from curl_cffi import requests as curl_requests

                proxy_url = str(self.service.ctx.proxy or "").strip() or None
                csess = curl_requests.Session(
                    impersonate=target,
                    default_headers=False,
                    http_version=CurlHttpVersion.V2TLS,
                    allow_redirects=False,
                    verify=True,
                    trust_env=False,
                    proxy=proxy_url,
                    discard_cookies=not use_cookies,
                )
                if jar is not None:
                    for cookie in jar:
                        try:
                            csess.cookies.set(
                                cookie.name,
                                cookie.value,
                                domain=cookie.domain or "",
                                path=cookie.path or "/",
                            )
                        except Exception:
                            continue
                csess._unidl_stream_capable = True  # type: ignore[attr-defined]
                return csess
            except Exception:
                LOG.debug("curl_cffi impersonate=%s unavailable; falling back to requests", target)
        req_client = str(http_client or "").strip().lower()
        want_httpx = req_client == "httpx" or (not req_client and http2 is True)
        if want_httpx:
            try:
                import httpx

                proxy_url = str(self.service.ctx.proxy or "").strip() or None
                use_h2 = _httpx_http2_available() if (http2 is None or http2) else False
                ssl_ctx = extra_ssl_ctx if extra_ssl_ctx is not None else _build_base_ssl_context(True)
                client = httpx.Client(
                    http2=use_h2,
                    verify=ssl_ctx,
                    proxy=proxy_url,
                    follow_redirects=False,
                    trust_env=False,
                )
                if jar is not None:
                    for cookie in jar:
                        try:
                            client.cookies.set(
                                cookie.name,
                                cookie.value,
                                domain=cookie.domain or "",
                                path=cookie.path or "/",
                            )
                        except Exception:
                            continue
                return _HttpxSessionAdapter(client)
            except Exception:
                LOG.debug("httpx transport unavailable; falling back to requests")
        # Use user's service-level proxy and (only if allowed) local cookie jar.
        sess = _ProviderSession()
        sess.trust_env = False
        if self.service.ctx.proxy:
            sess.proxies = {"http": self.service.ctx.proxy, "https": self.service.ctx.proxy}
        if jar is not None:
            sess.cookies.update(jar)
        return sess

    def _provider_url(self, url: str) -> str:
        safe, host, port = validate_fetch_url(url.strip(), self.descriptor.allowed_hosts, allow_http=False)
        if not self._skip_dns_check:
            check_host_public_ips(host, port, via_proxy=bool(self.service.ctx.proxy))
        return safe

    @contextmanager
    def _provider_response(
        self, method, url, *, headers, params, timeout, use_cookies, cookie_profile,
        body=None, json_body=None, max_hops=3, extra_ssl_ctx=None, impersonate="",
        http_client="", http2=None,
    ) -> Iterator[Any]:
        """One transport boundary for workflow effects, cleanups and local probes."""
        if "http" not in self.descriptor.permissions:
            raise UrspSandboxError("Service did not declare 'http' permission")
        if self.server.needs_permission_review(self.descriptor):
            raise UrspSandboxError(
                "Custom remote service requires permission approval before network access",
                code="permission_review_required",
            )
        current = self._provider_url(url)
        eff_impersonate = "" if extra_ssl_ctx is not None else str(impersonate or "").strip()
        eff_client = str(http_client or "").strip().lower()
        session = self._build_provider_session(
            use_cookies=use_cookies,
            cookie_profile=cookie_profile,
            impersonate=eff_impersonate,
            http_client=eff_client,
            http2=http2,
            extra_ssl_ctx=extra_ssl_ctx,
        )
        try:
            if extra_ssl_ctx is not None and isinstance(session, requests.Session):
                _apply_extra_ca_context(session, extra_ssl_ctx)
            for hop in range(max_hops + 1):
                options = {"json": json_body} if json_body is not None else {"data": body}
                if isinstance(session, requests.Session) or getattr(session, "_unidl_stream_capable", False):
                    options["stream"] = True
                trace_direct = not isinstance(session, requests.Session)
                traced_url = _merge_url_params(current, params) if trace_direct else current
                recorder = current_recorder() if trace_direct and should_trace_url(traced_url) else None
                req_payload = json_body if json_body is not None else body
                if recorder is not None:
                    traced_headers = dict(headers or {})
                    has_session_cookies = bool(
                        (use_cookies and self._can_use_cookies())
                        or getattr(session, "_cookie_header", "")
                    )
                    if has_session_cookies and "cookie" not in {str(k).lower() for k in traced_headers}:
                        traced_headers["Cookie"] = "<redacted>"
                    recorder.record_request(method, traced_url, traced_headers, req_payload)
                started = time.monotonic()
                try:
                    if isinstance(session, requests.Session):
                        remaining = current_cleanup_remaining()
                        delays = () if (remaining is not None and remaining <= 1.2) else (0.4,)
                        pre_only = method.upper() not in {"GET", "HEAD"}
                        if extra_ssl_ctx is None:
                            response = request_with_aia_fallback(
                                session,
                                method,
                                current,
                                retry_delays=delays,
                                pre_response_only=pre_only,
                                headers=headers,
                                params=params,
                                timeout=timeout,
                                allow_redirects=False,
                                **options,
                            )
                        else:
                            response = retry_transient_http_call(
                                session,
                                functools.partial(
                                    session.request,
                                    method,
                                    current,
                                    headers=headers,
                                    params=params,
                                    timeout=timeout,
                                    allow_redirects=False,
                                    **options,
                                ),
                                retry_delays=delays,
                                pre_response_only=pre_only,
                            )
                    else:
                        response = session.request(
                            method, current, headers=headers, params=params, timeout=timeout,
                            allow_redirects=False, **options,
                        )
                except Exception as exc:
                    if (
                        isinstance(session, _RnetSessionAdapter)
                        and hop == 0
                        and self._provider_factory is None
                        and _is_rnet_dns_connect_error(exc)
                    ):
                        self._evict_rnet_session(session)
                        self._mark_rnet_dns_broken(self.service.ctx.proxy)
                        LOG.debug(
                            "rnet hickory-dns failed (%s); falling back to system-DNS transport",
                            exc,
                        )
                        session = self._build_provider_session(
                            use_cookies=use_cookies,
                            cookie_profile=cookie_profile,
                            impersonate=eff_impersonate,
                            http_client=eff_client,
                            http2=http2,
                            extra_ssl_ctx=extra_ssl_ctx,
                            allow_rnet=False,
                        )
                        if extra_ssl_ctx is not None and isinstance(session, requests.Session):
                            _apply_extra_ca_context(session, extra_ssl_ctx)
                        started = time.monotonic()
                        try:
                            response = session.request(
                                method, current, headers=headers, params=params,
                                timeout=timeout, allow_redirects=False, **options,
                            )
                        except Exception as retry_exc:
                            if recorder is not None:
                                recorder.record_response(
                                    method,
                                    traced_url,
                                    None,
                                    request_body=req_payload,
                                    elapsed=time.monotonic() - started,
                                    error=retry_exc,
                                )
                            raise
                    else:
                        if recorder is not None:
                            recorder.record_response(
                                method,
                                traced_url,
                                None,
                                request_body=req_payload,
                                elapsed=time.monotonic() - started,
                                error=exc,
                            )
                        self._evict_rnet_session(session)
                        raise
                try:
                    code = response.status_code
                    if not max_hops or code not in {301, 302, 303, 307, 308}:
                        body_err: BaseException | None = None
                        try:
                            yield response
                        except BaseException as exc:
                            body_err = exc
                            raise
                        finally:
                            if recorder is not None:
                                has_preview = (
                                    isinstance(response, _RnetResponseAdapter)
                                    or getattr(response, "_debug_body_preview", None) is not None
                                )
                                recorder.record_response(
                                    method,
                                    traced_url,
                                    response,
                                    request_body=req_payload,
                                    streamed=not has_preview,
                                    elapsed=time.monotonic() - started,
                                    error=body_err,
                                )
                        return
                    if recorder is not None:
                        recorder.record_response(
                            method,
                            traced_url,
                            response,
                            request_body=req_payload,
                            streamed=True,
                            elapsed=time.monotonic() - started,
                        )
                    location = response.headers.get("Location")
                    if not location or hop >= max_hops:
                        raise UrspSandboxError("Unable to follow provider redirect")
                    target = self._provider_url(urljoin(current, location))
                finally:
                    if hasattr(response, "close"):
                        response.close()
                params = None
                if (code == 303 and method != "HEAD") or (code in {301, 302} and method == "POST"):
                    method, body, json_body = "GET", None, None
                    headers = {k: v for k, v in headers.items() if k.lower() not in {
                        "content-length", "content-type", "transfer-encoding", "content-encoding",
                    }}
                if not same_origin(current, target):
                    if method not in {"GET", "HEAD"} or body or json_body is not None:
                        raise UrspSandboxError("Cannot forward a provider request body across origins")
                    headers = redirect_headers(current, target, headers)
                    # Never carry a cookie jar, session auth or extra trust roots across origins.
                    if self._provider_factory is None and not getattr(session, "_unidl_pool_key", None):
                        session.close()
                    session = self._build_provider_session(
                        use_cookies=False,
                        cookie_profile="",
                        impersonate=eff_impersonate,
                        http_client=eff_client,
                        http2=http2,
                    )
                current = target
        finally:
            if self._provider_factory is None and not getattr(session, "_unidl_pool_key", None):
                session.close()

    def _exec_http_fetch(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        raw_url = str(effect.get("url") or "").strip()
        method = str(effect.get("method") or "GET").strip().upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
            raise UrspSandboxError(f"Unsupported HTTP method '{method}'")

        req_headers = {
            str(k): str(v)
            for k, v in (effect.get("headers") or {}).items()
            if str(k).strip()
        }
        req_params = effect.get("params") if isinstance(effect.get("params"), Mapping) else None
        raw_body = b""
        if effect.get("body_b64"):
            raw_body = base64.b64decode(str(effect["body_b64"]), validate=False)

        use_cookies = _setting_bool(effect.get("use_cookies"), False)
        cookie_profile = str(effect.get("cookie_profile") or "").strip()
        follow_redirects = _setting_bool(effect.get("follow_redirects"), True)
        debug_trace = _setting_bool(effect.get("debug_trace"), True)
        timeout = max(1.0, min(60.0, float(effect.get("timeout") or 30.0)))
        cleanup_remaining = current_cleanup_remaining()
        if cleanup_remaining is not None:
            if cleanup_remaining <= 0.3:
                return {"status_code": 0, "url": raw_url, "headers": {}, "body_b64": "", "error": "playback cleanup timed out"}
            if cleanup_remaining > 2.0:
                timeout = min(timeout, max(1.0, cleanup_remaining - 1.5))
            else:
                timeout = min(timeout, max(0.25, cleanup_remaining * 0.5))
        impersonate = str(effect.get("impersonate") or "").strip()
        http_client = str(effect.get("http_client") or "").strip().lower()
        if http_client not in {"", "requests", "httpx"}:
            http_client = ""
        http2_raw = effect.get("http2")
        http2 = None if http2_raw is None else _setting_bool(http2_raw, False)
        ca_bundle_pem = validate_ca_bundle_pem(effect.get("ca_bundle_pem"))
        if ca_bundle_pem:
            if not self.server.is_official and "tls_ca" not in self.descriptor.permissions:
                raise UrspSandboxError(
                    "Custom remote service must declare 'tls_ca' permission to supply extra CA certificates",
                    code="tls_ca_not_allowed",
                )
        client_cert_pem, client_key_pem = validate_client_cert_pair(
            effect.get("client_cert_pem"), effect.get("client_key_pem")
        )
        if client_cert_pem:
            if not self.server.is_official and "tls_client_cert" not in self.descriptor.permissions:
                raise UrspSandboxError(
                    "Custom remote service must declare 'tls_client_cert' permission to supply client TLS certificates",
                    code="tls_client_cert_not_allowed",
                )
        extra_ssl_ctx = (
            _ssl_context_with_tls(
                ca_bundle_pem=ca_bundle_pem,
                client_cert_pem=client_cert_pem,
                client_key_pem=client_key_pem,
            )
            if (ca_bundle_pem or client_cert_pem)
            else None
        )

        trace_ctx = nullcontext() if debug_trace else activate(None)
        try:
            with trace_ctx, self._provider_response(
                method, raw_url, headers=req_headers, params=req_params, body=raw_body or None,
                timeout=timeout, use_cookies=use_cookies, cookie_profile=cookie_profile,
                max_hops=5 if follow_redirects else 0, extra_ssl_ctx=extra_ssl_ctx,
                impersonate=impersonate, http_client=http_client, http2=http2,
            ) as resp:
                skip = str(effect.get("body_mode") or "auto").strip().lower() == "none"
                if skip:
                    body_b64, body_enc = "", "none"
                else:
                    raw_resp_body = _read_provider_body(resp, DEFAULT_MAX_RESPONSE_BYTES)
                    if current_recorder() is not None and not isinstance(resp, _RnetResponseAdapter):
                        try:
                            resp._debug_body_preview = raw_resp_body[:65536]  # type: ignore[attr-defined]
                        except Exception:
                            pass
                    body_b64, body_enc = encode_http_body(raw_resp_body)
                expose_resp_cookies = self._can_read_cookies() or not use_cookies
                safe_headers = strip_sensitive_response_headers(
                    resp.headers, allow_cookies=expose_resp_cookies
                )
                resp_cookies: dict[str, str] = {}
                resp_set_cookies: list[str] = []
                if expose_resp_cookies:
                    try:
                        resp_cookies = {str(k): str(v) for k, v in resp.cookies.items()}
                    except Exception:
                        resp_cookies = {}
                    raw_obj = getattr(resp, "raw", None)
                    raw_hdrs = getattr(raw_obj, "headers", None)
                    raw_rnet_cookies = getattr(resp, "_raw_set_cookies", None)
                    if raw_rnet_cookies:
                        resp_set_cookies = [str(v) for v in raw_rnet_cookies if v]
                    elif raw_hdrs is not None and hasattr(raw_hdrs, "getlist"):
                        resp_set_cookies = [str(v) for v in raw_hdrs.getlist("Set-Cookie") if v]
                    elif hasattr(resp.headers, "get_list"):
                        resp_set_cookies = [
                            str(v) for v in resp.headers.get_list("set-cookie") if v
                        ]
                    elif safe_headers.get("Set-Cookie"):
                        resp_set_cookies = [str(safe_headers["Set-Cookie"])]
                status_code = int(resp.status_code)
                final_url = str(resp.url or raw_url)
        except _http_transport_errors() as exc:
            return {"status_code": 0, "url": raw_url, "headers": {}, "body_b64": "", "error": str(exc)}
        return {
            "status_code": status_code,
            "url": final_url,
            "headers": safe_headers,
            "cookies": resp_cookies,
            "set_cookies": resp_set_cookies,
            "body_b64": body_b64,
            "body_encoding": body_enc,
            "error": "",
        }

    def _exec_http_batch(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        items = effect.get("requests", [])
        if not isinstance(items, list):
            raise UrspSandboxError("http_batch requires a requests list")
        if len(items) > 100 or any(not isinstance(item, Mapping) for item in items):
            raise UrspSandboxError("http_batch requires at most 100 request objects")
        ids = [str(item.get("id", f"r{idx}")) for idx, item in enumerate(items)]
        if len(set(ids)) != len(ids) or not all(ids):
            raise UrspSandboxError("http_batch requires unique nonempty IDs")
        max_workers = max(1, min(6, int(effect.get("max_concurrency") or 4)))
        results = [{} for _ in items]
        remaining = 4 * DEFAULT_MAX_RESPONSE_BYTES
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for offset in range(0, len(items), 20):
                futs = {
                    pool.submit(copy_context().run, self._exec_http_fetch, item): idx
                    for idx, item in enumerate(items[offset:offset + 20], offset)
                }
                for fut in as_completed(futs):
                    idx = futs.pop(fut)
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {"status_code": 0, "url": "", "headers": {}, "body_b64": "", "error": str(exc)}
                    size = len(res.get("body_b64", ""))
                    if size > remaining:
                        res = {"status_code": 0, "url": "", "headers": {}, "body_b64": "",
                               "error": "Batch response exceeds the aggregate body limit"}
                    else:
                        remaining -= size
                    results[idx] = {**res, "id": ids[idx]}
        return {"results": results}

    def fetch_local_bytes(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        byte_range: tuple[int, int] | None = None,
        use_cookies: bool = False,
        cookie_profile: str = "",
        timeout: float = 15.0,
        max_bytes: int = 2 * 1024 * 1024,
        allow_short: bool = False,
    ) -> tuple[int, str, bytes]:
        """Fetch a bounded local resource, never forwarding its body to the control plane."""
        req_headers = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip()}
        if byte_range is not None:
            req_headers["Range"] = f"bytes={int(byte_range[0])}-{int(byte_range[1])}"
        req_method = str(method or "GET").strip().upper()
        if req_method not in {"GET", "POST"}:
            raise UrspSandboxError(f"Unsupported local fetch method '{req_method}'")
        cap = max(1, min(DEFAULT_MAX_RESPONSE_BYTES, int(max_bytes)))
        if byte_range is not None:
            first, last = byte_range
            if first < 0 or first > last or last - first + 1 > cap:
                raise UrspSandboxError("Invalid or oversized byte range")
            req_headers["Accept-Encoding"] = "identity"
        with self._provider_response(
            req_method, url, headers=req_headers, params=params, json_body=json_body,
            timeout=max(1.0, min(30.0, float(timeout))),
            use_cookies=_setting_bool(use_cookies, False), cookie_profile=cookie_profile,
        ) as resp:
            body = _read_provider_body(resp, cap, byte_range, allow_short=allow_short)
            return int(resp.status_code), str(resp.url or url), body
