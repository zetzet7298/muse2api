"""Gateway: runs driver calls on pooled accounts with automatic failover."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from typing import TypeVar

from ..accounts.model import Account
from ..accounts.pool import AccountPool, Lease
from ..drivers.base import ChatRequest, ImageRequest, MediaResult, MuseDriver, VideoRequest
from ..errors import UpstreamError
from .request_log import note_account

log = logging.getLogger(__name__)
T = TypeVar("T")

_ANONYMOUS = Account(id="anonymous", label="driver without accounts")


class Gateway:
    def __init__(self, pool: AccountPool, driver: MuseDriver, *, max_failover: int = 2) -> None:
        self.pool = pool
        self.driver = driver
        self.max_failover = max_failover

    @asynccontextmanager
    async def _lease(self, exclude: list[str], hint: str | None, kind: str | None = None,
                     only: str | None = None,
                     timeout: float | None = None) -> AsyncIterator[Lease]:
        if not self.driver.requires_account and not self.pool.all():
            note_account(_ANONYMOUS.id)
            yield Lease(_ANONYMOUS)
            return
        async with self.pool.lease(exclude=exclude, hint=hint, kind=kind, only=only,
                                   timeout=timeout) as lease:
            note_account(lease.account.id)
            yield lease

    def _should_retry(self, exc: UpstreamError, attempt: int, tried: list[str],
                      kind: str | None = None) -> bool:
        # With no other account to switch to, a retry would only replace the real
        # error with "no usable account in pool".
        return (exc.retryable and attempt < self.max_failover
                and self.pool.has_alternative(tried, kind))

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]:
        tried: list[str] = []
        for attempt in range(self.max_failover + 1):
            async with self._lease(tried, req.conversation_hint) as lease:
                emitted = False
                try:
                    async for delta in self.driver.chat_stream(lease.account, req):
                        emitted = True
                        yield delta
                    return
                except UpstreamError as exc:
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    # Once text reached the client we cannot transparently switch accounts.
                    if emitted or not self._should_retry(exc, attempt, tried):
                        raise
                    log.warning("chat failed on %s (%s), failing over", lease.account.id, exc)

    async def _run(self, fn: Callable[[Account], Awaitable[T]], hint: str | None = None,
                   kind: str | None = None, exclude: Iterable[str] = (), failover: bool = True,
                   only: str | None = None, timeout: float | None = None) -> T:
        tried: list[str] = list(exclude)
        for attempt in range((self.max_failover if failover else 0) + 1):
            # ``only`` pins the first attempt; a failover has to look elsewhere.
            async with self._lease(tried, hint, kind, only=only if attempt == 0 else None,
                                   timeout=timeout) as lease:
                try:
                    return await fn(lease.account)
                except UpstreamError as exc:
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    if not self._should_retry(exc, attempt, tried, kind):
                        raise
                    log.warning("call failed on %s (%s), failing over", lease.account.id, exc)
        raise AssertionError("unreachable")

    async def generate_image(self, req: ImageRequest, *, exclude: Iterable[str] = (),
                             failover: bool = True, only: str | None = None,
                             timeout: float | None = None) -> list[MediaResult]:
        """Generate on a pooled account.

        ``only`` pins the job to one account so a batch can keep an even split; it
        waits there for a free slot instead of jumping to a less busy account.
        ``failover=False`` refuses to move to another account when that one fails.
        """
        return await self._run(lambda acc: self.driver.generate_image(acc, req),
                               exclude=exclude, failover=failover, only=only, timeout=timeout)

    async def generate_video(self, req: VideoRequest) -> MediaResult:
        return await self._run(lambda acc: self.driver.generate_video(acc, req), kind="video")
