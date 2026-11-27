"""Fail-fast report bookkeeping only; these tests never execute candidates."""

import pytest
from pydantic import ValidationError


def report(**overrides):
    from agent_smith.mbpp.contracts import MBPPTestReport
    fields = dict(status='passed', total=3, passed=3, failed=0, errored=0, not_run=0)
    return MBPPTestReport(**(fields | overrides))


def test_verified_pass_requires_nonempty_all_passed_tests():
    assert report().status == 'passed'
    with pytest.raises(ValidationError):
        report(total=0, passed=0)
    with pytest.raises(ValidationError):
        report(passed=2, not_run=1)
    assert report(status='unverified', total=0, passed=0).status == 'unverified'
    with pytest.raises(ValidationError):
        report(status='unverified')


@pytest.mark.parametrize('field', ['total', 'passed', 'failed', 'errored', 'not_run'])
@pytest.mark.parametrize('value', [-1, True, '0', 1.5, float('inf')])
def test_counters_are_strict_nonnegative_bounded_integers(field, value):
    with pytest.raises(ValidationError):
        report(**{field: value})


def test_total_sum_and_fail_fast_invariants():
    with pytest.raises(ValidationError):
        report(total=4)
    for fields in [dict(status='failed', passed=0, failed=2, not_run=1, test_index=2),
                   dict(status='error', passed=0, failed=1, errored=1, not_run=1, test_index=2,
                        error_code='test_error')]:
        with pytest.raises(ValidationError):
            report(**fields)


def test_assertion_failure_is_exactly_one_failed_test_with_one_based_index():
    observation = report(status='failed', passed=1, failed=1, not_run=1,
                         test_index=2, failure_details=['assertion failed'])
    assert observation.test_index == 2
    assert observation.not_run == 1
    for fields in [dict(failed=0, not_run=2), dict(test_index=None), dict(test_index=1),
                   dict(errored=1, not_run=0)]:
        with pytest.raises(ValidationError):
            report(**(dict(status='failed', passed=1, failed=1, not_run=1, test_index=2) | fields))


def test_execution_error_and_load_error_have_distinct_counter_semantics():
    assert report(status='error', passed=1, errored=1, not_run=1,
                  test_index=2, error_code='test_error').errored == 1
    load_error = report(status='error', passed=0, not_run=3, error_code='candidate_load_error')
    assert load_error.test_index is None and load_error.not_run == load_error.total
    assert report(status='error', passed=0, not_run=3, error_code='import_load_error').not_run == 3
    for fields in [dict(passed=1, not_run=2), dict(test_index=1), dict(errored=1, not_run=2),
                   dict(error_code=None), dict(error_code='test_error')]:
        with pytest.raises(ValidationError):
            report(**(dict(status='error', passed=0, not_run=3,
                           error_code='candidate_load_error') | fields))


def test_timeout_records_interrupted_test_as_not_completed_never_passed():
    observation = report(status='timeout', passed=1, not_run=2,
                         test_index=2, error_code='deadline_exceeded')
    assert observation.not_run == 2
    assert report(status='timeout', passed=0, not_run=3,
                  error_code='deadline_exceeded').test_index is None  # timeout during load
    for fields in [dict(test_index=1), dict(passed=3, not_run=0, test_index=None),
                   dict(failed=1, not_run=1), dict(test_index=None, passed=1, not_run=2)]:
        with pytest.raises(ValidationError):
            report(**(dict(status='timeout', passed=1, not_run=2, test_index=2,
                           error_code='deadline_exceeded') | fields))


def test_infrastructure_error_can_preserve_completed_passes_but_not_claim_success():
    assert report(status='infrastructure_error', passed=1, not_run=2,
                  error_code='disconnected').passed == 1
    with pytest.raises(ValidationError):
        report(status='infrastructure_error', error_code='disconnected')
    with pytest.raises(ValidationError):
        report(status='infrastructure_error', passed=0, not_run=3)


@pytest.mark.parametrize('overrides', [
    {'truncated': 1}, {'test_index': True}, {'test_index': 0}, {'test_index': 4},
    {'error_code': 'spaces not machine readable'}, {'error_code': 'x' * 65},
    {'failure_details': ['x', 'y']}, {'stdout': 'é' * 32769},
    {'stdout': 'a' * 40000, 'stderr': 'b' * 30000},
    {'failure_details': ['x' * 65537]}, {'extra': 'forbidden'},
    {'status': 'passed', 'test_index': 1}, {'error_code': 'unexpected'},
    {'failure_details': ['a passing test cannot have a failure']},
])
def test_bounded_diagnostics_and_semantically_consistent_status(overrides):
    with pytest.raises(ValidationError):
        report(**overrides)


def test_diagnostics_are_copied_frozen_bounded_and_round_trip():
    from agent_smith.mbpp.contracts import MBPPTestReport
    details = ['assertion failure']
    observation = report(status='failed', passed=0, failed=1, not_run=2, test_index=1,
                         stdout='x' * 100, stderr='err', failure_details=details, truncated=True)
    details[0] = 'mutated'
    assert observation.failure_details == ('assertion failure',)
    with pytest.raises(ValidationError):
        observation.passed = 3
    assert MBPPTestReport.model_validate_json(observation.model_dump_json()) == observation
    assert report(stdout='é' * 32768).stdout == 'é' * 32768
