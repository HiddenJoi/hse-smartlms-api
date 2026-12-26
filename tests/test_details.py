"""Synthetic student account. No network, credentials or private LMS pages required."""
import asyncio
import json
import re
import tomllib
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestClient, TestServer

from hse_api import Credentials, SmartLMS
from hse_api import documents
from hse_api.links import LMS, file_url, material_url
from hse_api.service import create_app
from hse_api.session import Reader
from hse_api.smartlms import CALLBACK

ACCOUNT = Credentials('learner@example.test', 'fake-password')
AUTH = {'Authorization': 'Bearer ' + 'x' * 40}
FILE = '/pluginfile.php/44/mod_resource/content/1/lecture%201.pdf'
TYPES = ['page', 'url', 'resource', 'assign', 'quiz', 'forum', 'folder', 'custom']
COURSE = '''<div class="course-content"><li class="course-section" data-id="5">
<h4 class="sectionname">Week 2</h4><div class="summary">Welcome</div>
<li class="activity modtype_label">Note</li>''' + ''.join(
    f'<li class="activity modtype_{kind}"><div class="activityname"><a href="/mod/{kind}/view.php?id={i}">'
    f'{kind}</a></div><div class="completion-info">Done</div></li>'
    for i, kind in enumerate(TYPES, 1)) + '</li></div>'
GRADE = '''<table class="user-grade">
<tr><th class="column-itemname header">Grade item</th></tr>
<tr><th class="column-itemname category">Unit</th></tr>
<tr><th class="column-itemname item"><div class="rowtitle"><a href="/mod/assign/view.php?id=4">Lab</a>
<div class="action-menu">Not content</div></div></th>
<td class="column-grade">4,75</td><td class="column-feedback">Review</td>
<td class="column-range">0–5</td><td class="column-weight">10%</td></tr>
<tr><th class="column-itemname courseitem">Total</th><td class="column-grade">-</td></tr></table>'''
ASSIGN = '''<div class="activity-dates">До пятницы</div><div class="activity-description">Задача</div>
<div class="submissionstatustable"><table>
<tr><th>Состояние ответа</th><td>Отправлено</td></tr>
<tr><th>Состояние оценивания</th><td>Оценено</td></tr>
<tr><th>Последнее изменение</th><td>Вчера</td></tr>
</table></div><div class="feedback"><table><tr><th>Оценка</th><td>5</td></tr></table></div>
<a href="/pluginfile.php/99/assignsubmission_file/submission_files/23/answer.txt">File</a>
<form action="edit.php"><input value="private"></form>'''
QUIZ = '''<div class="quizinfo"><p>Time limit 1h</p></div>
<table class="quizattemptsummary"><thead><tr><th>Attempt</th><th>Status</th></tr></thead>
<tbody><tr><td>1</td><td>Finished</td></tr></tbody></table>
<a href="/mod/quiz/review.php?attempt=42">Review</a>
<form action="/mod/quiz/startattempt.php"><button>Start</button></form>'''
FORUM = '''<table class="discussion-list"><tr>
<th><a href="/mod/forum/discuss.php?d=7">Welcome</a></th><td class="author">Teacher</td>
<td class="replies">3</td></tr></table>'''
POST = '''<article data-post-id="90"><h3>Subject</h3><div class="author"><a>Teacher</a></div>
<div class="post-content-container">Hello</div><time datetime="2026-01-08">Date</time></article>'''


def page(body):
    return httpx.Response(200, text=f'<main id="region-main"><div role="main">{body}</div></main>')


def redirect(url):
    return httpx.Response(302, headers={'location': url})


