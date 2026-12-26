import asyncio
import unittest

from aiohttp.test_utils import TestClient, TestServer

from hse_api import Credentials, LoginError, SourceError
from hse_api.service import create_app

ACCOUNT = Credentials('example@test.invalid', 'test-password')
TOKEN = 'local-test-token-not-for-real-use-' * 2
AUTH = {'Authorization': 'Bearer ' + TOKEN}
COURSE = {'id': 45, 'title': 'Example', 'url': 'https://edu.hse.ru/course/view.php?id=45'}
MATERIAL = {'title': 'Material', 'url': 'https://edu.hse.ru/mod/resource/view.php?id=91',
            'dates': '', 'kind': 'resource', 'section': 'Topic', 'text': 'A handout'}
EVENT = {'id': 1, 'title': 'Deadline', 'course_id': 45, 'subject': 'Example', 'kind': 'due',
         'time': '2027-01-19T20:30:00+03:00', 'due': True, 'url': 'https://edu.hse.ru/mod/assign/view.php?id=22'}


class FakeReader:
    def __init__(self):
        self.calls = self.closed = 0
        self.failure = None

    async def snapshot(self, now, previous):
        self.calls += 1
        await asyncio.sleep(.005)
        if self.failure:
            raise self.failure
        return {'courses': [COURSE | {'activities': [MATERIAL]}], 'events': [EVENT]}

    async def close(self):
        self.closed += 1


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader = FakeReader()
        self.client = TestClient(TestServer(create_app(ACCOUNT, TOKEN, reader=self.reader)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_every_read_is_authenticated_except_process_health(self):
        res = await self.client.get('/health')
        self.assertEqual(await res.json(), {'status': 'ok'})
        for path in ('courses', 'courses/45', 'events', 'snapshot', 'status'):
            for headers in ({}, {'Authorization': TOKEN}, AUTH | {'Origin': 'https://example.test'},
                            AUTH | {'Origin': ''}, [*AUTH.items(), *AUTH.items()]):
                res = await self.client.get('/v1/' + path, headers=headers)
                self.assertEqual(res.status, 401)
                self.assertEqual(res.headers['Cache-Control'], 'no-store')
                self.assertNotIn(TOKEN, await res.text())
        res = await self.client.post('/v1/courses', headers=AUTH)
        self.assertEqual(res.status, 405)
        self.assertEqual(self.reader.calls, 0)

    async def test_single_flight_and_minimal_responses(self):
        before = await (await self.client.get('/v1/status', headers=AUTH)).json()
        self.assertFalse(before['fresh'])
        paths = ('courses', 'courses/45', 'events', 'snapshot')
        responses = await asyncio.gather(*(self.client.get('/v1/' + p, headers=AUTH) for p in paths))
        self.assertEqual(self.reader.calls, 1)
        values = [await res.json() for res in responses]
        self.assertEqual(len({v['checked'] for v in values}), 1)
        self.assertEqual(values[0]['courses'], [COURSE | {'activity_count': 1}])
        self.assertEqual(values[1]['course']['activities'][0]['title'], 'Material')
        self.assertEqual(values[2]['events'], values[3]['events'])
        self.assertRegex(values[3]['account_ref'], '^[a-f0-9]{64}$')
        for word in (ACCOUNT.login, ACCOUNT.password, ACCOUNT.account, TOKEN):
            self.assertNotIn(word, str(values))
        self.assertEqual((await self.client.get('/v1/courses/65', headers=AUTH)).status, 404)
        self.assertEqual((await self.client.get('/v1/courses/0', headers=AUTH)).status, 404)
        self.assertTrue((await (await self.client.get('/v1/status', headers=AUTH)).json())['fresh'])

    async def test_rejected_login_stops_with_no_extra_password_attempts(self):
        self.reader.failure = LoginError('secret')
        for _ in range(3):
            res = await self.client.get('/v1/snapshot', headers=AUTH)
            self.assertEqual(res.status, 503)
            self.assertEqual(await res.json(), {'error': 'sign_in_required'})
        self.assertEqual(self.reader.calls, 1)

    async def test_upstream_failure_has_cooldown_and_no_raw_trace(self):
        self.reader.failure = OSError('full-private-url')
        for _ in range(2):
            res = await self.client.get('/v1/events', headers=AUTH)
            self.assertEqual(res.status, 503)
            self.assertEqual(await res.json(), {'error': 'upstream_unavailable'})
        self.assertEqual(self.reader.calls, 1)

    def test_invalid_configuration(self):
        for key in (None, 'short', 'x ' * 30):
            with self.assertRaises(SourceError):
                create_app(ACCOUNT, key)
        with self.assertRaises(SourceError):
            create_app(ACCOUNT, TOKEN, ttl=-5)
        with self.assertRaises(SourceError):
            create_app(None, TOKEN)
