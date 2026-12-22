"""Bound blocking work without leaving an unbounded queue at interpreter exit."""
from concurrent.futures import Future
from contextvars import copy_context
from threading import BoundedSemaphore, Thread


class BoundedWorkers:
    """A stuck OS operation retains its slot, even after its caller stops waiting."""

    def __init__(self, name, limit):
        self.name = name
        self.slots = BoundedSemaphore(limit)

    def submit(self, operation, *args, **kwargs):
        if not self.slots.acquire(blocking=False):
            raise TimeoutError("Нет свободных обработчиков запроса.")
        result = Future()
        context = copy_context()

        def run():
            try:
                if result.set_running_or_notify_cancel():
                    try:
                        value = context.run(operation, *args, **kwargs)
                    except BaseException as exc:
                        result.set_exception(exc)
                    else:
                        result.set_result(value)
            finally:
                self.slots.release()

        try:
            Thread(target=run, daemon=True, name=self.name).start()
        except BaseException:
            self.slots.release()
            raise
        return result
