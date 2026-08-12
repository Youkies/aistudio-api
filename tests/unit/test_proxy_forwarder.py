import asyncio
import base64
import ipaddress
from contextlib import suppress

import pytest

from aistudio_api.infrastructure.browser.proxy_forwarder import (
    AuthenticatedProxyForwarder,
)


async def _read_head(reader: asyncio.StreamReader) -> bytes:
    return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2)


def _header_value(head: bytes, name: bytes) -> bytes | None:
    expected = name.lower()
    for line in head.split(b"\r\n")[1:]:
        if b":" not in line:
            continue
        actual, value = line.split(b":", 1)
        if actual.lower() == expected:
            return value.strip()
    return None


async def _socks5_handshake(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    require_auth: bool,
    auth_status: int = 0,
    connect_response: bytes = b"\x05\x00\x00\x01\x7f\x00\x00\x01\x1f\x90",
) -> dict[str, object]:
    captured: dict[str, object] = {}
    greeting = await reader.readexactly(2)
    if greeting[0] != 0x05 or greeting[1] == 0:
        raise AssertionError("invalid SOCKS5 greeting")
    methods = await reader.readexactly(greeting[1])
    captured["methods"] = methods

    selected_method = 0x02 if require_auth else 0x00
    writer.write(bytes((0x05, selected_method)))
    await writer.drain()
    if require_auth:
        auth_header = await reader.readexactly(2)
        if auth_header[0] != 0x01 or auth_header[1] == 0:
            raise AssertionError("invalid RFC1929 request")
        username = await reader.readexactly(auth_header[1])
        password_length = (await reader.readexactly(1))[0]
        password = await reader.readexactly(password_length)
        captured["username"] = username
        captured["password"] = password
        writer.write(bytes((0x01, auth_status)))
        await writer.drain()
        if auth_status:
            return captured

    request_header = await reader.readexactly(4)
    if request_header[:3] != b"\x05\x01\x00":
        raise AssertionError("invalid SOCKS5 CONNECT request")
    address_type = request_header[3]
    if address_type == 0x01:
        address_bytes = await reader.readexactly(4)
        target_host = str(ipaddress.IPv4Address(address_bytes))
    elif address_type == 0x04:
        address_bytes = await reader.readexactly(16)
        target_host = str(ipaddress.IPv6Address(address_bytes))
    elif address_type == 0x03:
        address_length = (await reader.readexactly(1))[0]
        if address_length == 0:
            raise AssertionError("empty SOCKS5 domain")
        target_host = (await reader.readexactly(address_length)).decode("ascii")
    else:
        raise AssertionError("unsupported SOCKS5 address type")
    target_port = int.from_bytes(await reader.readexactly(2), "big")
    captured["address_type"] = address_type
    captured["target_host"] = target_host
    captured["target_port"] = target_port

    writer.write(connect_response)
    await writer.drain()
    return captured


def _set_future_result(future: asyncio.Future, value=None) -> None:
    if not future.done():
        future.set_result(value)


def _set_future_exception(future: asyncio.Future, exc: BaseException) -> None:
    if not future.done():
        future.set_exception(exc)


