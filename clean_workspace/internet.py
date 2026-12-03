"""
I have this running on a orangepi in my home, and my eero has been disconnecting from the internet
overnight. This makes sure that an intermittent internet failure doesn't cause the job not to run.
"""

import os
import socket

import backoff

DEFAULT_WAIT_TIMEOUT = 120
MAX_WAIT_TIME = DEFAULT_WAIT_TIMEOUT
SOCKET_CONNECT_TIMEOUT = 5.0


def _resolve_wait_timeout(max_wait_time: float | None) -> float:
    if max_wait_time is not None:
        return float(max_wait_time)
    if env_val := os.environ.get("CLEAN_WORKSPACE_WAIT_TIMEOUT"):
        return float(env_val)
    return float(DEFAULT_WAIT_TIMEOUT)


def wait_for_internet_connection(max_wait_time: float | None = None) -> None:
    timeout = _resolve_wait_timeout(max_wait_time)

    @backoff.on_exception(backoff.expo, ConnectionError, max_time=timeout)
    def _check() -> None:
        if is_internet_connected():
            return

        # raise an exception to trigger a retry
        raise ConnectionError("no internet connection")

    _check()


def is_internet_connected() -> bool:
    try:
        with socket.socket(socket.AF_INET) as s:
            s.settimeout(SOCKET_CONNECT_TIMEOUT)
            s.connect(("google.com", 80))
            return True
    except OSError:
        return False
