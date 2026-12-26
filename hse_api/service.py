"""Authenticated, single-account read service. Snapshots exist only in memory."""
import asyncio
import hmac
import re
import time
from datetime import datetime, timezone

import httpx
from aiohttp import web

from .common import MOSCOW, SourceError
from .session import Reader
from .smartlms import LoginError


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

    async def get(self):
        async with self.lock:
            if self.locked:
                raise Unavailable('sign_in_required')
            if self.data and time.monotonic() < self.expires:
                return self.data
            if time.monotonic() < self.retry_at:
                raise Unavailable('upstream_unavailable')
            try:
                async with asyncio.timeout(120):
                    now = datetime.now(MOSCOW)
                    data = await self.reader.snapshot(now, self.data)
            except LoginError:
                self.locked = True
                self.data = self.checked = None
                await self.reader.close()
                raise Unavailable('sign_in_required') from None
            except (ValueError, LookupError, TypeError, httpx.HTTPError, httpx.InvalidURL, OSError):
                self.retry_at = time.monotonic() + 60
                await self.reader.close()
                raise Unavailable('upstream_unavailable') from None
            self.data = data
            self.checked = datetime.now(timezone.utc).isoformat(timespec='seconds')
            self.expires = time.monotonic() + self.ttl
            return data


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

    app.on_cleanup.append(close)
    app.router.add_get('/health', health, allow_head=False)
    app.router.add_get('/v1/status', status, allow_head=False)
    for route in ('snapshot', 'courses', r'courses/{id:[1-9][0-9]*}', 'events'):
        app.router.add_get('/v1/' + route, read, allow_head=False)
    return app
