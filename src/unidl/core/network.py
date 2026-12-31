"""Cooperative network cancellation without closing another session's sockets."""

from __future__ import annotations

import errno
import http.client
import os
import select
import socket
import ssl
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs7
from requests.adapters import HTTPAdapter, TimeoutSauce
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util import connection as _urllib3_connection

_ORIG_URLLIB3_CREATE_CONNECTION = _urllib3_connection.create_connection
_HAPPY_EYEBALLS_STAGGER = 0.25
_HAPPY_EYEBALLS_MAX_INFLIGHT = 6
_CONNECT_IN_PROGRESS_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EINPROGRESS", None),
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EAGAIN", None),
        10035,  # WSAEWOULDBLOCK (Windows)
        10036,  # WSAEINPROGRESS (Windows)
    )
    if code is not None
)

_active: ContextVar[tuple[NetworkCancellation, ...]] = ContextVar("unidl_network_cancellation", default=())
_cleanup_deadline: ContextVar[float | None] = ContextVar("unidl_cleanup_deadline", default=None)


@dataclass(frozen=True, slots=True)
class PlaybackOutcome:
    """Exit reason passed from delivery callers to service release hooks."""

    cause: str
    detail: str = ""


_playback_outcome: ContextVar[PlaybackOutcome | None] = ContextVar("unidl_playback_outcome", default=None)


class NetworkStopped(OSError):
    """The owner interrupted its network operation."""


class NetworkCancellation:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._sockets: dict[object, socket.socket] = {}

    @contextmanager
    def activate(self):
        token = _active.set((*_active.get(), self))
        try:
            yield
        finally:
            _active.reset(token)

    @contextmanager
    def suspend(self):
        token = _active.set(tuple(scope for scope in _active.get() if scope is not self))
        try:
            yield
        finally:
            _active.reset(token)

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def cancel(self) -> None:
        # shutdown(), not close(): a buffered HTTP response may still own the
        # socket. Also don't call response.close() while a read holds its lock.
        with self._lock:
            self._stop.set()
            sockets = tuple(self._sockets.values())
            self._sockets.clear()
            for sock in sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _attach(self, key, sock) -> None:
        with self._lock:
            if self.stopped:
                raise NetworkStopped("network operation canceled")
            self._sockets[key] = sock

    def _detach(self, key) -> None:
        with self._lock:
            self._sockets.pop(key, None)


def network_checkpoint() -> None:
    if any(scope.stopped for scope in _active.get()):
        raise NetworkStopped("network operation canceled")


@contextmanager
def playback_cleanup_scope(*, timeout: float = 6.0):
    """Permit only bounded cleanup requests after the owning job is canceled."""
    cleanup = NetworkCancellation()
    deadline = _cleanup_deadline.set(time.monotonic() + timeout)
    scopes = _active.set((cleanup,))
    timer = threading.Timer(timeout, cleanup.cancel)
    timer.daemon = True
    try:
        timer.start()
        yield
    finally:
        timer.cancel()
        cleanup.cancel()
        _active.reset(scopes)
        _cleanup_deadline.reset(deadline)


def current_cleanup_remaining() -> float | None:
    """Return remaining seconds inside the active playback cleanup scope, if any."""
    deadline = _cleanup_deadline.get()
    return None if deadline is None else deadline - time.monotonic()


@contextmanager
def playback_outcome_scope(cause: str, detail: str = ""):
    """Expose why a playback is ending to service release_playback hooks."""
    token = _playback_outcome.set(PlaybackOutcome(cause=str(cause or "user"), detail=str(detail or "")))
    try:
        yield
    finally:
        _playback_outcome.reset(token)


def current_playback_outcome() -> PlaybackOutcome | None:
    """Return the active release outcome when inside playback_outcome_scope()."""
    return _playback_outcome.get()


def _cleanup_timeout(timeout, remaining: float):
    if remaining <= 0:
        raise NetworkStopped("playback cleanup timed out")
    if isinstance(timeout, TimeoutSauce):
        timeout = timeout.clone()
        timeout.start_connect()
        connect, read = timeout.connect_timeout, timeout.read_timeout
        if isinstance(timeout.total, (int, float)):
            remaining = min(remaining, timeout.total)
    elif isinstance(timeout, tuple):
        connect, read = timeout
    else:
        connect = read = timeout

    def bounded(value):
        return min(remaining, value) if isinstance(value, (int, float)) else remaining

    return TimeoutSauce(connect=bounded(connect), read=bounded(read), total=remaining)


def network_retry_delay(seconds: float) -> None:
    """Wait between requests, including preparation before a delivery exists."""
    scopes = _active.get()
    if not scopes:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while True:
        network_checkpoint()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        scopes[-1]._stop.wait(min(remaining, 0.05))


class SocketLease:
    """Keep the actual socket interruptible until the blocking I/O is done."""

    def __init__(self, sock, *, duplicate: bool = False):
        self.scopes = _active.get()
        # TLS can take ownership of the socket descriptor during a handshake.
        # A duplicate can still interrupt that same TCP connection.
        self.owned = None
        if duplicate and self.scopes and sock is not None:
            try:
                self.owned = sock.dup()
            except (AttributeError, NotImplementedError):
                pass  # TLS-in-TLS wrappers can already own the descriptor.
        watched = self.owned if self.owned is not None else sock
        try:
            if watched is not None:
                for scope in self.scopes:
                    scope._attach(self, watched)
            network_checkpoint()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        for scope in self.scopes:
            scope._detach(self)
        if self.owned is not None:
            self.owned.close()
            self.owned = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def _interleave_addrinfos(
    infos: Sequence[tuple[Any, ...]],
) -> list[tuple[Any, ...]]:
    """Interleave IPv6 and IPv4 candidates per RFC 8305, preserving OS family preference."""
    if len(infos) <= 1:
        return list(infos)
    first_family = infos[0][0]
    primary: list[tuple[Any, ...]] = []
    secondary: list[tuple[Any, ...]] = []
    for info in infos:
        if info[0] == first_family:
            primary.append(info)
        else:
            secondary.append(info)
    if not secondary:
        return primary
    ordered: list[tuple[Any, ...]] = []
    for idx in range(max(len(primary), len(secondary))):
        if idx < len(primary):
            ordered.append(primary[idx])
        if idx < len(secondary):
            ordered.append(secondary[idx])
    return ordered


