"""A real Redis for the tests marked ``redis``.

They exercise what a mock cannot: the scan store's Lua scripts, replays,
tombstones and fencing. They use the Redis at ``REDIS_TEST_URL``
(default ``redis://127.0.0.1:6380/15``, a port the app never uses) and flush
that one database before and after each test, so point it at a throwaway
Redis (the fixture refuses database 0 and any database the app's own
``REDIS_URL`` or broker reaches, however the URL writes it), e.g.::

    docker run -d --rm --name settledown-test-redis -p 127.0.0.1:6380:6379 redis:8

When no Redis answers there, the tests skip with the reason; with
``REQUIRE_REDIS=1`` (as in CI) they fail instead.
"""

import asyncio
import functools
import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from unittest.mock import patch

import pytest
import redis
from django.conf import settings
from django.test import override_settings
from redis.connection import parse_url

from receipts import tasks
from receipts.tasks import destroy_photo, notify_scan, process_scan

REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL", "redis://127.0.0.1:6380/15")
REQUIRE_REDIS = os.environ.get("REQUIRE_REDIS") == "1"


@functools.cache
def _server_database(url: str) -> tuple[str, int] | None:
    """The Redis server ``url`` reaches (its run ID) and the database it names.

    None when no Redis answers there. Asked once per URL and test session.
    """
    client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
    try:
        run_id = client.info("server")["run_id"]
    except redis.RedisError:
        return None
    finally:
        client.close()
    return run_id, int(parse_url(url).get("db", 0))


def refuse_an_app_database(test_url: str, app_urls: Iterable[str]) -> None:
    """Fail unless ``test_url`` names a database of its own on a live Redis.

    Database 0 is refused, and so is any database an app URL reaches. Servers
    are compared by identity, not URLs by text, so another way of writing the
    same database (``127.0.0.1`` for ``localhost``, another host name or a
    forwarded port, the ``db`` option) is refused too. An app URL no Redis
    answers at cannot be the test server.
    """
    test = _server_database(test_url)
    if test is None:
        pytest.fail(f"No Redis answers at REDIS_TEST_URL {test_url}")
    if test[1] == 0:
        pytest.fail(f"REDIS_TEST_URL {test_url} must name a database other than 0")
    if test in {_server_database(url) for url in app_urls}:
        pytest.fail(f"REDIS_TEST_URL {test_url} is a database the app uses")


def _unusable(reason: str) -> None:
    if REQUIRE_REDIS:
        pytest.fail(f"REQUIRE_REDIS=1, but {reason}")
    pytest.skip(f"{reason}; set REDIS_TEST_URL, or REQUIRE_REDIS=1 to fail instead")


@pytest.fixture(autouse=True)
def _no_real_broker() -> Iterator[None]:
    """Fail a test that would publish a real Celery message.

    The broker is the developer's own Redis. A test that queues a task
    patches ``receipts.scan_jobs._publish``, ``destroy_later`` or the task's
    ``delay``, which takes precedence.
    """
    reached = AssertionError("a test reached the real Celery broker")
    with (
        patch.object(process_scan, "apply_async", side_effect=reached),
        patch.object(notify_scan, "apply_async", side_effect=reached),
        patch.object(destroy_photo, "apply_async", side_effect=reached),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_real_cloudinary() -> Iterator[None]:
    """Fail a test that would call the real Cloudinary API: an upload or a destroy.

    The settings read ``.env``, so a developer's real credentials are loaded
    here. A test of the SDK's own request patches
    ``cloudinary.uploader._http.request`` itself, which takes precedence.
    """
    with patch(
        "cloudinary.uploader._http.request",
        side_effect=AssertionError("a test reached the real Cloudinary API"),
    ):
        yield


@pytest.fixture
def redis_db(request: pytest.FixtureRequest) -> Iterator[redis.Redis]:
    """An empty test database, also used as the cache the scan store runs on.

    It never flushes a database the app itself uses.
    """
    if request.node.get_closest_marker("redis") is None:
        pytest.fail("A test using a real Redis must be marked redis")
    client = redis.Redis.from_url(REDIS_TEST_URL)
    try:
        client.ping()
    except redis.RedisError as error:
        client.close()
        _unusable(f"no Redis answers at {REDIS_TEST_URL} ({error})")
    try:
        refuse_an_app_database(
            REDIS_TEST_URL, (settings.REDIS_URL, settings.CELERY_BROKER_URL)
        )
    except pytest.fail.Exception:
        client.close()
        raise
    client.flushdb()
    caches = {
        "default": {
            **settings.CACHES["default"],
            "LOCATION": REDIS_TEST_URL,
        }
    }
    try:
        with override_settings(CACHES=caches):
            yield client
    finally:
        client.flushdb()
        client.close()


REFUSALS = {
    "NOREPLICAS": (
        ("CONFIG", "SET", "min-replicas-to-write", "1"),
        ("CONFIG", "SET", "min-replicas-to-write", "0"),
    ),
    "READONLY": (("REPLICAOF", "127.0.0.1", "1"), ("REPLICAOF", "NO", "ONE")),
}
"""How to make a Redis serve reads and refuse writes, by the error code it then
answers a write with, and how to undo it: ask for a replica it does not have,
or make it the replica of a master that is not there, as the Redis at the
address can be after a failover. It keeps its data either way. A snapshot that
cannot be saved (``MISCONF``) needs a Redis started for it, so that one is
tested with the server's own words."""


@pytest.fixture
def refusing_writes(
    redis_db: redis.Redis,
) -> Callable[[str], AbstractContextManager[None]]:
    """``with refusing_writes(code):`` has the test Redis refuse writes inside it.

    ``code`` is a key of ``REFUSALS``. Writes are taken again on the way out,
    so the flush after the test still works.
    """

    @contextmanager
    def refuse(code: str) -> Iterator[None]:
        start, stop = REFUSALS[code]
        redis_db.execute_command(*start)
        try:
            yield
        finally:
            redis_db.execute_command(*stop)

    return refuse


@pytest.fixture
def worker_loop() -> Iterator[tasks._WorkerLoop]:
    """A fresh per-process loop for each test, closed afterwards."""
    loops: list[asyncio.AbstractEventLoop] = []
    new_event_loop = asyncio.new_event_loop

    def tracked() -> asyncio.AbstractEventLoop:
        loops.append(new_event_loop())
        return loops[-1]

    with (
        patch.object(tasks, "worker_loop", tasks._WorkerLoop()) as fresh,
        patch("receipts.tasks.asyncio.new_event_loop", side_effect=tracked),
    ):
        yield fresh
    for loop in loops:
        loop.close()
