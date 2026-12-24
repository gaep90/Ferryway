"""P17: a refused request never answers with the values it was sent (422). Every write route's
body model is fed wrong values at every depth, each holding a planted value, and the answer is
built by the application's own handler. No server and no sign-in: a route added later is
covered by itself."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from ferryway_central.api.errors import validation_error
from ferryway_central.app import create_app
from ferryway_central.config import Settings

PLANTED = "planted-value-5d1f0c"
WRONG: tuple[Any, ...] = (PLANTED, [PLANTED], {"x": PLANTED}, {"kind": PLANTED})


def answer(errors: list[Any]) -> bytes:
    exc = RequestValidationError(errors)
    return bytes(asyncio.run(validation_error(Request({"type": "http"}), exc)).body)


def _object(schema: dict[str, Any], defs: dict[str, Any]) -> list[dict[str, Any]]:
    """The object schemas a value may have, through references and alternatives."""
    if "$ref" in schema:
        return _object(defs[schema["$ref"].rsplit("/", 1)[1]], defs)
    either = [s for key in ("anyOf", "oneOf", "allOf") for s in schema.get(key, ())]
    found = [o for s in either for o in _object(s, defs)]
    return found + ([schema] if "properties" in schema else [])


def bodies(schema: dict[str, Any], defs: dict[str, Any], depth: int = 0) -> Iterator[Any]:
    """Wrong bodies: the whole value, then each property (and those of the objects inside it)."""
    yield from WRONG
    if depth > 3:
        return
    for obj in _object(schema, defs):
        fixed = {name: prop["const"] for name, prop in obj["properties"].items() if "const" in prop}
        for name, prop in obj["properties"].items():
            for value in bodies(prop, defs, depth + 1):
                yield {**fixed, name: value}


def _leaves(router: Any) -> Iterator[APIRoute]:
    for route in router.routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _leaves(inner)
        elif isinstance(route, APIRoute):
            yield route


def test_a_refused_body_is_never_repeated(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path))
    routes = [r for r in _leaves(app) if r.body_field is not None]
    documented = sum(
        "requestBody" in op for path in app.openapi()["paths"].values() for op in path.values()
    )
    assert len(routes) == documented > 30
    for route in routes:
        api = get_openapi(title="t", version="0", routes=[route])
        ((operation,),) = [list(path.values()) for path in api["paths"].values()]
        refused = 0
        for media in operation["requestBody"]["content"].values():
            for body in bodies(media["schema"], api["components"]["schemas"]):
                assert route.body_field is not None
                _, errors = route.body_field.validate(body, {}, loc=("body",))
                if errors:
                    refused += 1
                    assert PLANTED.encode() not in answer(errors), (route.path, body)
        assert refused, route.path


@pytest.mark.parametrize("raw", [f'{{"password": "{PLANTED}"', f'"{PLANTED}'])
def test_a_body_that_is_not_json_is_never_repeated(raw: str) -> None:
    error = {"type": "json_invalid", "loc": ("body", 1), "msg": "JSON decode error", "input": raw}
    assert PLANTED.encode() not in answer([error])
