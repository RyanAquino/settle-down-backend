"""Group-document fetching and the currency it carries.

The Settle Up group document (``groups/{group_id}.json``) is the source of
``convertedToCurrency``, the currency the group is configured in
(https://api.settleup.io/entities/). Every transaction is filed in it.
"""

from django.conf import settings


class TestGetGroup:
    def test_returns_group_document_and_caches_it(
        self, settle_up_client, mock_settleup
    ):
        group = settle_up_client.get_group("group-1")

        assert group == {"name": "Group A", "convertedToCurrency": "JPY"}
        mock_settleup.requests.get.assert_called_with(
            f"{settings.SETTLE_UP_BASE_URL}/groups/group-1.json",
            params=settle_up_client.auth_params,
            timeout=settings.UPSTREAM_HTTP_TIMEOUT,
        )
        mock_settleup.cache.set.assert_called_with(
            "group-1_settle_up_group", timeout=86500, value=group
        )

    def test_does_not_cache_firebase_error_body(self, settle_up_client, mock_settleup):
        """A Firebase error body is returned but never cached.

        Firebase RTDB signals auth/permission failures with a truthy error body
        rather than an HTTP error status. Caching that would pin the failure for
        the full ~24h group-cache timeout.
        """
        mock_settleup.group_json.clear()
        mock_settleup.group_json["error"] = "Permission denied"

        group = settle_up_client.get_group("group-1")

        assert group == {"error": "Permission denied"}
        group_cache_writes = [
            call
            for call in mock_settleup.cache.set.call_args_list
            if call.args and call.args[0] == "group-1_settle_up_group"
        ]
        assert group_cache_writes == []


class TestGetGroups:
    def test_returns_each_groups_currency(self, settle_up_client, mock_settleup):
        """Each listed group carries the currency of its group document.

        The fallback (non-``/groups/``) response serves the ``userGroups``
        listing. The test asserts on attributes, not on equality with a
        constructed ``SettleUpGroup``: pydantic ignores an unknown ``currency=``
        kwarg, so that comparison would pass even with no currency field at all.
        """
        mock_settleup.requests.get.return_value.json.return_value = {
            "group-1": {"member": "user-1"}
        }
        mock_settleup.group_json["convertedToCurrency"] = "TWD"

        groups = settle_up_client.get_groups()

        assert [(g.name, g.id, g.currency) for g in groups] == [
            ("Group A", "group-1", "TWD")
        ]

    def test_missing_currency_yields_none(self, settle_up_client, mock_settleup):
        """A group without a currency is listed with None.

        Tolerant here by design: one malformed group must not break the whole
        listing. Strictness lives at transaction time.
        """
        mock_settleup.requests.get.return_value.json.return_value = {
            "group-1": {"member": "user-1"}
        }
        del mock_settleup.group_json["convertedToCurrency"]

        groups = settle_up_client.get_groups()

        assert [(g.name, g.id, g.currency) for g in groups] == [
            ("Group A", "group-1", None)
        ]

    def test_lists_the_newest_group_first_and_caches_the_list(
        self, settle_up_client, mock_settleup
    ):
        """The newest group is listed first, and the list is cached.

        Firebase answers keys in order, and push ids sort by creation time.
        The app files a new receipt in the first group listed.
        """
        mock_settleup.requests.get.return_value.json.return_value = {
            "-Aolder": {"member": "user-1"},
            "-Bnewer": {"member": "user-1"},
        }

        groups = settle_up_client.get_groups()

        assert [g.id for g in groups] == ["-Bnewer", "-Aolder"]
        mock_settleup.cache.set.assert_any_call(
            "settle_up_groups_v2", timeout=86500, value=groups
        )
