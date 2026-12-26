"""Keep the hosted API awake while a package job runs (owner, 2026-11-17).

Container Apps scales the API to zero five minutes after its last HTTP request, and a job runs inside the API, so a
run nobody watched stopped mid-way: two Avila Beach runs did. While a job is queued or running, the API calls its own
address (KEEPALIVE_URL, through the environment's ingress) every KEEPALIVE_SECONDS, which the platform counts as
traffic. With no job it stays quiet, so an idle API still scales to zero.
"""

import logging
import threading
import time
import urllib.request
from collections.abc import Callable

THREAD_NAME = "keep-awake"
PING_TIMEOUT = 10.0
log = logging.getLogger("spec_review.api")


def ping_url(url: str) -> None:
    """One GET. The answer does not matter, only that the request passed the ingress."""
    with urllib.request.urlopen(url, timeout=PING_TIMEOUT) as reply:  # noqa: S310 - our own https address
        reply.read(64)


class KeepAwake:
    def __init__(self, url: str, every: float, ping: Callable[[str], None] | None = None, name: str = THREAD_NAME) -> None:
        self.url, self.every, self.name = url, every, name
        self._ping = ping if ping is not None else ping_url
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self, busy: Callable[[], bool]) -> None:
        """Ping until busy() turns false. A pinger already running carries on, so there is only ever one."""
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, args=(busy,), name=self.name, daemon=True)
                self._thread.start()

    def _loop(self, busy: Callable[[], bool]) -> None:
        while True:
            time.sleep(self.every)
            with self._lock:  # the same lock as start(), so a job submitted as the pinger stops still gets one
                if not busy():
                    self._thread = None
                    return
            try:
                self._ping(self.url)
            except Exception as exc:  # a missed ping only risks the scale-down it guards against; the job goes on
                log.warning("keep-awake ping to %s failed: %s: %s", self.url, type(exc).__name__, exc)
