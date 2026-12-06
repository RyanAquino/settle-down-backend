"""A real Redis for the tests marked ``redis``.

They exercise what a mock cannot: the scan store's transactions, replays,
tombstones and fencing. They use the Redis at ``REDIS_TEST_URL`` (default
``redis://127.0.0.1:6380/15``, a port the app never uses), which must be a
server of their own. They flush their database before and after each test,
and ``refusing_writes`` and ``pause_redis`` change the whole server for a
moment (a setting of it, what it is a replica of, or whether it answers at
all), which every client of every database on it feels: on the app's server,
its cache and its broker. Start a throwaway one::

    docker run -d --rm --name settledown-test-redis -p 127.0.0.1:6380:6379 redis:8

The ``redis_db`` fixture refuses database 0 and every database of a server
the app's own ``REDIS_URL`` or broker reaches, however the URL writes it.
That is all it can see, so share the server with nothing else, and with no
second test run at the same time. A run killed while the server refuses
writes leaves it refusing them, and every redis test then fails with the
commands that put it back.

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
def _run_id(url: str) -> str | None:
    """The identity of the Redis server ``url`` reaches: its run ID.

    None when no Redis answers there. Asked once per URL and test session.
    """
    client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
    try:
        run_id: str = client.info("server")["run_id"]
    except redis.RedisError:
        return None
    finally:
        client.close()
    return run_id


def refuse_an_app_server(test_url: str, app_urls: Iterable[str]) -> None:
    """Fail unless ``test_url`` names a live Redis server the app does not use.

    Database 0 is refused, and so is every database of a server an app URL
    reaches: a spare database there is not enough, since a test may change
    the whole server. Servers are compared by identity, not URLs by text, so
    another way of writing the same server (``127.0.0.1`` for ``localhost``,
    another host name or a forwarded port) is refused too. An app URL no
    Redis answers at cannot be the test server.
    """
    server = _run_id(test_url)
    if server is None:
        pytest.fail(f"No Redis answers at REDIS_TEST_URL {test_url}")
    if int(parse_url(test_url).get("db", 0)) == 0:
        pytest.fail(f"REDIS_TEST_URL {test_url} must name a database other than 0")
    if server in {_run_id(url) for url in app_urls}:
        pytest.fail(
            f"REDIS_TEST_URL {test_url} is on a Redis server the app uses; "
            "the redis tests need a server of their own"
        )


def _unusable(reason: str) -> None:
    if REQUIRE_REDIS:
        pytest.fail(f"REQUIRE_REDIS=1, but {reason}")
    pytest.skip(f"{reason}; set REDIS_TEST_URL, or REQUIRE_REDIS=1 to fail instead")


def empty(database: redis.Redis) -> None:
    """Flush the test database, or fail with how to put its server back.

    A Redis that answers and refuses the flush refuses every write. A test
    run killed inside ``refusing_writes`` left it so, or a second run on the
    server is inside such a block right now. The server's own error names
    neither, and every redis test would end on it under redis-py's traceback.
    So the failure names both and the commands that put the server back, has
    no traceback, and is raised outside the handler, where pytest prints it
    alone instead of after the error it already quotes.
    """
    try:
        database.flushdb()
    except redis.ResponseError as refusal:
        refused = str(refusal)
    else:
        return
    pytest.fail(
        f"The Redis at REDIS_TEST_URL {REDIS_TEST_URL} refuses writes: {refused}\n"
        "A test run killed inside refusing_writes leaves it so, until CONFIG SET "
        "min-replicas-to-write 0 (NOREPLICAS) or REPLICAOF NO ONE (a read only "
        "replica) puts it back, or it restarts.\n"
        "A second test run on the server has it so for a moment: the redis "
        "tests need the server to themselves.",
        pytrace=False,
    )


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


def an_empty_database() -> redis.Redis:
    """A client of the test database, emptied: all ``redis_db`` does to the
    server before a test.

    A database that cannot be used ends the test instead, with the reason and
    with the client closed. No Redis answering there is a skip, or a failure
    with ``REQUIRE_REDIS=1``. A server the app uses is a failure
    (``refuse_an_app_server``), and so is one that refuses the flush
    (``empty``).

    It is a function of its own, and not the fixture's first lines, so that a
    test can call it while the server refuses writes. A fixture has run by
    the time its test starts, so no test could show ``redis_db`` such a
    server, and its flush could go back to a bare ``flushdb`` with every test
    passing.
    """
    client = redis.Redis.from_url(REDIS_TEST_URL)
    try:
        client.ping()
    except redis.RedisError as error:
        client.close()
        _unusable(f"no Redis answers at {REDIS_TEST_URL} ({error})")
    try:
        refuse_an_app_server(
            REDIS_TEST_URL, (settings.REDIS_URL, settings.CELERY_BROKER_URL)
        )
        empty(client)
    except pytest.fail.Exception:
        client.close()
        raise
    return client


@pytest.fixture
def redis_db(request: pytest.FixtureRequest) -> Iterator[redis.Redis]:
    """An empty test database, also used as the cache the scan store runs on.

    Only ever on a server the app does not use, so a test can flush the
    database, or change the whole server, without the app noticing. A server
    that refuses the flush fails the test with how to put it back (``empty``).
    """
    if request.node.get_closest_marker("redis") is None:
        pytest.fail("A test using a real Redis must be marked redis")
    client = an_empty_database()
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


@contextmanager
def _for_the_block[State](
    found: State, refusing: State, put: Callable[[State], object]
) -> Iterator[None]:
    """Have the server in its ``refusing`` state for the length of the block.

    Afterwards it is put back as it was ``found``, however the block ends:
    never at a fixed state, which would leave a server that asked for replicas
    asking for none.

    A server found refusing already is left alone, on the way in and on the
    way out. Another block made it so, one this block is inside of or one of
    a second test run on the server, and that block puts it back. This one
    putting the refusal back after that one ended would leave the server
    refusing writes for good, after both runs. So no block ever puts the
    refusing state back, and the server ends as the first block found it,
    whatever order the blocks end in.
    """
    if found == refusing:
        yield
        return
    put(refusing)
    try:
        yield
    finally:
        put(found)


@contextmanager
def _too_few_replicas(server: redis.Redis) -> Iterator[None]:
    """Ask for a replica the server does not have, for the length of the block."""
    setting = "min-replicas-to-write"
    found = server.config_get(setting)[setting]
    assert found is not None
    with _for_the_block(found, "1", functools.partial(server.config_set, setting)):
        yield


@contextmanager
def _a_replica(server: redis.Redis) -> Iterator[None]:
    """Make the server the replica of a master that is not there, for the
    length of the block, as the Redis at the address can be after a failover.

    Its state is the arguments of the ``REPLICAOF`` that makes it so.
    """
    replication = server.info("replication")
    found: tuple[str, str | int] = (
        ("NO", "ONE")
        if replication["role"] == "master"
        else (replication["master_host"], replication["master_port"])
    )
    with _for_the_block(
        found, ("127.0.0.1", 1), lambda master: server.replicaof(*master)
    ):
        yield


REFUSALS: dict[str, Callable[[redis.Redis], AbstractContextManager[None]]] = {
    "NOREPLICAS": _too_few_replicas,
    "READONLY": _a_replica,
}
"""How to make a Redis serve reads and refuse writes, by the error code it then
answers a write with: ask for a replica it does not have, or make it the
replica of a master that is not there. It keeps its data either way, and each
reads what it is about to change first and puts that back as it found it,
however its block ends, unless it found the server refusing in that way
already (``_for_the_block``). A snapshot that cannot be saved (``MISCONF``)
needs a Redis started for it, so that one is tested with the server's own
words."""


@pytest.fixture
def refusing_writes(
    redis_db: redis.Redis,
) -> Callable[[str], AbstractContextManager[None]]:
    """``with refusing_writes(code):`` has the test Redis refuse writes inside it.

    ``code`` is a key of ``REFUSALS``. The server still serves reads, like a
    Redis that failed a snapshot or a replica after a failover. Both ways
    change the whole server, not the test database, which is why they are only
    reached through ``redis_db``, on a server of the tests' own. The server is
    put back as it was found when the block ends, however it ends, so the
    flush after the test still works. Blocks may end in any order: one inside
    another, or the blocks of a second test run on the server, which can end
    this run's refusal early but never leaves the server refusing. Only a run
    killed inside the block does, until the server is put back by hand
    (``CONFIG SET min-replicas-to-write 0``, ``REPLICAOF NO ONE``) or
    restarts, and until then every redis test fails saying so (``empty``).
    """

    def refuse(code: str) -> AbstractContextManager[None]:
        return REFUSALS[code](redis_db)

    return refuse


@pytest.fixture
def pause_redis(redis_db: redis.Redis) -> Iterator[Callable[[float], None]]:
    """``pause_redis(seconds)`` has the test Redis answer no command for that long.

    It is ``CLIENT PAUSE``, a Redis that stalls: every client of every
    database on the server waits meanwhile, which is why it is only reached
    through ``redis_db``, on a server of the tests' own. A pause ends by
    itself, so even a run killed during one leaves the server as it found it.
    The test ends only once the server answers again: its ``PING`` waits like
    any other command until the pause is over. ``CLIENT UNPAUSE`` would end
    it no sooner, since it waits too (measured on 6.2.4 and 8), and Redis 6.0
    does not have it, where the store supports 6.0.15 and later.
    """
    paused = False

    def pause(seconds: float) -> None:
        nonlocal paused
        redis_db.client_pause(round(seconds * 1000))
        paused = True

    yield pause
    if paused:
        redis_db.ping()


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