def _wait_connect_ready(pending: list[socket.socket], wait_seconds: float) -> list[socket.socket]:
    """Wait until any non-blocking connecting socket succeeds or fails (Windows + POSIX safe)."""
    if not pending:
        return []
    timeout = max(0.0, float(wait_seconds))
    if sys.platform != "win32" and hasattr(select, "poll"):
        poller = select.poll()
        by_fd: dict[int, socket.socket] = {}
        mask = select.POLLOUT | select.POLLERR | select.POLLHUP
        for sock in pending:
            fd = sock.fileno()
            if fd < 0:
                continue
            by_fd[fd] = sock
            poller.register(fd, mask)
        if not by_fd:
            return []
        events = poller.poll(int(timeout * 1000))
        return [by_fd[fd] for fd, _ev in events if fd in by_fd]
    _, writable, exceptional = select.select([], pending, pending, timeout)
    ready: list[socket.socket] = []
    seen: set[int] = set()
    for sock in (*writable, *exceptional):
        sid = id(sock)
        if sid not in seen:
            seen.add(sid)
            ready.append(sock)
    return ready


# getaddrinfo has no portable cancellation API. Limit abandoned resolver
# calls even when the OS resolver hangs and the caller has moved on.
_RESOLVER_SLOTS = threading.BoundedSemaphore(16)


def _resolve_candidates(host: str, port: int, deadline: float | None):
    family = _urllib3_connection.allowed_gai_family()

    def interval() -> float:
        network_checkpoint()
        if deadline is None:
            return 0.05
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("timed out resolving host")
        return min(left, 0.05)

    if deadline is None and not _active.get():
        return socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
    result = []
    errors = []
    ready = threading.Event()

    def resolve():
        try:
            result.extend(socket.getaddrinfo(host, port, family, socket.SOCK_STREAM))
        except Exception as exc:
            errors.append(exc)
        finally:
            _RESOLVER_SLOTS.release()
            ready.set()

    while not _RESOLVER_SLOTS.acquire(timeout=interval()):
        pass
    try:
        threading.Thread(target=resolve, name="unidl-resolver", daemon=True).start()
    except BaseException:
        _RESOLVER_SLOTS.release()
        raise
    while not ready.wait(interval()):
        pass
    interval()
    if errors:
        raise errors[0]
    return result


def _happy_eyeballs_create_connection(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
    socket_options: Sequence[tuple[int, int, int]] | None = None,
    *,
    stagger: float = _HAPPY_EYEBALLS_STAGGER,
) -> socket.socket:
    """Connect using RFC 8305 Happy Eyeballs with a bounded total connect timeout.

    Prevents broken IPv6 routes on multi-AAAA CDNs (e.g. CloudFront's 8 AAAA + 4 A
    records) from multiplying the per-address connect timeout across every dead IP.
    """
    host, port = address
    if host.startswith("["):
        host = host.strip("[]")
    if timeout is not None and not isinstance(timeout, (int, float)):
        timeout = socket.getdefaulttimeout()
    deadline = time.monotonic() + timeout if timeout is not None else None
    infos = _resolve_candidates(host, port, deadline)
    if not infos:
        raise socket.gaierror("getaddrinfo returns an empty list")
    ordered = _interleave_addrinfos(infos)
    stagger_s = max(0.01, float(stagger))

    pending: list[socket.socket] = []
    next_idx = 0
    next_launch = 0.0
    last_err: OSError | None = None

    def _finish_winner(winner: socket.socket) -> socket.socket:
        try:
            network_checkpoint()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("timed out")
            winner.settimeout(timeout)
        except BaseException:
            winner.close()
            raise
        return winner

    def _start_next() -> socket.socket | None:
        nonlocal next_idx, next_launch, last_err
        while next_idx < len(ordered) and len(pending) < _HAPPY_EYEBALLS_MAX_INFLIGHT:
            af, socktype, proto, _canon, sa = ordered[next_idx]
            next_idx += 1
            sock: socket.socket | None = None
            try:
                sock = socket.socket(af, socktype, proto)
                _urllib3_connection._set_socket_options(sock, socket_options)
                if source_address:
                    sock.bind(source_address)
                sock.setblocking(False)
                err = sock.connect_ex(sa)
            except OSError as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                continue
            if err == 0:
                return _finish_winner(sock)
            if err in _CONNECT_IN_PROGRESS_ERRNOS:
                pending.append(sock)
                next_launch = time.monotonic() + stagger_s
                return None
            last_err = OSError(err, os.strerror(err))
            try:
                sock.close()
            except OSError:
                pass
        return None

    try:
        while True:
            network_checkpoint()
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise TimeoutError("timed out")

            if (not pending or now >= next_launch) and next_idx < len(ordered):
                # Keep racing the remaining addresses even if every slot is
                # occupied by an unresponsive peer.
                if len(pending) >= _HAPPY_EYEBALLS_MAX_INFLIGHT:
                    pending.pop(0).close()
                winner = _start_next()
                if winner is not None:
                    return winner

            if not pending:
                if next_idx >= len(ordered):
                    if last_err is not None:
                        raise last_err
                    raise OSError("Failed to establish a new connection")
                continue

            now = time.monotonic()
            wait_s = 0.05
            if deadline is not None:
                remaining = deadline - now
                if remaining <= 0:
                    raise TimeoutError("timed out")
                wait_s = min(wait_s, remaining)
            if next_idx < len(ordered):
                stagger_rem = next_launch - now
                if stagger_rem > 0:
                    wait_s = min(wait_s, stagger_rem)
                else:
                    wait_s = 0.0

            ready = _wait_connect_ready(pending, wait_s)
            for sock in ready:
                if sock in pending:
                    pending.remove(sock)
                try:
                    so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                except OSError as exc:
                    so_err = exc.errno or errno.ECONNRESET
                if so_err == 0:
                    return _finish_winner(sock)
                last_err = OSError(so_err, os.strerror(so_err))
                try:
                    sock.close()
                except OSError:
                    pass
                # Immediate failover on error without waiting for the stagger delay.
                next_launch = 0.0
    finally:
        for sock in pending:
            try:
                sock.close()
            except OSError:
                pass


