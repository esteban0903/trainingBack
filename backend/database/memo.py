"""
Per-request memory for read-only calculations
=============================================
A plan asks for the same history, recovery data and settings dozens of times, and every query
is a round trip to the database. Inside a `@reads_once` function each `@memoized` helper runs
once per set of arguments; everything is forgotten when that function ends, so what a later
step of the same request saves is never missed.
"""

import copy
from functools import wraps

_KEY = "memo"


def reads_once(fn):
    @wraps(fn)
    def run(db, *args, **kwargs):
        info = getattr(db, "info", None)
        if info is None or _KEY in info:  # nested: the outer call owns the memory
            return fn(db, *args, **kwargs)
        from .models import AppMeta

        # all the settings in one query (see `setting`)
        info[_KEY] = {"settings": {r.key: r for r in db.query(AppMeta).all()}}
        try:
            return fn(db, *args, **kwargs)
        finally:
            info.pop(_KEY, None)
    return run


def setting(db, key: str):
    """The AppMeta row of a setting, or None."""
    from .models import AppMeta

    memo = (getattr(db, "info", None) or {}).get(_KEY)
    return memo["settings"].get(key) if memo is not None else db.get(AppMeta, key)


def memoized(fn):
    @wraps(fn)
    def run(db, *args, **kwargs):
        memo = (getattr(db, "info", None) or {}).get(_KEY)
        if memo is None:
            return fn(db, *args, **kwargs)
        key = (fn.__module__, fn.__name__, args, tuple(sorted(kwargs.items())))
        try:
            if key not in memo:
                memo[key] = fn(db, *args, **kwargs)
        except TypeError:  # unhashable argument
            return fn(db, *args, **kwargs)
        out = memo[key]
        return copy.deepcopy(out) if isinstance(out, dict) and fn.__name__ != "_planned_rows" else out
    return run
