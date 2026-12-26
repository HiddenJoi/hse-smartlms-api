"""Owner's SmartLMS reader. Only the regular HSE sign-in flow and read operations."""
import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from hashlib import sha256
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .common import MOSCOW, SourceError, normalize

LMS = 'https://edu.hse.ru'
SSO = 'https://saml.hse.ru'
LOGIN = '/realms/hse/login-actions/authenticate'
CALLBACK = '/auth/oidckc/'
READS = frozenset(('core_course_get_enrolled_courses_by_timeline_classification',
                   'core_calendar_get_action_events_by_timesort'))


class LoginError(SourceError):
    """Stop until the operator fixes sign-in, never repeatedly submit a rejected password."""


class SessionExpired(LoginError):
    """A previously working read session has expired. One fresh login is permitted."""


@dataclass(frozen=True)
class Credentials:
    login: str = field(repr=False)
    password: str = field(repr=False)

    @classmethod
    def configured(cls):
        name, secret = os.getenv('HSE_LOGIN', '').strip(), os.getenv('HSE_PASSWORD', '')
        if not name and not secret:
            return None
        if not name or not secret:
            raise LoginError('Для SmartLMS нужны обе переменные HSE_LOGIN и HSE_PASSWORD')
        return cls(name, secret)

    @property
    def account(self):
        return sha256(self.login.casefold().encode()).hexdigest()


def checked_url(url, *, sso=False):
    try:
        parsed = httpx.URL(url)
        origins = ('edu.hse.ru', 'saml.hse.ru') if sso else ('edu.hse.ru',)
        if (parsed.scheme == 'https' and parsed.host in origins and parsed.port in (None, 443)
                and not parsed.userinfo and '@' not in urlsplit(url).netloc and '\\' not in url
                and not re.search(r'[\x00-\x20]', url)):
            return parsed
    except (httpx.InvalidURL, ValueError):
        pass
    raise SourceError('SmartLMS вернул недопустимый адрес')


