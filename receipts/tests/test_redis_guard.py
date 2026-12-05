"""The guard that keeps the redis tests off a Redis server the app uses.

The tests flush their database, and a test may change the whole server for a
moment, so a spare database on the app's server is refused too. The guard
compares servers by identity, not URLs by text, so another way of writing the
same server (another host name) is refused as well.
"""

from urllib.parse import urlsplit, urlunsplit

import pytest

from receipts.tests.conftest import REDIS_TEST_URL, refuse_an_app_server

pytestmark = [pytest.mark.redis, pytest.mark.usefixtures("redis_db")]

TEST_URL = urlsplit(REDIS_TEST_URL)
TEST_DB = TEST_URL.path.lstrip("/")


def _url(**parts) -> str:
    return urlunsplit(TEST_URL._replace(**parts))


def _refused(app_url: str) -> bool:
    try:
        refuse_an_app_server(REDIS_TEST_URL, [app_url])
    except pytest.fail.Exception:
        return True
    return False


def test_the_same_url_is_refused():
    assert _refused(REDIS_TEST_URL)


def test_another_database_on_the_same_server_is_refused():
    """Before, a spare database beside the app's cache and broker was accepted,
    and both had their writes refused while a test made the server refuse them."""
    assert _refused(_url(path=f"/{int(TEST_DB) - 1}"))


def test_another_name_for_the_same_server_is_refused():
    """Before, ``127.0.0.1`` and ``localhost`` were two servers to the guard."""
    host = TEST_URL.hostname or ""
    other = {"127.0.0.1": "localhost", "localhost": "127.0.0.1"}.get(host)
    if other is None:
        pytest.skip(f"no other name known for {host}")

    assert _refused(_url(netloc=TEST_URL.netloc.replace(host, other, 1)))


def test_a_server_that_does_not_answer_is_allowed():
    """It cannot be the test server, which just answered. In CI nothing
    answers at the app's default ``REDIS_URL`` and broker."""
    assert not _refused(f"redis://127.0.0.1:1/{TEST_DB}")


@pytest.mark.parametrize(
    "unnamed",
    [{"path": "/0"}, {"path": "", "query": "db=0"}, {"path": ""}],
    ids=["in the path", "as an option", "by default"],
)
def test_database_zero_is_refused(unnamed):
    with pytest.raises(pytest.fail.Exception, match="other than 0"):
        refuse_an_app_server(_url(**unnamed), [])
