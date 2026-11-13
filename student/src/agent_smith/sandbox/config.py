"""Standalone sandbox settings, not admitted authority or proven resource limits.

Constructing a config never touches configured directories or launches code.
Native startup remains gated on the separately approved enforcement policy.
"""

import json
from pathlib import Path, PurePosixPath
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_CONFIG_BYTES = 65536
_IMPORT = re.compile(r'[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*(?:\.\*)?')
ImportPattern = Annotated[str, Field(min_length=1, max_length=256)]
Directory = Annotated[str, Field(min_length=1, max_length=4096)]

_DEFAULT_IMPORTS = (
    'math', 'math.*', 'collections', 'collections.*', 'itertools', 're',
    'json', 'typing', 'typing.*', 'functools', 'operator', 'heapq', 'bisect',
    'copy', 'string', 'random', 'datetime', 'datetime.*', 'array', 'cmath',
)


class SandboxConfig(BaseModel):
    """Strict external configuration; max_memory_mb is NOT an enforcement claim.

    Supported ceilings: 300s, 1 TiB configured memory, 16 MiB per output stream,
    1 MiB source, 512 import patterns, and 32 directories. Admission and actual
    platform capabilities may impose narrower limits or refuse startup entirely.
    """

    model_config = ConfigDict(strict=True, extra='forbid', validate_default=True)

    authorized_imports: list[ImportPattern] = Field(
        default_factory=lambda: list(_DEFAULT_IMPORTS), max_length=512,
    )
    allowed_directories: list[Directory] = Field(
        default_factory=lambda: ['/testbed', '/tmp/agent'], max_length=32,
    )
    max_execution_time_seconds: int = Field(default=30, gt=0, le=300)
    max_memory_mb: int = Field(default=512, gt=0, le=1048576)
    max_stdout_bytes: int = Field(default=65536, gt=0, le=16777216)
    max_stderr_bytes: int = Field(default=65536, gt=0, le=16777216)
    max_code_bytes: int = Field(default=65536, gt=0, le=1048576)

    @field_validator('authorized_imports')
    @classmethod
    def valid_imports(cls, entries: list[str]) -> list[str]:
        if len(set(entries)) != len(entries):
            raise ValueError('duplicate import patterns')
        if any(_IMPORT.fullmatch(entry) is None for entry in entries):
            raise ValueError('expected module names or terminal .* patterns')
        return entries

    @field_validator('allowed_directories')
    @classmethod
    def valid_directories(cls, entries: list[str]) -> list[str]:
        for entry in entries:
            path = PurePosixPath(entry)
            if (not path.is_absolute() or entry.startswith('//') or str(path) == '/'
                    or '..' in path.parts or entry != str(path)
                    or any(ord(char) < 32 or ord(char) == 127 for char in entry)):
                raise ValueError('expected canonical absolute non-root directory paths')
        if len(set(entries)) != len(entries):
            raise ValueError('duplicate allowed directories')
        return entries


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate configuration key')
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError('non-finite JSON constants are not allowed')


def load_config(path: str | Path) -> SandboxConfig:
    """Read at most 64 KiB of strict UTF-8 JSON; filesystem errors propagate."""
    with open(path, 'rb') as stream:
        payload = stream.read(MAX_CONFIG_BYTES + 1)
    if len(payload) > MAX_CONFIG_BYTES:
        raise ValueError('configuration exceeds size limit')
    try:
        data = json.loads(payload.decode('utf-8'), object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant)
    except RecursionError as exc:
        raise ValueError('configuration is too deeply nested') from exc
    return SandboxConfig.model_validate(data)
