import re

from typing_extensions import override

from guava.call import CallTags
from guava.testing.mocks._http import _http_error

# Limits enforced by the server.
_MAX_TAGS = 5
_TAG_PATTERN = re.compile(r"[a-z0-9._:-]{1,50}")


def _validate_tags(method: str, tags: list[str]) -> None:
    if len(tags) > _MAX_TAGS:
        raise _http_error(method, "tags", 422, f"at most {_MAX_TAGS} tags are allowed")
    for tag in tags:
        # fullmatch, since $ would also match before a trailing newline.
        if not isinstance(tag, str) or not _TAG_PATTERN.fullmatch(tag):
            raise _http_error(
                method,
                "tags",
                422,
                f"invalid tag {tag!r}, must match {_TAG_PATTERN.pattern}",
            )
    if len(set(tags)) != len(tags):
        raise _http_error(method, "tags", 422, "tags must be unique")


class MockCallTags(CallTags):
    """Stores call tags in memory, rejecting the same input as the server."""

    def __init__(self) -> None:
        self._value: list[str] = []

    @override
    def get(self) -> list[str]:
        return list(self._value)

    @override
    def replace(self, tags: list[str]) -> None:
        _validate_tags("PUT", tags)
        self._value = list(tags)

    @override
    def update(self, add: list[str] | None = None, remove: list[str] | None = None) -> list[str]:
        add, remove = add or [], remove or []
        _validate_tags("PATCH", add)
        _validate_tags("PATCH", remove)
        if overlap := set(add) & set(remove):
            raise _http_error(
                "PATCH", "tags", 422, f"tags can't be both added and removed: {sorted(overlap)}"
            )

        kept = [t for t in self._value if t not in remove]
        tags = kept + [t for t in add if t not in self._value]
        if len(tags) > _MAX_TAGS:
            raise _http_error(
                "PATCH",
                "tags",
                409,
                f"this update would result in {len(tags)} tags, max is {_MAX_TAGS}",
            )
        self._value = tags
        return list(self._value)