class SmartLMS:
    """Do not share this cookie jar with file hosting, Telegram or OpenAI."""
    def __init__(self, credentials, *, transport=None):
        self.credentials = credentials
        self._http = httpx.AsyncClient(transport=transport, timeout=24, follow_redirects=False, trust_env=False,
                                       headers={'User-Agent': 'HSE-SmartLMS-API/0.1'})
        self._key = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._http.aclose()

    async def _request(self, url, *, sso=False, form=None, payload=None, limit=6_000_000):
        for _ in range(12):
            target = checked_url(url, sso=sso)
            method = 'GET' if form is None and payload is None else 'POST'
            async with self._http.stream(method, target, data=form, json=payload) as response:
                if response.is_redirect and response.headers.get('location'):
                    if method == 'POST' and response.status_code in (307, 308):
                        raise SourceError('Неожиданная переадресация формы ВШЭ')
                    url = urljoin(str(target), response.headers['location'])
                    if self._key and not sso:
                        redirect = checked_url(url, sso=True)
                        if redirect.host == 'saml.hse.ru' or redirect.path.startswith(('/login/', '/auth/')):
                            raise SessionExpired('Сессия SmartLMS истекла')
                        raise SourceError('Неожиданный переход при чтении SmartLMS')
                    form = payload = None
                    continue
                if self._key and response.status_code == 401:
                    raise SessionExpired('Сессия SmartLMS истекла')
                if self._key and response.status_code == 403 and target.path == '/course/view.php':
                    raise SourceError('Нет доступа к курсу SmartLMS')
                if response.status_code in (401, 403):
                    raise LoginError('SmartLMS отклонил доступ')
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise SourceError('Превышен размер ответа SmartLMS')
                return target, bytes(data)
        raise SourceError('Слишком много переходов при входе в SmartLMS')

    async def login(self):
        self._key = None
        target, html = await self._request(LMS + CALLBACK, sso=True)
        if target.host == 'saml.hse.ru':
            if target.path != '/realms/hse/protocol/openid-connect/auth':
                raise LoginError('Изменился адрес входа ВШЭ')
            state = target.params.get('state')
            if not state:
                raise LoginError('ВШЭ не передала идентификатор запроса входа')
            page = BeautifulSoup(html, 'html.parser')
            form = page.find('form', method=re.compile('^post$', re.I))
            if not form or not form.select_one('input[name=username]') or not form.select_one('input[name=password]'):
                raise LoginError('Форма ВШЭ требует ручного входа')
            action = checked_url(urljoin(str(target), form.get('action', '')), sso=True)
            if action.host != 'saml.hse.ru' or action.path != LOGIN:
                raise LoginError('Неизвестный адрес формы ВШЭ')
            fields = {i['name']: i.get('value', '') for i in form.select('input[type=hidden][name]')}
            fields.update(username=self.credentials.login, password=self.credentials.password)
            target, html = await self._request(str(action), sso=True, form=fields)
            if target.host == 'saml.hse.ru':
                page = BeautifulSoup(html, 'html.parser')
                form = page.find('form', method=re.compile('^post$', re.I))
                if not form or not form.select_one('input[name=code][type=hidden]'):
                    if page.select_one('input[name=otp], input[autocomplete=one-time-code], #kc-otp-login-form'):
                        raise LoginError('ВШЭ требует второй фактор. Автоматический вход остановлен.')
                    raise LoginError('ВШЭ не завершила вход. Проверь учётные данные или дополнительное подтверждение.')
                action = checked_url(urljoin(str(target), form.get('action', '')))
                result = {i['name']: i.get('value', '') for i in form.select('input[type=hidden][name]')}
                if action.path != CALLBACK or not state or result.get('state') != state:
                    raise LoginError('Не удалось проверить ответ авторизации ВШЭ')
                target, html = await self._request(str(action), form=result)
        if target.host != 'edu.hse.ru' or target.path.startswith('/login/'):
            raise LoginError('Вход в SmartLMS не подтверждён')
        self._session(html)

    def _session(self, html):
        key = re.search(rb'"sesskey"\s*:\s*"([A-Za-z0-9]+)"', html)
        if not key or re.search(rb'"userid"\s*:\s*0\b', html) or b'notloggedin' in html:
            raise LoginError('Нет активной сессии SmartLMS')
        self._key = key[1].decode()

    async def _read(self, method, **arguments):
        if method not in READS or not self._key:
            raise SourceError('Чтение SmartLMS недоступно')
        url = f'{LMS}/lib/ajax/service.php?sesskey={self._key}&info={method}'
        target, body = await self._request(url, payload=[{'index': 0, 'methodname': method, 'args': arguments}])
        if target.path != '/lib/ajax/service.php':
            raise SessionExpired('Сессия SmartLMS истекла')
        try:
            records = json.loads(body)
            if not isinstance(records, list) or len(records) != 1:
                raise SourceError('Неожиданный формат SmartLMS')
            result = records[0]
            if result.get('error') and (result.get('exception') or {}).get('errorcode') in (
                    'invalidsesskey', 'requireloginerror', 'sessionerror', 'servicerequireslogin'):
                raise SessionExpired('Сессия SmartLMS истекла')
            if result.get('error') or not isinstance(result.get('data'), dict):
                raise SourceError('SmartLMS не вернул учебные данные')
            return result['data']
        except (TypeError, AttributeError, json.JSONDecodeError) as exc:
            raise SourceError('Неожиданный формат SmartLMS') from exc

    async def courses(self):
        found = {}
        offset = 0
        for _ in range(10):
            page = await self._read('core_course_get_enrolled_courses_by_timeline_classification',
                                    classification='all', limit=50, offset=offset, sort='fullname')
            rows = page.get('courses')
            if not isinstance(rows, list):
                raise SourceError('Не удалось прочитать список курсов SmartLMS')
            for course in rows:
                if (not isinstance(course, dict) or type(course.get('id')) is not int or course['id'] <= 0
                        or any(course.get(k) is not None and type(course[k]) is not int for k in ('startdate', 'enddate'))
                        or not isinstance(course.get('fullname'), str) or not course['fullname'].strip()):
                    raise SourceError('Неожиданная запись курса SmartLMS')
                cid = course['id']
                found[cid] = dict(id=cid, title=normalize(course['fullname'])[:300],
                                  url=f'{LMS}/course/view.php?id={cid}', start=course.get('startdate'),
                                  end=course.get('enddate'))
            following = page.get('nextoffset')
            if not rows or following in (None, 0, -1):
                return list(found.values())
            if type(following) is not int or following <= offset:
                raise SourceError('Ошибка постраничного чтения SmartLMS')
            offset = following
        raise SourceError('Слишком много курсов SmartLMS')

    async def _course_page(self, course_id):
        if type(course_id) is not int or course_id <= 0:
            raise SourceError('Проверь номер курса SmartLMS')
        target, html = await self._request(f'{LMS}/course/view.php?id={course_id}')
        if target.path != '/course/view.php' or target.params.get('id') != str(course_id):
            raise SourceError('Нет доступа к странице курса SmartLMS')
        return html

    async def events(self, now):
        events = {}
        params = {'timesortfrom': int(now.timestamp()), 'limitnum': 25}
        for _ in range(10):
            page = await self._read('core_calendar_get_action_events_by_timesort', **params)
            rows = page.get('events')
            if not isinstance(rows, list):
                raise SourceError('Неизвестный формат календаря SmartLMS')
            for event in rows:
                item = calendar_entry(event)
                if item:
                    events[item['id']] = item
            if len(rows) < params['limitnum']:
                return list(events.values())
            last = page.get('lastid')
            if type(last) is not int or last == params.get('aftereventid'):
                raise SourceError('Неполный ответ календаря SmartLMS')
            params['aftereventid'] = last
        raise SourceError('Слишком много событий SmartLMS')

    async def snapshot(self, now, previous=None):
        courses = await self.courses()
        events = await self.events(now)
        previous = {c['id']: c for c in (previous or {}).get('courses', [])}
        limit = asyncio.Semaphore(2)

        async def read(course):
            async with limit:
                old = previous.get(course['id'], {})
                try:
                    html = await self._course_page(course['id'])
                    course['activities'] = await asyncio.to_thread(course_activities, html)
                    course['checked'] = now.isoformat(timespec='seconds')
                except LoginError:
                    raise
                except (httpx.HTTPError, ValueError) as exc:
                    # Never reuse a course on an explicit loss of access.
                    if isinstance(exc, httpx.TransportError) or (
                            isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500):
                        course.update(activities=old.get('activities', []), checked=old.get('checked'))
                    else:
                        course['activities'] = []
                    course['stale'] = True
                await asyncio.sleep(.25)

        tasks = [asyncio.create_task(read(course)) for course in courses]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return dict(courses=courses, events=events)


