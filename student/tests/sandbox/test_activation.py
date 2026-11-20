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
