"""Pure worker-helper tests, not native execution or CPython isolation tests."""

import pytest

from agent_smith.sandbox.final_answer import FinalAnswerCapture
from agent_smith.sandbox.protocol import MAX_ANSWER_BYTES


@pytest.mark.parametrize('answer', ['', 'done', 'x' * MAX_ANSWER_BYTES,
                                     '\U0001f642' * (MAX_ANSWER_BYTES // 4)])
def test_one_bounded_string_is_returned_after_success(answer):
    capture = FinalAnswerCapture()
    assert capture(answer) is None  # capture is not a control-flow event
    assert capture.finish(succeeded=True) == answer


@pytest.mark.parametrize('succeeded', [True, False])
def test_no_call_means_no_answer(succeeded):
    assert FinalAnswerCapture().finish(succeeded=succeeded) is None


def test_later_uncaught_error_suppresses_captured_answer():
    capture = FinalAnswerCapture()
    capture('not successful')
    assert capture.finish(succeeded=False) is None


def test_caught_repeated_call_keeps_first_answer():
    capture = FinalAnswerCapture()
    capture('first')
    with pytest.raises(RuntimeError, match='already'):
        capture('second')
    assert capture.finish(succeeded=True) == 'first'


def test_uncaught_repeated_call_suppresses_answer():
    capture = FinalAnswerCapture()
    capture('first')
    try:
        capture('second')
    except RuntimeError:
        assert capture.finish(succeeded=False) is None
    else:
        pytest.fail('second call did not fail')


class Hostile:
    def __str__(self):
        pytest.fail('coercion must not run')

    def __repr__(self):
        return '<hostile fixture>'


class StringSubclass(str):
    def encode(self, *args, **kwargs):
        pytest.fail('subclass encoder must not run')

    def __len__(self):
        pytest.fail('subclass length must not run')


@pytest.mark.parametrize('answer', [None, 1, True, b'answer', ['answer'],
                                     Hostile(), StringSubclass('answer')],
                         ids=['none', 'integer', 'bool', 'bytes', 'list',
                              'hostile-object', 'str-subclass'])
def test_non_builtin_strings_are_rejected_without_capture(answer):
    capture = FinalAnswerCapture()
    with pytest.raises(TypeError, match='string'):
        capture(answer)
    capture('valid after caught invalid call')
    assert capture.finish(succeeded=True) == 'valid after caught invalid call'


@pytest.mark.parametrize('answer', ['x' * (MAX_ANSWER_BYTES + 1),
                                     '\U0001f642' * (MAX_ANSWER_BYTES // 4) + 'x',
                                     '\ud800'])
def test_oversized_or_invalid_utf8_is_not_captured(answer):
    capture = FinalAnswerCapture()
    with pytest.raises(ValueError):
        capture(answer)
    assert capture.finish(succeeded=True) is None


@pytest.mark.parametrize('succeeded', [True, False])
def test_finalization_seals_even_an_empty_capture(succeeded):
    capture = FinalAnswerCapture()
    assert capture.finish(succeeded=succeeded) is None
    with pytest.raises(RuntimeError, match='finished'):
        capture('too late')
    with pytest.raises(RuntimeError, match='finished'):
        capture.finish(succeeded=True)


@pytest.mark.parametrize('succeeded', [True, False])
def test_old_callback_cannot_affect_next_submission(succeeded):
    old = FinalAnswerCapture()
    old('previous')
    old.finish(succeeded=succeeded)
    current = FinalAnswerCapture()
    with pytest.raises(RuntimeError):
        old('stale')
    current('current')
    assert current.finish(succeeded=True) == 'current'


@pytest.mark.parametrize('value', [None, 0, 1, 'yes'])
def test_finish_requires_exact_success_boolean(value):
    capture = FinalAnswerCapture()
    capture('answer')
    with pytest.raises(TypeError):
        capture.finish(succeeded=value)
    assert capture.finish(succeeded=True) == 'answer'
