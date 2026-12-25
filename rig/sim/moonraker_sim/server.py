"""HTTP and websocket on one port, written on asyncio streams.

``websockets`` serves websockets but refuses a POST, so its sans-I/O protocol is used for the
upgrade and the frames only, and HTTP is read here.
"""
from __future__ import annotations

import asyncio
import json
import traceback
from dataclasses import dataclass, field
from email.utils import formatdate
from http import HTTPStatus
from urllib.parse import parse_qsl, unquote, urlsplit

from websockets.exceptions import ConnectionClosed
from websockets.frames import Opcode
from websockets.server import ServerProtocol

MAX_HEAD = 64 * 1024
MAX_MESSAGE = 4 * 1024 * 1024


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class Raw:
    """An answer that is not Moonraker's {"result": ...}: a file, a page, an unwrapped object."""
    body: object
    content_type: str = "application/json"
    status: int = 200


class Drop(Exception):
    """Close the connection without an answer."""


@dataclass
class Request:
    method: str
    path: str
    query: list
    body: bytes = b""
    content_type: str = ""
    source: str = "http"
    json_body: object = None
    args: dict = field(default_factory=dict)

    def read_args(self):
        """Query and body arguments together, as Moonraker reads them."""
        self.args = dict(self.query)
        if self.body and "multipart/" not in self.content_type:
            if "x-www-form-urlencoded" in self.content_type and self.body[:1] not in b"{[":
                self.args.update(parse_qsl(self.body.decode("utf-8", "replace"), keep_blank_values=True))
            else:
                try:
                    self.json_body = json.loads(self.body)
                except ValueError:
                    raise ApiError(400, "Error Parsing Request Body") from None
        if isinstance(self.json_body, dict):
            self.args.update(self.json_body)


class WebsocketConnection:
    def __init__(self, writer, protocol):
        self.writer, self.protocol = writer, protocol
        self.subscriptions, self.sent = {}, {}

    def send(self, message):
        try:
            self.protocol.send_text(json.dumps(message).encode())
        except ConnectionClosed:
            return
        self.flush()

    def flush(self):
        for data in self.protocol.data_to_send():
            if data and not self.writer.is_closing():
                self.writer.write(data)

    def close(self):
        self.writer.close()


class Server:
    """``api.handle(request)`` answers HTTP; ``api.call(connection, message)`` answers JSON-RPC."""

    def __init__(self, api):
        self.api = api
        self.server = None

    async def start(self, host, port):
        self.server = await asyncio.start_server(self._client, host, port, limit=MAX_HEAD)
        return self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer):
        try:
            while await self._request(reader, writer):
                pass
        except (Drop, ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    async def _request(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        first, *lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, _version = first.split(" ")
        except ValueError:
            return False
        headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines if line)}
        if headers.get("upgrade", "").lower() == "websocket":
            await self._websocket(head, reader, writer)
            return False
        if "transfer-encoding" in headers:
            await self._answer(writer, 411, {"error": {"code": 411, "message": "Length Required"}}, True)
            return False
        if headers.get("expect", "").lower() == "100-continue":
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        body = await reader.readexactly(int(headers.get("content-length") or 0))
        parts = urlsplit(target)
        request = Request(method, unquote(parts.path), parse_qsl(parts.query, keep_blank_values=True), body,
                          headers.get("content-type", ""))
        status, answer = await self.respond(request)
        close = headers.get("connection", "").lower() == "close"
        await self._answer(writer, status, answer, close)
        return not close

    async def respond(self, request):
        """(status, body) for one request; every failure becomes Moonraker's error object."""
        try:
            request.read_args()
            result = await self.api.handle(request)
        except ApiError as exc:
            return exc.code, {"error": {"code": exc.code, "message": exc.message, "traceback": ""}}
        except Drop:
            raise
        except Exception as exc:
            traceback.print_exc()
            return 500, {"error": {"code": 500, "message": f"simulator fault: {exc!r}", "traceback": ""}}
        return (result.status, result) if isinstance(result, Raw) else (200, {"result": result})

    async def _answer(self, writer, status, answer, close):
        content_type = "application/json"
        if isinstance(answer, Raw):
            content_type, answer = answer.content_type, answer.body
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        reason = HTTPStatus(status).phrase
        writer.write((f"HTTP/1.1 {status} {reason}\r\nDate: {formatdate(usegmt=True)}\r\n"
                      f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
                      f"Connection: {'close' if close else 'keep-alive'}\r\n\r\n").encode() + body)
        await writer.drain()

    # ---------------------------------------------------------------- websocket
    async def _websocket(self, head, reader, writer):
        protocol = ServerProtocol(max_size=MAX_MESSAGE)
        connection = WebsocketConnection(writer, protocol)
        protocol.receive_data(head)
        for request in protocol.events_received():
            protocol.send_response(protocol.accept(request))
        connection.flush()
        if protocol.handshake_exc is not None:
            return
        self.api.opened(connection)
        tasks, text = set(), b""
        try:
            while data := await reader.read(65536):
                protocol.receive_data(data)
                for frame in protocol.events_received():
                    if frame.opcode in (Opcode.TEXT, Opcode.BINARY, Opcode.CONT):
                        text += bytes(frame.data)
                        if frame.fin:
                            # Its own task: a held call must not keep the next message waiting.
                            task = asyncio.create_task(self._message(connection, text))
                            tasks.add(task)
                            task.add_done_callback(tasks.discard)
                            text = b""
                connection.flush()
                if protocol.close_expected():
                    break
        finally:
            self.api.closed(connection)

    async def _message(self, connection, text):
        try:
            message = json.loads(text)
            method = message["method"]
        except (ValueError, KeyError, TypeError):
            connection.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        answer = {"jsonrpc": "2.0", "id": message.get("id")}
        try:
            answer["result"] = await self.api.call(connection, method, message.get("params") or {})
        except ApiError as exc:
            answer["error"] = {"code": exc.code, "message": exc.message}
        except Drop:
            connection.close()
            return
        except Exception as exc:
            traceback.print_exc()
            answer["error"] = {"code": 500, "message": f"simulator fault: {exc!r}"}
        if "id" in message:
            connection.send(answer)
