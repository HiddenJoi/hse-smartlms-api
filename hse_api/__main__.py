import argparse
import logging
import os
import secrets
from pathlib import Path

from aiohttp import web
from dotenv import load_dotenv

from .common import SourceError
from .service import create_app
from .smartlms import Credentials


def main():
    cli = argparse.ArgumentParser(description='Personal read-only HSE SmartLMS service')
    cli.add_argument('command', choices=('serve', 'key'), nargs='?', default='serve')
    cli.add_argument('--env-file', type=Path, default=Path('.env'))
    args = cli.parse_args()
    if args.command == 'key':
        print(secrets.token_urlsafe(36))
        return 0
    # Never walk up into a parent project's environment.
    load_dotenv(args.env_file, interpolate=False)
    for name in ('httpx', 'httpcore'):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        host = os.getenv('HSE_API_HOST', '127.0.0.1')
        port = int(os.getenv('HSE_API_PORT', '8083'))
        ttl = int(os.getenv('HSE_API_TTL', '1800'))
        if not 1 <= port <= 65535:
            raise ValueError
        app = create_app(Credentials.configured(), os.getenv('HSE_API_TOKEN', ''), ttl=ttl)
    except SourceError as exc:
        cli.error(str(exc))
    except ValueError:
        cli.error('Проверь HSE_API_PORT и HSE_API_TTL')
    web.run_app(app, host=host, port=port, access_log=None)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
