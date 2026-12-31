"""What a printer answered to the last thing it was asked (OPHQ-347, OPHQ-349).

The clients send from their own loop and return at once, so "sent" is all a
caller knew. A client that hears an answer keeps it here, and whoever asked can
wait for it a moment.
"""

import asyncio
from concurrent.futures import Future


def settle(answer: Future | None, said: str | None) -> None:
    """Note the answer: None for a yes (or nobody knows), else the reason for a no."""
    if answer is not None and not answer.done():
        answer.set_result(said)


async def heard(answer: Future | None, timeout: float) -> str | None:
    """Why the printer said no, in its own words. None when it did as asked, or hasn't said."""
    if answer is None:
        return None
    try:
        return await asyncio.wait_for(asyncio.wrap_future(answer), timeout)
    except (TimeoutError, asyncio.CancelledError):
        if (task := asyncio.current_task()) is not None and task.cancelling():
            raise
        return None


class Answers:
    """For a client that hears what the printer says to pause, resume and stop."""

    _control_answer: Future | None = None

    def _asked(self) -> Future:
        self._control_answer = Future()
        return self._control_answer

    async def control_refused(self, timeout: float = 5.0) -> str | None:
        return await heard(self._control_answer, timeout)
