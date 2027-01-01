"""SSRF guard and DNS-pinned HTTP transport for caller-supplied URLs.

Callers pass the target Schulnetz instance (or push callback URL) per request, so
unvalidated URLs, non-canonical IP notations (decimal/hex/octal/shortened), DNS
records resolving to private addresses, DNS rebinding, or HTTP redirects could
direct the server to internal targets (loopback, RFC1918, link-local/metadata,
CGNAT, NAT64). This module validates every resolved IP, isolates connection pools
per (scheme, hostname, port), and pins outbound connections to the validated
public IPs while preserving TLS SNI and Host headers.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from collections import OrderedDict
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

MAX_URL_LENGTH = 8192
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB
DNS_RESOLVE_TIMEOUT = 5.0
_MAX_HOST_TRANSPORTS = 64

_EXTRA_BLOCKED_IPV4_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),   # CGNAT (RFC 6598)
    ipaddress.ip_network("192.0.0.0/24"),    # IETF Protocol Assignments
    ipaddress.ip_network("198.18.0.0/15"),   # Benchmarking
    ipaddress.ip_network("240.0.0.0/4"),     # Reserved
)
# Conservatively block all NAT64 translation prefixes (RFC 6052 / RFC 8215).
_NAT64_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


class UnsafeTargetUrlError(httpx.RequestError):
    """Raised when an outbound request or redirect targets a disallowed host/IP."""


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True iff ``ip_obj`` is strictly a globally routable public unicast IP."""
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return _is_public_ip(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            return _is_public_ip(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            server_ip, client_ip = ip_obj.teredo
            return _is_public_ip(server_ip) and _is_public_ip(client_ip)
        for nat64_net in _NAT64_NETS:
            if ip_obj in nat64_net:
                return False
        if (
            not ip_obj.is_global
            or ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
            or ip_obj.is_site_local
        ):
            return False
        return True

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if (
            not ip_obj.is_global
            or ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return False
        for blocked_net in _EXTRA_BLOCKED_IPV4_NETS:
            if ip_obj in blocked_net:
                return False
        return True

    return False


def resolve_public_target(
    url: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
    allow_query_or_fragment: bool = True,
    require_dns_for_allowed: bool = True,
) -> tuple[str, str, int, list[str]]:
    """Validate ``url`` and resolve its hostname to pinned target IPs.

    Returns ``(scheme, ascii_host, port, pinned_ips)``.
    Raises ``ValueError`` if the URL is malformed, uses a disallowed scheme or
    credentials, fails DNS resolution, or resolves to any non-public IP (unless
    explicitly present in ``allowed_hosts``).
    """
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_URL_LENGTH:
        raise ValueError("URL is empty or exceeds maximum length")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise ValueError("URL contains illegal control or whitespace characters")

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise ValueError("Malformed URL") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("Only http and https schemes are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL credentials are not allowed")
    if not allow_query_or_fragment and (parsed.query or parsed.fragment):
        raise ValueError("Base URL must not include query or fragment")

    raw_host = parsed.hostname
    if not raw_host or "%" in raw_host:
        raise ValueError("URL is missing a valid hostname")

    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise ValueError("URL port is invalid") from exc
    port = (443 if scheme == "https" else 80) if raw_port is None else raw_port
    if not (1 <= port <= 65535):
        raise ValueError("URL port out of range")

    normalized_host = raw_host.rstrip(".").lower()
    if not normalized_host:
        raise ValueError("URL hostname is empty")

    allowset = {h.strip().rstrip(".").lower() for h in (allowed_hosts or ()) if h and h.strip()}
    explicitly_allowed = normalized_host in allowset

    if not explicitly_allowed and (
        normalized_host == "localhost"
        or normalized_host.endswith((".localhost", ".local", ".internal"))
    ):
        raise ValueError("Localhost and local domains are disallowed")

    # Direct IP literal check (canonical dotted IPv4 or bracketed IPv6).
    try:
        literal_ip = ipaddress.ip_address(raw_host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not explicitly_allowed and not _is_public_ip(literal_ip):
            raise ValueError("Non-public IP literal is disallowed")
        return scheme, str(literal_ip), port, [str(literal_ip)]

    try:
        ascii_host = normalized_host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("Invalid IDNA hostname") from exc

    if explicitly_allowed and not require_dns_for_allowed:
        return scheme, ascii_host, port, []

    # Resolve via OS resolver so integer/hex/octal/shortened IPv4 notations
    # (e.g. 2130706433, 0x7f000001, 127.1) and DNS aliases are checked identically
    # to what httpx would connect to.
    try:
        addr_infos = socket.getaddrinfo(ascii_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("Hostname failed DNS resolution") from exc

    pinned_ips: list[str] = []
    seen: set[str] = set()
    for info in addr_infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError("Resolved IP address is invalid") from exc
        if not explicitly_allowed and not _is_public_ip(ip_obj):
            raise ValueError("Hostname resolved to a non-public IP address")
        canonical = str(ip_obj)
        if canonical not in seen:
            seen.add(canonical)
            pinned_ips.append(canonical)

    if not pinned_ips:
        raise ValueError("Hostname resolved to no usable IP addresses")

    return scheme, ascii_host, port, pinned_ips


def is_safe_base_url(url: str) -> bool:
    """True if ``url`` is a public http/https base URL with all resolved IPs public."""
    try:
        resolve_public_target(url, allow_query_or_fragment=False)
        return True
    except (ValueError, OSError):
        return False


def validate_base_url(url: str | None) -> str:
    """Returns the trimmed URL, or raises 400 if it is missing or a disallowed target."""
    trimmed = (url or "").strip().rstrip("/")
    if not is_safe_base_url(trimmed):
        raise HTTPException(status_code=400, detail="Invalid or disallowed Schulnetz base URL.")
    return trimmed


async def validate_base_url_async(
    url: str | None, *, timeout: float = DNS_RESOLVE_TIMEOUT
) -> str:
    """Async wrapper for ``validate_base_url`` with bounded off-loop DNS resolution."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(validate_base_url, url), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=400, detail="Invalid or disallowed Schulnetz base URL."
        ) from exc


def validate_relative_download_url(base_url: str, download_url: str) -> str:
    """Validate that ``download_url`` is a safe relative path under ``base_url``."""
    if not isinstance(download_url, str):
        raise ValueError("Invalid download_url")
    cleaned = download_url.strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("Invalid download_url")
    if "://" in cleaned or cleaned.startswith("//") or "\\" in cleaned:
        raise ValueError("download_url must be a relative path")

    rel = cleaned.lstrip("/")
    if not rel or rel.startswith("@"):
        raise ValueError("Invalid download_url")

    combined = f"{base_url.rstrip('/')}/{rel}"
    base_parts = urlsplit(base_url.rstrip("/"))
    comb_parts = urlsplit(combined)
    if comb_parts.scheme != base_parts.scheme or comb_parts.netloc != base_parts.netloc:
        raise ValueError("download_url changed target origin")
    return combined


def _extract_request_deadline_seconds(request: httpx.Request) -> float:
    """Derive an aggregate connect/DNS deadline from httpx request timeout extensions."""
    timeout_ext = request.extensions.get("timeout")
    if isinstance(timeout_ext, dict):
        candidates = [
            float(v)
            for k in ("connect", "read", "pool")
            if isinstance((v := timeout_ext.get(k)), (int, float)) and v > 0
        ]
        if candidates:
            return max(candidates)
    return 30.0


def _build_pinned_request(
    request: httpx.Request,
    scheme: str,
    ascii_host: str,
    port: int,
    pinned_ip: str,
    *,
    remaining_timeout: float | None = None,
) -> httpx.Request:
    """Construct an httpx.Request connecting to ``pinned_ip`` while preserving Host and SNI."""
    raw_path = request.url.raw_path.decode("ascii") or "/"
    ip_obj = ipaddress.ip_address(pinned_ip)
    ip_host = f"[{pinned_ip}]" if isinstance(ip_obj, ipaddress.IPv6Address) else pinned_ip
    default_port = 443 if scheme == "https" else 80
    pinned_netloc = ip_host if port == default_port else f"{ip_host}:{port}"
    pinned_url = f"{scheme}://{pinned_netloc}{raw_path}"

    try:
        host_is_v6 = isinstance(ipaddress.ip_address(ascii_host), ipaddress.IPv6Address)
    except ValueError:
        host_is_v6 = False
    host_display = f"[{ascii_host}]" if host_is_v6 else ascii_host
    host_header = host_display if port == default_port else f"{host_display}:{port}"

    headers = request.headers.copy()
    headers["host"] = host_header
    extensions = dict(request.extensions)
    if scheme == "https":
        extensions["sni_hostname"] = ascii_host
    if remaining_timeout is not None:
        timeout_ext = dict(extensions.get("timeout") or {})
        cur_connect = timeout_ext.get("connect")
        timeout_ext["connect"] = (
            min(float(cur_connect), remaining_timeout)
            if isinstance(cur_connect, (int, float)) and cur_connect > 0
            else remaining_timeout
        )
        extensions["timeout"] = timeout_ext

    return httpx.Request(
        method=request.method,
        url=pinned_url,
        headers=headers,
        stream=request.stream,
        extensions=extensions,
    )


class _OriginPoolEntry:
    """Reference-counted origin transport entry so LRU eviction never interrupts active streams."""

    __slots__ = ("transport", "active", "retired")

    def __init__(self, transport: httpx.AsyncHTTPTransport) -> None:
        self.transport = transport
        self.active = 0
        self.retired = False


class _TrackedAsyncByteStream(httpx.AsyncByteStream):
    """Wraps an httpx response stream to release an origin pool ref only once closed."""

    def __init__(self, stream: httpx.AsyncByteStream, on_close) -> None:
        self._stream = stream
        self._on_close = on_close
        self._closed = False

    async def __aiter__(self):
        async for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        try:
            await self._stream.aclose()
        finally:
            if not self._closed:
                self._closed = True
                await self._on_close()


class SafeAsyncHTTPTransport(httpx.AsyncBaseTransport):
    """Async HTTP transport that validates, IP-pins, and isolates pools per (scheme, host, port)."""

    def __init__(
        self,
        *,
        allowed_hosts: Iterable[str] | None = None,
        inner_transport: httpx.AsyncBaseTransport | None = None,
        verify: bool | object = True,
        dns_timeout: float = DNS_RESOLVE_TIMEOUT,
        max_host_transports: int = _MAX_HOST_TRANSPORTS,
    ) -> None:
        self._allowed_hosts = tuple(
            h.strip().rstrip(".").lower() for h in (allowed_hosts or ()) if h and h.strip()
        )
        self._injected_transport = inner_transport
        self._verify = verify
        self._dns_timeout = dns_timeout
        self._max_host_transports = max(1, int(max_host_transports))
        # Per-origin connection pools prevent TLS connection reuse across distinct
        # virtual hosts that happen to resolve to the same IP address.
        self._host_transports: OrderedDict[tuple[str, str, int], _OriginPoolEntry] = OrderedDict()
        self._retired_entries: set[_OriginPoolEntry] = set()

    async def _acquire_origin_transport(
        self, scheme: str, ascii_host: str, port: int
    ) -> tuple[httpx.AsyncBaseTransport, _OriginPoolEntry | None]:
        if self._injected_transport is not None:
            return self._injected_transport, None
        key = (scheme, ascii_host, port)
        entry = self._host_transports.get(key)
        if entry is not None:
            self._host_transports.move_to_end(key)
            entry.active += 1
            return entry.transport, entry

        entry = _OriginPoolEntry(httpx.AsyncHTTPTransport(verify=self._verify))
        entry.active = 1
        self._host_transports[key] = entry

        to_close: list[httpx.AsyncHTTPTransport] = []
        while len(self._host_transports) > self._max_host_transports:
            # Prefer evicting the oldest idle entry; if all are active, retire the oldest
            # non-current entry and defer its aclose() until its active streams finish.
            evict_key = None
            for cand_key, cand_entry in self._host_transports.items():
                if cand_key == key:
                    continue
                if cand_entry.active == 0:
                    evict_key = cand_key
                    break
            if evict_key is None:
                for cand_key in self._host_transports:
                    if cand_key != key:
                        evict_key = cand_key
                        break
            if evict_key is None:
                break
            evicted = self._host_transports.pop(evict_key)
            evicted.retired = True
            if evicted.active == 0:
                to_close.append(evicted.transport)
            else:
                self._retired_entries.add(evicted)

        if to_close:
            try:
                for old_transport in to_close:
                    await old_transport.aclose()
            except BaseException:
                # Never leave the newly acquired entry with a leaked active ref if eviction
                # cleanup raises or is cancelled before returning to handle_async_request.
                await self._release_origin_entry(entry)
                raise

        return entry.transport, entry

    async def _release_origin_entry(self, entry: _OriginPoolEntry | None) -> None:
        if entry is None:
            return
        entry.active = max(0, entry.active - 1)
        if entry.retired and entry.active == 0:
            self._retired_entries.discard(entry)
            await entry.transport.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        budget = _extract_request_deadline_seconds(request)
        deadline = time.monotonic() + budget
        dns_wait = min(self._dns_timeout, max(0.05, deadline - time.monotonic()))
        try:
            scheme, ascii_host, port, pinned_ips = await asyncio.wait_for(
                asyncio.to_thread(
                    resolve_public_target,
                    str(request.url),
                    allowed_hosts=self._allowed_hosts,
                    allow_query_or_fragment=True,
                ),
                timeout=dns_wait,
            )
        except asyncio.TimeoutError as exc:
            raise httpx.ConnectTimeout("DNS resolution timed out", request=request) from exc
        except (ValueError, OSError) as exc:
            raise UnsafeTargetUrlError(f"Disallowed outbound URL: {exc}", request=request) from exc

        transport, entry = await self._acquire_origin_transport(scheme, ascii_host, port)
        last_err: Exception | None = None
        response: httpx.Response | None = None
        try:
            for pinned_ip in pinned_ips:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise httpx.ConnectTimeout("Outbound connection budget exceeded", request=request)
                pinned_req = _build_pinned_request(
                    request,
                    scheme,
                    ascii_host,
                    port,
                    pinned_ip,
                    remaining_timeout=remaining,
                )
                try:
                    response = await asyncio.wait_for(
                        transport.handle_async_request(pinned_req),
                        timeout=remaining,
                    )
                    break
                except asyncio.TimeoutError:
                    last_err = httpx.ConnectTimeout(
                        "Outbound connection budget exceeded", request=request
                    )
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_err = exc
                    continue

            if response is None:
                assert last_err is not None
                raise last_err

            if entry is not None:
                response.stream = _TrackedAsyncByteStream(
                    response.stream, lambda e=entry: self._release_origin_entry(e)
                )
            return response
        except BaseException:
            await self._release_origin_entry(entry)
            raise

    async def aclose(self) -> None:
        if self._injected_transport is not None:
            await self._injected_transport.aclose()
        for entry in list(self._host_transports.values()):
            entry.retired = True
            await entry.transport.aclose()
        self._host_transports.clear()
        for entry in list(self._retired_entries):
            await entry.transport.aclose()
        self._retired_entries.clear()


def safe_async_client(
    *,
    allowed_hosts: Iterable[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    verify: bool | object = True,
    **kwargs,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient with proxy env vars disabled and SSRF-safe IP pinning."""
    kwargs.setdefault("trust_env", False)
    if kwargs.get("follow_redirects") and "max_redirects" not in kwargs:
        kwargs["max_redirects"] = 10
    effective_transport = (
        transport
        if transport is not None
        else SafeAsyncHTTPTransport(allowed_hosts=allowed_hosts, verify=verify)
    )
    return httpx.AsyncClient(transport=effective_transport, **kwargs)