class _ConnectionMixin:
    """Lease a urllib3 connection through headers and streamed response body."""

    _network_lease = None
    _receiving_headers = False

    def _watch(self, sock, *, duplicate=False):
        self._unwatch()
        self._network_lease = SocketLease(sock, duplicate=duplicate)

    def _unwatch(self):
        if self._network_lease is not None:
            self._network_lease.close()
            self._network_lease = None

    def _new_conn(self):
        network_checkpoint()
        if _urllib3_connection.create_connection is not _ORIG_URLLIB3_CREATE_CONNECTION:
            sock = super()._new_conn()
        else:
            try:
                sock = _happy_eyeballs_create_connection(
                    (self._dns_host, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except NetworkStopped:
                raise
            except socket.gaierror as e:
                raise NameResolutionError(self.host, self, e) from e
            except TimeoutError as e:
                raise ConnectTimeoutError(
                    self,
                    f"Connection to {self.host} timed out. (connect timeout={self.timeout})",
                ) from e
            except OSError as e:
                raise NewConnectionError(
                    self, f"Failed to establish a new connection: {e}"
                ) from e
            sys.audit("http.client.connect", self, self.host, self.port)
        try:
            self._watch(sock, duplicate=True)
        except BaseException:
            sock.close()
            raise
        return sock

    def request(self, *args, **kwargs):
        network_checkpoint()
        if self.sock is not None:
            # A reused TLS-in-TLS proxy stream may not expose dup(). It still
            # provides shutdown() through urllib3's socket wrapper.
            self._watch(self.sock)
        return super().request(*args, **kwargs)

    def getresponse(self):
        # HTTPConnection.getresponse() calls close() for Connection: close,
        # even though the response's buffered reader is still using the socket.
        self._receiving_headers = True
        try:
            return super().getresponse()
        finally:
            self._receiving_headers = False

    def close(self):
        try:
            super().close()
        finally:
            if not self._receiving_headers:
                self._unwatch()


class _PoolMixin:
    def _put_conn(self, conn):
        if conn is not None:
            conn._unwatch()
        return super()._put_conn(conn)


def _interruptible_pools(manager):
    if getattr(manager, "_unidl_interruptible", False):
        return manager
    manager.pool_classes_by_scheme = {
        scheme: type(
            pool.__name__, (_PoolMixin, pool),
            {"ConnectionCls": type(pool.ConnectionCls.__name__, (_ConnectionMixin, pool.ConnectionCls), {})},
        )
        for scheme, pool in manager.pool_classes_by_scheme.items()
    }
    manager._unidl_interruptible = True
    return manager


class _InterruptibleAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        _interruptible_pools(self.poolmanager)

    def proxy_manager_for(self, proxy, **kwargs):
        return _interruptible_pools(super().proxy_manager_for(proxy, **kwargs))

    def send(self, request, **kwargs):
        network_checkpoint()
        response = super().send(request, **kwargs)
        try:
            network_checkpoint()
        except NetworkStopped:
            response.close()
            raise
        return response


class NetworkSession(requests.Session):
    """A normal Requests session whose built-in adapters respect the active scope."""

    def __init__(self):
        super().__init__()
        for prefix in ("http://", "https://"):
            self.adapters[prefix].close()
            self.mount(prefix, _InterruptibleAdapter())

    def send(self, request, **kwargs):
        deadline = _cleanup_deadline.get()
        if deadline is not None:
            kwargs["timeout"] = _cleanup_timeout(kwargs.get("timeout"), deadline - time.monotonic())
        response = super().send(request, **kwargs)
        try:
            network_checkpoint()
        except NetworkStopped:
            response.close()
            raise
        return response


def network_get(url, **kwargs):
    """Apply Core's scoped transport while preserving Requests' GET API."""
    if not _active.get():
        return requests.get(url, **kwargs)
    with NetworkSession() as session:
        return session.get(url, **kwargs)


# Public Sectigo intermediate CA sometimes omitted by servers with incomplete
# TLS chains (chains to "Sectigo Public Server Authentication Root R46" in
# certifi; always verified against the active root store at runtime before use).
SECTIGO_PUBLIC_SERVER_AUTH_OV_R36_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIGTDCCBDSgAwIBAgIQLBo8dulD3d3/GRsxiQrtcTANBgkqhkiG9w0BAQwFADBf\n"
    "MQswCQYDVQQGEwJHQjEYMBYGA1UEChMPU2VjdGlnbyBMaW1pdGVkMTYwNAYDVQQD\n"
    "Ey1TZWN0aWdvIFB1YmxpYyBTZXJ2ZXIgQXV0aGVudGljYXRpb24gUm9vdCBSNDYw\n"
    "HhcNMjEwMzIyMDAwMDAwWhcNMzYwMzIxMjM1OTU5WjBgMQswCQYDVQQGEwJHQjEY\n"
    "MBYGA1UEChMPU2VjdGlnbyBMaW1pdGVkMTcwNQYDVQQDEy5TZWN0aWdvIFB1Ymxp\n"
    "YyBTZXJ2ZXIgQXV0aGVudGljYXRpb24gQ0EgT1YgUjM2MIIBojANBgkqhkiG9w0B\n"
    "AQEFAAOCAY8AMIIBigKCAYEApkMtJ3R06jo0fceI0M52B7K+TyMeGcv2BQ5AVc3j\n"
    "lYt76TvHIu/nNe22W/RJXX9rWUD/2GE6GF5x0V4bsY7K3IeJ8E7+KzG/TGboySfD\n"
    "u+F52jqQBbY62ofhYjMeiAbLI02+FqwHeM8uIrUtcX8b2RCxF358TB0NHVccAXZc\n"
    "FYgZndZCeXxjuca7pJJ20LLUnXtgXcjAE1vY4WvbReW0W6mkeZyNGdmpTcFs5Y+s\n"
    "yy6LtE5Zocji9J9NlNnReox2RWVyEXpA1ChZ4gqN+ZpVSIQ0HBorVFbBKyhdZyEX\n"
    "gZgNSNtBRwxqwIzJePJhYd4ZUhO1vk+/uP3nwDk0p95q/j7naXNCSvESnrHPypaB\n"
    "WRK066nKfPRPi9m9kIOhMdYfS8giFRTcdgL24Ycilj7ecAK9Trh0VbjwouJ4WH+x\n"
    "bt47u68ZFCD/ac55I0DNHkCpaPruj6e9Rmr7K46wZDAYXuEAqB7tGG/jd6JAA+H2\n"
    "O44CV98NRsU213f1kScIZntNAgMBAAGjggGBMIIBfTAfBgNVHSMEGDAWgBRWc1hk\n"
    "lfmSGrASKgRieaFAFYghSTAdBgNVHQ4EFgQU42Z0u3BojSxdTg6mSo+bNyKcgpIw\n"
    "DgYDVR0PAQH/BAQDAgGGMBIGA1UdEwEB/wQIMAYBAf8CAQAwHQYDVR0lBBYwFAYI\n"
    "KwYBBQUHAwEGCCsGAQUFBwMCMBsGA1UdIAQUMBIwBgYEVR0gADAIBgZngQwBAgIw\n"
    "VAYDVR0fBE0wSzBJoEegRYZDaHR0cDovL2NybC5zZWN0aWdvLmNvbS9TZWN0aWdv\n"
    "UHVibGljU2VydmVyQXV0aGVudGljYXRpb25Sb290UjQ2LmNybDCBhAYIKwYBBQUH\n"
    "AQEEeDB2ME8GCCsGAQUFBzAChkNodHRwOi8vY3J0LnNlY3RpZ28uY29tL1NlY3Rp\n"
    "Z29QdWJsaWNTZXJ2ZXJBdXRoZW50aWNhdGlvblJvb3RSNDYucDdjMCMGCCsGAQUF\n"
    "BzABhhdodHRwOi8vb2NzcC5zZWN0aWdvLmNvbTANBgkqhkiG9w0BAQwFAAOCAgEA\n"
    "BZXWDHWC3cubb/e1I1kzi8lPFiK/ZUoH09ufmVOrc5ObYH/XKkWUexSPqRkwKFKr\n"
    "7r8OuG+p7VNB8rifX6uopqKAgsvZtZsq7iAFw04To6vNcxeBt1Eush3cQ4b8nbQR\n"
    "MQLChgEAqwhuXp9P48T4QEBSksYav7+aFjNySsLYlPzNqVM3RNwvBdvp6vgDtGwc\n"
    "xlKQZVuuNVIaoYyls8swhxDeSHKpRdxRauTLZ+pl+wGvy0pnrLEJGSz9mOEmfbod\n"
    "e/XopR2NGqaHJ6bIjyxPu6UtyQGI26En7UAEozACrHz06Nx2jTAY9E6NeB6XuobE\n"
    "wLK025ZRmvglcURG1BrV24tGHHTgxCe8M3oGlpUSMTKQ2dkgljZVYt+gKdFtWELZ\n"
    "MuRdi+X3XsrR8LFz+aLUiDRfQqhmw3RxjIyVKvvu9UPYY1nsvxYmFnUSeM+2q1z/\n"
    "iPUry+xDY9MC6+IhleKT094VKdFVp7LXH42+wvU+17lRolQ2mK2N/nBLVBwaIhib\n"
    "QXw4VYKwB86Bc6eS6iqsc94KEgD/U4VsjmgfhK+Xp4NM+VYzTTa3QeV3p8xOM0cw\n"
    "q1p8oZFA+OBcz3FYWpDIe5j0NWKlw9hXsTyPY/HeZUV59akskSOSRSmDfe8wJDPX\n"
    "58uB9/7lud0G3x0pxQAcffP0ayKavNwDTw4UfJ34cEw=\n"
    "-----END CERTIFICATE-----\n"
)

_MAX_AIA_DEPTH = 3
_MAX_AIA_FETCHES = 6
_MAX_AIA_CERT_BYTES = 64 * 1024
_SCOPED_ADAPTER_CACHE: dict[type[HTTPAdapter], type[HTTPAdapter]] = {}
_SCOPED_ADAPTER_LOCK = threading.Lock()
_AIA_INTERMEDIATE_CACHE: dict[tuple[str, int, str], tuple[str, ...]] = {}
_AIA_CACHE_LOCK = threading.Lock()


def _dispatch_session_request(session: Any, method: str, url: str, **kwargs: Any) -> requests.Response:
    if isinstance(session, requests.Session) or callable(getattr(session, "request", None)):
        return session.request(method, url, **kwargs)
    if method.upper() == "GET" and callable(getattr(session, "get", None)):
        return session.get(url, **kwargs)
    return session.request(method, url, **kwargs)


def _is_missing_issuer_ssl_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        text = str(current).lower()
        if "unable to get local issuer certificate" in text or "unable to verify the first certificate" in text:
            return True
        current = current.__cause__ or current.__context__
    return False


def _probe_timeout(timeout: Any) -> float:
    if isinstance(timeout, TimeoutSauce):
        candidate = timeout.connect_timeout if isinstance(timeout.connect_timeout, (int, float)) else timeout.total
        return min(float(candidate), 10.0) if isinstance(candidate, (int, float)) and candidate > 0 else 10.0
    if isinstance(timeout, tuple) and timeout:
        candidate = timeout[0]
        return min(float(candidate), 10.0) if isinstance(candidate, (int, float)) and candidate > 0 else 10.0
    if isinstance(timeout, (int, float)) and timeout > 0:
        return min(float(timeout), 10.0)
    return 10.0


def _build_base_ssl_context(verify: bool | str = True) -> ssl.SSLContext:
    if isinstance(verify, str):
        if os.path.isdir(verify):
            return ssl.create_default_context(capath=verify)
        return ssl.create_default_context(cafile=verify)
    context = ssl.create_default_context()
    try:
        import certifi

        ca_file = certifi.where()
        if ca_file:
            context.load_verify_locations(cafile=ca_file)
    except Exception:
        pass
    return context


def _parse_certificates(data: bytes) -> list[x509.Certificate]:
    if not data:
        return []
    certs: list[x509.Certificate] = []
    if b"-----BEGIN CERTIFICATE-----" in data:
        try:
            certs.extend(x509.load_pem_x509_certificates(data))
        except Exception:
            pass
    if not certs:
        try:
            certs.append(x509.load_der_x509_certificate(data))
        except Exception:
            pass
    if not certs:
        try:
            certs.extend(pkcs7.load_der_pkcs7_certificates(data))
        except Exception:
            pass
    return certs


def _is_valid_ca_candidate(cert: x509.Certificate, now: datetime) -> bool:
    if cert.issuer == cert.subject:
        return False
    if not (cert.not_valid_before_utc <= now <= cert.not_valid_after_utc):
        return False
    try:
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    except x509.ExtensionNotFound:
        return False
    if not bc.ca:
        return False
    try:
        ku = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    except x509.ExtensionNotFound:
        return True
    return bool(ku.key_cert_sign)


def _trusted_roots_by_subject(base_context: ssl.SSLContext) -> dict[x509.Name, list[x509.Certificate]]:
    by_subject: dict[x509.Name, list[x509.Certificate]] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for der in base_context.get_ca_certs(binary_form=True):
            try:
                cert = x509.load_der_x509_certificate(der)
            except Exception:
                continue
            by_subject.setdefault(cert.subject, []).append(cert)
    return by_subject


def _chains_to_trusted_root(
    cert: x509.Certificate,
    candidates_by_subject: dict[x509.Name, list[x509.Certificate]],
    roots_by_subject: dict[x509.Name, list[x509.Certificate]],
    now: datetime,
    visited: frozenset[bytes],
) -> bool:
    if not _is_valid_ca_candidate(cert, now):
        return False
    for root in roots_by_subject.get(cert.issuer, ()):
        if not (root.not_valid_before_utc <= now <= root.not_valid_after_utc):
            continue
        try:
            cert.verify_directly_issued_by(root)
            return True
        except Exception:
            continue
    for parent in candidates_by_subject.get(cert.issuer, ()):
        parent_fp = parent.fingerprint(hashes.SHA256())
        if parent_fp in visited:
            continue
        try:
            cert.verify_directly_issued_by(parent)
        except Exception:
            continue
        if _chains_to_trusted_root(parent, candidates_by_subject, roots_by_subject, now, visited | {parent_fp}):
            return True
    return False


def _verified_intermediate_pems(
    candidates: Sequence[x509.Certificate],
    base_context: ssl.SSLContext,
) -> tuple[str, ...]:
    if not candidates:
        return ()
    now = datetime.now(timezone.utc)
    roots_by_subject = _trusted_roots_by_subject(base_context)
    deduped: dict[bytes, x509.Certificate] = {}
    for cert in candidates:
        fp = cert.fingerprint(hashes.SHA256())
        if fp not in deduped:
            deduped[fp] = cert
    candidates_by_subject: dict[x509.Name, list[x509.Certificate]] = {}
    for cert in deduped.values():
        candidates_by_subject.setdefault(cert.subject, []).append(cert)
    verified: list[str] = []
    for fp, cert in deduped.items():
        if _chains_to_trusted_root(cert, candidates_by_subject, roots_by_subject, now, frozenset({fp})):
            verified.append(cert.public_bytes(serialization.Encoding.PEM).decode("ascii"))
    return tuple(verified)


def _aia_ca_issuer_urls(cert: x509.Certificate) -> list[str]:
    try:
        aia = cert.extensions.get_extension_for_class(x509.AuthorityInformationAccess).value
    except x509.ExtensionNotFound:
        return []
    urls: list[str] = []
    for desc in aia:
        if desc.access_method != x509.AuthorityInformationAccessOID.CA_ISSUERS:
            continue
        if isinstance(desc.access_location, x509.UniformResourceIdentifier):
            uri = str(desc.access_location.value).strip()
            try:
                target = urlsplit(uri)
                _ = target.port
            except ValueError:
                continue
            if (
                target.scheme.lower() in {"http", "https"}
                and target.hostname
                and target.username is None
                and target.password is None
                and not any(ord(ch) < 33 or ord(ch) == 127 for ch in uri)
            ):
                urls.append(uri)
    return urls


def _probe_peer_cert(
    session: requests.Session,
    url: str,
    *,
    proxies: dict[str, str] | None,
    timeout: float,
) -> bytes | None:
    prep = requests.Request("GET", url).prepare()
    target_url = prep.url or url
    adapter = session.get_adapter(target_url)
    temp_adapter: HTTPAdapter | None = None
    if hasattr(adapter, "get_connection_with_tls_context"):
        pool = adapter.get_connection_with_tls_context(prep, verify=False, proxies=proxies)
    else:
        class _ProbeAdapter(HTTPAdapter):
            def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
                kwargs["cert_reqs"] = ssl.CERT_NONE
                super().init_poolmanager(*args, **kwargs)

            def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
                proxy_kwargs["cert_reqs"] = ssl.CERT_NONE
                return super().proxy_manager_for(proxy, **proxy_kwargs)

        temp_adapter = _ProbeAdapter()
        pool = temp_adapter.get_connection(target_url, proxies=proxies)
    conn = None
    try:
        conn = pool._get_conn(timeout=timeout)
        conn.timeout = timeout
        if getattr(pool, "proxy", None) is not None and conn.is_closed:
            pool._prepare_proxy(conn)
        elif conn.is_closed:
            conn.connect()
        if conn.sock is None:
            return None
        return conn.sock.getpeercert(binary_form=True)
    finally:
        if conn is not None:
            conn.close()
            pool._put_conn(None)
        if temp_adapter is not None:
            temp_adapter.close()


def _fetch_aia_intermediates(
    leaf_der: bytes,
    *,
    base_context: ssl.SSLContext,
    proxies: dict[str, str] | None,
    timeout: float,
) -> tuple[str, ...]:
    try:
        leaf = x509.load_der_x509_certificate(leaf_der)
    except Exception:
        return ()
    roots_by_subject = _trusted_roots_by_subject(base_context)
    candidates: list[x509.Certificate] = []
    seen_urls: set[str] = set()
    seen_fps: set[bytes] = set()
    queue: list[tuple[x509.Certificate, int]] = [(leaf, 0)]
    fetches = 0

    while queue and fetches < _MAX_AIA_FETCHES:
        current, depth = queue.pop(0)
        if depth >= _MAX_AIA_DEPTH:
            continue
        for uri in _aia_ca_issuer_urls(current):
            if uri in seen_urls or fetches >= _MAX_AIA_FETCHES:
                continue
            seen_urls.add(uri)
            fetches += 1
            try:
                # AIA points to a CA, not the authenticated service. Isolate
                # cookies, auth, client certs, headers, and netrc credentials.
                with NetworkSession() as issuer_session:
                    issuer_session.trust_env = False
                    with issuer_session.request(
                        "GET",
                        uri,
                        proxies=proxies,
                        timeout=timeout,
                        allow_redirects=False,
                        stream=True,
                    ) as resp:
                        if resp.status_code != 200:
                            continue
                        buf = bytearray()
                        for chunk in resp.iter_content(8192):
                            if not chunk:
                                continue
                            buf.extend(chunk)
                            if len(buf) > _MAX_AIA_CERT_BYTES:
                                buf.clear()
                                break
                        raw = bytes(buf)
            except NetworkStopped:
                raise
            except requests.RequestException:
                continue
            for cert in _parse_certificates(raw):
                fp = cert.fingerprint(hashes.SHA256())
                if fp in seen_fps:
                    continue
                seen_fps.add(fp)
                candidates.append(cert)
                if cert.issuer in roots_by_subject or not _is_valid_ca_candidate(cert, datetime.now(timezone.utc)):
                    continue
                try:
                    current.verify_directly_issued_by(cert)
                except Exception:
                    continue
                queue.append((cert, depth + 1))

    return _verified_intermediate_pems(candidates, base_context)


class _ScopedSslMixin:
    """Attach a per-adapter SSLContext across both direct and proxied urllib3 pools."""

    _scoped_ssl_base_cls: type[HTTPAdapter]

    def __init__(self, *args: Any, ssl_context: ssl.SSLContext, **kwargs: Any) -> None:
        self._scoped_ssl_context = ssl_context
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
        if not hasattr(HTTPAdapter, "build_connection_pool_key_attributes"):
            kwargs.setdefault("ssl_context", self._scoped_ssl_context)
        return super().init_poolmanager(*args, **kwargs)  # type: ignore[misc]

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        if not hasattr(HTTPAdapter, "build_connection_pool_key_attributes"):
            proxy_kwargs.setdefault("ssl_context", self._scoped_ssl_context)
        return super().proxy_manager_for(proxy, **proxy_kwargs)  # type: ignore[misc]

    def build_connection_pool_key_attributes(
        self,
        request: requests.PreparedRequest,
        verify: Any,
        cert: Any = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)  # type: ignore[misc]
        if verify:
            pool_kwargs.pop("ca_certs", None)
            pool_kwargs.pop("ca_cert_dir", None)
            pool_kwargs["ssl_context"] = self._scoped_ssl_context
        else:
            pool_kwargs["ssl_context"] = None
        return host_params, pool_kwargs

    def cert_verify(self, conn: Any, url: str, verify: Any, cert: Any) -> None:
        super().cert_verify(conn, url, verify, cert)  # type: ignore[misc]
        if verify and getattr(conn, "conn_kw", {}).get("ssl_context") is self._scoped_ssl_context:
            conn.ca_certs = None
            conn.ca_cert_dir = None


def _wrap_adapter_with_ssl_context(existing: HTTPAdapter, ssl_context: ssl.SSLContext) -> HTTPAdapter:
    base_cls = getattr(type(existing), "_scoped_ssl_base_cls", type(existing))
    with _SCOPED_ADAPTER_LOCK:
        wrapped_cls = _SCOPED_ADAPTER_CACHE.get(base_cls)
        if wrapped_cls is None:
            wrapped_cls = type(
                f"_ScopedSsl{base_cls.__name__}",
                (_ScopedSslMixin, base_cls),
                {"_scoped_ssl_base_cls": base_cls},
            )
            _SCOPED_ADAPTER_CACHE[base_cls] = wrapped_cls
    try:
        return wrapped_cls(
            ssl_context=ssl_context,
            pool_connections=getattr(existing, "_pool_connections", 10),
            pool_maxsize=getattr(existing, "_pool_maxsize", 10),
            max_retries=getattr(existing, "max_retries", 0),
            pool_block=getattr(existing, "_pool_block", False),
        )
    except TypeError:
        return wrapped_cls(ssl_context=ssl_context)


def _mount_scoped_ssl_context(
    session: requests.Session,
    origin: str,
    verify: bool | str,
    intermediate_pems: Sequence[str],
) -> None:
    context = _build_base_ssl_context(verify)
    # Added intermediates must not become independent trust anchors.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    for pem in intermediate_pems:
        context.load_verify_locations(cadata=pem)
    previous = session.adapters.get(origin)
    base_adapter = previous if isinstance(previous, HTTPAdapter) else session.get_adapter(origin)
    if not isinstance(base_adapter, HTTPAdapter):
        base_adapter = HTTPAdapter()
    replacement = _wrap_adapter_with_ssl_context(base_adapter, context)
    session.mount(origin, replacement)
    if isinstance(previous, HTTPAdapter) and issubclass(type(previous), _ScopedSslMixin):
        previous.close()


def reset_session_pools(session: Any) -> None:
    """Drop pooled connections on a requests session without discarding config or cookies."""
    if not isinstance(session, requests.Session):
        return
    for adapter in tuple(session.adapters.values()):
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Traverse linked causes, contexts, urllib3 reasons, and wrapped exception args."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        for linked in (
            current.__cause__,
            current.__context__,
            getattr(current, "reason", None),
            *getattr(current, "args", ()),
        ):
            if isinstance(linked, BaseException) and id(linked) not in seen:
                stack.append(linked)


