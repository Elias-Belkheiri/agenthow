"""Activation is bounded parent setup data, never an execution request."""
import pytest
from agent_smith.sandbox.bootstrap_protocol import validate_activation
from agent_smith.sandbox.protocol import ProtocolError

def command(**changes):
    value={'version':1,'type':'activate','nonce':'a'*32,'authorized_imports':['math','collections.*'],
        'allowed_directories':['/private/tmp/work'],'max_code_bytes':65536,
        'max_stdout_bytes':2048,'max_stderr_bytes':2048}
    value.update(changes)
    return value

def test_valid_activation():
    assert validate_activation(command(),'a'*32)['authorized_imports']==['math','collections.*']

@pytest.mark.parametrize('changes',[
    {'version':True},{'nonce':'b'*32},{'code':'pass'},{'authorized_imports':'math'},
    {'authorized_imports':['*']},{'authorized_imports':['math','math']},
    {'allowed_directories':['/']},{'allowed_directories':['relative']},
    {'max_code_bytes':True},{'max_stdout_bytes':0},{'max_stderr_bytes':16777217},
])
def test_invalid_activation_cannot_reach_ready(changes):
    with pytest.raises(ProtocolError): validate_activation(command(**changes),'a'*32)

from agent_smith.sandbox.bootstrap_protocol import validate_test_activation, validate_tests_ready


def test_test_activation_is_exact_and_cannot_select_a_worker():
    tests = command(type='activate_tests')
    assert validate_test_activation(tests, 'a'*32) == tests
    with pytest.raises(ProtocolError): validate_activation(tests, 'a'*32)
    with pytest.raises(ProtocolError): validate_test_activation(command(), 'a'*32)
    for changes in ({'worker':'python_worker'}, {'capability':'execute'}, {'nonce':'b'*32},
                    {'max_code_bytes':True}, {'code':'pass'}):
        with pytest.raises(ProtocolError):
            validate_test_activation({**tests, **changes}, 'a'*32)


@pytest.mark.parametrize('changes', [ {'type':'ready'}, {'nonce':'b'*32},
    {'capability':'execute'}, {'capability':['run_tests']}, {'extra':None}, {'version':True} ])
def test_fixed_test_readiness_rejects_crossmode_wrong_nonce_and_extra(changes):
    message = dict(version=1, type='ready_tests', nonce='a'*32, capability='run_tests')
    validate_tests_ready(message, 'a'*32)
    with pytest.raises(ProtocolError): validate_tests_ready({**message, **changes}, 'a'*32)
