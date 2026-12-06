"""``refusing_writes``, the fixture that changes the whole test Redis.

It must leave the server as it found it, whatever happens in its block, or
every test after it is refused its writes. That holds for each way it has of
making the server refuse them (``conftest.REFUSALS``). A run killed inside a
block still leaves the server refusing, and then ``redis_db`` says so.
"""

from contextlib import ExitStack

import pytest
import redis

from receipts.tests.conftest import REFUSALS, an_empty_database

pytestmark = [pytest.mark.redis, pytest.mark.parametrize("code", REFUSALS)]


def _code(error: redis.ResponseError) -> str:
    """The error code Redis refused a write with.

    It is the first word of redis-py's message, except ``READONLY``, which
    redis-py turns into an exception type of its own.
    """
    if isinstance(error, redis.ReadOnlyError):
        return "READONLY"
    return str(error).split()[0]


def test_writes_are_refused_and_reads_served_until_the_block_ends(
    redis_db, refusing_writes, code
):
    redis_db.set("key", "value")

    with refusing_writes(code):
        with pytest.raises(redis.ResponseError) as refused:
            redis_db.set("key", "other")
        assert redis_db.get("key") == b"value"

    assert _code(refused.value) == code
    redis_db.set("key", "other")


def test_a_block_that_fails_still_ends_the_refusal(redis_db, refusing_writes, code):
    with pytest.raises(RuntimeError), refusing_writes(code):
        raise RuntimeError("the test failed")

    redis_db.set("key", "value")


def test_the_server_is_put_back_as_it_was_found(redis_db, refusing_writes, code):
    """Before, it was put back to a fixed state whatever it had been (asking
    for no replica, a master): a block inside another ended the outer one, and
    a server that asked for replicas stopped asking."""
    with refusing_writes(code):
        with refusing_writes(code):
            pass
        with pytest.raises(redis.ResponseError) as refused:
            redis_db.set("key", "value")

    assert _code(refused.value) == code
    redis_db.set("key", "value")


def test_blocks_that_overlap_leave_the_server_as_the_first_found_it(
    redis_db, refusing_writes, code
):
    """Two test runs on one server: the first to enter its block is the first
    to leave it. Before, the second had read the first's refusal as the state
    it found, and put it back after the first had ended it: the server refused
    writes for good, after both runs."""
    with ExitStack() as first_run:
        first_run.enter_context(refusing_writes(code))
        with refusing_writes(code):
            first_run.close()

    redis_db.set("key", "value")


def test_a_server_left_refusing_writes_fails_a_test_with_how_to_put_it_back(
    refusing_writes, code
):
    """As a run killed inside the block leaves the server. The next test then
    asks for its database as every redis test does: ``an_empty_database`` is
    what ``redis_db`` runs before one. Before, every redis test after that
    ended in the flush that starts it, on the server's bare error under
    redis-py's traceback, with no word of the fixture or of the commands that
    put the server back."""
    with refusing_writes(code), pytest.raises(pytest.fail.Exception) as failed:
        an_empty_database()

    assert "CONFIG SET min-replicas-to-write 0" in str(failed.value)
    assert "REPLICAOF NO ONE" in str(failed.value)
    assert not failed.value.pytrace
    assert failed.value.__context__ is None