def _contains_network_stopped(exc: BaseException) -> bool:
    return any(isinstance(current, NetworkStopped) for current in _iter_exception_chain(exc))


def _is_cert_verify_ssl_error(exc: BaseException) -> bool:
    for current in _iter_exception_chain(exc):
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        text = str(current).lower()
        if "certificate_verify_failed" in text or "certificate verify failed" in text:
            return True
    return False


def is_pre_response_transport_error(exc: BaseException) -> bool:
    """Return True for connection/TLS drops before an upstream HTTP response arrived."""
    if _contains_network_stopped(exc) or _is_cert_verify_ssl_error(exc):
        return False
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return False
    if isinstance(exc, (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout)):
        return True
    for current in _iter_exception_chain(exc):
        if isinstance(
            current,
            (
                ssl.SSLEOFError,
                ConnectionResetError,
                BrokenPipeError,
                http.client.RemoteDisconnected,
            ),
        ):
            return True
        text = str(current).lower()
        if any(
            token in text
            for token in (
                "unexpected_eof_while_reading",
                "eof occurred in violation of protocol",
                "connection reset by peer",
                "remotedisconnected",
                "tunnel connection failed",
            )
        ):
            return True
    return False


def _is_transient_transport_error(exc: BaseException) -> bool:
    if _contains_network_stopped(exc):
        return False
    if isinstance(exc, requests.exceptions.SSLError):
        return not _is_cert_verify_ssl_error(exc)
    return isinstance(
        exc,
        (
            requests.exceptions.ProxyError,
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
        ),
    )


