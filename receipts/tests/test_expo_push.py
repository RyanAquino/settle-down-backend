"""Sending a push through Expo, with Expo's push API mocked at ``requests``."""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.conf import settings
from django.test import override_settings

from receipts.expo_push import EXPO_PUSH_URL, PushTemporaryError, send_push
from receipts.notifications import PushMessage

TOKEN = "ExponentPushToken[abc123]"
MESSAGE = PushMessage(
    title="Receipt ready",
    body="Your Sample Mart receipt is ready to split.",
    data={"type": "scan-result", "scanId": "scan-1", "status": "ready"},
)


def _answer(status_code: int, body: object) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = (
        body.encode() if isinstance(body, str) else json.dumps(body).encode()
    )
    return response


def _ticket(**ticket: object) -> requests.Response:
    return _answer(200, {"data": [ticket]})


def _send(answer: requests.Response | Exception) -> tuple[str, MagicMock]:
    with patch("receipts.expo_push.requests.post") as post:
        if isinstance(answer, Exception):
            post.side_effect = answer
        else:
            post.return_value = answer
        delivery = send_push(TOKEN, MESSAGE)
    return delivery, post


class TestRequest:
    @override_settings(EXPO_ACCESS_TOKEN=None)
    def test_posts_one_message_to_expo(self):
        delivery, post = _send(_ticket(status="ok", id="ticket-1"))

        assert delivery == "sent"
        (url,) = post.call_args.args
        assert url == EXPO_PUSH_URL == "https://exp.host/--/api/v2/push/send"
        assert post.call_args.kwargs == {
            "json": [
                {
                    "to": TOKEN,
                    "title": "Receipt ready",
                    "body": "Your Sample Mart receipt is ready to split.",
                    "data": {
                        "type": "scan-result",
                        "scanId": "scan-1",
                        "status": "ready",
                    },
                    "sound": "default",
                }
            ],
            "headers": {"Accept": "application/json"},
            "timeout": settings.UPSTREAM_HTTP_TIMEOUT,
        }

    @override_settings(EXPO_ACCESS_TOKEN="expo-secret")
    def test_sends_the_access_token_when_one_is_set(self):
        _, post = _send(_ticket(status="ok", id="ticket-1"))

        assert post.call_args.kwargs["headers"] == {
            "Accept": "application/json",
            "Authorization": "Bearer expo-secret",
        }


class TestTemporaryFailures:
    @pytest.mark.parametrize(
        "error", [requests.ConnectionError("down"), requests.Timeout("slow")]
    )
    def test_a_network_error(self, error):
        with pytest.raises(PushTemporaryError) as raised:
            _send(error)

        assert raised.value.__cause__ is error

    @pytest.mark.parametrize("status_code", [429, 500, 502, 503])
    def test_a_rate_limit_or_server_error(self, status_code):
        with pytest.raises(PushTemporaryError, match=str(status_code)):
            _send(_answer(status_code, {"errors": [{"code": "INTERNAL"}]}))

    def test_a_device_rate_limit(self):
        with pytest.raises(PushTemporaryError, match="rate limiting"):
            _send(
                _ticket(
                    status="error",
                    message="Too many messages",
                    details={"error": "MessageRateExceeded"},
                )
            )


class TestTickets:
    def test_a_token_expo_no_longer_knows(self):
        delivery, _ = _send(
            _ticket(
                status="error",
                message='"ExponentPushToken[abc123]" is not a registered push token',
                details={"error": "DeviceNotRegistered"},
            )
        )

        assert delivery == "device_not_registered"

    @pytest.mark.parametrize(
        "ticket",
        [
            {
                "status": "error",
                "message": "too big",
                "details": {"error": "MessageTooBig"},
            },
            {"status": "error", "message": "no details"},
            {"status": "error", "message": "odd details", "details": "MessageTooBig"},
        ],
    )
    def test_any_other_ticket_error_is_logged_and_dropped(self, ticket, caplog):
        with caplog.at_level(logging.ERROR, logger="receipts.expo_push"):
            delivery, _ = _send(_ticket(**ticket))

        assert delivery == "rejected"
        (record,) = caplog.records
        assert "did not send the push" in record.getMessage()

    def test_a_refused_request_is_logged_and_dropped(self, caplog):
        with caplog.at_level(logging.ERROR, logger="receipts.expo_push"):
            delivery, _ = _send(
                _answer(400, {"errors": [{"code": "VALIDATION_ERROR"}]})
            )

        assert delivery == "rejected"
        (record,) = caplog.records
        assert "VALIDATION_ERROR" in record.getMessage()

    @pytest.mark.parametrize(
        "body", ["not json", {"data": []}, {"data": ["ok"]}, {"errors": []}]
    )
    def test_an_unexpected_body_is_logged_and_dropped(self, body, caplog):
        with caplog.at_level(logging.ERROR, logger="receipts.expo_push"):
            delivery, _ = _send(_answer(200, body))

        assert delivery == "rejected"
        (record,) = caplog.records
        assert "unexpected body" in record.getMessage()
        assert record.exc_info is not None
