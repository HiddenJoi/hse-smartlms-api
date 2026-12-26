"""Authenticated, single-account read service. Snapshots exist only in memory."""
import asyncio
import hmac
import re
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from aiohttp import web

from .common import MOSCOW, NotAvailable, SourceError, TooLarge
from .links import activity_id, file_url, positive
from .session import Reader
from .smartlms import KINDS, MAX_FILE, LoginError


class Unavailable(Exception):
    def __init__(self, code):
        self.code = code


class Cache:
    def __init__(self, reader, ttl):
        self.reader, self.ttl = reader, ttl
        self.lock = asyncio.Lock()
        self.data = self.checked = None
        self.expires = self.retry_at = 0
        self.locked = False
        self.files = OrderedDict()

    @asynccontextmanager
    async def access(self):
        # Serialize access to the owner's cookie jar, including session renewal.
        async with self.lock:
            if self.locked:
                raise Unavailable('sign_in_required')
            if time.monotonic() < self.retry_at:
                raise Unavailable('upstream_unavailable')
            try:
                yield
            except LoginError:
                self.locked = True
                self.data = self.checked = None
                self.files.clear()
                await self.reader.close()
                raise Unavailable('sign_in_required') from None
            except NotAvailable:
                raise web.HTTPNotFound() from None
            except TooLarge:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_FILE, actual_size=MAX_FILE + 1) from None
            except (LookupError, TypeError, AttributeError, ValueError, httpx.InvalidURL):
                raise Unavailable('upstream_unavailable') from None
            except (httpx.HTTPError, OSError):
                self.retry_at = time.monotonic() + 60
                await self.reader.close()
                raise Unavailable('upstream_unavailable') from None

    async def snapshot(self):
        if self.data and time.monotonic() < self.expires:
            return self.data
        async with asyncio.timeout(180):
            data = await self.reader.snapshot(datetime.now(MOSCOW), self.data)
        self.files.clear()
        self.data = data
        self.checked = timestamp()
        self.expires = time.monotonic() + self.ttl
        return data

    async def get(self):
        async with self.access():
            return await self.snapshot()

    async def detail(self, method, *args, with_files=False):
        # Parsing can run in a worker. Publish handles atomically after a successful read only.
        pending = {}

        def register(url):
            if not url or file_url(url) != url or len(pending) >= 4096:
                raise SourceError('Некорректное вложение')
            name = httpx.URL(url).path.rsplit('/', 1)[-1]
            name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', '_', name)[:220]
            handle = secrets.token_urlsafe(24)
            pending[handle] = (url, name)
            return dict(id=handle, name=name, download=f'/v1/files/{handle}')

        if with_files:
            args = (*args, register)
        async with asyncio.timeout(75):
            result = await self.reader.read(method, *args)
        self.files.update(pending)
        while len(self.files) > 4096:
            self.files.popitem(last=False)
        return {'checked': timestamp(), **result}

    async def download(self, handle):
        async with self.access():
            if time.monotonic() >= self.expires or handle not in self.files:
                raise web.HTTPNotFound()
            url, name = self.files[handle]
            try:
                async with asyncio.timeout(90):
                    data = await self.reader.read('download', url)
            except NotAvailable:
                self.files.pop(handle, None)
                raise
            return web.Response(body=data, content_type='application/octet-stream',
                                headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(name, safe=''),
                                         'Content-Security-Policy': "default-src 'none'; sandbox"})


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def available_course(data, key):
    course = next((c for c in data['courses'] if str(c['id']) == key), None)
    if not course:
        raise web.HTTPNotFound()
    if course.get('stale'):
        raise Unavailable('course_unavailable')
    return course


def activities(data):
    for course in data['courses']:
        for item in course['activities']:
            if key := activity_id(item['url']):
                yield {**item, 'id': key, 'course_id': course['id'], 'stale': bool(course.get('stale'))}


def query(request, *allowed):
    if any(key not in allowed or len(request.query.getall(key)) != 1 for key in request.query):
        raise web.HTTPBadRequest()
    return request.query