def _request_with_aia_once(
    session: Any,
    method: str,
    url: str,
    *,
    fallback_ca_pems: Sequence[str] = (),
    **kwargs: Any,
) -> requests.Response:
    try:
        return _dispatch_session_request(session, method, url, **kwargs)
    except requests.exceptions.SSLError as exc:
        if not isinstance(session, requests.Session) or not _is_missing_issuer_ssl_error(exc):
            raise
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise
        verify_arg = kwargs.get("verify", session.verify)
        if verify_arg is False:
            raise
        settings = session.merge_environment_settings(
            url,
            kwargs.get("proxies") or {},
            None,
            verify_arg,
            None,
        )
        effective_verify = settings.get("verify", verify_arg)
        if effective_verify is False:
            raise
        origin = f"https://{parsed.netloc}/"
        host = (parsed.hostname or "").lower()
        port = parsed.port or 443
        trust_key = effective_verify if isinstance(effective_verify, str) else ""
        cache_key = (host, port, trust_key)
        base_context = _build_base_ssl_context(effective_verify)
        proxies = settings.get("proxies")
        timeout = _probe_timeout(kwargs.get("timeout"))
        last_exc: requests.exceptions.SSLError = exc

        with _AIA_CACHE_LOCK:
            cached_pems = _AIA_INTERMEDIATE_CACHE.get(cache_key)
        if cached_pems:
            _mount_scoped_ssl_context(session, origin, effective_verify, cached_pems)
            try:
                return _dispatch_session_request(session, method, url, **kwargs)
            except requests.exceptions.SSLError as retry_exc:
                if not _is_missing_issuer_ssl_error(retry_exc):
                    raise
                last_exc = retry_exc
                with _AIA_CACHE_LOCK:
                    if _AIA_INTERMEDIATE_CACHE.get(cache_key) == cached_pems:
                        _AIA_INTERMEDIATE_CACHE.pop(cache_key, None)

        if fallback_ca_pems:
            fallback_certs: list[x509.Certificate] = []
            for pem_text in fallback_ca_pems:
                fallback_certs.extend(_parse_certificates(pem_text.encode("utf-8")))
            verified_fallback = _verified_intermediate_pems(fallback_certs, base_context)
            if verified_fallback and verified_fallback != cached_pems:
                _mount_scoped_ssl_context(session, origin, effective_verify, verified_fallback)
                try:
                    response = _dispatch_session_request(session, method, url, **kwargs)
                except requests.exceptions.SSLError as retry_exc:
                    if not _is_missing_issuer_ssl_error(retry_exc):
                        raise
                    last_exc = retry_exc
                else:
                    with _AIA_CACHE_LOCK:
                        _AIA_INTERMEDIATE_CACHE[cache_key] = verified_fallback
                    return response

        try:
            leaf_der = _probe_peer_cert(session, url, proxies=proxies, timeout=timeout)
        except NetworkStopped:
            raise
        except Exception:
            leaf_der = None

        if leaf_der:
            aia_pems = _fetch_aia_intermediates(
                leaf_der,
                base_context=base_context,
                proxies=proxies,
                timeout=timeout,
            )
            if aia_pems:
                _mount_scoped_ssl_context(session, origin, effective_verify, aia_pems)
                try:
                    response = _dispatch_session_request(session, method, url, **kwargs)
                except requests.exceptions.SSLError as retry_exc:
                    last_exc = retry_exc
                else:
                    with _AIA_CACHE_LOCK:
                        _AIA_INTERMEDIATE_CACHE[cache_key] = aia_pems
                    return response

        if last_exc is exc:
            raise
        raise last_exc from None