def test_connect_injects_authorization_and_relays_both_directions():
    async def scenario():
        captured = {}

        async def upstream(reader, writer):
            try:
                head = await _read_head(reader)
                captured["head"] = head
                writer.write(
                    b"HTTP/1.1 200 Connection Established\r\n"
                    b"Proxy-Agent: fake\r\n\r\n"
                    b"from-upstream"
                )
                await writer.drain()
                captured["payload"] = await asyncio.wait_for(
                    reader.readexactly(len(b"from-browser")), timeout=2
                )
                writer.write(b"echo:" + captured["payload"])
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        expected_auth = b"Basic " + base64.b64encode(b"secret-user:secret-pass")
        forwarder = AuthenticatedProxyForwarder(
            f"http://secret-user:secret-pass@localhost:{upstream_port}"
        )

        async with forwarder:
            assert "secret-user" not in forwarder.browser_proxy_url
            assert "secret-pass" not in forwarder.browser_proxy_url
            assert "localhost" not in forwarder.browser_proxy_url
            assert "secret-user" not in repr(forwarder)
            assert "secret-pass" not in repr(forwarder)
            assert "localhost" not in repr(forwarder)

            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(
                b"CONNECT destination.invalid:443 HTTP/1.1\r\n"
                b"Host: destination.invalid:443\r\n"
                b"Proxy-Authorization: Basic attacker-value\r\n\r\n"
            )
            await writer.drain()
            response = await _read_head(reader)
            assert response.startswith(b"HTTP/1.1 200")
            assert await reader.readexactly(len(b"from-upstream")) == b"from-upstream"

            writer.write(b"from-browser")
            await writer.drain()
            assert await reader.readexactly(len(b"echo:from-browser")) == b"echo:from-browser"
            writer.close()
            await writer.wait_closed()

        server.close()
        await server.wait_closed()
        assert captured["head"].startswith(
            b"CONNECT destination.invalid:443 HTTP/1.1\r\n"
        )
        assert _header_value(captured["head"], b"Proxy-Authorization") == expected_auth
        assert b"attacker-value" not in captured["head"]
        assert captured["payload"] == b"from-browser"

    asyncio.run(scenario())


def test_absolute_uri_http_request_is_forwarded_with_body_and_auth():
    async def scenario():
        captured = {}

        async def upstream(reader, writer):
            try:
                head = await _read_head(reader)
                length = int(_header_value(head, b"Content-Length") or b"0")
                captured["head"] = head
                captured["body"] = await reader.readexactly(length)
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: close\r\n\r\nOK"
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        expected_auth = b"Basic " + base64.b64encode(b"user@example:password:value")

        async with AuthenticatedProxyForwarder(
            f"http://user%40example:password%3Avalue@127.0.0.1:{upstream_port}"
        ) as forwarder:
            port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                b"POST http://service.invalid/path?q=1 HTTP/1.1\r\n"
                b"Host: service.invalid\r\nContent-Length: 7\r\n"
                b"Proxy-Authorization: Basic wrong\r\n\r\npayload"
            )
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), timeout=2)
            writer.close()
            await writer.wait_closed()

        server.close()
        await server.wait_closed()
        assert response.endswith(b"OK")
        assert captured["head"].startswith(
            b"POST http://service.invalid/path?q=1 HTTP/1.1\r\n"
        )
        assert _header_value(captured["head"], b"Proxy-Authorization") == expected_auth
        assert _header_value(captured["head"], b"Connection") == b"close"
        assert b"Basic wrong" not in captured["head"]
        assert captured["body"] == b"payload"

    asyncio.run(scenario())


def test_malformed_oversized_and_timed_out_clients_fail_closed():
    async def scenario():
        async def unused_upstream(reader, writer):
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(unused_upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        async with AuthenticatedProxyForwarder(
            f"http://user:pass@127.0.0.1:{upstream_port}",
            max_header_bytes=128,
            header_timeout=0.05,
        ) as forwarder:
            port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"BROKEN\r\n\r\n")
            await writer.drain()
            assert (await _read_head(reader)).startswith(b"HTTP/1.1 400")
            writer.close()
            await writer.wait_closed()

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                b"GET http://example.invalid/ HTTP/1.1\r\nX-Large: "
                + (b"x" * 180)
                + b"\r\n\r\n"
            )
            await writer.drain()
            assert (await _read_head(reader)).startswith(b"HTTP/1.1 431")
            writer.close()
            await writer.wait_closed()

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET http://example.invalid/ HTTP/1.1\r\n")
            await writer.drain()
            assert (await _read_head(reader)).startswith(b"HTTP/1.1 408")
            writer.close()
            await writer.wait_closed()

        server.close()
        await server.wait_closed()

    asyncio.run(scenario())


