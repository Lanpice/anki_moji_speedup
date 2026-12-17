import random
import time
from functools import wraps

import requests

from . import common


class MojiError(Exception):
    """Base error for MojiToAnki."""


class MojiAuthError(MojiError):
    """Authentication or session token error."""


class MojiTransientError(MojiError):
    """Transient network or server error eligible for retry."""


class MojiInterruptedError(MojiError):
    """Operation was cancelled by the user."""


_DEFAULT_RETRY_EXCEPTIONS = (
    requests.RequestException,
    MojiTransientError,
    TimeoutError,
    ConnectionError,
)


def get(obj, path: str, default=None):
    """Safely traverse nested dicts by dot-separated path."""
    if not isinstance(obj, dict):
        return default
    current = obj
    for field_name in path.split("."):
        if not isinstance(current, dict):
            return default
        current = current.get(field_name)
        if current is None:
            return default
    return current


def _check_interrupted(args) -> bool:
    if args:
        checker = getattr(args[0], "is_interrupted", None)
        if callable(checker) and checker():
            return True
    return False


def _sleep_interruptible(seconds: float, args) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if _check_interrupted(args):
            raise MojiInterruptedError("Operation interrupted")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))


def _exec_should_retry_func(*args, **_) -> bool:
    if args:
        should_retry = getattr(args[0], "should_retry", None)
        if callable(should_retry):
            return bool(should_retry())
    return False


def retry(
    times: int = 3,
    interval: float = 0.5,
    max_interval: float = 8.0,
    check_should_retry: bool = False,
    retry_exceptions=_DEFAULT_RETRY_EXCEPTIONS,
):
    """Retry transient failures with exponential backoff and interrupt awareness."""

    def decorator(func):
        @wraps(func)
        def target(*args, **kwargs):
            actual_times = 0
            while True:
                if _check_interrupted(args):
                    raise MojiInterruptedError("Operation interrupted")
                try:
                    return func(*args, **kwargs)
                except (MojiInterruptedError, MojiAuthError):
                    raise
                except retry_exceptions as e:
                    if _check_interrupted(args):
                        raise MojiInterruptedError("Operation interrupted") from e
                    actual_times += 1
                    if actual_times <= times:
                        delay = min(max_interval, interval * (2 ** (actual_times - 1)))
                        delay *= random.uniform(0.85, 1.15)
                        common.get_logger().warning(
                            f"{func.__name__} failed ({e}), retry {actual_times}/{times} in {delay:.2f}s"
                        )
                        _sleep_interruptible(delay, args)
                    elif check_should_retry and _exec_should_retry_func(*args, **kwargs):
                        common.get_logger().info(
                            f"{func.__name__} retrying per user confirmation"
                        )
                        actual_times = 0
                    else:
                        common.get_logger().warning(
                            f"{func.__name__} failed after {times} retries: {e}"
                        )
                        raise

        return target

    return decorator
