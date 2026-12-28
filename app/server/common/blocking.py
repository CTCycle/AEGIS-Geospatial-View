from __future__ import annotations

import asyncio
from collections.abc import Callable


###############################################################################
async def run_blocking[**P, T](
    function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run a blocking call in a worker thread without stalling the event loop.

    A thread cannot be interrupted, so a caller cancelled meanwhile waits for
    the call to end first. A database write is then finished, never still under
    way, when whatever follows the cancellation runs. A plain read has nothing to
    finish: use asyncio.to_thread for it, which a cancelled caller leaves at once.
    """

    call = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(call)
    except asyncio.CancelledError:
        while not call.done():
            try:
                await asyncio.wait({call})
            except asyncio.CancelledError:
                continue
        if not call.cancelled():
            call.exception()
        raise
