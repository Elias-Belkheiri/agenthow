"""Bounded fail-fast observations, not an implementation of test execution.

Indices are one-based. Completed assertions form a prefix; an interrupted test
is identified by test_index but remains in not_run (not completed). Load errors
happen before that prefix. Diagnostics are rejected when oversized: producers
must truncate explicitly and set truncated, never silently lose bookkeeping.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_REPORT_OUTPUT_BYTES = 65536
Counter = Annotated[int, Field(ge=0, le=2**63 - 1)]
TestIndex = Annotated[int, Field(ge=1, le=2**63 - 1)]
ErrorCode = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')]


class MBPPTestReport(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', frozen=True, validate_default=True)

    status: Literal['passed', 'failed', 'error', 'timeout', 'unverified', 'infrastructure_error']
    total: Counter
    passed: Counter
    failed: Counter
    errored: Counter
    not_run: Counter
    stdout: str = ''
    stderr: str = ''
    failure_details: tuple[str, ...] = Field(default=(), max_length=1)
    truncated: bool = False
    test_index: TestIndex | None = None
    error_code: ErrorCode | None = None

    @field_validator('failure_details', mode='before')
    @classmethod
    def copy_details(cls, value):
        if type(value) in (list, tuple):
            return tuple(value)
        raise ValueError('failure_details must be a list or tuple')

    @model_validator(mode='after')
    def consistent_report(self):
        if self.total != self.passed + self.failed + self.errored + self.not_run:
            raise ValueError('total must equal passed + failed + errored + not_run')
        if self.failed + self.errored > 1:
            raise ValueError('fail-fast permits at most one failed or errored test')
        try:
            size = sum(len(text.encode('utf-8'))
                       for text in (self.stdout, self.stderr, *self.failure_details))
        except UnicodeError:
            raise ValueError('diagnostics must be valid UTF-8') from None
        if size > MAX_REPORT_OUTPUT_BYTES:
            raise ValueError('combined diagnostics exceed byte limit')
        if self.test_index is not None and self.test_index > self.total:
            raise ValueError('test_index exceeds total')

        if self.status == 'passed':
            if not self.total or self.passed != self.total:
                raise ValueError('verified pass requires nonempty tests all passed')
            self._no_failure_metadata()
        elif self.status == 'unverified':
            if self.total != 0:
                raise ValueError('unverified is reserved for an empty test set')
            self._no_failure_metadata()
        elif self.status == 'failed':
            if (self.failed != 1 or self.errored or self.test_index != self.passed + 1
                    or self.error_code not in (None, 'assertion_failed')):
                raise ValueError('failed requires the first failed assertion index')
        elif self.status == 'error':
            if self.error_code in ('candidate_load_error', 'import_load_error'):
                if (self.passed or self.failed or self.errored or self.test_index is not None
                        or self.not_run != self.total):
                    raise ValueError('load errors leave every test not_run')
            elif (self.error_code != 'test_error' or self.errored != 1 or self.failed
                  or self.test_index != self.passed + 1):
                raise ValueError('test error requires the first errored assertion index')
        else:  # timeout or infrastructure_error: no fabricated completed test
            if self.error_code is None or self.failed or self.errored:
                raise ValueError('interruption requires an error code and no failed/errored assertion')
            if self.total and self.not_run == 0:
                raise ValueError('interruption must leave tests not completed')
            if self.test_index is not None:
                if self.test_index != self.passed + 1 or not self.not_run:
                    raise ValueError('interrupted test belongs to not_run after the passed prefix')
            elif self.status == 'timeout' and self.passed:
                raise ValueError('timeout after completed tests must identify the interrupted test')
        return self

    def _no_failure_metadata(self) -> None:
        if self.test_index is not None or self.error_code is not None or self.failure_details:
            raise ValueError('passed/unverified cannot contain failure metadata')
