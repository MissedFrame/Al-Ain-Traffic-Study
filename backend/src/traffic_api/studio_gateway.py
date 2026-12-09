"""Owner-only access to the local Review Studio runtime."""

import asyncio
from contextlib import suppress
from http.client import HTTPConnection, HTTPException
import re
import socket

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, StreamingResponse


PRIVATE_PORT = 18086
STUDIO_STUDIES = "/api/studio/studies"
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_EVIDENCE = r"[0-9a-f]{64}\.jpg"
_FILE_RUN = rf"/api/prototype/runs/{_UUID}"
_RECORDING_REPORT = rf"{_FILE_RUN}/recording-report"
_TRACKING_WINDOW = rf"{_FILE_RUN}/tracking-window"
_LIVE_RUN = rf"/api/prototype/live-runs/{_UUID}"
_LIVE_SEGMENT = rf"/api/prototype/live-segments/{_UUID}"
_REVIEWS = rf"/api/prototype/tracks/{_UUID}/reviews"
_STUDY = rf"{STUDIO_STUDIES}/{_UUID}"

_ROUTES = {
    "GET": re.compile("|".join((
        r"/api/prototype/(?:catalog|runs|live-segments)",
        rf"{_FILE_RUN}(?:/(?:recording|processing-frame|tracking-history|review-summary|tracks))?",
        rf"{_RECORDING_REPORT}(?:/measurements|/jobs/{_UUID}(?:/files/[A-Za-z0-9][A-Za-z0-9_.-]{{0,127}})?)?",
        rf"{_RECORDING_REPORT}/shadow(?:/tracks\.csv)?",
        _TRACKING_WINDOW,
        rf"{_FILE_RUN}/tracking-target/{_UUID}",
        _LIVE_RUN,
        rf"{_LIVE_SEGMENT}(?:/(?:tracks|review-summary))?",
        rf"(?:{_FILE_RUN}|{_LIVE_SEGMENT})/tracks/{_UUID}/evidence/{_EVIDENCE}",
        _REVIEWS,
        STUDIO_STUDIES,
        rf"{_STUDY}(?:/package-jobs/{_UUID}|/files/{_UUID}/[A-Za-z0-9][A-Za-z0-9_.-]{{0,127}})?",
    ))),
    "HEAD": re.compile(rf"{_FILE_RUN}/recording"),
    "POST": re.compile("|".join((
        r"/api/prototype/(?:inputs|runs|live-runs)",
        rf"{_FILE_RUN}/stop",
        rf"{_RECORDING_REPORT}/jobs",
        rf"{_RECORDING_REPORT}/shadow",
        rf"{_LIVE_RUN}/(?:frames|geometry|lease|stop)",
        _REVIEWS,
        STUDIO_STUDIES,
        rf"{_STUDY}/(?:evaluate|package-jobs)",
    ))),
    "PUT": re.compile(_STUDY),
}
_QUERY_PATHS = re.compile("|".join((
    r"/api/prototype/(?:runs|live-segments)",
    rf"(?:{_FILE_RUN}|{_LIVE_SEGMENT})/tracks",
    _RECORDING_REPORT,
    _TRACKING_WINDOW,
    _REVIEWS,
)))
_REQUEST_HEADERS = (
    "accept", "content-type", "range", "if-range", "if-none-match", "if-modified-since",
)
_RESPONSE_HEADERS = {
    "accept-ranges", "content-disposition", "content-length",
    "content-range", "content-type", "etag", "last-modified",
}
_NO_STORE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def _error(status, code):
    return JSONResponse({"detail": {"code": code}}, status_code=status, headers=_NO_STORE)


def _body_limit(path):
    if path.startswith(STUDIO_STUDIES):
        return 4 * 1024 * 1024
    if path.endswith("/frames"):
        return 2 * 1024 * 1024
    return 16 * 1024


