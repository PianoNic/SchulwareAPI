"""Security regression tests for SSRF url_guard, DNS-pinned transport, pool isolation, redirects, and download bounds."""

import asyncio
import json
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api import url_guard
from src.application.services import push_relay_service, web_session_service


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "http://127.0.0.1:8000",
        "http://2130706433:8000",
        "http://0x7f000001:8000",
        "http://0177.0.0.1:8000",
        "http://127.1:8000",
        "http://93.184.216.34:0",
        "https://93.184.216.34:0",
        "http://localhost:8000",
        "http://sub.localhost:8000",
        "http://service.local:8000",
        "http://metadata.internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1",
        "http://172.16.0.5",
        "http://192.168.1.1",
        "http://100.64.0.1",
        "http://0.0.0.0:8000",
        "http://[::1]:8000",
        "http://[::1/malformed",
        "http://[::ffff:127.0.0.1]:8000",
        "http://[64:ff9b::127.0.0.1]",
        "http://[64:ff9b::93.184.216.34]",
        "http://[64:ff9b:1::93.184.216.34]",
        "http://[fe80::1]",
        "http://user:pass@93.184.216.34",
        "https://93.184.216.34/path?query=1",
        "https://93.184.216.34/path#frag",
        "https://93.184.216.34\r\nX-Injected: 1",
    ],
)
def test_is_safe_base_url_rejects_internal_integer_port0_nat64_and_malformed_urls(bad_url):
    assert not url_guard.is_safe_base_url(bad_url)


def test_long_oauth_and_signed_download_urls_are_accepted(monkeypatch):
    def fake_public(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_public)
    long_query = "code=" + ("a" * 3000) + "&state=" + ("b" * 512)
    scheme, host, port, ips = url_guard.resolve_public_target(
        f"https://school.example.ch/?{long_query}",
        allow_query_or_fragment=True,
    )
    assert (scheme, host, port, ips) == ("https", "school.example.ch", 443, ["93.184.216.34"])


def test_is_safe_base_url_rejects_dns_resolving_to_private_or_mixed_ips(monkeypatch):
    def fake_private(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_private)
    assert not url_guard.is_safe_base_url("https://rebind.example.ch")

    def fake_mixed(host, port, type=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
        ]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_mixed)
    assert not url_guard.is_safe_base_url("https://mixed.example.ch")

    def fake_public(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_public)
    assert url_guard.is_safe_base_url("https://school.example.ch")


def test_websession_endpoints_reject_integer_and_hex_ssrf_headers():
    from src.api.app import app

    client = TestClient(app)
    for bad_base in (
        "http://2130706433:8000",
        "http://0x7f000001:8000",
        "http://127.1:8000",
        "http://169.254.169.254",
        "http://93.184.216.34:0",
    ):
        r = client.post(
            "/api/websession/download",
            headers={"X-Schulnetz-Base-Url": bad_base},
            json={"session_id": "x", "download_url": "api/app/app-info"},
        )
        assert r.status_code == 400
        assert "disallowed" in r.text.lower()


@pytest.mark.asyncio
async def test_safe_transport_pins_ip_and_blocks_redirect_to_internal(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        if host == "school.example.ch":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        if host in ("2130706433", "0x7f000001"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        raise socket.gaierror("unknown host")

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_getaddrinfo)

    seen_requests: list[httpx.Request] = []

    def inner_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/redirect-loopback":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8000/api/app/app-info"})
        if request.url.path == "/redirect-integer":
            return httpx.Response(302, headers={"Location": "http://2130706433:8000/api/app/app-info"})
        if request.url.path == "/ok":
            return httpx.Response(200, content=b"OK")
        return httpx.Response(404)

    transport = url_guard.SafeAsyncHTTPTransport(inner_transport=httpx.MockTransport(inner_handler))
    async with httpx.AsyncClient(transport=transport, follow_redirects=True, trust_env=False) as client:
        resp = await client.get("https://school.example.ch/ok")
        assert resp.status_code == 200
        assert resp.content == b"OK"
        assert str(resp.url) == "https://school.example.ch/ok"
        assert seen_requests[-1].url.host == "93.184.216.34"
        assert seen_requests[-1].headers["host"] == "school.example.ch"
        assert seen_requests[-1].extensions.get("sni_hostname") == "school.example.ch"

        before_count = len(seen_requests)
        with pytest.raises(url_guard.UnsafeTargetUrlError):
            await client.get("https://school.example.ch/redirect-loopback")
        assert len(seen_requests) == before_count + 1
        assert all(req.url.host == "93.184.216.34" for req in seen_requests)

        with pytest.raises(url_guard.UnsafeTargetUrlError):
            await client.get("https://school.example.ch/redirect-integer")
        assert all(req.url.host == "93.184.216.34" for req in seen_requests)


