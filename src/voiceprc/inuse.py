"""A client that may be replaced while requests use it: new settings apply at once, without cutting
what is in progress.

    clients = InUse(AxlClient(...))
    async with clients.use() as axl:   # each request, from its start to its end
        ...
    old, clients = clients, InUse(AxlClient(...))
    await old.retire()                 # closed now, or at the end of the last request that uses it
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Generic, Protocol, TypeVar


class Closable(Protocol):
    async def aclose(self) -> None: ...


T = TypeVar("T", bound=Closable)


class InUse(Generic[T]):
    def __init__(self, thing: T) -> None:
        self.thing = thing
        self._uses = 0
        self._retired = False

    @asynccontextmanager
    async def use(self) -> AsyncIterator[T]:
        self._uses += 1
        try:
            yield self.thing
        finally:
            self._uses -= 1
            if self._retired and not self._uses:
                await self.thing.aclose()

    async def retire(self) -> None:
        """Replaced: nobody starts to use it any more."""
        self._retired = True
        if not self._uses:
            await self.thing.aclose()