async def _stream_response(stream, transport, receive, send):
    delivery = asyncio.create_task(stream.stream_response(send))
    disconnected = asyncio.create_task(stream.listen_for_disconnect(receive))
    try:
        done, _ = await asyncio.wait((delivery, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if disconnected in done:
            await disconnected
        else:
            await delivery
    finally:
        if not delivery.done():
            # The response file can keep the socket alive after HTTPConnection
            # drops it. Interrupt its pending threadpool read before closing it.
            with suppress(OSError):
                transport.shutdown(socket.SHUT_RDWR)
        delivery.cancel()
        disconnected.cancel()
        await asyncio.gather(delivery, disconnected, return_exceptions=True)


class StudioGateway:
    """Use a fixed HTTP target after the owner transport has been validated."""

    def __init__(self, private_port=PRIVATE_PORT):
        self.private_port = private_port
        self._recording_upload = asyncio.Lock()

    @staticmethod
    def handles(path):
        return path.startswith(("/api/prototype/", "/api/studio/"))

    async def __call__(self, scope, receive, send):
        response = await self.prepare(scope, receive)
        if response is None:
            return  # The client disconnected before a request was sent upstream.
        if isinstance(response, JSONResponse):
            await response(scope, receive, send)
            return

        connection, transport, upstream = response
        try:
            headers = {}
            for name, value in upstream.getheaders():
                key = name.lower()
                if key in _RESPONSE_HEADERS:
                    if key in headers:
                        await _error(502, "invalid_studio_response")(scope, receive, send)
                        return
                    headers[key] = value
            encodings = upstream.headers.get_all("Content-Encoding", [])
            if encodings and [item.strip().lower() for item in encodings] != ["identity"]:
                await _error(502, "invalid_studio_response")(scope, receive, send)
                return
            headers.update(_NO_STORE)

            async def chunks():
                while chunk := await run_in_threadpool(upstream.read, 64 * 1024):
                    yield chunk

            stream = StreamingResponse(chunks(), status_code=upstream.status, headers=headers)
            await _stream_response(stream, transport, receive, send)
        finally:
            # BufferedReader.close can wait for a cancelled worker to leave read().
            await run_in_threadpool(upstream.close)
            connection.close()

    async def prepare(self, scope, receive):
        request = Request(scope, receive)
        method, path = request.method, scope["path"]
        route = _ROUTES.get(method)
        raw_path = scope.get("raw_path", b"").partition(b"?")[0]
        if not route or not route.fullmatch(path) or (raw_path and raw_path != path.encode("ascii")):
            return _error(404, "studio_route_not_found")
        hosts, origins = request.headers.getlist("host"), request.headers.getlist("origin")
        sites = request.headers.getlist("sec-fetch-site")
        if (
            len(hosts) != 1 or (origins and origins != ["http://" + hosts[0]])
            or (sites and sites not in (["same-origin"], ["none"]))
        ):
            return _error(403, "studio_origin_mismatch")
        encodings = request.headers.getlist("content-encoding")
        if encodings and [item.strip().lower() for item in encodings] != ["identity"]:
            return _error(415, "invalid_studio_request")

        query = scope["query_string"]
        if query:
            if (
                not _QUERY_PATHS.fullmatch(path)
                or (method != "GET" and not (method == "POST" and re.fullmatch(_REVIEWS, path)))
                or len(query) > 4096 or not re.fullmatch(rb"[\x21-\x7e]+", query)
            ):
                return _error(400, "invalid_studio_request")
        target = (
            "/api/studies" + path[len(STUDIO_STUDIES):]
            if path.startswith(STUDIO_STUDIES) else path
        )
        if query:
            target += "?" + query.decode("ascii")

        headers = {
            "Origin": f"http://127.0.0.1:{self.private_port}",
            "Connection": "close",
        }
        for name in _REQUEST_HEADERS:
            values = request.headers.getlist(name)
            if values:
                if len(values) != 1 or (name in {"range", "if-range"} and len(values[0]) > 128):
                    return _error(400, "invalid_studio_request")
                headers[name] = values[0]
        if method == "POST" and path == "/api/prototype/inputs":
            return await self.upload_recording(request, target, headers)
        body = None
        if method in {"POST", "PUT"}:
            if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                return _error(422, "invalid_studio_request")
            body = bytearray()
            body_limit = _body_limit(path)
            try:
                async with asyncio.timeout(15):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > body_limit:
                            return _error(413, "studio_request_too_large")
                        body.extend(chunk)
            except TimeoutError:
                return _error(408, "studio_request_timeout")
            except ClientDisconnect:
                return None
        elif request.headers.getlist("content-length") not in ([], ["0"]) or "transfer-encoding" in request.headers:
            return _error(400, "invalid_studio_request")

        connection = HTTPConnection("127.0.0.1", self.private_port, timeout=3)

        def open_response():
            connection.connect()
            transport = connection.sock
            transport.settimeout(95)  # The Studio's report API allows up to 90 seconds.
            connection.request(method, target, body=body, headers=headers)
            return transport, connection.getresponse()

        try:
            transport, upstream = await run_in_threadpool(open_response)
        except (OSError, HTTPException, ValueError):
            connection.close()
            return _error(503, "studio_runtime_unavailable")
        except BaseException:
            connection.close()
            raise
        if 300 <= upstream.status < 400 and upstream.status != 304:
            upstream.close()
            connection.close()
            return _error(502, "unexpected_studio_redirect")
        return connection, transport, upstream

    async def upload_recording(self, request, target, headers):
        from traffic_api.recording_import import (
            MAX_ENCODED_RECORDING_NAME, MAX_RECORDING_BYTES, RECORDING_UPLOAD_TIMEOUT_SECONDS,
        )

        lengths, names = request.headers.getlist("content-length"), request.headers.getlist("x-recording-name")
        if headers.get("content-type") != "video/mp4":
            return _error(415, "recording_type_required")
        if (len(lengths) != 1 or not re.fullmatch(r"[1-9][0-9]{0,9}", lengths[0])
                or "transfer-encoding" in request.headers or len(names) != 1
                or len(names[0]) > MAX_ENCODED_RECORDING_NAME or not re.fullmatch(r"[!-~]+", names[0])):
            return _error(400, "invalid_recording_upload")
        size = int(lengths[0])
        if size > MAX_RECORDING_BYTES:
            return _error(413, "recording_too_large")
        if self._recording_upload.locked():
            return _error(409, "recording_upload_busy")
        headers.update({"Content-Length": lengths[0], "X-Recording-Name": names[0]})
        connection = HTTPConnection("127.0.0.1", self.private_port, timeout=3)

        def open_upload():
            connection.connect()
            transport = connection.sock
            transport.settimeout(95)
            connection.putrequest("POST", target)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders()
            return transport

        async with self._recording_upload:
            try:
                # Give Studio time to flush, validate and publish after the last byte.
                async with asyncio.timeout(RECORDING_UPLOAD_TIMEOUT_SECONDS + 60):
                    transport = await run_in_threadpool(open_upload)
                    received = 0
                    tail = b""
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > size:
                            connection.close()
                            return _error(400, "invalid_recording_upload")
                        if chunk:
                            # A disconnect before the final ASGI message must
                            # leave the upstream Content-Length incomplete.
                            ready = tail + chunk[:-1]
                            tail = chunk[-1:]
                            if ready:
                                await run_in_threadpool(connection.send, ready)
                    if received != size:
                        connection.close()
                        return _error(400, "invalid_recording_upload")
                    await run_in_threadpool(connection.send, tail)
                    upstream = await run_in_threadpool(connection.getresponse)
            except TimeoutError:
                connection.close()
                return _error(408, "studio_request_timeout")
            except ClientDisconnect:
                connection.close()
                return None
            except (OSError, HTTPException, ValueError):
                connection.close()
                return _error(503, "studio_runtime_unavailable")
            except BaseException:
                connection.close()
                raise
        if 300 <= upstream.status < 400:
            upstream.close()
            connection.close()
            return _error(502, "unexpected_studio_redirect")
        return connection, transport, upstream
