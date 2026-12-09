"""Exercise the actual ASGI ingress boundary without starting cameras or storage."""

from pathlib import Path
import asyncio
import socket
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient
import httpx
from starlette.responses import JSONResponse

from traffic_api.remote_dashboard_server import DashboardIngress, serve_dashboard


class DashboardIngressTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        dist = Path(self.temp.name)
        (dist / 'assets').mkdir()
        (dist / 'index.html').write_text('<title>Al Ain Traffic Data Collection</title>', encoding='utf-8')
        (dist / 'assets/app.js').write_text('/* compiled */', encoding='utf-8')
        (dist / 'assets/app.js.map').write_text('{}', encoding='utf-8')
        self.calls = []

        async def upstream(scope, receive, send):
            self.calls.append((scope['method'], scope['path']))
            await JSONResponse({'ok': True}, headers={'Access-Control-Allow-Origin': '*'})(scope, receive, send)

        self.ingress = DashboardIngress(upstream, dist, owner_port=8000, guest_port=5180)
        self.visitor = TestClient(self.ingress, base_url='http://127.0.0.1:5180', client=('127.0.0.1', 40200))
        self.owner = TestClient(self.ingress, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 40200))

    def test_visitor_page_and_assets_cannot_reach_the_backend(self):
        self.assertEqual(self.visitor.get('/', follow_redirects=False).headers['location'], '/guest')
        page = self.visitor.get('/guest')
        self.assertIn('Al Ain Traffic', page.text)
        self.assertIn('camera=(self)', page.headers['permissions-policy'])
        self.assertEqual(page.headers['referrer-policy'], 'no-referrer')
        self.assertEqual(self.visitor.get('/assets/app.js').status_code, 200)
        self.assertEqual(self.visitor.get('/assets/app.js.map').status_code, 404)
        self.assertEqual(self.calls, [])

    def test_recording_playback_page_is_served_only_to_owner(self):
        self.ingress.index.write_text('<html><head></head><body>Dashboard</body></html>', encoding='utf-8')
        ingress = DashboardIngress(self.ingress.app, self.ingress.dist, owner_port=8000, guest_port=5180,
                                   studio_gateway=object())
        owner = TestClient(ingress, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 40200))
        visitor = TestClient(ingress, base_url='http://127.0.0.1:5180', client=('127.0.0.1', 40200))
        response = owner.get('/recording-review?track=2102')
        self.assertEqual(response.status_code, 200)
        self.assertIn('al-ain-studio-gateway', response.text)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(visitor.get('/recording-review').status_code, 404)
        self.assertEqual(self.calls, [])

    def test_local_operations_marks_only_owner_pages_without_routing_to_studio(self):
        self.ingress.index.write_text('<html><head></head><body>Dashboard</body></html>', encoding='utf-8')
        ingress = DashboardIngress(self.ingress.app, self.ingress.dist, owner_port=8000, guest_port=5180,
                                   local_operations=True)
        owner = TestClient(ingress, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 40200))
        visitor = TestClient(ingress, base_url='http://127.0.0.1:5180', client=('127.0.0.1', 40200))
        for path in ('/', '/recording-review'):
            response = owner.get(path)
            self.assertIn('al-ain-local-operations', response.text)
            self.assertNotIn('al-ain-studio-gateway', response.text)
        self.assertNotIn('al-ain-local-operations', visitor.get('/guest').text)
        self.assertEqual(owner.get('/api/system/status').status_code, 200)
        self.assertEqual(self.calls, [('GET', '/api/system/status')])

    def test_public_port_cannot_reach_private_routes_even_with_forged_proxy_headers(self):
        headers = {'Host': 'localhost:8000', 'X-Forwarded-Port': '8000', 'X-Forwarded-For': '127.0.0.1'}
        for method, path in [('GET', '/api/studies'), ('POST', '/api/camera/start'),
                             ('POST', '/api/remote-admin/invites'), ('GET', '/api/system/status'),
                             ('GET', '/docs'), ('GET', '/openapi.json'), ('GET', '/prototype'),
                             ('POST', '/api/remote/%73tart'), ('POST', '/api/remote/start?token=secret'),
                             ('GET', '/api/remote/start'), ('OPTIONS', '/api/remote/start')]:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.visitor.request(method, path, headers=headers).status_code, 404)
        self.assertEqual(self.calls, [])

    def test_guest_route_methods_and_owner_boundary(self):
        run = '/api/remote/runs/01234567-89ab-4def-8abc-0123456789ab'
        for method, path in [('POST', '/api/remote/redeem'), ('POST', '/api/remote/start'), ('GET', run),
                             *[('POST', run + '/' + action) for action in ('lease', 'chunk', 'frame', 'stop')]]:
            response = self.visitor.request(method, path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('access-control-allow-origin', response.headers)
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(self.owner.get('/api/studies').status_code, 200)
        self.assertEqual(self.owner.get('/api/studies', headers={'Host': 'unrelated.example'}).status_code, 400)


class DashboardSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_listeners_enforce_scope_and_share_one_lifespan(self):
        events = []

        async def upstream(scope, receive, send):
            if scope['type'] == 'lifespan':
                for stage in ('startup', 'shutdown'):
                    self.assertEqual((await receive())['type'], 'lifespan.' + stage)
                    events.append(stage)
                    await send({'type': f'lifespan.{stage}.complete'})
            else:
                await JSONResponse({'port': scope['server'][1]})(scope, receive, send)

        with TemporaryDirectory() as temporary, socket.socket() as owner, socket.socket() as guest:
            for listener in (owner, guest):
                listener.bind(('127.0.0.1', 0))
                listener.listen(64)
            ports = [listener.getsockname()[1] for listener in (owner, guest)]
            dist = Path(temporary)
            (dist / 'assets').mkdir()
            (dist / 'index.html').write_text('Dashboard', encoding='utf-8')
            ingress = DashboardIngress(upstream, dist, owner_port=ports[0], guest_port=ports[1])
            stop = asyncio.Event()
            server = asyncio.create_task(serve_dashboard(ingress, owner, guest, stop=stop))
            try:
                async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                    guest_url = f'http://127.0.0.1:{ports[1]}'
                    for _ in range(40):
                        try:
                            await client.get(guest_url + '/guest')
                            break
                        except httpx.NetworkError:
                            await asyncio.sleep(.05)
                    admin = await client.get(f'http://127.0.0.1:{ports[0]}/api/studies')
                    self.assertEqual(admin.json()['port'], ports[0])
                    visitor = await client.get(guest_url + '/api/studies', headers={
                        'Host': f'localhost:{ports[0]}', 'X-Forwarded-Port': str(ports[0]),
                    })
                    self.assertEqual(visitor.status_code, 404)
                    self.assertEqual((await client.post(guest_url + '/api/remote/redeem')).json()['port'], ports[1])
            finally:
                stop.set()
                self.assertTrue(await asyncio.wait_for(server, 6))
        self.assertEqual(events, ['startup', 'shutdown'])


if __name__ == '__main__':
    unittest.main()
