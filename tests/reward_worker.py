"""Helpers for exercising the real reward worker with a finite test queue."""

import asyncio


# Regeneration can take ten sequential FULL SQLite commits. This is a hang
# guard for CI, not a latency requirement for the filesystem or the bot.
REWARD_TIMEOUT = 30


async def wait_for_rewards(queue, worker):
    """Wait for task_done on every reward, surfacing worker failures immediately."""
    drained = asyncio.create_task(queue.join())
    try:
        done, _ = await asyncio.wait(
            (worker, drained), timeout=REWARD_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
        if worker in done:
            await worker
            raise AssertionError("Reward worker exited unexpectedly")
        if not done:
            raise TimeoutError(f"Reward queue did not drain within {REWARD_TIMEOUT}s: {worker!r}")
        await drained
    finally:
        drained.cancel()
        await asyncio.gather(drained, return_exceptions=True)


async def run_reward_worker(instance, writer, queue):
    worker = asyncio.create_task(instance.worker(writer, queue))
    try:
        await wait_for_rewards(queue, worker)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
