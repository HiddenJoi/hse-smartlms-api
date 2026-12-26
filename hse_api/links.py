"""Boundaries for links returned by the LMS."""
import re
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .common import SourceError

LMS = 'https://edu.hse.ru'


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


def module_url(raw):
    if not raw or not isinstance(raw, str):
        return None
    try:
        target = checked_url(urljoin(LMS, raw))
        key = target.params.get('id', '')
        if re.fullmatch(r'/mod/[a-z0-9_]+/view\.php', target.path) and re.fullmatch('[0-9]{1,12}', key):
            return f'{LMS}{target.path}?id={key}'
    except (SourceError, ValueError, httpx.InvalidURL):
        pass
    return None


def file_url(raw, base=LMS):
    """Only cookie-authenticated pluginfile paths. Never forward a token from a link."""
    try:
        target = checked_url(urljoin(base, raw))
        path = target.path
        if (not re.fullmatch(r'/pluginfile\.php/[0-9]+/[a-zA-Z0-9_]+/[a-zA-Z0-9_]+/.+', path)
                or any(p in ('.', '..', '') for p in path.split('/')[1:])
                or re.search(r'[\\?#\x00-\x1f\x7f]', path) or unquote(path) != path
                or set(target.params) - {'forcedownload', 'preview', 'rev'}):
            return None
        return str(target.copy_with(query=None, fragment=None))
    except (SourceError, ValueError, httpx.InvalidURL):
        return None


def material_url(raw, base=LMS):
    """Return a navigable link as metadata only. External addresses are never fetched."""
    if not raw or len(raw) > 4096 or re.search(r'[\\\x00-\x20]', raw):
        return None
    try:
        url = urljoin(base, raw)
        target = httpx.URL(url)
        if (target.scheme not in ('http', 'https') or not target.host or target.userinfo
                or '@' in urlsplit(url).netloc or target.host == 'saml.hse.ru'
                or re.search(r'(?i)(sesskey|password|token|signature|access_key|authcode|[?&#]code=)',
                             unquote(url))):
            return None
        if target.host == 'edu.hse.ru':
            if target.path == '/course/view.php' and (key := positive(target.params.get('id'))):
                return f'{LMS}/course/view.php?id={key}'
            if target.path == '/mod/forum/discuss.php' and (key := positive(target.params.get('d'))):
                return f'{LMS}/mod/forum/discuss.php?d={key}'
            return module_url(url)
        return str(target)
    except (httpx.InvalidURL, ValueError):
        return None


def positive(value):
    return int(value) if re.fullmatch(r'[1-9][0-9]{0,11}', str(value)) else None


def activity_id(url):
    return positive(httpx.URL(url).params.get('id')) if url else None