def test_connect_idle_timeout_closes_without_second_http_response():
    async def scenario():
        async def upstream(reader, writer):
            try:
                await _read_head(reader)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await reader.read()
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        async with AuthenticatedProxyForwarder(
            f"http://user:pass@127.0.0.1:{upstream_port}",
            relay_idle_timeout=0.05,
        ) as forwarder:
            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(b"CONNECT target.invalid:443 HTTP/1.1\r\n\r\n")
            await writer.drain()

            assert (await _read_head(reader)).startswith(b"HTTP/1.1 200")
            remainder = await asyncio.wait_for(reader.read(), timeout=1)
            assert remainder == b""
            assert b"408 Request Timeout" not in remainder

            writer.close()
            await writer.wait_closed()

        server.close()
        await server.wait_closed()

    asyncio.run(scenario())


def test_connect_upstream_eof_has_no_unretrieved_task_exception():
    async def scenario():
        loop = asyncio.get_running_loop()
        unhandled = []
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

        async def upstream(reader, writer):
            try:
                await _read_head(reader)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        try:
            async with AuthenticatedProxyForwarder(
                f"http://user:pass@127.0.0.1:{upstream_port}",
                relay_idle_timeout=0.05,
            ) as forwarder:
                local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", local_port
                )
                writer.write(b"CONNECT target.invalid:443 HTTP/1.1\r\n\r\n")
                await writer.drain()

                assert (await _read_head(reader)).startswith(b"HTTP/1.1 200")
                assert await asyncio.wait_for(reader.read(), timeout=1) == b""
                await asyncio.sleep(0.1)
                assert not forwarder._tasks

                writer.close()
                await writer.wait_closed()

            await asyncio.sleep(0)
            assert unhandled == []
        finally:
            loop.set_exception_handler(previous_handler)
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_write_error_ignores_streamwriter_runtime_races():
    class WriteRace:
        def is_closing(self):
            return False

        def write(self, _data):
            raise RuntimeError("transport already ended")

        async def drain(self):
            raise AssertionError("drain must not run after a failed write")

    class DrainRace:
        def is_closing(self):
            return False

        def write(self, _data):
            return None

        async def drain(self):
            raise RuntimeError("transport closed during drain")

    async def scenario():
        await AuthenticatedProxyForwarder._write_error(
            WriteRace(), b"408 Request Timeout"
        )
        await AuthenticatedProxyForwarder._write_error(
            DrainRace(), b"408 Request Timeout"
        )

    asyncio.run(scenario())


