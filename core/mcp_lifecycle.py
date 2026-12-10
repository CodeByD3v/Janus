"""Keep ADK's AnyIO stdio session enter and exit in the same task."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from google.adk.tools.mcp_tool import MCPToolset
from google.adk.tools.mcp_tool.mcp_session_manager import MCPSessionManager, StdioConnectionParams
from mcp import ClientSession


@dataclass(frozen=True)
class _Lifetime:
    ready: asyncio.Future[ClientSession]
    stop: asyncio.Event
    owner: asyncio.Task[None]


def _observe_startup(future: asyncio.Future[ClientSession]) -> None:
    # A caller may time out while the owner is still starting the subprocess.
    # Read a late exception even if no waiter remains. Awaiters still see it.
    if not future.cancelled():
        future.exception()


class _OwnedSessionManager(MCPSessionManager):
    """Give a session a lifetime independent of any individual model call.

    ADK 1.3.0 enters the stdio and client-session cancel scopes in
    create_session(). Closing from a different task can cancel the review
    before its terminal state is persisted. Tool calls share the session,
    while only the owner enters and closes its contexts.
    """

    def __init__(self, connection_params: StdioConnectionParams) -> None:
        super().__init__(connection_params=connection_params)
        self._lifetime: _Lifetime | None = None
        self._lifecycle_lock = asyncio.Lock()

    async def _own_session(self, ready: asyncio.Future[ClientSession], stop: asyncio.Event) -> None:
        try:
            ready.set_result(await super().create_session())
            await stop.wait()
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as exc:
            if ready.done():
                raise
            ready.set_exception(exc)
        finally:
            await super().close()

    async def create_session(self) -> ClientSession:
        async with self._lifecycle_lock:
            lifetime = self._lifetime
            if lifetime is None or lifetime.owner.done():
                ready = asyncio.get_running_loop().create_future()
                ready.add_done_callback(_observe_startup)
                stop = asyncio.Event()
                owner = asyncio.create_task(self._own_session(ready, stop), name="janus-mcp-session")
                lifetime = self._lifetime = _Lifetime(ready, stop, owner)
        return await asyncio.shield(lifetime.ready)

    async def close(self) -> None:
        async with self._lifecycle_lock:
            lifetime = self._lifetime
            if lifetime is None:
                return
            lifetime.stop.set()
            # A closed or canceled owner must not inject cancellation into
            # the debate awaiting cleanup. Shield keeps teardown in the owner.
            await asyncio.shield(asyncio.gather(lifetime.owner, return_exceptions=True))
            self._lifetime = None


class OwnedStdioToolset(MCPToolset):
    """Use ADK's discovery, schema conversion, and role filters as usual."""

    def __init__(self, connection_params: StdioConnectionParams, tool_filter: list[str]) -> None:
        super().__init__(connection_params=connection_params, tool_filter=tool_filter)
        # ADK 1.3.0 has no public hook for supplying its session manager.
        self._mcp_session_manager = _OwnedSessionManager(connection_params)

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self._session = None
