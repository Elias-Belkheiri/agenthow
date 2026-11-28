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
@pytest.mark.parametrize('value', [-1, 2**63, True, '0', 1.5, float('inf')])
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


@pytest.mark.parametrize('total', [0, 3])
def test_test_load_error_is_pre_progress_not_a_candidate_or_assertion_failure(total):
    observation = report(status='error', total=total, passed=0, not_run=total,
                         error_code='test_load_error', failure_details=['invalid test source'])
    assert observation.status == 'error'
    assert observation.error_code == 'test_load_error'
    assert observation.passed == observation.failed == observation.errored == 0
    assert observation.not_run == total and observation.test_index is None


@pytest.mark.parametrize('code', ['candidate_load_error', 'import_load_error', 'test_load_error'])
@pytest.mark.parametrize('overrides', [
    dict(passed=1, not_run=2), dict(test_index=1), dict(failed=1, not_run=2),
    dict(errored=1, not_run=2),
])
def test_load_errors_cannot_count_or_identify_an_assertion(code, overrides):
    with pytest.raises(ValidationError):
        report(**(dict(status='error', passed=0, not_run=3, error_code=code) | overrides))


@pytest.mark.parametrize('overrides', [
    dict(passed=0, not_run=3), dict(passed=1, errored=1, not_run=1, test_index=2),
    dict(total=0, passed=0),
])
def test_unknown_error_code_cannot_bypass_load_or_test_error_semantics(overrides):
    with pytest.raises(ValidationError):
        report(status='error', error_code='unknown_error', **overrides)


@pytest.mark.parametrize('status,error_code', [
    ('timeout', 'deadline_exceeded'), ('infrastructure_error', 'disconnected'),
])
@pytest.mark.parametrize('total,passed,active_index', [
    (3, 0, None), (3, 0, 1), (3, 1, None), (3, 1, 2), (3, 3, None), (0, 0, None),
])
def test_parent_interruption_preserves_truthful_prefix_without_claiming_success(
        status, error_code, total, passed, active_index):
    from agent_smith.mbpp.contracts import MBPPTestReport

    # Synthetic collector failure fields, not candidate execution or an adapter.
    # Former rejections of all passes and timeout between tests invented progress:
    # no terminal report means failure, and no test_started means no active index.
    observation = report(status=status, total=total, passed=passed, not_run=total - passed,
                         test_index=active_index, error_code=error_code)
    assert observation.status == status and observation.status not in ('passed', 'unverified')
    assert observation.passed == passed and observation.not_run == total - passed
    assert observation.failed == observation.errored == 0
    assert observation.test_index == active_index and observation.error_code == error_code
    assert MBPPTestReport.model_validate_json(observation.model_dump_json()) == observation


@pytest.mark.parametrize('status', ['timeout', 'infrastructure_error'])
@pytest.mark.parametrize('overrides', [
    dict(test_index=1), dict(test_index=3), dict(test_index=4),
    dict(passed=3, not_run=0, test_index=3), dict(passed=3, not_run=0, test_index=4),
    dict(total=0, passed=0, not_run=0, test_index=1),
    dict(failed=1, not_run=1), dict(errored=1, not_run=1), dict(error_code=None),
    dict(passed=3, not_run=0, test_index=None, error_code=None),
    dict(total=0, passed=0, not_run=0, test_index=None, error_code=None),
])
def test_interruption_requires_explicit_code_and_only_an_observed_next_active_index(status, overrides):
    with pytest.raises(ValidationError):
        report(**(dict(status=status, passed=1, not_run=2, test_index=2,
                       error_code='parent_failure') | overrides))


@pytest.mark.parametrize('overrides', [
    {'truncated': 1}, {'test_index': True}, {'test_index': 0}, {'test_index': 4},
    {'test_index': -1}, {'test_index': '1'}, {'test_index': 1.5}, {'test_index': 2**63},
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
