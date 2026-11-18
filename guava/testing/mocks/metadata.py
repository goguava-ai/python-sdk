import copy
import json
from typing import Any

from typing_extensions import override

from guava.call import CallMetadata
from guava.testing.mocks._http import _http_error

# Limits enforced by the server.
_MAX_METADATA_BYTES = 4 * 1024
_MAX_METADATA_DEPTH = 5


def _json_merge_patch(target: Any, patch: Any) -> Any:
    """Applies an RFC 7396 JSON merge patch."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = _json_merge_patch(result.get(key), value)
    return result


def _json_depth(value: Any) -> int:
    """Max nesting depth of dicts/lists, where a top-level container is depth 1."""
    if isinstance(value, dict):
        return 1 + max(map(_json_depth, value.values()), default=0)
    if isinstance(value, list):
        return 1 + max(map(_json_depth, value), default=0)
    return 0


def _validate_metadata(method: str, metadata: dict[str, Any]) -> None:
    if _json_depth(metadata) > _MAX_METADATA_DEPTH:
        raise _http_error(
            method,
            "metadata",
            400,
            f"custom metadata is nested too deeply, max depth is {_MAX_METADATA_DEPTH}",
        )
    try:
        serialized = json.dumps(metadata, separators=(",", ":"), allow_nan=False)
    except ValueError:
        raise _http_error(
            method, "metadata", 400, "custom metadata must not contain NaN or Infinity"
        ) from None
    size = len(serialized.encode())
    if size > _MAX_METADATA_BYTES:
        raise _http_error(
            method,
            "metadata",
            413,
            f"custom metadata is {size} bytes, max is {_MAX_METADATA_BYTES} bytes",
        )


class MockCallMetadata(CallMetadata):
    """Stores call metadata in memory, rejecting the same input as the server."""

    def __init__(self) -> None:
        self._value: dict[str, Any] = {}

    @override
    def get(self) -> dict[str, Any]:
        return copy.deepcopy(self._value)

    @override
    def replace(self, metadata: dict[str, Any]) -> None:
        _validate_metadata("PUT", metadata)
        self._value = copy.deepcopy(metadata)

    @override
    def patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        _validate_metadata("PATCH", patch)
        merged = _json_merge_patch(self._value, patch)
        _validate_metadata("PATCH", merged)
        self._value = merged
        return copy.deepcopy(self._value)
