import asyncio
from asgiref.sync import async_to_sync
from typing import Any, Coroutine

def run_async(coro: Coroutine) -> Any:
    """Run an async coroutine in a synchronous context.

    Uses asgiref.async_to_sync if an event loop is already running,
    otherwise uses asyncio.run().
    """
    try:
        asyncio.get_running_loop()
        # If we have a loop, use asgiref to run safely within it
        return async_to_sync(lambda: coro)()
    except RuntimeError:
        # No loop running, use the standard asyncio.run
        return asyncio.run(coro)