def test_real_tls_sni_pinning_and_cross_host_pool_isolation_on_same_client(tmp_path, monkeypatch):
    """Consecutive HTTPS requests to two hostnames sharing one IP on ONE client must NOT reuse TLS."""
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=schulnetz-tls.test",
            "-addext",
            "subjectAltName=DNS:schulnetz-tls.test",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    observed_sni: list[str | None] = []
    observed_hosts: list[str | None] = []

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            observed_hosts.append(self.headers.get("Host"))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    def _sni_cb(ssl_sock, server_name, ctx):
        observed_sni.append(server_name)

    server_ctx.sni_callback = _sni_cb

    class _ThreadedHTTPSServer(ThreadingHTTPServer):
        daemon_threads = True

    httpd = _ThreadedHTTPSServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    client_ctx = ssl.create_default_context(cafile=str(cert_path))

    def fake_resolve(u, **kw):
        from urllib.parse import urlsplit

        host = urlsplit(u).hostname
        return ("https", host, port, ["127.0.0.1"])

    async def _run():
        monkeypatch.setattr(url_guard, "resolve_public_target", fake_resolve)
        # Single shared client issuing consecutive requests to two virtual hosts on the SAME IP
        async with url_guard.safe_async_client(verify=client_ctx, timeout=5.0) as client:
            r1 = await client.get(f"https://schulnetz-tls.test:{port}/api")
            assert r1.status_code == 200
            assert r1.json() == {"ok": True}
            assert observed_sni[-1] == "schulnetz-tls.test"
            assert observed_hosts[-1] == f"schulnetz-tls.test:{port}"

            # Second request to a DIFFERENT hostname resolving to the SAME 127.0.0.1 IP on the SAME client
            # must establish its own isolated TLS connection and fail certificate SAN verification!
            with pytest.raises(httpx.ConnectError) as exc_info:
                await client.get(f"https://wrong-host.test:{port}/api")
            assert observed_sni[-1] == "wrong-host.test"
            err_chain = f"{exc_info.value!r} {exc_info.value.__cause__!r} {exc_info.value.__context__!r}"
            assert "CERTIFICATE_VERIFY_FAILED" in err_chain or "SSLCertVerificationError" in err_chain

    try:
        asyncio.run(_run())
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_origin_pool_eviction_does_not_interrupt_active_streaming_response(monkeypatch):
    """Evicting an origin pool while a response stream is open must defer aclose() until stream closes."""
    gate = asyncio.Event()

    class _SlowBodyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = b"chunk-1-and-chunk-2" if self.path == "/slow" else b"fast-ok"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path == "/slow":
                self.wfile.write(body[:8])
                self.wfile.flush()
                time.sleep(0.15)
                self.wfile.write(body[8:])
                self.wfile.flush()
            else:
                self.wfile.write(body)
                self.wfile.flush()

        def log_message(self, format, *args):
            pass

    class _ThreadedHTTPServer(ThreadingHTTPServer):
        daemon_threads = True

    httpd = _ThreadedHTTPServer(("127.0.0.1", 0), _SlowBodyHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def fake_resolve(u, **kw):
        from urllib.parse import urlsplit

        host = urlsplit(u).hostname
        return ("http", host, port, ["127.0.0.1"])

    monkeypatch.setattr(url_guard, "resolve_public_target", fake_resolve)
    transport = url_guard.SafeAsyncHTTPTransport(max_host_transports=1)
    try:
        async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=5.0) as client:
            async with client.stream("GET", f"http://origin-a.test:{port}/slow") as resp_a:
                assert resp_a.status_code == 200
                # Trigger eviction of origin-a while its response stream is still open
                resp_b = await client.get(f"http://origin-b.test:{port}/fast")
                assert resp_b.status_code == 200
                assert resp_b.content == b"fast-ok"
                assert len(transport._retired_entries) == 1
                # origin-a's open stream must still complete intact!
                data_a = await resp_a.aread()
                assert data_a == b"chunk-1-and-chunk-2"
    # Once resp_a closes, retired entry is released and closed cleanly
            assert len(transport._retired_entries) == 0
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_origin_pool_eviction_failure_does_not_leak_active_ref():
    """If closing an evicted idle transport raises or is cancelled, the new entry must not leak active=1."""
    transport = url_guard.SafeAsyncHTTPTransport(max_host_transports=1)

    class _FailingCloseTransport:
        async def aclose(self) -> None:
            raise RuntimeError("simulated close failure")

    stale_entry = url_guard._OriginPoolEntry(_FailingCloseTransport())  # type: ignore[arg-type]
    stale_entry.active = 0
    transport._host_transports[("https", "old.example.ch", 443)] = stale_entry

    with pytest.raises(RuntimeError, match="simulated close failure"):
        await transport._acquire_origin_transport("https", "new.example.ch", 443)

    new_entry = transport._host_transports[("https", "new.example.ch", 443)]
    assert new_entry.active == 0
    await transport.aclose()


