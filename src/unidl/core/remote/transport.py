"""Provider HTTP sessions, request budgets, redirects, TLS and deferred cleanup."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import ssl
import threading
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter

from ...downloader.http_client import HttpClientError, redirect_headers, same_origin
from ..network import NetworkSession, _build_base_ssl_context, _wrap_adapter_with_ssl_context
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


def _http_transport_errors() -> tuple[type[BaseException], ...]:
    errors: list[type[BaseException]] = [requests.RequestException]
    try:
        from curl_cffi.requests import exceptions as curl_exc

        req_exc = getattr(curl_exc, "RequestException", None)
        if isinstance(req_exc, type) and issubclass(req_exc, BaseException):
            errors.append(req_exc)
    except Exception:
        pass
    return tuple(errors)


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

    def _can_use_cookies(self) -> bool:
        return self.server.permits_cookie_use(self.descriptor)

    def _can_read_cookies(self) -> bool:
        return self.server.permits_cookie_read(self.descriptor)

    def _build_provider_session(
        self, *, use_cookies: bool, cookie_profile: str, impersonate: str = ""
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
        target = _resolve_impersonate_target(impersonate) if impersonate else ""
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
        session = self._build_provider_session(
            use_cookies=use_cookies, cookie_profile=cookie_profile, impersonate=eff_impersonate
        )
        try:
            if extra_ssl_ctx is not None and isinstance(session, requests.Session):
                _apply_extra_ca_context(session, extra_ssl_ctx)
            for hop in range(max_hops + 1):
                options = {"json": json_body} if json_body is not None else {"data": body}
                if isinstance(session, requests.Session) or getattr(session, "_unidl_stream_capable", False):
                    options["stream"] = True
                response = session.request(
                    method, current, headers=headers, params=params, timeout=timeout,
                    allow_redirects=False, **options,
                )
                try:
                    code = response.status_code
                    if not max_hops or code not in {301, 302, 303, 307, 308}:
                        yield response
                        return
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
                    if self._provider_factory is None:
                        session.close()
                    session = self._build_provider_session(
                        use_cookies=False, cookie_profile="", impersonate=eff_impersonate
                    )
                current = target
        finally:
            if self._provider_factory is None:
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
        timeout = max(1.0, min(60.0, float(effect.get("timeout") or 30.0)))
        impersonate = str(effect.get("impersonate") or "").strip()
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

        try:
            with self._provider_response(
                method, raw_url, headers=req_headers, params=req_params, body=raw_body or None,
                timeout=timeout, use_cookies=use_cookies, cookie_profile=cookie_profile,
                max_hops=5 if follow_redirects else 0, extra_ssl_ctx=extra_ssl_ctx,
                impersonate=impersonate,
            ) as resp:
                skip = str(effect.get("body_mode") or "auto").strip().lower() == "none"
                if skip:
                    body_b64, body_enc = "", "none"
                else:
                    body_b64, body_enc = encode_http_body(_read_provider_body(resp, DEFAULT_MAX_RESPONSE_BYTES))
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
                    if raw_hdrs is not None and hasattr(raw_hdrs, "getlist"):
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
