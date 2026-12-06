"""Exercise the owner-only Studio gateway against an isolated HTTP service."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import asyncio
from http.client import HTTPResponse
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from traffic_api import studio_gateway
from traffic_api.remote_dashboard_server import DashboardIngress
from traffic_api.studio_gateway import STUDIO_STUDIES, StudioGateway


STUDY_ID = '01234567-89ab-4def-8abc-0123456789ab'
RECORDING_PATH = f'/api/prototype/runs/{STUDY_ID}/recording'
FILE_PATH = f'{STUDIO_STUDIES}/{STUDY_ID}/files/{STUDY_ID}/manifest.json'
OWNER_ORIGIN = 'http://127.0.0.1:8000'
MEDIA = b'verified video bytes'
ETAG = '"fixture-video"'


class PrivateStudioFixture(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.respond()

    def do_HEAD(self):
        self.respond()

    def do_POST(self):
        self.respond()

    def do_PUT(self):
        self.respond()

    def respond(self):
        size = int(self.headers.get('Content-Length', '0'))
        body = self.rfile.read(size)
        self.server.calls.append((self.command, self.path, dict(self.headers), body))
        if self.path == RECORDING_PATH:
            self.recording()
        elif self.path == '/api/prototype/catalog' and self.server.redirect:
            self.reply(307, b'', Location='/api/studies')
        else:
            status = 422 if self.path.endswith('/evaluate') else 200
            headers = {'Content-Type': 'application/json', 'Set-Cookie': 'private=1',
                       'Access-Control-Allow-Origin': '*', 'Cache-Control': 'public, max-age=999'}
            if self.server.content_encoding:
                headers['Content-Encoding'] = self.server.content_encoding
            self.reply(status, json.dumps({'service': 'private', 'target': self.path}).encode(), **headers)

    def recording(self):
        headers = {'Accept-Ranges': 'bytes', 'ETag': ETAG, 'Content-Type': 'video/mp4',
                   'Content-Disposition': 'inline; filename="recording.mp4"'}
        range_header = self.headers.get('Range')
        if self.headers.get('If-Range', ETAG) != ETAG or not range_header:
            return self.reply(200, MEDIA, **headers)
        if range_header == 'bytes=0-3':
            return self.reply(206, MEDIA[:4], **headers,
                              **{'Content-Range': f'bytes 0-3/{len(MEDIA)}'})
        return self.reply(416, b'', **headers, **{'Content-Range': f'bytes */{len(MEDIA)}'})

    def reply(self, status, body, **headers):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)


class StudioGatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = ThreadingHTTPServer(('127.0.0.1', 0), PrivateStudioFixture)
        cls.addClassCleanup(cls.private.server_close)
        worker = Thread(target=cls.private.serve_forever, kwargs={'poll_interval': .03}, daemon=True)
        worker.start()

        def stop_private():
            cls.private.shutdown()
            worker.join(timeout=5)

        cls.addClassCleanup(stop_private)

    def setUp(self):
        self.private.calls = []
        self.private.redirect = False
        self.private.content_encoding = None
        self.original_calls = []
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dist = Path(temporary.name)
        (self.dist / 'assets').mkdir()
        (self.dist / 'index.html').write_text('<html><head></head><body>Al Ain</body></html>', encoding='utf-8')
        (self.dist / 'assets/app.js').write_text('/* fixture */', encoding='utf-8')
        self.ingress = self.new_ingress(self.private.server_port)
        self.owner = self.client(self.ingress, port=8000)
        self.guest = self.client(self.ingress, port=5180)

    def new_ingress(self, private_port):
        async def original(scope, receive, send):
            self.original_calls.append((scope['method'], scope['path']))
            await JSONResponse({'service': 'original'})(scope, receive, send)

        return DashboardIngress(original, self.dist, owner_port=8000, guest_port=5180,
                                studio_gateway=StudioGateway(private_port=private_port))

    def client(self, ingress, *, port):
        client = TestClient(ingress, base_url=f'http://127.0.0.1:{port}', client=('127.0.0.1', 40200))
        self.addCleanup(client.close)
        return client

    def test_owner_frontend_and_routes_are_separate_from_guest_and_legacy_studies(self):
        page = self.owner.get('/')
        self.assertEqual(page.status_code, 200)
        self.assertIn('no-store', page.headers['cache-control'])
        self.assertEqual(page.headers['content-security-policy'], "frame-ancestors 'none'")
        marker = '<meta name="al-ain-studio-gateway" content="1">'
        self.assertIn(marker, page.text)
        for old_page in ('/prototype', '/prototype/'):
            response = self.owner.get(old_page, follow_redirects=False)
            self.assertEqual(response.status_code, 308)
            self.assertEqual(response.headers['location'], '/')
            self.assertEqual(self.owner.get(old_page).text, page.text)
        self.assertEqual(self.owner.get('/api/studies').json(), {'service': 'original'})
        self.assertEqual(self.owner.get(STUDIO_STUDIES).json(), {'service': 'private', 'target': '/api/studies'})

        owner_headers = {'Host': 'localhost:8000', 'X-Forwarded-Port': '8000'}
        for method, path in [('GET', '/prototype'), ('GET', '/prototype/'),
                             ('GET', '/api/prototype/catalog'), ('GET', STUDIO_STUDIES),
                             ('GET', FILE_PATH), ('HEAD', RECORDING_PATH),
                             ('GET', '/api/remote-admin/invites'), ('GET', '/__prototype_lifecycle')]:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.guest.request(method, path, headers=owner_headers).status_code, 404)
        guest_page = self.guest.get('/guest')
        self.assertEqual(self.guest.get('/', follow_redirects=False).headers['location'], '/guest')
        self.assertEqual(guest_page.status_code, 200)
        self.assertNotIn(marker, guest_page.text)
        self.assertEqual(self.guest.get('/assets/app.js').status_code, 200)
        self.assertEqual(self.guest.post('/api/remote/redeem').status_code, 200)
        self.assertEqual(self.original_calls, [('GET', '/api/studies'), ('POST', '/api/remote/redeem')])
        self.assertEqual([call[:2] for call in self.private.calls], [('GET', '/api/studies')])

    def test_translates_only_the_private_path_and_needed_headers(self):
        query = 'cursor=next%2Bpage&limit=5'
        response = self.owner.get('/api/prototype/runs?' + query, headers={
            'Origin': OWNER_ORIGIN, 'Accept': 'application/json',
            'Authorization': 'Bearer fake', 'Cookie': 'fixture=1', 'X-Forwarded-Host': 'ignored.example',
        })
        self.assertEqual(response.json(), {'service': 'private', 'target': '/api/prototype/runs?' + query})
        request_headers = {name.lower(): value for name, value in self.private.calls[-1][2].items()}
        self.assertEqual(request_headers['origin'], f'http://127.0.0.1:{self.private.server_port}')
        self.assertEqual(request_headers['host'], f'127.0.0.1:{self.private.server_port}')
        self.assertEqual(request_headers['accept'], 'application/json')
        for name in ('authorization', 'cookie', 'x-forwarded-host'):
            self.assertNotIn(name, request_headers)
        for name in ('set-cookie', 'access-control-allow-origin'):
            self.assertNotIn(name, response.headers)
        self.assertEqual(response.headers.get_list('cache-control'), ['private, no-store'])

        study = f'{STUDIO_STUDIES}/{STUDY_ID}'
        data = {'test': True}
        body = self.owner.post(study + '/evaluate', json=data, headers={'Origin': OWNER_ORIGIN})
        self.assertEqual(body.status_code, 422)
        self.assertEqual(body.json()['target'], f'/api/studies/{STUDY_ID}/evaluate')
        self.assertEqual(json.loads(self.private.calls[-1][3]), data)
        self.assertEqual(self.owner.put(study, json=data).status_code, 200)
        self.assertEqual(self.private.calls[-1][:2], ('PUT', f'/api/studies/{STUDY_ID}'))
        report = self.owner.get(FILE_PATH)
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json()['target'], FILE_PATH.replace(STUDIO_STUDIES, '/api/studies'))

    def test_recording_upload_streams_only_from_the_owner(self):
        media = b'private fixture recording' * 4096
        headers = {'Origin': OWNER_ORIGIN, 'Content-Type': 'video/mp4',
                   'X-Recording-Name': 'Local%20clip.mp4'}
        path = '/api/prototype/inputs'
        self.assertEqual(self.guest.post(path, content=media, headers=headers).status_code, 404)
        self.assertEqual(self.owner.post(path, content=media, headers={**headers, 'Origin': 'https://elsewhere.test'}).status_code, 403)
        self.assertEqual(self.owner.post(path, content=media, headers={**headers, 'Content-Type': 'application/json'}).status_code, 415)
        self.assertEqual(self.private.calls, [])
        response = self.owner.post(path, content=media, headers=headers)
        self.assertEqual(response.status_code, 200)
        method, target, received_headers, body = self.private.calls[0]
        self.assertEqual((method, target, body), ('POST', path, media))
        mapped = {key.lower(): value for key, value in received_headers.items()}
        self.assertEqual(mapped['x-recording-name'], 'Local%20clip.mp4')
        self.assertEqual(mapped['origin'], f'http://127.0.0.1:{self.private.server_port}')

    def test_recording_preserves_range_validators_status_and_head(self):
        head = self.owner.head(RECORDING_PATH)
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.content, b'')
        self.assertEqual(int(head.headers['content-length']), len(MEDIA))
        self.assertEqual(head.headers['accept-ranges'], 'bytes')
        self.assertEqual(head.headers['etag'], ETAG)

        partial = self.owner.get(RECORDING_PATH, headers={'Range': 'bytes=0-3', 'If-Range': ETAG})
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial.content, MEDIA[:4])
        self.assertEqual(partial.headers['content-range'], f'bytes 0-3/{len(MEDIA)}')
        self.assertEqual(partial.headers['content-type'], 'video/mp4')
        self.assertEqual(partial.headers['content-disposition'], 'inline; filename="recording.mp4"')

        stale = self.owner.get(RECORDING_PATH, headers={'Range': 'bytes=0-3', 'If-Range': '"stale"'})
        self.assertEqual(stale.status_code, 200)
        self.assertEqual(stale.content, MEDIA)

        unsatisfiable = self.owner.get(RECORDING_PATH, headers={'Range': 'bytes=100-101'})
        self.assertEqual(unsatisfiable.status_code, 416)
        self.assertEqual(unsatisfiable.headers['content-range'], f'bytes */{len(MEDIA)}')

    def test_origin_unknown_routes_and_body_limits_do_not_contact_private_service(self):
        catalog = '/api/prototype/catalog'
        self.assertEqual(self.owner.get(catalog, headers={'Host': 'wrong.example'}).status_code, 400)
        self.assertEqual(self.owner.get(catalog, headers={'Origin': 'https://wrong.example'}).status_code, 403)
        self.assertEqual(self.owner.get(catalog, headers=[('Origin', OWNER_ORIGIN), ('Origin', OWNER_ORIGIN)]).status_code, 403)
        self.assertEqual(self.owner.get(catalog, headers={'Sec-Fetch-Site': 'same-site'}).status_code, 403)
        self.assertEqual(self.owner.head(RECORDING_PATH, headers={'Content-Length': '2'}).status_code, 400)
        self.assertEqual(self.owner.get(catalog + '?unlisted=test').status_code, 400)
        self.assertEqual(self.owner.put(catalog, json={}).status_code, 404)
        self.assertEqual(self.owner.get('/api/prototype/unlisted').status_code, 404)
        self.assertEqual(self.owner.get('/api/prototype/%63atalog').status_code, 404)
        self.assertEqual(self.owner.post('/api/prototype/runs', content='{}').status_code, 422)
        self.assertEqual(self.owner.post('/api/prototype/runs?cursor=unexpected', json={}).status_code, 400)
        packed = self.owner.post('/api/prototype/runs', json={}, headers={'Content-Encoding': 'gzip'})
        self.assertEqual(packed.status_code, 415)
        for header in ('Range', 'If-Range'):
            too_long = self.owner.get(RECORDING_PATH, headers={header: 'x' * 129})
            self.assertEqual(too_long.status_code, 400)
        too_large = 'x' * (16 * 1024 + 1)
        self.assertEqual(self.owner.post('/api/prototype/runs', json={'oversize': too_large}).status_code, 413)
        self.assertEqual(self.private.calls, [])
        self.assertEqual(self.original_calls, [])

    def test_unexpected_upstream_content_encoding_returns_private_error(self):
        self.private.content_encoding = 'gzip'
        response = self.owner.get('/api/prototype/catalog')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['detail']['code'], 'invalid_studio_response')
        self.assertNotIn('content-encoding', response.headers)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')

    def test_unavailable_private_service_and_redirect_return_bounded_errors(self):
        catalog = '/api/prototype/catalog'
        self.private.redirect = True
        response = self.owner.get(catalog)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn('location', response.headers)
        self.assertEqual([call[:2] for call in self.private.calls], [('GET', catalog)])

        with socket.socket() as offline:
            offline.bind(('127.0.0.1', 0))
            owner = self.client(self.new_ingress(offline.getsockname()[1]), port=8000)
            response = owner.get(catalog)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['detail']['code'], 'studio_runtime_unavailable')
            self.assertIn('no-store', response.headers['cache-control'])


class StudioGatewayDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_downstream_disconnect_interrupts_a_stalled_upstream_read(self):
        loop = asyncio.get_running_loop()
        payload = b'x' * (64 * 1024)
        eof = loop.create_future()
        read_pending = asyncio.Event()
        disconnected = asyncio.Event()

        def record_eof(result):
            if not eof.done():
                eof.set_result(result)

        def private(listener):
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(5)
                    with connection.makefile('rb') as request:
                        while request.readline() not in (b'', b'\r\n'):
                            pass
                    # Send the first chunk and leave one declared byte outstanding.
                    headers = (f'HTTP/1.1 200 OK\r\nContent-Length: {len(payload) + 1}\r\n'
                               'Content-Type: video/mp4\r\nConnection: close\r\n\r\n')
                    connection.sendall(headers.encode() + payload)
                    result = connection.recv(1)
            except OSError as error:
                result = error
            loop.call_soon_threadsafe(record_eof, result)

        response = []

        async def receive():
            await disconnected.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            response.append(message)

        threadpool = studio_gateway.run_in_threadpool
        reads = 0

        async def observe_reads(function, *args):
            nonlocal reads
            if isinstance(getattr(function, '__self__', None), HTTPResponse) and function.__name__ == 'read':
                reads += 1
                if reads == 2:
                    def observe_pending_read():
                        loop.call_soon_threadsafe(read_pending.set)
                        return function(*args)

                    return await threadpool(observe_pending_read)
            return await threadpool(function, *args)

        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            listener.settimeout(5)
            worker = Thread(target=private, args=(listener,), daemon=True)
            worker.start()
            gateway = StudioGateway(private_port=listener.getsockname()[1])
            scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'method': 'GET',
                     'path': RECORDING_PATH, 'raw_path': RECORDING_PATH.encode(), 'query_string': b'',
                     'headers': [(b'host', b'127.0.0.1:8000')]}
            with patch.object(studio_gateway, 'run_in_threadpool', observe_reads):
                task = asyncio.create_task(gateway(scope, receive, send))
                try:
                    await asyncio.wait_for(read_pending.wait(), timeout=3)
                    self.assertEqual(response[0]['status'], 200)
                    self.assertEqual(response[1]['body'], payload)
                    started = loop.time()
                    disconnected.set()
                    done, _ = await asyncio.wait({task}, timeout=3)
                    self.assertIn(task, done, 'Gateway kept reading after downstream disconnected')
                    await task
                    self.assertLess(loop.time() - started, 3, 'Gateway blocked the event loop during cleanup')
                    self.assertEqual(await asyncio.wait_for(asyncio.shield(eof), timeout=3), b'')
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await asyncio.to_thread(worker.join, 6)


if __name__ == '__main__':
    unittest.main()
