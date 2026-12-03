"""Lenient coercion of untrusted JSON (portal responses, small state files) to typed values."""

import json
from pathlib import Path
from typing import Any, cast

import httpx

Json = dict[str, Any]


def as_dict(value: object) -> dict[str, object]:
    """``value`` if it is a JSON object, else {}."""
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def as_str(value: object) -> str:
    """``value`` if it is a string, else ""."""
    return value if isinstance(value, str) else ""


def as_list(value: object) -> list[Any]:
    """A copy of ``value`` if it is a list, else []."""
    return list(cast(list[Any], value)) if isinstance(value, list) else []


def as_dicts(value: object) -> list[Json]:
    """The JSON objects in ``value`` if it is a list, else []."""
    return [cast(Json, x) for x in as_list(value) if isinstance(x, dict)]


def json_object(response: httpx.Response) -> dict[str, object]:
    """The response body as a JSON object, or {} when it is not one."""
    try:
        data: object = response.json()
    except ValueError:
        return {}
    return as_dict(data)


def read_json_object(path: Path) -> dict[str, object]:
    """The file's content as a JSON object; {} when it is missing, unreadable or not one."""
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return as_dict(data)