def test_close_releases_listener_and_active_client():
    async def scenario():
        async def unused_upstream(reader, writer):
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(unused_upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        forwarder = AuthenticatedProxyForwarder(
            f"http://user:pass@127.0.0.1:{upstream_port}",
            header_timeout=5,
        )
        await forwarder.start()
        port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET http://example.invalid/ HTTP/1.1\r\n")
        await writer.drain()
        await asyncio.sleep(0)

        await forwarder.close()
        try:
            closed_read = await asyncio.wait_for(reader.read(), timeout=1)
        except ConnectionResetError:
            closed_read = b""
        assert closed_read == b""
        assert not forwarder._tasks
        assert not forwarder._writers
        with pytest.raises(RuntimeError):
            _ = forwarder.browser_proxy_url
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()
        server.close()
        await server.wait_closed()

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_close_atomically_owns_client_before_handler_first_step():
    async def scenario():
        forwarder = AuthenticatedProxyForwarder(
            "http://user:pass@127.0.0.1:9",
            header_timeout=5,
        )
        handler_entered = asyncio.Event()
        release_handler = asyncio.Event()
        original_handler = forwarder._handle_client

        async def gated_handler(reader, writer):
            handler_entered.set()
            await release_handler.wait()
            await original_handler(reader, writer)

        forwarder._handle_client = gated_handler
        await forwarder.start()
        port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.wait_for(handler_entered.wait(), timeout=1)

        # The transport must already belong to the forwarder even though the
        # real handler has not reached its first instruction yet.
        assert len(forwarder._tasks) == 1
        assert len(forwarder._writers) == 1
        await asyncio.wait_for(
            asyncio.gather(forwarder.close(), forwarder.close()),
            timeout=1,
        )

        try:
            closed_read = await asyncio.wait_for(reader.read(), timeout=1)
        except ConnectionResetError:
            closed_read = b""
        assert closed_read == b""
        assert forwarder._close_task is not None
        assert forwarder._close_task.done()
        assert not forwarder._tasks
        assert not forwarder._writers

        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_close_bounds_server_wait_closed():
    class HangingServer:
        def __init__(self):
            self.close_called = False
            self.wait_entered = False

        def close(self):
            self.close_called = True

        async def wait_closed(self):
            self.wait_entered = True
            await asyncio.Event().wait()

    async def scenario():
        forwarder = AuthenticatedProxyForwarder(
            "http://user:pass@127.0.0.1:9"
        )
        server = HangingServer()
        forwarder._server = server
        forwarder._browser_proxy_url = "http://127.0.0.1:1"
        forwarder._shutdown_timeout = 0.02

        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(forwarder.close(), timeout=0.25)
        elapsed = loop.time() - started

        assert server.close_called
        assert server.wait_entered
        assert elapsed < 0.2
        assert forwarder._closed
        assert not forwarder._tasks
        assert not forwarder._writers

    asyncio.run(scenario())


def test_non_loopback_listener_and_invalid_upstream_are_rejected_safely():
    with pytest.raises(ValueError, match="loopback"):
        AuthenticatedProxyForwarder("http://user:pass@proxy.invalid:8080", "0.0.0.0")

    secret_url = "https://very-secret:do-not-print@private-upstream.invalid:8443"
    with pytest.raises(ValueError) as exc_info:
        AuthenticatedProxyForwarder(secret_url)
    message = str(exc_info.value)
    assert "very-secret" not in message
    assert "do-not-print" not in message
    assert "private-upstream" not in message


def test_socks5_authenticated_connect_relays_and_percent_decodes_credentials():
    async def scenario():
        done = asyncio.get_running_loop().create_future()

        async def upstream(reader, writer):
            try:
                captured = await _socks5_handshake(
                    reader,
                    writer,
                    require_auth=True,
                    connect_response=(
                        b"\x05\x00\x00\x04"
                        + ipaddress.IPv6Address("2001:db8::1").packed
                        + b"\x01\xbb"
                    ),
                )
                writer.write(b"from-socks")
                await writer.drain()
                payload = await asyncio.wait_for(
                    reader.readexactly(len(b"from-browser")), timeout=2
                )
                writer.write(b"echo:" + payload)
                await writer.drain()
                _set_future_result(done, (captured, payload))
            except BaseException as exc:
                _set_future_exception(done, exc)
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        forwarder = AuthenticatedProxyForwarder(
            "socks5://user%40example:password%3Avalue"
            f"@localhost:{upstream_port}"
        )

        async with forwarder:
            public_state = forwarder.browser_proxy_url + repr(forwarder)
            assert "user" not in public_state
            assert "password" not in public_state
            assert "localhost" not in public_state

            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(
                b"CONNECT destination.invalid:443 HTTP/1.1\r\n"
                b"Host: destination.invalid:443\r\n"
                b"Proxy-Authorization: Basic browser-secret\r\n\r\n"
            )
            await writer.drain()
            response = await _read_head(reader)
            assert response == b"HTTP/1.1 200 Connection Established\r\n\r\n"
            assert await reader.readexactly(len(b"from-socks")) == b"from-socks"

            writer.write(b"from-browser")
            await writer.drain()
            assert await reader.readexactly(len(b"echo:from-browser")) == (
                b"echo:from-browser"
            )
            writer.close()
            await writer.wait_closed()

            captured, payload = await asyncio.wait_for(done, timeout=2)

        server.close()
        await server.wait_closed()
        assert captured["methods"] == b"\x02"
        assert captured["username"] == b"user@example"
        assert captured["password"] == b"password:value"
        assert captured["address_type"] == 0x03
        assert captured["target_host"] == "destination.invalid"
        assert captured["target_port"] == 443
        assert payload == b"from-browser"

    asyncio.run(scenario())


def test_socks5_absolute_http_uses_origin_form_and_strips_proxy_auth():
    async def scenario():
        done = asyncio.get_running_loop().create_future()

        async def upstream(reader, writer):
            try:
                captured = await _socks5_handshake(
                    reader,
                    writer,
                    require_auth=False,
                    connect_response=(
                        b"\x05\x00\x00\x03\x0dbound.invalid\x23\x28"
                    ),
                )
                head = await _read_head(reader)
                length = int(_header_value(head, b"Content-Length") or b"0")
                body = await reader.readexactly(length)
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: close\r\n\r\nOK"
                )
                await writer.drain()
                _set_future_result(done, (captured, head, body))
            except BaseException as exc:
                _set_future_exception(done, exc)
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        async with AuthenticatedProxyForwarder(
            f"socks5://127.0.0.1:{upstream_port}"
        ) as forwarder:
            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(
                b"POST http://service.invalid:8088/path?q=1 HTTP/1.1\r\n"
                b"Content-Length: 7\r\nConnection: keep-alive\r\n"
                b"Proxy-Authorization: Basic browser-secret\r\n\r\npayload"
            )
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), timeout=2)
            writer.close()
            await writer.wait_closed()
            captured, head, body = await asyncio.wait_for(done, timeout=2)

        server.close()
        await server.wait_closed()
        assert response.endswith(b"OK")
        assert captured["methods"] == b"\x00"
        assert captured["address_type"] == 0x03
        assert captured["target_host"] == "service.invalid"
        assert captured["target_port"] == 8088
        assert head.startswith(b"POST /path?q=1 HTTP/1.1\r\n")
        assert _header_value(head, b"Host") == b"service.invalid:8088"
        assert _header_value(head, b"Connection") == b"close"
        assert _header_value(head, b"Proxy-Authorization") is None
        assert b"browser-secret" not in head
        assert body == b"payload"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("connect_target", "expected_type", "expected_host"),
    [
        ("127.0.0.1:8443", 0x01, "127.0.0.1"),
        ("[2001:db8::25]:8443", 0x04, "2001:db8::25"),
    ],
)
def test_socks5_connect_encodes_ip_address_types(
    connect_target,
    expected_type,
    expected_host,
):
    async def scenario():
        done = asyncio.get_running_loop().create_future()

        async def upstream(reader, writer):
            try:
                captured = await _socks5_handshake(
                    reader,
                    writer,
                    require_auth=False,
                )
                _set_future_result(done, captured)
            except BaseException as exc:
                _set_future_exception(done, exc)
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        async with AuthenticatedProxyForwarder(
            f"socks5://127.0.0.1:{upstream_port}"
        ) as forwarder:
            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            encoded_target = connect_target.encode("ascii")
            writer.write(
                b"CONNECT "
                + encoded_target
                + b" HTTP/1.1\r\nHost: "
                + encoded_target
                + b"\r\n\r\n"
            )
            await writer.drain()
            assert (await _read_head(reader)).startswith(b"HTTP/1.1 200")
            writer.close()
            await writer.wait_closed()
            captured = await asyncio.wait_for(done, timeout=2)

        server.close()
        await server.wait_closed()
        assert captured["methods"] == b"\x00"
        assert captured["address_type"] == expected_type
        assert captured["target_host"] == expected_host
        assert captured["target_port"] == 8443

    asyncio.run(scenario())


