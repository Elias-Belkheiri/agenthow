"""Single-submission answer capture for the future confined Python worker.

No execution, native startup, or legacy-executor wiring. A trusted worker must
create a fresh capture for every submission and finalize it according to the
actual execution outcome. This interface is not a CPython security boundary.
"""

from agent_smith.sandbox.protocol import MAX_ANSWER_BYTES


class FinalAnswerCapture:
    """Capture once without stopping execution; publish only after success."""

    def __init__(self) -> None:
        self._answer: str | None = None
        self._finished = False

    def __call__(self, answer: str) -> None:
        if self._finished:
            raise RuntimeError('final_answer submission is finished')
        if self._answer is not None:
            raise RuntimeError('final_answer was already called')
        if type(answer) is not str:
            raise TypeError('final_answer requires a builtin string')
        if len(answer) > MAX_ANSWER_BYTES:
            raise ValueError('final_answer exceeds UTF-8 byte limit')
        try:
            data = answer.encode('utf-8')
        except UnicodeError as exc:
            raise ValueError('final_answer requires valid UTF-8') from exc
        if len(data) > MAX_ANSWER_BYTES:
            raise ValueError('final_answer exceeds UTF-8 byte limit')
        self._answer = answer

    def finish(self, *, succeeded: bool) -> str | None:
        """Seal the capture, returning no answer for an unsuccessful submission."""
        if self._finished:
            raise RuntimeError('final_answer submission is finished')
        if type(succeeded) is not bool:
            raise TypeError('succeeded must be a boolean')
        self._finished = True
        answer = self._answer if succeeded else None
        self._answer = None
        return answer
