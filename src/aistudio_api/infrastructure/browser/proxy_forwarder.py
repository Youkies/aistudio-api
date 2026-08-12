"""Loopback-only forward proxy for HTTP and SOCKS5 upstream proxies.

The browser connects to this process without credentials.  This forwarder then
adds HTTP Basic proxy authorization or performs SOCKS5/RFC1929 negotiation with
the configured upstream.  It deliberately does not inspect tunnel payloads.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import re
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import unquote_to_bytes, urlsplit


_HEADER_NAME_RE: Final[re.Pattern[bytes]] = re.compile(
    rb"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$"
)
_METHOD_RE: Final[re.Pattern[bytes]] = re.compile(rb"^[A-Z][A-Z0-9!#$%&'*+.^_`|~-]*$")
_INVALID_PERCENT_ESCAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"%(?![0-9A-Fa-f]{2})"
)
_SHUTDOWN_TIMEOUT: Final[float] = 4.0
_WRITER_CLOSE_TIMEOUT: Final[float] = 2.0


class _ProtocolError(Exception):
    """A malformed downstream or upstream HTTP message."""


class _HeaderTooLarge(Exception):
    """An HTTP header block exceeded the configured limit."""


class _ReadTimeout(Exception):
    """A bounded network read timed out."""


class _UpstreamProtocolError(Exception):
    """A SOCKS upstream returned an invalid or unsuccessful handshake."""


@dataclass(frozen=True, slots=True)
class _UpstreamConfig:
    scheme: str = field(repr=False)
    host: str = field(repr=False)
    port: int = field(repr=False)
    authorization: bytes | None = field(repr=False)
    username: bytes | None = field(repr=False)
    password: bytes | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class _AbsoluteTarget:
    host: str = field(repr=False)
    port: int = field(repr=False)
    authority: bytes = field(repr=False)
    origin_form: bytes = field(repr=False)


class AuthenticatedProxyForwarder:
    """Adapt an HTTP or SOCKS5 upstream to a loopback HTTP proxy listener.

    The upstream endpoint and authorization value are intentionally excluded
    from ``repr`` and from all raised runtime errors.  Call :meth:`start` before
    reading :attr:`browser_proxy_url`, or use the instance as an async context
    manager.
    """

    def __init__(
        self,
        upstream_url: str,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        *,
        max_header_bytes: int = 64 * 1024,
        header_timeout: float = 10.0,
        connect_timeout: float = 10.0,
        relay_idle_timeout: float = 300.0,
    ) -> None:
        self._validate_loopback(listen_host)
        if not 0 <= listen_port <= 65535:
            raise ValueError("invalid proxy listener configuration")
        if max_header_bytes < 128:
            raise ValueError("invalid proxy header limit")
        if min(header_timeout, connect_timeout, relay_idle_timeout) <= 0:
            raise ValueError("invalid proxy timeout configuration")

        self._upstream = self._parse_upstream(upstream_url)
        self._listen_host = listen_host
        self._listen_port = listen_port
        self._max_header_bytes = max_header_bytes
        self._header_timeout = header_timeout
        self._connect_timeout = connect_timeout
        self._relay_idle_timeout = relay_idle_timeout

        self._server: asyncio.AbstractServer | None = None
        self._browser_proxy_url: str | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._close_task: asyncio.Task[None] | None = None
        self._shutdown_timeout = _SHUTDOWN_TIMEOUT
        self._closing = False
        self._closed = False

    def __repr__(self) -> str:
        state = "started" if self._server is not None else "stopped"
        if self._closed:
            state = "closed"
        return f"{type(self).__name__}(state={state!r})"

    @staticmethod
    def _validate_loopback(host: str) -> None:
        if host == "localhost":
            return
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            raise ValueError("proxy listener must use a loopback address") from None
        if not address.is_loopback:
            raise ValueError("proxy listener must use a loopback address")

    @staticmethod
    def _parse_upstream(upstream_url: str) -> _UpstreamConfig:
        if not isinstance(upstream_url, str) or any(
            ord(character) < 0x21 or character.isspace()
            for character in upstream_url
        ):
            raise ValueError("invalid upstream proxy configuration")
        try:
            parsed = urlsplit(upstream_url)
            port = parsed.port
        except (TypeError, ValueError):
            raise ValueError("invalid upstream proxy configuration") from None

        if (
            parsed.scheme.lower() not in {"http", "socks5"}
            or not parsed.hostname
            or port is None
            or not 1 <= port <= 65535
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid upstream proxy configuration")

        scheme = parsed.scheme.lower()
        authorization: bytes | None = None
        username: bytes | None = None
        password: bytes | None = None
        if parsed.username is not None:
            try:
                username = AuthenticatedProxyForwarder._decode_userinfo(
                    parsed.username
                )
                password = AuthenticatedProxyForwarder._decode_userinfo(
                    parsed.password or ""
                )
            except (TypeError, UnicodeError, ValueError):
                raise ValueError("invalid upstream proxy configuration") from None
            if scheme == "socks5":
                if (
                    not 1 <= len(username) <= 255
                    or not 1 <= len(password) <= 255
                ):
                    raise ValueError("invalid upstream proxy configuration")
            else:
                authorization = b"Basic " + base64.b64encode(
                    username + b":" + password
                )
        elif parsed.password is not None:
            raise ValueError("invalid upstream proxy configuration")

        return _UpstreamConfig(
            scheme=scheme,
            host=parsed.hostname,
            port=port,
            authorization=authorization,
            username=username,
            password=password,
        )

    @staticmethod
    def _decode_userinfo(value: str) -> bytes:
        if _INVALID_PERCENT_ESCAPE_RE.search(value):
            raise ValueError("invalid percent escape")
        return unquote_to_bytes(value)

    @property
    def browser_proxy_url(self) -> str:
        """Credential-free URL for the browser's proxy configuration."""
        if self._browser_proxy_url is None:
            raise RuntimeError("proxy forwarder has not been started")
        return self._browser_proxy_url

    async def __aenter__(self) -> AuthenticatedProxyForwarder:
        return await self.start()

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.close()

    async def start(self) -> AuthenticatedProxyForwarder:
        if self._closed or self._closing:
            raise RuntimeError("proxy forwarder is closed")
        if self._server is not None:
            return self

        self._server = await asyncio.start_server(
            self._accept_client,
            self._listen_host,
            self._listen_port,
            limit=self._max_header_bytes + 1,
        )
        sockets = self._server.sockets or ()
        if not sockets:
            self._server.close()
            await self._wait_server_closed(
                self._server,
                timeout=self._shutdown_timeout,
            )
            self._server = None
            raise RuntimeError("proxy forwarder failed to start")

        address = sockets[0].getsockname()
        host = str(address[0])
        port = int(address[1])
        display_host = f"[{host}]" if ":" in host else host
        self._browser_proxy_url = f"http://{display_host}:{port}"
        return self

    async def close(self) -> None:
        """Stop accepting traffic and close every active tunnel."""
        if self._closed:
            return
        close_task = self._close_task
        if close_task is None:
            close_task = asyncio.create_task(self._close_impl())
            self._close_task = close_task
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            # A cancelled owner must not strand listener or client transports.
            await asyncio.shield(close_task)
            raise

    async def _close_impl(self) -> None:
        self._closing = True
        server = self._server
        self._server = None
        if server is not None:
            server.close()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._shutdown_timeout
        try:
            await self._drain_registered_clients(deadline)
            if server is not None:
                await self._wait_server_closed(
                    server,
                    timeout=max(0.0, deadline - loop.time()),
                )
            # A connection accepted by the kernel just before server.close()
            # can run its callback while wait_closed() yields.  Closing state
            # rejects it synchronously; this second drain covers any callback
            # that was already registered before closing state became visible.
            await self._drain_registered_clients(deadline)
        finally:
            for writer in tuple(self._writers):
                self._abort_writer(writer)
            self._writers.clear()
            for task in tuple(self._tasks):
                if task.done():
                    self._tasks.discard(task)
                else:
                    task.cancel()
            self._browser_proxy_url = None
            self._closed = True

    async def _drain_registered_clients(self, deadline: float) -> None:
        """Cancel registered handlers and close writers within one deadline."""
        loop = asyncio.get_running_loop()
        while self._tasks or self._writers:
            writers = tuple(self._writers)
            for writer in writers:
                writer.close()

            current = asyncio.current_task()
            tasks = tuple(task for task in self._tasks if task is not current)
            for task in tasks:
                task.cancel()

            remaining = max(0.0, deadline - loop.time())
            if tasks and remaining > 0:
                done, pending = await asyncio.wait(tasks, timeout=remaining)
                self._tasks.difference_update(done)
                for task in pending:
                    task.cancel()

            remaining = max(0.0, deadline - loop.time())
            if writers and remaining > 0:
                await asyncio.gather(
                    *(
                        self._wait_writer_closed(
                            writer,
                            timeout=min(_WRITER_CLOSE_TIMEOUT, remaining),
                        )
                        for writer in writers
                    ),
                    return_exceptions=True,
                )
                self._writers.difference_update(writers)

            if loop.time() >= deadline:
                return
            # Run task completion callbacks before deciding whether a late
            # registration requires another bounded shutdown pass.
            await asyncio.sleep(0)

    async def aclose(self) -> None:
        """Alias for callers that use the common async-close naming."""
        await self.close()

    def _accept_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._closing or self._closed:
            self._abort_writer(writer)
            return
        # The callback is synchronous, so registering the transport before
        # creating its task is atomic with respect to close().  Even if close
        # cancels the task before its coroutine first runs, it still owns and
        # closes the accepted transport.
        self._writers.add(writer)
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(
            lambda completed, client_writer=writer: self._client_task_done(
                completed,
                client_writer,
            )
        )

    def _client_task_done(
        self,
        task: asyncio.Task[None],
        writer: asyncio.StreamWriter,
    ) -> None:
        self._tasks.discard(task)
        if writer in self._writers:
            # This is the pre-first-step cancellation path.  A normally-run
            # handler removes its writer in its own finally block.
            self._writers.discard(writer)
            self._abort_writer(writer)
        if not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._writers.add(writer)
        try:
            raw_head = await self._read_head(reader)
            method, target, version, headers = self._parse_request_head(raw_head)
            if method == b"CONNECT":
                await self._handle_connect(reader, writer, target, version, headers)
            else:
                await self._handle_http(
                    reader,
                    writer,
                    method,
                    target,
                    version,
                    headers,
                )
        except _ReadTimeout:
            await self._write_error(writer, b"408 Request Timeout")
        except _HeaderTooLarge:
            await self._write_error(writer, b"431 Request Header Fields Too Large")
        except _UpstreamProtocolError:
            await self._write_error(writer, b"502 Bad Gateway")
        except _ProtocolError:
            await self._write_error(writer, b"400 Bad Request")
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            await self._write_error(writer, b"502 Bad Gateway")
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._write_error(writer, b"502 Bad Gateway")
        finally:
            await self._close_writer(writer)

    async def _handle_connect(
        self,
        downstream_reader: asyncio.StreamReader,
        downstream_writer: asyncio.StreamWriter,
        target: bytes,
        version: bytes,
        headers: list[tuple[bytes, bytes]],
    ) -> None:
        destination_host, destination_port = self._parse_connect_target(target)
        if self._upstream.scheme == "socks5":
            upstream_reader, upstream_writer = await self._open_socks_connection(
                destination_host,
                destination_port,
            )
            self._writers.add(upstream_writer)
            try:
                downstream_writer.write(
                    b"HTTP/1.1 200 Connection Established\r\n\r\n"
                )
                await self._finish_established_tunnel(
                    downstream_reader,
                    downstream_writer,
                    upstream_reader,
                    upstream_writer,
                )
            finally:
                await self._close_writer(upstream_writer)
            return

        upstream_reader, upstream_writer = await self._open_upstream()
        self._writers.add(upstream_writer)
        try:
            request = self._build_forward_head(
                b"CONNECT",
                target,
                version,
                headers,
                default_host=target,
                force_close=False,
            )
            upstream_writer.write(request)
            await upstream_writer.drain()

            response_head = await self._read_head(upstream_reader)
            status = self._parse_response_status(response_head)
            downstream_writer.write(response_head)
            if not 200 <= status < 300:
                await downstream_writer.drain()
                return

            await self._finish_established_tunnel(
                downstream_reader,
                downstream_writer,
                upstream_reader,
                upstream_writer,
            )
        finally:
            await self._close_writer(upstream_writer)

    async def _handle_http(
        self,
        downstream_reader: asyncio.StreamReader,
        downstream_writer: asyncio.StreamWriter,
        method: bytes,
        target: bytes,
        version: bytes,
        headers: list[tuple[bytes, bytes]],
    ) -> None:
        absolute_target = self._parse_absolute_target(target)
        content_length, is_chunked = self._request_body_framing(headers)
        if self._upstream.scheme == "socks5":
            upstream_reader, upstream_writer = await self._open_socks_connection(
                absolute_target.host,
                absolute_target.port,
            )
            forwarded_target = absolute_target.origin_form
        else:
            upstream_reader, upstream_writer = await self._open_upstream()
            forwarded_target = target
        self._writers.add(upstream_writer)
        try:
            request = self._build_forward_head(
                method,
                forwarded_target,
                version,
                headers,
                default_host=absolute_target.authority,
                force_close=True,
            )
            upstream_writer.write(request)
            await upstream_writer.drain()

            if is_chunked:
                await self._forward_chunked_body(downstream_reader, upstream_writer)
            elif content_length:
                await self._copy_exactly(
                    downstream_reader,
                    upstream_writer,
                    content_length,
                )

            await self._relay_one_way(upstream_reader, downstream_writer)
        finally:
            await self._close_writer(upstream_writer)

    async def _open_upstream(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(self._upstream.host, self._upstream.port),
                timeout=self._connect_timeout,
            )
        except asyncio.TimeoutError:
            raise _ReadTimeout("network read timed out") from None
        except (ConnectionError, OSError):
            raise ConnectionError("upstream proxy connection failed") from None

    async def _open_socks_connection(
        self,
        destination_host: str,
        destination_port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            reader, writer = await self._open_upstream()
        except _ReadTimeout:
            raise _UpstreamProtocolError("upstream SOCKS connection failed") from None

        self._writers.add(writer)
        try:
            await asyncio.wait_for(
                self._negotiate_socks5(
                    reader,
                    writer,
                    destination_host,
                    destination_port,
                ),
                timeout=self._connect_timeout,
            )
        except asyncio.CancelledError:
            await self._close_writer(writer)
            raise
        except asyncio.TimeoutError:
            await self._close_writer(writer)
            raise _UpstreamProtocolError("upstream SOCKS handshake failed") from None
        except _UpstreamProtocolError:
            await self._close_writer(writer)
            raise
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
            await self._close_writer(writer)
            raise _UpstreamProtocolError("upstream SOCKS handshake failed") from None
        return reader, writer

    async def _negotiate_socks5(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        destination_host: str,
        destination_port: int,
    ) -> None:
        username = self._upstream.username
        password = self._upstream.password
        method = 0x02 if username is not None else 0x00

        writer.write(bytes((0x05, 0x01, method)))
        await writer.drain()
        greeting = await reader.readexactly(2)
        if greeting != bytes((0x05, method)):
            raise _UpstreamProtocolError("upstream SOCKS negotiation failed")

        if method == 0x02:
            if (
                username is None
                or password is None
                or not 1 <= len(username) <= 255
                or not 1 <= len(password) <= 255
            ):
                raise _UpstreamProtocolError("upstream SOCKS authentication failed")
            writer.write(
                bytes((0x01, len(username)))
                + username
                + bytes((len(password),))
                + password
            )
            await writer.drain()
            authentication = await reader.readexactly(2)
            if authentication != b"\x01\x00":
                raise _UpstreamProtocolError("upstream SOCKS authentication failed")

        if not 1 <= destination_port <= 65535:
            raise _UpstreamProtocolError("invalid SOCKS destination")
        encoded_destination = self._encode_socks_destination(destination_host)
        writer.write(
            b"\x05\x01\x00"
            + encoded_destination
            + destination_port.to_bytes(2, "big")
        )
        await writer.drain()

        response = await reader.readexactly(4)
        if (
            response[0] != 0x05
            or response[1] != 0x00
            or response[2] != 0x00
        ):
            raise _UpstreamProtocolError("upstream SOCKS CONNECT failed")
        address_type = response[3]
        if address_type == 0x01:
            await reader.readexactly(4)
        elif address_type == 0x04:
            await reader.readexactly(16)
        elif address_type == 0x03:
            domain_length = (await reader.readexactly(1))[0]
            if domain_length == 0:
                raise _UpstreamProtocolError("invalid upstream SOCKS response")
            await reader.readexactly(domain_length)
        else:
            raise _UpstreamProtocolError("invalid upstream SOCKS response")
        await reader.readexactly(2)

    @staticmethod
    def _encode_socks_destination(host: str) -> bytes:
        if not host or "%" in host:
            raise _UpstreamProtocolError("invalid SOCKS destination")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            try:
                encoded_host = host.encode("idna")
            except UnicodeError:
                raise _UpstreamProtocolError("invalid SOCKS destination") from None
            if (
                not 1 <= len(encoded_host) <= 255
                or any(byte <= 0x20 or byte == 0x7F for byte in encoded_host)
                or any(byte in b"/\\[]:@" for byte in encoded_host)
            ):
                raise _UpstreamProtocolError("invalid SOCKS destination")
            return b"\x03" + bytes((len(encoded_host),)) + encoded_host
        if isinstance(address, ipaddress.IPv4Address):
            return b"\x01" + address.packed
        return b"\x04" + address.packed

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes:
        async def read() -> bytes:
            chunks: list[bytes] = []
            size = 0
            while True:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError) as exc:
                    raise _HeaderTooLarge("HTTP header too large") from exc
                if not line:
                    raise _ProtocolError("incomplete HTTP header")
                size += len(line)
                if size > self._max_header_bytes:
                    raise _HeaderTooLarge("HTTP header too large")
                chunks.append(line)
                if line in (b"\r\n", b"\n"):
                    return b"".join(chunks)

        try:
            return await asyncio.wait_for(read(), timeout=self._header_timeout)
        except asyncio.TimeoutError as exc:
            raise _ReadTimeout("network read timed out") from exc

    @staticmethod
    def _parse_request_head(
        raw_head: bytes,
    ) -> tuple[bytes, bytes, bytes, list[tuple[bytes, bytes]]]:
        lines = raw_head.replace(b"\r\n", b"\n").split(b"\n")
        parts = lines[0].split(b" ")
        if len(parts) != 3:
            raise _ProtocolError("invalid HTTP request")
        method, target, version = parts
        if (
            not _METHOD_RE.fullmatch(method)
            or not target
            or version not in (b"HTTP/1.0", b"HTTP/1.1")
            or any(byte < 0x21 or byte == 0x7F for byte in target)
        ):
            raise _ProtocolError("invalid HTTP request")

        headers: list[tuple[bytes, bytes]] = []
        for line in lines[1:]:
            if not line:
                continue
            if line[:1] in (b" ", b"\t") or b":" not in line:
                raise _ProtocolError("invalid HTTP header")
            name, value = line.split(b":", 1)
            if not _HEADER_NAME_RE.fullmatch(name):
                raise _ProtocolError("invalid HTTP header")
            value = value.strip(b" \t")
            if b"\r" in value or b"\n" in value:
                raise _ProtocolError("invalid HTTP header")
            headers.append((name, value))
        return method, target, version, headers

    @staticmethod
    def _parse_response_status(raw_head: bytes) -> int:
        first_line = raw_head.splitlines()[0] if raw_head else b""
        parts = first_line.split(b" ", 2)
        if len(parts) < 2 or parts[0] not in (b"HTTP/1.0", b"HTTP/1.1"):
            raise _ProtocolError("invalid HTTP response")
        try:
            status = int(parts[1])
        except ValueError as exc:
            raise _ProtocolError("invalid HTTP response") from exc
        if not 100 <= status <= 999:
            raise _ProtocolError("invalid HTTP response")
        return status

    @staticmethod
    def _parse_connect_target(target: bytes) -> tuple[str, int]:
        try:
            text = target.decode("ascii")
            parsed = urlsplit("//" + text)
            port = parsed.port
        except (UnicodeError, ValueError):
            raise _ProtocolError("invalid CONNECT target") from None
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or not parsed.hostname
            or port is None
            or not 1 <= port <= 65535
            or "%" in parsed.hostname
        ):
            raise _ProtocolError("invalid CONNECT target")
        return parsed.hostname, port

    @staticmethod
    def _parse_absolute_target(target: bytes) -> _AbsoluteTarget:
        try:
            parsed = urlsplit(target.decode("ascii"))
            port = parsed.port
        except (UnicodeError, ValueError):
            raise _ProtocolError("invalid proxy request target") from None
        host = parsed.hostname
        scheme = parsed.scheme.lower()
        if (
            scheme not in ("http", "https")
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or not host
            or "%" in host
        ):
            raise _ProtocolError("invalid proxy request target")
        default_port = 443 if scheme == "https" else 80
        destination_port = default_port if port is None else port
        if not 1 <= destination_port <= 65535:
            raise _ProtocolError("invalid proxy request target")
        display_host = f"[{host}]" if ":" in host else host
        authority = (
            display_host
            if destination_port == default_port
            else f"{display_host}:{destination_port}"
        )
        path = parsed.path or "/"
        origin_form = path + (f"?{parsed.query}" if parsed.query else "")
        try:
            return _AbsoluteTarget(
                host=host,
                port=destination_port,
                authority=authority.encode("ascii"),
                origin_form=origin_form.encode("ascii"),
            )
        except UnicodeError:
            raise _ProtocolError("invalid proxy request target") from None

    @staticmethod
    def _request_body_framing(
        headers: list[tuple[bytes, bytes]],
    ) -> tuple[int, bool]:
        content_lengths: list[bytes] = []
        transfer_encodings: list[bytes] = []
        for name, value in headers:
            lower_name = name.lower()
            if lower_name == b"content-length":
                content_lengths.append(value)
            elif lower_name == b"transfer-encoding":
                transfer_encodings.extend(
                    item.strip().lower() for item in value.split(b",")
                )

        if transfer_encodings:
            if transfer_encodings[-1] != b"chunked" or content_lengths:
                raise _ProtocolError("unsupported HTTP body framing")
            return 0, True
        if not content_lengths:
            return 0, False
        if any(value != content_lengths[0] for value in content_lengths):
            raise _ProtocolError("conflicting content lengths")
        try:
            length = int(content_lengths[0])
        except ValueError as exc:
            raise _ProtocolError("invalid content length") from exc
        if length < 0:
            raise _ProtocolError("invalid content length")
        return length, False

    def _build_forward_head(
        self,
        method: bytes,
        target: bytes,
        version: bytes,
        headers: list[tuple[bytes, bytes]],
        *,
        default_host: bytes,
        force_close: bool,
    ) -> bytes:
        output = [method + b" " + target + b" " + version + b"\r\n"]
        has_host = False
        for name, value in headers:
            lower_name = name.lower()
            if lower_name == b"proxy-authorization":
                continue
            if lower_name == b"proxy-connection":
                continue
            if force_close and lower_name == b"connection":
                continue
            if lower_name == b"host":
                has_host = True
            output.append(name + b": " + value + b"\r\n")
        if not has_host:
            output.append(b"Host: " + default_host + b"\r\n")
        if self._upstream.authorization is not None:
            output.append(
                b"Proxy-Authorization: " + self._upstream.authorization + b"\r\n"
            )
        if force_close:
            output.append(b"Connection: close\r\n")
        output.append(b"\r\n")
        head = b"".join(output)
        if len(head) > self._max_header_bytes:
            raise _HeaderTooLarge("HTTP header too large")
        return head

    async def _copy_exactly(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        remaining: int,
    ) -> None:
        while remaining:
            size = min(64 * 1024, remaining)
            try:
                chunk = await asyncio.wait_for(
                    reader.readexactly(size),
                    timeout=self._relay_idle_timeout,
                )
            except asyncio.TimeoutError as exc:
                raise _ReadTimeout("network read timed out") from exc
            writer.write(chunk)
            await writer.drain()
            remaining -= len(chunk)

    async def _forward_chunked_body(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        while True:
            line = await self._read_bounded_line(reader)
            size_token = line.rstrip(b"\r\n").split(b";", 1)[0].strip()
            try:
                size = int(size_token, 16)
            except ValueError as exc:
                raise _ProtocolError("invalid chunked body") from exc
            writer.write(line)
            if size:
                await writer.drain()
                await self._copy_exactly(reader, writer, size + 2)
                continue

            while True:
                trailer = await self._read_bounded_line(reader)
                writer.write(trailer)
                if trailer in (b"\r\n", b"\n"):
                    await writer.drain()
                    return

    async def _read_bounded_line(self, reader: asyncio.StreamReader) -> bytes:
        try:
            line = await asyncio.wait_for(
                reader.readline(),
                timeout=self._relay_idle_timeout,
            )
        except (ValueError, asyncio.LimitOverrunError) as exc:
            raise _HeaderTooLarge("HTTP line too large") from exc
        except asyncio.TimeoutError as exc:
            raise _ReadTimeout("network read timed out") from exc
        if not line or len(line) > self._max_header_bytes:
            raise _ProtocolError("invalid HTTP line")
        return line

    async def _relay_tunnel(
        self,
        downstream_reader: asyncio.StreamReader,
        downstream_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        downstream_to_upstream = asyncio.create_task(
            self._relay_one_way(downstream_reader, upstream_writer, half_close=True)
        )
        upstream_to_downstream = asyncio.create_task(
            self._relay_one_way(upstream_reader, downstream_writer, half_close=True)
        )
        pumps = (downstream_to_upstream, upstream_to_downstream)
        try:
            await asyncio.gather(*pumps)
        finally:
            for pump in pumps:
                if not pump.done():
                    pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)

    async def _finish_established_tunnel(
        self,
        downstream_reader: asyncio.StreamReader,
        downstream_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        """Drain a successful CONNECT response and close silently thereafter.

        Once the 2xx response is queued, downstream bytes are an opaque tunnel
        (normally TLS).  An HTTP error response can no longer be serialized on
        that stream, including when either relay direction times out or closes.
        """
        try:
            await downstream_writer.drain()
            await self._relay_tunnel(
                downstream_reader,
                downstream_writer,
                upstream_reader,
                upstream_writer,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # The caller's finally blocks close both sides.  Do not let a
            # post-CONNECT transport race escape to the HTTP error mapper.
            return

    async def _relay_one_way(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        half_close: bool = False,
    ) -> None:
        while True:
            try:
                data = await asyncio.wait_for(
                    reader.read(64 * 1024),
                    timeout=self._relay_idle_timeout,
                )
            except asyncio.TimeoutError as exc:
                raise _ReadTimeout("network read timed out") from exc
            if not data:
                if half_close and writer.can_write_eof():
                    with contextlib.suppress(ConnectionError, OSError):
                        writer.write_eof()
                        await writer.drain()
                return
            writer.write(data)
            await writer.drain()

    @staticmethod
    async def _write_error(writer: asyncio.StreamWriter, status: bytes) -> None:
        if writer.is_closing():
            return
        try:
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            )
            await writer.drain()
        except (ConnectionError, OSError, RuntimeError):
            pass

    async def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        self._writers.discard(writer)
        writer.close()
        await self._wait_writer_closed(writer)

    @staticmethod
    async def _wait_writer_closed(
        writer: asyncio.StreamWriter,
        *,
        timeout: float = _WRITER_CLOSE_TIMEOUT,
    ) -> None:
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=timeout)
        except (ConnectionError, OSError):
            pass
        except (asyncio.CancelledError, asyncio.TimeoutError):
            AuthenticatedProxyForwarder._abort_writer(writer)

    @staticmethod
    def _abort_writer(writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            writer.close()
        with contextlib.suppress(Exception):
            writer.transport.abort()

    @staticmethod
    async def _wait_server_closed(
        server: asyncio.AbstractServer,
        *,
        timeout: float,
    ) -> None:
        if timeout <= 0:
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(server.wait_closed(), timeout=timeout)