def test_socks5_auth_rejection_is_fail_closed_without_secret_disclosure():
    async def scenario():
        done = asyncio.get_running_loop().create_future()

        async def upstream(reader, writer):
            try:
                captured = await _socks5_handshake(
                    reader,
                    writer,
                    require_auth=True,
                    auth_status=0x01,
                )
                _set_future_result(done, captured)
            except BaseException as exc:
                _set_future_exception(done, exc)
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        forwarder = AuthenticatedProxyForwarder(
            "socks5://vault-user:vault-password"
            f"@localhost:{upstream_port}",
        )
        async with forwarder:
            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(
                b"CONNECT private-destination.invalid:443 HTTP/1.1\r\n\r\n"
            )
            await writer.drain()
            response = await _read_head(reader)
            writer.close()
            await writer.wait_closed()
            captured = await asyncio.wait_for(done, timeout=2)

            exposed = response.decode("ascii") + repr(forwarder)
            assert response.startswith(b"HTTP/1.1 502")
            assert "vault-user" not in exposed
            assert "vault-password" not in exposed
            assert "localhost" not in exposed
            assert "private-destination" not in exposed

        server.close()
        await server.wait_closed()
        assert captured["username"] == b"vault-user"
        assert captured["password"] == b"vault-password"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "connect_response",
    [
        b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00",
        b"\x05\x00\x00\x03\x00",
        b"\x05\x00\x00\x09",
    ],
)
def test_socks5_rejects_error_status_and_malformed_connect_responses(
    connect_response,
):
    async def scenario():
        done = asyncio.get_running_loop().create_future()

        async def upstream(reader, writer):
            try:
                captured = await _socks5_handshake(
                    reader,
                    writer,
                    require_auth=False,
                    connect_response=connect_response,
                )
                _set_future_result(done, captured)
            except BaseException as exc:
                _set_future_exception(done, exc)
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        async with AuthenticatedProxyForwarder(
            f"socks5://127.0.0.1:{upstream_port}"
        ) as forwarder:
            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(b"CONNECT target.invalid:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            assert (await _read_head(reader)).startswith(b"HTTP/1.1 502")
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(done, timeout=2)

        server.close()
        await server.wait_closed()

    asyncio.run(scenario())


def test_socks5_handshake_timeout_returns_bad_gateway():
    async def scenario():
        done = asyncio.get_running_loop().create_future()

        async def upstream(reader, writer):
            try:
                greeting = await reader.readexactly(3)
                _set_future_result(done, greeting)
                await reader.read()
            except BaseException as exc:
                _set_future_exception(done, exc)
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]
        async with AuthenticatedProxyForwarder(
            f"socks5://127.0.0.1:{upstream_port}",
            connect_timeout=0.05,
        ) as forwarder:
            local_port = int(forwarder.browser_proxy_url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            writer.write(b"CONNECT target.invalid:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            response = await asyncio.wait_for(_read_head(reader), timeout=1)
            assert response.startswith(b"HTTP/1.1 502")
            writer.close()
            await writer.wait_closed()
            assert await asyncio.wait_for(done, timeout=1) == b"\x05\x01\x00"

        server.close()
        await server.wait_closed()

    asyncio.run(scenario())


def test_invalid_socks5_credentials_are_rejected_without_echoing_values():
    invalid_urls = [
        "socks5://credential-secret:@proxy.invalid:1080",
        "socks5://credential-secret%ZZ:value@proxy.invalid:1080",
        f"socks5://{'x' * 256}:value@proxy.invalid:1080",
        f"socks5://user:{'y' * 256}@proxy.invalid:1080",
        "socks5://proxy.invalid:0",
    ]
    for invalid_url in invalid_urls:
        with pytest.raises(ValueError) as exc_info:
            AuthenticatedProxyForwarder(invalid_url)
        message = str(exc_info.value)
        assert "credential-secret" not in message
        assert "proxy.invalid" not in message
        assert "x" * 32 not in message
        assert "y" * 32 not in message
