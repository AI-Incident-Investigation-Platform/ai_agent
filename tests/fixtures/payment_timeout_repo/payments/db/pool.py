import asyncio
from contextlib import asynccontextmanager


class DemoPool:
    def __init__(self, capacity: int):
        self.slots = asyncio.Semaphore(capacity)
        self.checked_out = 0

    @asynccontextmanager
    async def acquire(self, *, timeout: float):
        async with asyncio.timeout(timeout):
            await asyncio.sleep(0.035)
            await self.slots.acquire()
        self.checked_out += 1
        try:
            yield
        finally:
            self.checked_out -= 1
            self.slots.release()