class Upstream:
    def __init__(self):
        self.calls = []
        self.download = httpx.Response(200, content=b'example', headers={'Content-Type': 'application/pdf'})
        self.target = 'https://example.test/lesson'
        self.expired = False
        self.locked = False
        self.revoked = False

    def __call__(self, request):
        path = request.url.path
        self.calls.append(path)
        assert request.url.host == 'edu.hse.ru'
        assert 'authorization' not in request.headers
        if path == CALLBACK:
            if self.locked:
                return page('Sign in manually')
            return page('{"userid":1,"sesskey":"private"}')
        if self.expired:
            self.expired = False
            return redirect('/login/index.php')
        if path == '/lib/ajax/service.php':
            query, = json.loads(request.content)
            method = query['methodname']
            if method == 'core_course_get_enrolled_courses_by_timeline_classification':
                data = {'courses': [{'id': 42, 'fullname': 'Example', 'summary': '<b>Info</b>',
                                     'progress': 75.0, 'hasprogress': True}]}
            elif method == 'core_calendar_get_calendar_monthly_view':
                assert query['args'] == {'year': 2026, 'month': 1}
                event = dict(id=19, name='Task', eventtype='due', timestart=1767801600,
                             description='<b>Read</b><script>private</script>', course={'id': 42})
                data = {'weeks': [{'days': [{'events': [event, event, event | {'id': 20, 'visible': 0}]}]}]}
            elif method == 'message_popup_get_popup_notifications':
                assert query['args'] == {'useridto': 0, 'offset': 1, 'limit': 5}
                data = {'unreadcount': 1, 'notifications': [dict(id=11, timecreated=1767801600,
                        subject='Announcement', text='Hello', read=False, contexturl='/course/view.php?id=42')]}
            elif method == 'core_calendar_get_action_events_by_timesort':
                data = {'events': []}
            else:
                raise AssertionError(method)
            return httpx.Response(200, json=[{'data': data}])
        assert request.method == 'GET'
        if path == '/course/view.php':
            return httpx.Response(403) if self.revoked else page(COURSE)
        if path == '/user/profile.php':
            return page('<div class="userprofile"><dl><dt>City</dt><dd>Test</dd></dl></div>')
        if path == '/grade/report/overview/index.php':
            return page('<table class="generaltable"><tr><td><a href="/course/user.php?id=42&user=1">'
                        'Test</a></td><td>4,75</td></tr><tr><td>Other</td><td>-</td></tr></table>')
        if path == '/grade/report/user/index.php':
            return page(GRADE)
        if path == '/mod/resource/view.php':
            return redirect(FILE)
        if path.startswith('/pluginfile.php/'):
            return self.download
        if path == '/mod/url/view.php':
            assert request.url.params['forceview'] == '1'
            return redirect(self.target)
        if path == '/mod/page/view.php':
            return page(f'<div class="generalbox">Lecture<script>private</script><img src="{FILE}">'
                        f'<a href="{FILE}?forcedownload=1">Notes</a><a href="/login/logout.php?sesskey=private">'
                        'Logout</a><a href="https://example.test/reference">Reference</a></div>')
        if path == '/mod/forum/discuss.php':
            assert request.url.params['d'] == '7'
            return page(POST)
        return page({'assign': ASSIGN, 'quiz': QUIZ, 'forum': FORUM,
                     'folder': f'<a href="{FILE}">Notes</a>'}[path.split('/')[2]])


class DetailTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = Upstream()
        reader = Reader(ACCOUNT, factory=lambda c: SmartLMS(c, transport=httpx.MockTransport(self.server)))
        self.app = create_app(ACCOUNT, 'x' * 40, reader=reader)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def get(self, url, status=200):
        response = await self.client.get('/v1/' + url, headers=AUTH)
        self.assertEqual(response.status, status, url)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertNotIn('private', await response.text())
        return await response.json()

    async def test_profile_and_month_without_opening_courses(self):
        self.assertEqual((await self.get('profile'))['fields'][0]['value'], 'Test')
        event, = (await self.get('calendar?month=2026-01'))['events']
        self.assertEqual((event['due'], event['description'], event['course_id']), (True, 'Read', 42))
        for query in ('', '?month=2026-13', '?month=1', '?month=2026-01&month=2026-02'):
            await self.get('calendar' + query, 400)
        self.assertNotIn('/course/view.php', self.server.calls)

    async def test_personal_grades_and_report(self):
        rows = (await self.get('grades'))['grades']
        self.assertEqual([g['course_id'] for g in rows], [42, None])
        items = (await self.get('courses/42/grades'))['items']
        self.assertEqual([x['kind'] for x in items], ['category', 'item', 'courseitem'])
        self.assertEqual([items[1][k] for k in ('title', 'grade', 'activity_id', 'feedback', 'weight')],
                         ['Lab', '4,75', 4, 'Review', '10%'])
        self.assertIsNone(items[1]['percentage'])
        self.assertEqual(items[2]['grade'], '-')
        snap = await self.get('snapshot')
        self.assertNotIn('4,75', str(snap))
        self.assertEqual(snap['courses'][0]['progress'], 75.0)

    async def test_sections_and_filters(self):
        section, = (await self.get('courses/42/sections'))['sections']
        self.assertEqual((section['id'], section['title'], section['summary']), (5, 'Week 2', 'Welcome'))
        self.assertEqual(section['entries'][0]['description'], 'Note')
        self.assertEqual(section['entries'][1]['completion'], 'Done')
        activity, = (await self.get('activities?kind=assign&course_id=42'))['activities']
        self.assertEqual(activity['id'], 4)
        self.assertFalse(any(x.startswith('/mod/') for x in self.server.calls))

    async def test_assignment_quiz_and_forum_without_actions(self):
        work = (await self.get('activities/4'))['assignment']
        self.assertEqual((work['submission_status'], work['grade']), ('Отправлено', '5'))
        quiz = (await self.get('activities/5'))['quiz']
        self.assertEqual(quiz['attempts'][0]['fields'][1], {'label': 'Status', 'value': 'Finished'})
        self.assertEqual((await self.get('activities/6?page=0'))['discussions'][0]['id'], 7)
        await self.get('activities/6/discussions/8', 404)
        self.assertNotIn('/mod/forum/discuss.php', self.server.calls)
        post, = (await self.get('activities/6/discussions/7'))['posts']
        self.assertEqual((post['id'], post['text']), (90, 'Hello'))
        self.assertFalse(any('attempt' in x or 'review' in x or 'edit' in x for x in self.server.calls))
    async def test_notifications_are_current_user_only(self):
        data = await self.get('notifications?limit=5&offset=1')
        self.assertEqual(data['unread'], 1)
        self.assertEqual(data['notifications'][0]['text'], 'Hello')
        for q in ('limit=51', 'offset=-1', 'useridto=42', 'limit=0'):
            await self.get('notifications?' + q, 400)

    async def test_files_are_scoped_to_discovered_links(self):
        for key in (1, 3, 7):
            result = await self.get(f'activities/{key}')
            attachment, = result['files']
            self.assertEqual(attachment['name'], 'lecture 1.pdf')
            self.assertNotIn('pluginfile.php', str(result))
            if key == 1:
                self.assertEqual(result['links'], [{'title': 'Reference', 'url': 'https://example.test/reference'}])
                self.assertTrue(result['content'].startswith('Lecture'))
        path = attachment['download']
        self.assertEqual((await self.client.get(path)).status, 401)
        self.assertEqual((await self.client.get(path + '?url=test', headers=AUTH)).status, 400)
        self.assertEqual((await self.client.get('/v1/files/' + 'a' * 32, headers=AUTH)).status, 404)
        self.assertFalse(any('pluginfile' in x for x in self.server.calls))
        response = await self.client.get(path, headers=AUTH)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b'example')
        self.assertTrue(response.headers['Content-Disposition'].startswith('attachment;'))
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        with patch('hse_api.service.time', monotonic=lambda: 10**12):
            self.assertEqual((await self.client.get(path, headers=AUTH)).status, 404)

    async def test_file_denial_invalidates_handle_and_never_relays_html(self):
        path = (await self.get('activities/3'))['files'][0]['download']
        self.server.download = page('Sign in manually')
        self.assertEqual((await self.client.get(path, headers=AUTH)).status, 404)
        self.server.download = httpx.Response(200, content=b'OK')
        self.assertEqual((await self.client.get(path, headers=AUTH)).status, 404)

    async def test_file_size_limit_for_known_and_unknown_lengths(self):
        path = (await self.get('activities/3'))['files'][0]['download']
        with patch('hse_api.smartlms.MAX_FILE', 3):
            for headers in ({'content-length': '20'}, {'transfer-encoding': 'chunked'}):
                self.server.download = httpx.Response(200, content=b'large', headers=headers)
                self.assertEqual((await self.client.get(path, headers=AUTH)).status, 413)

    async def test_external_redirect_is_never_followed(self):
        result = await self.get('activities/2')
        self.assertEqual(result['links'][0]['url'], self.server.target)
        self.assertEqual(self.server.calls[-1], '/mod/url/view.php')
        self.server.download = redirect('https://outside.test/file.pdf')
        path = (await self.get('activities/3'))['files'][0]['download']
        self.assertEqual((await self.client.get(path, headers=AUTH)).status, 404)
        self.assertTrue(self.server.calls[-1].startswith('/pluginfile.php'))

    async def test_unknown_or_revoked_activities_cannot_fetch_arbitrary_ids(self):
        for name in ('activities/777', 'courses/77/grades', 'courses/77/sections',
                     'activities/4/discussions/7', 'activities?course_id=99'):
            await self.get(name, 404)
        for name in ('activities?page=0', 'activities/4?page=2', 'activities?course_id=bad',
                     'activities/2?url=https://example.test', 'activities/6?page=-1'):
            await self.get(name, 400)
        self.assertFalse((await self.get('activities/8'))['detail_available'])
        self.assertFalse(any(x.startswith(('/mod/', '/grade/')) for x in self.server.calls))
        with patch('hse_api.service.time', monotonic=lambda: 10**12):
            self.server.revoked = True
            await self.get('courses/42/grades', 503)
            await self.get('activities/4', 404)

    async def test_failed_renewal_blocks_all_routes(self):
        await self.get('profile')
        self.server.expired = True
        await self.get('profile')
        self.assertEqual(self.server.calls.count(CALLBACK), 2)
        self.server.expired = self.server.locked = True
        for route in ['profile', 'snapshot', 'grades']:
            self.assertEqual((await self.get(route, 503))['error'], 'sign_in_required')
        self.assertEqual(self.server.calls.count(CALLBACK), 3)

    async def test_no_anonymous_or_write_routes(self):
        for route in self.app.router.resources():
            path = route.canonical
            if path == '/health':
                continue
            path = path.replace('{id}', '1').replace('{handle}', 'a' * 32).replace('{discussion}', '7')
            self.assertEqual((await self.client.get(path)).status, 401)
            self.assertEqual((await self.client.post(path, headers=AUTH)).status, 405)
        self.assertFalse(self.server.calls)

    async def test_openapi_tracks_all_routes_and_the_release(self):
        root = Path(__file__).resolve().parents[1]
        spec = json.loads((root / 'openapi.json').read_text(encoding='utf-8'))
        project = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))
        self.assertEqual(spec['info']['version'], project['project']['version'])
        paths = {route.canonical for route in self.app.router.resources()}
        self.assertEqual(paths, set(spec['paths']))
        for path, methods in spec['paths'].items():
            self.assertEqual(list(methods), ['get'])
            get = methods['get']
            self.assertEqual(set(re.findall(r'{(\w+)}', path)),
                             {p['name'] for p in get.get('parameters', []) if p['in'] == 'path'})
            self.assertEqual(bool(get.get('security', spec['security'])), path != '/health')

    async def test_concurrent_reads_share_one_session(self):
        await asyncio.gather(*(self.get(path) for path in ('activities/3', 'grades', 'courses/42/grades', 'profile')))
        self.assertEqual(self.server.calls.count(CALLBACK), 1)
        self.assertEqual(self.server.calls.count('/course/view.php'), 1)


class ParsingTests(TestCase):
    def test_links_reject_private_parameters_and_untrusted_downloads(self):
        for url in ('https://other.invalid' + FILE, '/login/logout.php', FILE + '?token=private',
                    FILE + '%0a', FILE + '/%252e%252e/value', FILE + '?sesskey=x', 'http://edu.hse.ru' + FILE):
            self.assertIsNone(file_url(url))
        self.assertEqual(file_url(FILE + '?forcedownload=1'), LMS + FILE)
        for url in ('javascript:alert(1)', 'https://user@other.test/', 'https://saml.hse.ru/login',
                    'https://example.test/x?access_token=p', 'https://edu.hse.ru/mod/quiz/startattempt.php?id=4'):
            self.assertIsNone(material_url(url))

    def test_missing_grade_and_unattempted_quiz_are_not_invented(self):
        scope = documents.main('<main role="main"><div class="quizinfo">No attempts</div></main>')
        self.assertIsNone(documents.assignment(scope)['grade'])
        self.assertEqual(documents.quiz(scope)['attempts'], [])
        self.assertIsNone(documents.quiz(scope)['result'])
