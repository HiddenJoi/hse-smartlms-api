"""One cookie jar per account, refreshed only for an expired read session."""
from contextlib import AsyncExitStack

from .smartlms import SmartLMS, SessionExpired


class Reader:
    def __init__(self, credentials, *, factory=SmartLMS):
        self.credentials = credentials
        self.factory = factory
        self.stack = AsyncExitStack()
        self.client = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        self.client = None
        await self.stack.aclose()

    async def login(self):
        await self.close()
        client = await self.stack.enter_async_context(self.factory(self.credentials))
        try:
            await client.login()
        except BaseException:
            await self.close()
            raise
        self.client = client

    async def snapshot(self, now, previous=None):
        return await self.read('snapshot', now, previous)

    async def read(self, method, *args):
        # Method names come only from the fixed service handlers.
        established = self.client is not None
        if not established:
            await self.login()
        try:
            return await getattr(self.client, method)(*args)
        except SessionExpired:
            if not established:
                raise
        await self.login()
        return await getattr(self.client, method)(*args)
