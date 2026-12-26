from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo('Europe/Moscow')


class SourceError(ValueError):
    """Public-safe error. Never include raw URLs, cookies, forms or response bodies."""


def normalize(value):
    return ' '.join(str(value).split()) if value is not None else ''
