"""Fixtures for graphql tests"""

import json
from asyncio import get_running_loop
from contextlib import contextmanager, suppress
from gc import collect
from pathlib import Path
from platform import python_implementation
from warnings import catch_warnings, simplefilter

import pytest

__all__ = [
    "big_schema_introspection_result",
    "big_schema_sdl",
    "cleanup",
    "kitchen_sink_query",
    "kitchen_sink_sdl",
    "large_query",
    "no_leftovers",
]


def cleanup(rounds=5):
    """Run garbage collector.

    This can be used to remove coroutines that were not awaited after running tests.
    """
    for _generation in range(rounds):
        collect()


@contextmanager
def no_leftovers():
    """Check that no asynchronous work is left behind.

    Fails if a coroutine has never been awaited, if a pending task is destroyed, or if
    the exception of a future is never retrieved.
    """
    messages = []
    loop = None
    with suppress(RuntimeError):
        loop = get_running_loop()
        loop.set_exception_handler(
            lambda _loop, context: messages.append(context["message"])
        )
    # Do not report what other tests have left behind. In PyPy, coroutines held by other
    # coroutines are only collected in the next round.
    cleanup(20 if python_implementation() == "PyPy" else 2)
    messages.clear()
    try:
        with catch_warnings(record=True) as caught:
            simplefilter("always")
            yield
            cleanup()
    finally:
        if loop is not None:
            loop.set_exception_handler(None)
    messages.extend(str(warning.message) for warning in caught)
    assert not messages, messages


def read_graphql(name):
    path = (Path(__file__).parent / name).with_suffix(".graphql")
    with path.open(encoding="utf-8") as file:
        return file.read()


def read_json(name):
    path = (Path(__file__).parent / name).with_suffix(".json")
    with path.open(encoding="utf-8") as file:
        return json.load(file)


@pytest.fixture(scope="module")
def kitchen_sink_query():
    return read_graphql("kitchen_sink")


@pytest.fixture(scope="module")
def kitchen_sink_sdl():
    return read_graphql("schema_kitchen_sink")


@pytest.fixture(scope="module")
def big_schema_sdl():
    return read_graphql("github_schema")


@pytest.fixture(scope="module")
def big_schema_introspection_result():
    return read_json("github_schema")


@pytest.fixture(scope="module")
def large_query():
    return read_graphql("large_query")
