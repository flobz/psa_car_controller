import contextlib
import inspect
import time
from functools import wraps
from threading import Lock
from typing import List, Optional

import requests
TIMEOUT_IN_S = 10


class _RateWindow:
    """At most `limit` calls, each one holding its slot until `every` seconds after it returned."""

    def __init__(self, limit, every):
        self.limit = limit
        self.every = every
        self.running = 0
        self.release_times: List[float] = []
        self.lock = Lock()

    def acquire(self, func_name):
        with self.lock:
            now = time.monotonic()
            self.release_times = [t for t in self.release_times if t > now]
            if self.running + len(self.release_times) >= self.limit:
                retry_in = min(self.release_times) - now if self.release_times else self.every
                raise RateLimitException(func_name, retry_in)
            self.running += 1

    def release(self):
        with self.lock:
            self.running -= 1
            self.release_times.append(time.monotonic() + self.every)


def rate_limit(limit, every):
    """Limit calls to `limit` per `every` seconds.

    On a method (first parameter named ``self``) the quota is per instance: a client whose
    session is dead must not use up the quota of the new client created by a fresh login.
    """
    def limit_decorator(func):
        params = list(inspect.signature(func).parameters)
        is_method = bool(params) and params[0] == "self"
        attr_name = "_rate_limit_" + func.__name__
        shared_window = _RateWindow(limit, every)
        creation_lock = Lock()

        def get_window(args) -> _RateWindow:
            if not is_method or not args or not hasattr(args[0], "__dict__"):
                return shared_window
            owner = args[0]
            with creation_lock:
                window = owner.__dict__.get(attr_name)
                if window is None:
                    window = _RateWindow(limit, every)
                    owner.__dict__[attr_name] = window
            return window

        @wraps(func)
        def wrapper(*args, **kwargs):
            window = get_window(args)
            window.acquire(func.__name__)
            try:
                return func(*args, **kwargs)
            finally:  # don't catch but ensure the slot is released
                window.release()

        return wrapper

    return limit_decorator


def parse_hour(s):
    s = s[2:]
    separators = ("H", "M", "S")
    res: List[int] = []
    for sep in separators:
        if sep in s:
            n, s = s.split(sep)
        else:
            n = 0
        res.append(int(n))
        if s.isnumeric():
            res.append(int(s))
            break
    if len(res) == 2:
        res.append(0)
    return res


class RateLimitException(Exception):
    def __init__(self, func_name, retry_in: Optional[float] = None):
        self.func_name = func_name
        self.retry_in = retry_in
        message = f"Rate limit exceeded for {func_name}"
        if retry_in is not None:
            message += f", retry in {max(1, round(retry_in / 60))} min"
        super().__init__(message)


def get_positions(locations):
    latitude = 0
    longitude = 1
    locations_str = ""
    for line in locations:
        locations_str += str(line[latitude]) + "," + str(line[longitude]) + "|"
    locations_str = locations_str[:-1]
    res = requests.get("https://api.opentopodata.org/v1/srtm30m",
                       params={"locations": locations_str},
                       timeout=TIMEOUT_IN_S)
    return res.json()["results"]


@contextlib.contextmanager
def nonblocking(lock):
    locked = lock.acquire(False)
    try:
        yield locked
    finally:
        if locked:
            lock.release()
