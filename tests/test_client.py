import json
import unittest
from datetime import datetime
from urllib.parse import parse_qs

import httpx

from hse_api import Credentials, SmartLMS, SourceError
from hse_api.common import MOSCOW
from hse_api.session import Reader
from hse_api.smartlms import (CALLBACK, LMS, LOGIN, SSO, SessionExpired, calendar_entry, checked_url,
                               course_activities, module_url)

AUTH = '/realms/hse/protocol/openid-connect/auth'
ACCOUNT = Credentials('learner@example.test', 'example fictional password')
NOW = datetime(2027, 1, 10, 12, tzinfo=MOSCOW)
COURSE = {'id': 42, 'fullname': 'Test course'}
EVENT = {'id': 22, 'course': COURSE, 'timestart': int(NOW.timestamp()), 'name': 'Close',
         'eventtype': 'close', 'url': '/mod/quiz/view.php?id=23&sesskey=private'}
PAGE = '''<main id="region-main"><div class="course-content">
  <div class="section"><h3 class="sectionname">Week 2</h3>
    <div class="activity"><div class="activityname">
    <a href="/mod/resource/view.php?id=11&amp;private=data"><span class="instancename">Notes
    <span class="accesshide">File</span></span></a></div>
    <div class="activity-dates">Due date</div><div class="activity-description">Text<script>bad()</script></div></div>
    <div class="activity"><div class="activityname"><a href="https://other.example/view.php?id=12">Unknown</a></div></div>
  </div></div></main>'''


def page(text):
    return httpx.Response(200, text=text)


