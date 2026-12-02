"""Cancel a silent async feed so its owner can reconnect without a service restart."""

import asyncio
import time


async def watch_stream(stream, last_received, *, timeout=180, poll=10, clock=time.time):
    # Wall clock deliberately includes laptop suspend time on Linux.
    task = asyncio.create_task(stream)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll)
            if done:
                return task.result()
            if clock() - last_received() > timeout:
                raise TimeoutError('Tibber live measurements silent for more than 180 seconds')
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
