"""What a printer answered to the last thing it was asked (OPHQ-347, OPHQ-349).

The clients send from their own loop and return at once, so "sent" is all a
caller knew. A client that hears an answer keeps it here, and whoever asked can
wait for it a moment. A route that sends something is marked with
``tells_a_refusal``: every answer its command waits for is read before it says
that it worked (OPHQ-340 to 342).
"""

import asyncio
import functools
import time
from concurrent.futures import Future
from contextvars import ContextVar

from fastapi import HTTPException

#: How long a route waits for a printer's answer. One that says nothing by then has taken it, as far as anybody knows.
ANSWER_SECONDS = 2.5


class Answer(Future):
    """What a printer will say to one command: None for a yes, else the reason for its no."""

    def __init__(self, patience: float = ANSWER_SECONDS, wanted: bool = False) -> None:
        super().__init__()
        #: How long a route waits for it. 0 for one that takes far longer than anybody waits.
        self.patience = patience
        #: Somebody pressed a button, not the engine by itself.
        self.wanted = wanted


# The answers asked for while a marked route runs.
_waiting: ContextVar[list[Answer] | None] = ContextVar("printer_answers", default=None)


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


def why_not(status_code: int) -> str | None:
    """What a web answer to a command says, in words. None for a yes."""
    if status_code < 400:
        return None
    if status_code in (401, 403):
        return "it does not accept the key saved for it"
    if status_code in (404, 409):
        return "it can't do that right now"
    return f"it answered with error {status_code}"


def tells_a_refusal(route):
    """A route that answers 409 with the printer's own reason when the printer does not do what it was sent."""

    @functools.wraps(route)
    async def told(*args, **kwargs):
        answers: list[Answer] = []
        mark = _waiting.set(answers)
        try:
            done = await route(*args, **kwargs)
        finally:
            _waiting.reset(mark)
        answers = [a for a in answers if a.patience > 0]
        end = time.monotonic() + max([a.patience for a in answers], default=0)
        for answer in answers:
            if why := await heard(answer, max(0.05, end - time.monotonic())):
                raise HTTPException(409, f"The printer did not do it: {why}")
        return done

    return told


class Answers:
    """For a client that hears what the printer says to a command."""

    _control_answer: Answer | None = None

    def _asked(self, patience: float = ANSWER_SECONDS) -> Answer:
        waiting = _waiting.get()
        self._control_answer = answer = Answer(patience, wanted=waiting is not None)
        if waiting is not None:
            waiting.append(answer)
        return answer

    async def control_refused(self, timeout: float = 5.0) -> str | None:
        if self._control_answer is not None and self._control_answer.patience == 0:
            return None
        return await heard(self._control_answer, timeout)