def create_app(credentials, token, *, ttl=1800, reader=None):
    if not credentials:
        raise SourceError('Укажи HSE_LOGIN и HSE_PASSWORD')
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9._~+/=-]{32,256}', token):
        raise SourceError('Нужен отдельный HSE_API_TOKEN от 32 до 256 символов')
    if type(ttl) is not int or not 60 <= ttl <= 86400:
        raise SourceError('HSE_API_TTL должен быть от 60 до 86400 секунд')
    cache = Cache(reader or Reader(credentials), ttl)
    expected = ('Bearer ' + token).encode()
    # Opaque account binding. A consumer can discard a previous user's data after a credential change.
    account = hmac.digest(token.encode(), credentials.account.encode(), 'sha256').hex()

    @web.middleware
    async def protect(request, handler):
        try:
            if request.path != '/health':
                values = request.headers.getall('Authorization', [])
                if ('Origin' in request.headers or len(values) != 1
                        or not hmac.compare_digest(values[0].encode(), expected)):
                    raise web.HTTPUnauthorized()
            response = await handler(request)
        except Unavailable as exc:
            response = web.json_response({'error': exc.code}, status=503)
        except web.HTTPException as exc:
            response = web.json_response({'error': exc.reason}, status=exc.status)
            if exc.status == 401:
                response.headers['WWW-Authenticate'] = 'Bearer'
        except Exception:
            # No raw upstream HTTP exceptions, redirects, LMS forms or user data in traces.
            response = web.json_response({'error': 'internal_error'}, status=500)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    app = web.Application(middlewares=[protect])

    async def close(_):
        await cache.reader.close()

    async def health(request):
        return web.json_response({'status': 'ok'})

    async def status(request):
        return web.json_response(dict(checked=cache.checked, ttl=ttl, sign_in_required=cache.locked,
                                      fresh=bool(cache.data and time.monotonic() < cache.expires)))

    async def read(request):
        data = await cache.get()
        result = {'checked': cache.checked}
        if request.path == '/v1/snapshot':
            result.update(account_ref=account, courses=data['courses'], events=data['events'])
        elif request.path == '/v1/events':
            result['events'] = data['events']
        elif key := request.match_info.get('id'):
            course = next((c for c in data['courses'] if str(c['id']) == key), None)
            if not course:
                raise web.HTTPNotFound()
            result['course'] = course
        else:
            result['courses'] = [{k: v for k, v in c.items() if k != 'activities'}
                                 | {'activity_count': len(c['activities'])} for c in data['courses']]
        return web.json_response(result)

    async def personal(request):
        method = request.match_info.route.name
        args = ()
        if method == 'calendar':
            month = query(request, 'month').get('month', '')
            if not re.fullmatch(r'20[0-9]{2}-(0[1-9]|1[0-2])', month):
                raise web.HTTPBadRequest()
            args = tuple(map(int, month.split('-')))
        elif method == 'notifications':
            params = query(request, 'offset', 'limit')
            offset = params.get('offset', '0')
            limit = params.get('limit', '25')
            if not re.fullmatch(r'0|[1-9][0-9]{0,5}', offset) or not re.fullmatch(r'[1-9]|[1-4][0-9]|50', limit):
                raise web.HTTPBadRequest()
            args = int(offset), int(limit)
        else:
            query(request)
        async with cache.access():
            result = await cache.detail(method, *args)
        if method == 'calendar':
            result['month'] = month
        return web.json_response(result)

    async def course_detail(request):
        query(request)
        async with cache.access():
            course = available_course(await cache.snapshot(), request.match_info['id'])
            sections = request.match_info.route.name == 'sections'
            data = await cache.detail('sections' if sections else 'grades', course['id'], with_files=sections)
            return web.json_response({'course_id': course['id'], **data})

    async def listing(request):
        params = query(request, 'course_id', 'kind')
        cid, kind = params.get('course_id'), params.get('kind')
        if ((cid is not None and not positive(cid))
                or (kind is not None and not re.fullmatch('[a-z0-9_]{1,48}', kind))):
            raise web.HTTPBadRequest()
        data = await cache.get()
        if cid:
            available_course(data, cid)
        rows = [a for a in activities(data) if (not cid or str(a['course_id']) == cid)
                and (not kind or kind == a['kind'])]
        return web.json_response(dict(checked=cache.checked, activities=rows))

    async def activity(request):
        page = query(request, 'page').get('page', '0')
        if not re.fullmatch(r'0|[1-9][0-9]{0,2}', page):
            raise web.HTTPBadRequest()
        async with cache.access():
            data = await cache.snapshot()
            item = next((a for a in activities(data) if str(a['id']) == request.match_info['id']), None)
            if not item:
                raise web.HTTPNotFound()
            if item['stale']:
                raise Unavailable('course_unavailable')
            if 'page' in request.query and item['kind'] != 'forum':
                raise web.HTTPBadRequest()
            if discussion := request.match_info.get('discussion'):
                result = await cache.detail('discussion', item, int(page), int(discussion), with_files=True)
                result['discussion_id'] = int(discussion)
            elif item['kind'] in KINDS:
                result = await cache.detail('activity', item, int(page), with_files=True)
                result['detail_available'] = True
            else:
                result = {'checked': cache.checked, 'detail_available': False}
            return web.json_response({'activity': item, **result})

    async def download(request):
        query(request)
        return await cache.download(request.match_info['handle'])

    app.on_cleanup.append(close)
    app.router.add_get('/health', health, allow_head=False)
    app.router.add_get('/v1/status', status, allow_head=False)
    key = r'{id:[1-9][0-9]{0,11}}'
    for route in ('snapshot', 'courses', 'courses/' + key, 'events'):
        app.router.add_get('/v1/' + route, read, allow_head=False)
    for route in ('grades', 'profile', 'calendar', 'notifications'):
        app.router.add_get('/v1/' + route, personal, name=route, allow_head=False)
    for route in ('grades', 'sections'):
        app.router.add_get('/v1/courses/' + key + '/' + route, course_detail,
                           name='sections' if route == 'sections' else 'report', allow_head=False)
    app.router.add_get('/v1/activities', listing, allow_head=False)
    app.router.add_get('/v1/activities/' + key, activity, allow_head=False)
    app.router.add_get('/v1/activities/' + key + r'/discussions/{discussion:[1-9][0-9]{0,11}}',
                       activity, allow_head=False)
    app.router.add_get(r'/v1/files/{handle:[A-Za-z0-9_-]{32}}', download, allow_head=False)
    return app