def retry_transient_http_call(
    session: Any,
    call: Callable[[], requests.Response],
    *,
    retry_delays: Sequence[float] = (0.4, 0.8),
    pre_response_only: bool = True,
) -> requests.Response:
    """Retry a callable HTTP invocation only on transient transport drops, resetting pools."""
    delays = tuple(retry_delays)
    matcher = is_pre_response_transport_error if pre_response_only else _is_transient_transport_error
    for attempt in range(len(delays) + 1):
        try:
            return call()
        except requests.RequestException as exc:
            remaining = current_cleanup_remaining()
            if (
                attempt >= len(delays)
                or (remaining is not None and remaining <= delays[attempt] + 0.5)
                or not matcher(exc)
            ):
                raise
            reset_session_pools(session)
            network_retry_delay(delays[attempt])
    raise AssertionError("unreachable")


def request_with_aia_fallback(
    session: Any,
    method: str,
    url: str,
    *,
    fallback_ca_pems: Sequence[str] = (),
    retry_delays: Sequence[float] = (),
    pre_response_only: bool = False,
    **kwargs: Any,
) -> requests.Response:
    """Send an HTTP request, recovering missing intermediate CA chains strictly via verified roots.

    Runs the request normally first. Only when a real ``requests.Session`` fails
    TLS verification with an incomplete chain error (``unable to get local issuer
    certificate`` / ``unable to verify the first certificate``) and verification is
    enabled, it retries with verified intermediate CAs from ``fallback_ca_pems``
    or the server's AIA ``CA Issuers`` URLs — always verifying that intermediates
    cryptographically chain to a trusted root CA in the active store. Issuer
    downloads use a separate session without application credentials or redirects.

    When ``retry_delays`` is provided, bounded transient transport drops (such as
    local HTTP proxy ``503 Service Unavailable`` tunnel drops or EOF resets) also
    clear pooled connections and retry after each delay. Set ``pre_response_only=True``
    for non-idempotent requests so only pre-response TLS/proxy drops retry.
    """
    delays = tuple(retry_delays)
    matcher = is_pre_response_transport_error if pre_response_only else _is_transient_transport_error
    for attempt in range(len(delays) + 1):
        try:
            response = _request_with_aia_once(
                session,
                method,
                url,
                fallback_ca_pems=fallback_ca_pems,
                **kwargs,
            )
        except requests.RequestException as exc:
            remaining = current_cleanup_remaining()
            if (
                attempt >= len(delays)
                or (remaining is not None and remaining <= delays[attempt] + 0.5)
                or not matcher(exc)
            ):
                raise
            reset_session_pools(session)
            network_retry_delay(delays[attempt])
            continue
        if (
            not pre_response_only
            and attempt < len(delays)
            and method.upper() in {"GET", "HEAD"}
            and getattr(response, "status_code", None) in {502, 503, 504}
        ):
            close = getattr(response, "close", None)
            if callable(close):
                close()
            reset_session_pools(session)
            network_retry_delay(delays[attempt])
            continue
        return response
    raise AssertionError("unreachable")