def calendar_entry(event):
    """Action events have a sorting date. Only explicit close/due events are deadlines."""
    from datetime import datetime
    if not isinstance(event, dict) or not isinstance(event.get('course'), dict):
        raise SourceError('Неизвестный формат события SmartLMS')
    if not event.get('visible', True):
        return None
    course = event['course']
    when = event.get('timestart')
    if (type(event.get('id')) is not int or event['id'] <= 0 or type(course.get('id')) is not int
            or course['id'] <= 0 or not isinstance(event.get('name'), str) or not event['name'].strip()
            or type(when) is not int or not 0 < when < 4_102_444_800 or not event.get('name')):
        raise SourceError('Некорректное событие SmartLMS')
    url = module_url(event.get('url')) or module_url(event.get('viewurl'))
    event_type = event.get('eventtype')
    return dict(id=event['id'], title=normalize(event['name'])[:300], course_id=course['id'],
                subject=normalize(course.get('fullname'))[:300], kind=normalize(event_type)[:40],
                time=datetime.fromtimestamp(when, MOSCOW).isoformat(timespec='seconds'),
                due=event_type in ('due', 'close', 'submissionend', 'assessmentend'),
                url=url or f"{LMS}/calendar/view.php?view=day&time={when}")


def module_url(raw):
    if not raw or not isinstance(raw, str):
        return None
    try:
        target = checked_url(urljoin(LMS, raw))
        key = target.params.get('id', '')
        if re.fullmatch(r'/mod/[a-z0-9_]+/view\.php', target.path) and re.fullmatch('[0-9]{1,12}', key):
            return f'{LMS}{target.path}?id={key}'
    except (SourceError, ValueError):
        pass
    return None


def course_activities(html):
    page = BeautifulSoup(html, 'html.parser')
    content = page.select_one('#region-main .course-content, .course-content')
    if content is None:
        raise SourceError('Неизвестная разметка курса SmartLMS')
    for tag in content.select('script, style, .accesshide, .visually-hidden, .sr-only'):
        tag.decompose()
    activities = []
    for node in content.select('.activity'):
        name = node.select_one('.instancename, .activityname')
        anchor = node.select_one('.activityname a[href], a.aalink[href]')
        url = module_url(anchor['href']) if anchor else None
        if not name or not url:
            continue
        dates = node.select_one('.activity-dates, [data-region=activity-dates]')
        description = node.select_one('.activity-altcontent, .activity-description, .contentafterlink')
        section = node.find_parent(class_='section')
        heading = section.select_one('.sectionname, .section-title') if section else None
        activities.append(dict(title=normalize(name.get_text(' ', strip=True))[:300],
                               kind=urlsplit(url).path.split('/')[2], url=url,
                               section=normalize(heading.get_text(' ', strip=True))[:160] if heading else '',
                               dates=normalize(dates.get_text(' ', strip=True))[:500] if dates else '',
                               text=normalize(description.get_text(' ', strip=True))[:2400] if description else ''))
        if len(activities) > 1000:
            raise SourceError('Слишком много элементов курса SmartLMS')
    return activities
