"""Fixtures that run a real ``SettleUpClient`` with every boundary mocked.

``FAKE_CREDS`` are the fake Firebase credentials the mocked sign-in returns.
Their shape mirrors the Firebase Auth REST response, so
``SettleUpClient.__init__`` can read ``localId`` and ``idToken``.

``GROUP_MEMBERS`` is the stubbed Settle Up answer for
``members/{group_id}.json``. The transaction assertions in this suite depend on
the group having exactly these two members.

``GROUP_INFO`` is the stubbed Settle Up answer for ``groups/{group_id}.json``,
the group document that carries the group's currency. It defaults to JPY so the
long-standing payload-pinning tests keep seeing the currency they pinned.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from settle_up.services import SettleUpClient

FAKE_CREDS = {"localId": "test-local-id", "idToken": "test-id-token"}

GROUP_MEMBERS = {
    "Member 1": {"name": "Member 1"},
    "Member 2": {"name": "Member 2"},
}

GROUP_INFO = {"name": "Group A", "convertedToCurrency": "JPY"}


def firebase_answer(status_code: int, body: object) -> requests.Response:
    """A real ``requests.Response``, as the Firebase REST API answers.

    Real rather than a MagicMock, so the code under test sees the status a
    MagicMock would hide: its ``ok`` is always truthy.
    """
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    return response


@pytest.fixture
def mock_settleup():
    """Patch every external boundary ``SettleUpClient`` touches.

    - Firebase auth (``firebase_auth``): the real
      ``sign_in_with_email_and_password`` login is replaced with fake
      credentials, so constructing a ``SettleUpClient`` performs **no real
      login**.
    - The SettleUp REST API (``requests``) used to fetch group members. Requests
      for ``groups/{group_id}.json`` are routed to the yielded ``group_json``
      (a copy of ``GROUP_INFO``), which tests mutate **in place** to simulate a
      group configured in another currency; every other URL falls through to
      the shared ``requests.get.return_value``, so a test that retargets the
      members or ``userGroups`` endpoint through its ``json.return_value``
      keeps working. ``/userGroups/`` is not routed: it contains ``/groups/``
      only as a case-insensitive substring of a different endpoint. A write
      (``requests.post``) is accepted: Firebase answers it with the new
      transaction's key.
    - The cache, forced to always miss so the mocked login/REST paths run and
      Redis is never contacted.

    Yields the mocks so individual tests can tailor responses (for example a
    different member set) before exercising the client.
    """
    with (
        patch("settle_up.services.firebase_auth") as mock_firebase_auth,
        patch("settle_up.services.requests") as mock_requests,
        patch("settle_up.services.cache") as mock_cache,
    ):
        mock_cache.get.return_value = None

        mock_firebase_auth.sign_in_with_email_and_password.return_value = FAKE_CREDS

        mock_requests.get.return_value.json.return_value = GROUP_MEMBERS

        group_json = dict(GROUP_INFO)

        def _route_get(url, *args, **kwargs):
            if "/userGroups/" not in url and "/groups/" in url:
                resp = MagicMock()
                resp.json.return_value = group_json
                return resp
            return mock_requests.get.return_value

        mock_requests.get.side_effect = _route_get

        mock_requests.post.return_value = firebase_answer(200, {"name": "tx-1"})

        yield SimpleNamespace(
            firebase_auth=mock_firebase_auth,
            requests=mock_requests,
            cache=mock_cache,
            group_json=group_json,
        )


@pytest.fixture
def settle_up_client(mock_settleup):
    """A ready-to-use ``SettleUpClient`` with all boundaries mocked.

    Reusable across the whole transaction suite: request a ``settle_up_client``
    argument in any test to get a client that performs no real login, network,
    or Redis traffic.
    """
    return SettleUpClient()
