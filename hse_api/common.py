from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo('Europe/Moscow')


class SourceError(ValueError):
    """Public-safe error. Never include raw URLs, cookies, forms or response bodies."""


class NotAvailable(SourceError):
    """The account cannot read this item or it no longer exists."""


class TooLarge(SourceError):
    """A download exceeded the byte limit."""


def normalize(value):
    return ' '.join(str(value).split()) if value is not None else ''