def redirect(target):
    return httpx.Response(302, headers={'location': target})


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_snapshot(self):
        calls = []

        def server(request):
            path = request.url.path
            calls.append((path, request.method))
            if path == CALLBACK and request.method == 'GET':
                return redirect(SSO + AUTH + '?state=fixture')
            if path == AUTH:
                return page(f'<form method="post" action="{LOGIN}"><input name="username">'
                            '<input name="password"><input type="hidden" name="abc" value="xyz"></form>')
            if path == LOGIN:
                self.assertEqual(request.url.host, 'saml.hse.ru')
                self.assertEqual(parse_qs(request.content.decode()),
                                 {'username': [ACCOUNT.login], 'password': [ACCOUNT.password], 'abc': ['xyz']})
                return page(f'<form method="post" action="{LMS}{CALLBACK}">'
                            '<input type="hidden" name="state" value="fixture">'
                            '<input type="hidden" name="code" value="auth-code"></form>')
            if path == CALLBACK:
                self.assertNotIn(b'password', request.content)
                return page('{"userid":7,"sesskey":"testkey"}')
            if path == '/lib/ajax/service.php':
                record, = json.loads(request.content)
                if record['methodname'].startswith('core_course_get'):
                    data = {'courses': [COURSE], 'nextoffset': 0}
                else:
                    self.assertEqual(record['methodname'], 'core_calendar_get_action_events_by_timesort')
                    self.assertEqual(record['args'], {'timesortfrom': int(NOW.timestamp()), 'limitnum': 25})
                    data = {'events': [EVENT]}
                return httpx.Response(200, json=[{'data': data}])
            self.assertEqual(path, '/course/view.php')
            self.assertEqual(request.url.params.get('id'), '42')
            return page(PAGE)

        async with SmartLMS(ACCOUNT, transport=httpx.MockTransport(server)) as client:
            await client.login()
            result = await client.snapshot(NOW)
            with self.assertRaises(SourceError):
                await client._read('mod_assign_submit_for_grading')
        self.assertEqual(len(calls), 7)
        entry, = result['courses'][0]['activities']
        self.assertEqual(entry, dict(title='Notes', kind='resource', text='Text', dates='Due date',
                                     section='Week 2', url=LMS + '/mod/resource/view.php?id=11'))
        event, = result['events']
        self.assertTrue(event['due'])
        self.assertEqual(event['time'], '2027-01-10T12:00:00+03:00')
        for word in ('private', 'sesskey', ACCOUNT.password, ACCOUNT.login, 'testkey', 'auth-code'):
            self.assertNotIn(word, repr(result) + repr(ACCOUNT))

    async def test_never_send_credentials_to_another_host_or_unexpected_form(self):
        for action in ['https://invalid.example' + LOGIN, SSO + '/wrong', LMS + LOGIN]:
            def handler(r, action=action):
                self.assertEqual(r.method, 'GET')
                if r.url.host == 'edu.hse.ru':
                    return redirect(SSO + AUTH + '?state=x')
                return page(f'<form method="post" action="{action}"><input name="username">'
                            '<input name="password"></form>')

            async with SmartLMS(ACCOUNT, transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(SourceError):
                    await client.login()

    async def test_mismatched_state_otp_and_reposted_password_are_refused(self):
        for result in ('mismatch', 'otp', 'repost'):
            requests = []
            def handler(r, requests=requests, result=result):
                requests.append(r.method)
                if r.url.path == CALLBACK:
                    return redirect(SSO + AUTH + '?state=expected')
                if r.url.path == AUTH:
                    return page(f'<form method="post" action="{LOGIN}"><input name="username">'
                                '<input name="password"></form>')
                if result == 'otp':
                    return page('<form method="post"><input name="otp"></form>')
                if result == 'repost':
                    return httpx.Response(307, headers={'location': LMS + CALLBACK})
                return page(f'<form method="post" action="{LMS}{CALLBACK}">'
                            '<input type="hidden" name="state" value="other">'
                            '<input type="hidden" name="code" value="auth-code"></form>')

            async with SmartLMS(ACCOUNT, transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(SourceError):
                    await client.login()
            self.assertEqual(requests, ['GET', 'GET', 'POST'])

    async def test_relogin_only_after_an_expired_session(self):
        logins = []

        class Client:
            def __init__(self, account):
                self.reads = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def login(self):
                logins.append(True)

            async def snapshot(self, now, previous):
                self.reads += 1
                if self.reads > 1:
                    raise SessionExpired()
                return {'courses': [], 'events': []}

        async with Reader(ACCOUNT, factory=Client) as reader:
            await reader.snapshot(NOW)
            await reader.snapshot(NOW)
        self.assertEqual(len(logins), 2)

    async def test_an_expired_read_does_not_follow_the_login_redirect(self):
        requests = []

        def handler(request):
            requests.append(request.url.host)
            if request.url.path == CALLBACK:
                return page('{"userid":1,"sesskey":"session"}')
            return redirect(SSO + AUTH)

        async with SmartLMS(ACCOUNT, transport=httpx.MockTransport(handler)) as client:
            await client.login()
            with self.assertRaises(SessionExpired):
                await client.events(NOW)
        self.assertEqual(requests, ['edu.hse.ru', 'edu.hse.ru'])

    async def test_transport_failure_distinguished_from_revoked_course(self):
        previous = {'courses': [{'id': cid, 'activities': [{'title': 'Previous'}], 'checked': NOW.isoformat()}
                                for cid in (42, 43)]}

        def handler(request):
            if request.url.path == CALLBACK:
                return page('{"userid":1,"sesskey":"session"}')
            if request.url.path == '/course/view.php':
                return httpx.Response(403 if request.url.params['id'] == '42' else 503)
            data = {'events': [], 'courses': [COURSE, COURSE | {'id': 43}]}
            return httpx.Response(200, json=[{'data': data}])

        async with SmartLMS(ACCOUNT, transport=httpx.MockTransport(handler)) as client:
            await client.login()
            revoked, unavailable = (await client.snapshot(NOW, previous))['courses']
        self.assertTrue(revoked['stale'] and unavailable['stale'])
        self.assertFalse(revoked['activities'])
        self.assertEqual(unavailable['activities'], [{'title': 'Previous'}])

    async def test_calendar_and_course_pagination(self):
        seen = []

        def handler(request):
            if request.url.path == CALLBACK:
                return page('{"userid":1,"sesskey":"session"}')
            args = json.loads(request.content)[0]['args']
            if 'offset' in args:
                seen.append(args['offset'])
                data = {'courses': [COURSE | {'id': 42 + args['offset']}],
                        'nextoffset': 1 if not args['offset'] else 0}
            elif 'aftereventid' in args:
                seen.append(args['aftereventid'])
                data = {'events': [EVENT | {'id': 26}]}
            else:
                data = {'events': [EVENT | {'id': i} for i in range(1, 26)], 'lastid': 25}
            return httpx.Response(200, json=[{'data': data}])

        async with SmartLMS(ACCOUNT, transport=httpx.MockTransport(handler)) as client:
            await client.login()
            self.assertEqual([c['id'] for c in await client.courses()], [42, 43])
            self.assertEqual(len(await client.events(NOW)), 26)
        self.assertEqual(seen, [0, 1, 25])

    def test_urls_and_invalid_documents(self):
        for url in ['http://edu.hse.ru/', LMS + '.example.test/', 'https://name@edu.hse.ru/',
                    LMS + ':8443/', 'https://@edu.hse.ru/', SSO + LOGIN]:
            with self.assertRaises(SourceError):
                checked_url(url)
        self.assertIsNone(module_url('/mod/quiz/attempt.php?id=5'))
        self.assertIsNone(module_url('/mod/quiz/viewXphp?id=5'))
        with self.assertRaises(SourceError):
            course_activities('<html>login</html>')
        self.assertFalse(calendar_entry(EVENT | {'eventtype': 'open'})['due'])
        self.assertIsNone(calendar_entry(EVENT | {'visible': False}))
        with self.assertRaises(SourceError):
            calendar_entry(EVENT | {'timestart': None})