@pytest.mark.asyncio
async def test_download_file_enforces_size_bounds_and_does_not_buffer_redirect_bodies(monkeypatch):
    def fake_getaddrinfo(host, port, type=0):
        if host == "school.example.ch":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        raise socket.gaierror("unknown host")

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_getaddrinfo)

    redirect_body_read = False
    gzip_body_read = False
    oversize_cl_body_read = False

    class _SentinelStream(httpx.AsyncByteStream):
        def __init__(self, flag_name: str):
            self._flag_name = flag_name

        async def __aiter__(self):
            nonlocal redirect_body_read, gzip_body_read, oversize_cl_body_read
            if self._flag_name == "redirect":
                redirect_body_read = True
            elif self._flag_name == "gzip":
                gzip_body_read = True
            elif self._flag_name == "cl":
                oversize_cl_body_read = True
            yield b"X" * (1024 * 1024)

    class _SlowFinalStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"part1"
            await asyncio.sleep(2.0)
            yield b"part2"

    class _ChunkedBody(httpx.AsyncByteStream):
        def __init__(self, payload: bytes, step: int = 256):
            self._payload = payload
            self._step = step

        async def __aiter__(self):
            for i in range(0, len(self._payload), self._step):
                yield self._payload[i : i + self._step]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redir":
            return httpx.Response(
                302,
                headers={"Location": "/exact"},
                stream=_SentinelStream("redirect"),
            )
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        if request.url.path == "/gzip-encoded":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf", "Content-Encoding": "gzip"},
                stream=_SentinelStream("gzip"),
            )
        if request.url.path == "/oversize-cl":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf", "Content-Length": "99999"},
                stream=_SentinelStream("cl"),
            )
        if request.url.path == "/slow-body":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_SlowFinalStream(),
            )
        if request.url.path == "/below":
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": "attachment; filename*=UTF-8''Zeugnis%202026.pdf",
                },
                stream=_ChunkedBody(b"A" * 512),
            )
        if request.url.path == "/exact":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_ChunkedBody(b"B" * 1024),
            )
        if request.url.path == "/above-no-cl":
            # Missing Content-Length header; must still abort during streaming
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_ChunkedBody(b"C" * 1025),
            )
        if request.url.path == "/signed-long":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf"},
                stream=_ChunkedBody(b"L" * 64),
            )
        if request.url.path == "/redir-internal":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8000/secret"})
        return httpx.Response(404)

    transport = url_guard.SafeAsyncHTTPTransport(inner_transport=httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False) as client:
        # Below limit + RFC 5987 internationalized filename
        res_below = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, "below", client=client, max_bytes=1024
        )
        assert res_below is not None
        assert len(res_below[0]) == 512
        assert res_below[2] == "Zeugnis 2026.pdf"

        # Intermediate 302 redirect body is NOT buffered, final /exact (== limit) succeeds
        res_exact = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, "redir", client=client, max_bytes=1024
        )
        assert res_exact is not None
        assert len(res_exact[0]) == 1024
        assert not redirect_body_read

        # Non-identity Content-Encoding rejected BEFORE consuming body
        res_gzip = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, "gzip-encoded", client=client, max_bytes=1024
        )
        assert res_gzip is None
        assert not gzip_body_read

        # Oversized declared Content-Length rejected BEFORE consuming body
        res_cl = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, "oversize-cl", client=client, max_bytes=1024
        )
        assert res_cl is None
        assert not oversize_cl_body_read

        # Above limit with missing Content-Length is rejected
        res_above = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, "above-no-cl", client=client, max_bytes=1024
        )
        assert res_above is None

        # Redirect exhaustion returns None
        res_loop = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, "loop", client=client, max_bytes=1024
        )
        assert res_loop is None

        # Timeout during final-body streaming returns None promptly
        t0 = time.monotonic()
        res_slow = await web_session_service.download_file(
            "https://school.example.ch",
            {"PHPSESSID": "s"},
            "slow-body",
            client=client,
            max_bytes=1024,
            timeout=0.2,
        )
        assert res_slow is None
        assert time.monotonic() - t0 < 1.0

        # Long signed download URL (>2048 chars) works through full download_file path
        long_dl = "signed-long?sig=" + ("s" * 2500)
        res_long = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, long_dl, client=client, max_bytes=1024
        )
        assert res_long is not None
        assert len(res_long[0]) == 64

        # Redirect to loopback is blocked
        res_ssrf = await web_session_service.download_file(
            "https://school.example.ch", {"PHPSESSID": "s"}, "redir-internal", client=client, max_bytes=1024
        )
        assert res_ssrf is None


