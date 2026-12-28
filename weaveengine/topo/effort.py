"""Cooperative per-attempt search effort, independent of the phase deadline."""
from contextlib import contextmanager
from contextvars import ContextVar


class SearchDeferred(Exception):
    """Budget exhausted: this is NOT proof that a route does not exist."""


_current = ContextVar("search_effort", default=None)


def active():
    return _current.get() is not None


@contextmanager
def search_effort(expansions):
    token = _current.set([max(1, int(expansions))])
    try:
        yield
    finally:
        _current.reset(token)


def remaining():
    budget = _current.get()
    if budget is None:
        return 0
    if budget[0] <= 0:
        raise SearchDeferred()
    return budget[0]


def consume(expansions):
    budget = _current.get()
    if budget is not None:
        budget[0] -= expansions