@pytest.mark.asyncio
async def test_multi_ip_fallback_dns_delay_and_aggregate_deadline(monkeypatch):
    # 1. Multi-IP fallback: first IP ConnectError -> second IP succeeds
    def fake_two_ips(host, port, type=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", port)),
        ]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_two_ips)
    attempted_ips: list[str] = []

    class _FallbackTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            attempted_ips.append(request.url.host)
            if request.url.host == "93.184.216.34":
                raise httpx.ConnectError("first ip unreachable", request=request)
            return httpx.Response(200, content=b"fallback-ok")

    transport = url_guard.SafeAsyncHTTPTransport(inner_transport=_FallbackTransport())
    async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=2.0) as client:
        r = await client.get("https://multi.example.ch/ping")
        assert r.status_code == 200
        assert r.content == b"fallback-ok"
        assert attempted_ips == ["93.184.216.34", "93.184.216.35"]

    # 2. Aggregate deadline bounds partially elapsed multi-IP attempts without resetting budget
    partial_attempts: list[str] = []
    connect_budgets: list[float] = []

    class _PartialSlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            partial_attempts.append(request.url.host)
            connect_budgets.append(float(request.extensions["timeout"]["connect"]))
            if request.url.host == "93.184.216.34":
                await asyncio.sleep(0.2)
                raise httpx.ConnectError("first ip failed after delay", request=request)
            await asyncio.sleep(1.0)
            return httpx.Response(200)

    slow_transport = url_guard.SafeAsyncHTTPTransport(inner_transport=_PartialSlowTransport())
    t0 = time.monotonic()
    async with httpx.AsyncClient(transport=slow_transport, trust_env=False, timeout=0.35) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.get("https://multi.example.ch/slow")
    elapsed = time.monotonic() - t0
    assert partial_attempts == ["93.184.216.34", "93.184.216.35"]
    assert len(connect_budgets) == 2
    assert connect_budgets[1] < connect_budgets[0]
    assert connect_budgets[1] <= 0.20
    assert 0.25 <= elapsed < 0.50

    # 3. Slow DNS resolution times out cleanly without hanging
    def slow_dns(host, port, type=0):
        time.sleep(2.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", slow_dns)
    dns_transport = url_guard.SafeAsyncHTTPTransport(dns_timeout=0.15)
    t1 = time.monotonic()
    async with httpx.AsyncClient(transport=dns_transport, trust_env=False, timeout=1.0) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.get("https://slowdns.example.ch/ping")
    assert time.monotonic() - t1 < 1.0


@pytest.mark.asyncio
async def test_push_relay_allowlisted_callback_delivers_through_production_transport(monkeypatch):
    received: list[tuple[bytes, str | None]] = []

    class _HookHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append((body, self.headers.get(push_relay_service.SIGNATURE_HEADER)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), _HookHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        monkeypatch.setenv("PUSH_CALLBACK_ALLOWED_HOSTS", "127.0.0.1")
        callback_url = f"http://127.0.0.1:{port}/hook"
        secret = "allowlist-secret-123456"
        assert await push_relay_service.is_allowed_callback_async(callback_url)

        relay = push_relay_service.PushRelay()
        listener = push_relay_service._Listener(
            callback_url=callback_url, secret=secret, credentials={"fcm": {}}
        )
        # Exercises production SafeAsyncHTTPTransport (self._http is None)
        await relay._forward("acct-1", listener, {"title": "Test"}, "pid-42")
        assert len(received) == 1
        body, sig = received[0]
        assert sig == push_relay_service.sign(secret, body)
        assert json.loads(body)["persistent_id"] == "pid-42"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_download_url_validation_filename_sanitization_and_callback_hardening(monkeypatch):
    base = "https://school.example.ch"
    assert (
        url_guard.validate_relative_download_url(base, "index.php?pageid=10051&id=1")
        == "https://school.example.ch/index.php?pageid=10051&id=1"
    )
    for bad in (
        "http://127.0.0.1:8000/secret",
        "//127.0.0.1:8000/secret",
        "@127.0.0.1:8000/secret",
        "foo\\bar",
        "a\r\nb",
    ):
        with pytest.raises(ValueError):
            url_guard.validate_relative_download_url(base, bad)

    assert (
        web_session_service._filename_from_disposition(
            'attachment; FILENAME="Report_2026.PDF"', "document"
        )
        == "Report_2026.PDF"
    )
    assert (
        web_session_service._filename_from_disposition(
            "attachment; filename*=UTF-8''%C3%9Cbersicht.pdf", "document"
        )
        == "Übersicht.pdf"
    )
    # Prefer RFC 5987 filename* when both legacy filename and filename* are present (round-trip)
    roundtrip_header = web_session_service.build_content_disposition("資料.pdf")
    assert web_session_service._filename_from_disposition(roundtrip_header, "document") == "資料.pdf"
    assert (
        web_session_service._filename_from_disposition(
            'attachment; filename="fallback.pdf"; filename*=UTF-8\'\'%C3%9Cbersicht%202026.pdf',
            "document",
        )
        == "Übersicht 2026.pdf"
    )
    # Quote-aware parsing must ignore filename*= tokens nested inside another quoted parameter
    assert (
        web_session_service._filename_from_disposition(
            'attachment; title="Notes; filename*=UTF-8\'\'draft.pdf"; filename="summary.pdf"; filename*=UTF-8\'\'final.pdf',
            "document",
        )
        == "final.pdf"
    )
    assert (
        web_session_service._filename_from_disposition(
            'attachment; filename=".."', "document"
        )
        == "document"
    )
    assert (
        web_session_service._filename_from_disposition(
            'attachment; filename="report%20final.pdf"', "document"
        )
        == "report%20final.pdf"
    )
    assert (
        web_session_service._filename_from_disposition(
            'attachment; filename="../../evil\r\nX-Inject: 1.pdf"', "document"
        )
        == "evil X-Inject: 1.pdf"
    )

    monkeypatch.delenv("PUSH_CALLBACK_ALLOWED_HOSTS", raising=False)
    assert not push_relay_service.is_allowed_callback("http://2130706433:5033/hook")
    assert not push_relay_service.is_allowed_callback("http://0x7f000001:5033/hook")
    monkeypatch.setenv("PUSH_CALLBACK_ALLOWED_HOSTS", "host.docker.internal")
    assert not push_relay_service.is_allowed_callback("http://user:pass@host.docker.internal:5033/hook")
    assert push_relay_service.is_allowed_callback("http://host.docker.internal:5033/hook?k=1")


def test_download_controller_handles_non_latin_and_percent_filenames(monkeypatch):
    from src.api.app import app
    from src.api.controllers import web_session_controller as ctrl

    def fake_public(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(url_guard.socket, "getaddrinfo", fake_public)
    client = TestClient(app)

    # 1. Non-Latin Unicode filename (資料.pdf) must NOT cause UnicodeEncodeError / HTTP 500
    async def fake_dl_unicode(*args, **kwargs):
        return (b"%PDF-1.4", "application/pdf", "資料.pdf")

    monkeypatch.setattr(ctrl, "download_file", fake_dl_unicode)
    r_uni = client.post(
        "/api/websession/download",
        headers={"X-Schulnetz-Base-Url": "https://school.example.ch"},
        json={"session_id": "s", "download_url": "index.php?pageid=10051"},
    )
    assert r_uni.status_code == 200
    cd_uni = r_uni.headers["content-disposition"]
    cd_uni.encode("latin-1")
    assert "filename*=UTF-8''%E8%B3%87%E6%96%99.pdf" in cd_uni

    # 2. Literal percent sequence in filename is preserved without double-decoding
    async def fake_dl_pct(*args, **kwargs):
        return (b"%PDF-1.4", "application/pdf", "report%20final.pdf")

    monkeypatch.setattr(ctrl, "download_file", fake_dl_pct)
    r_pct = client.post(
        "/api/websession/download",
        headers={"X-Schulnetz-Base-Url": "https://school.example.ch"},
        json={"session_id": "s", "download_url": "index.php?pageid=10051"},
    )
    assert r_pct.status_code == 200
    assert r_pct.headers["content-disposition"] == 'attachment; filename="report%20final.pdf"'
