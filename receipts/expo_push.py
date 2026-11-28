"""Sending push notifications through Expo's push service.

One message per request, posted to Expo's push API. Expo answers with a ticket
per message: ``ok``, or an error such as ``DeviceNotRegistered`` (the app was
uninstalled or its token is no longer valid). Push receipts are not checked.
"""

import logging
from typing import Literal

import requests
from django.conf import settings

from receipts.notifications import PushMessage

logger = logging.getLogger(__name__)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"

Delivery = Literal["sent", "device_not_registered", "rejected"]


class PushTemporaryError(Exception):
    """Expo could not take the message now: a network error, 429, 5xx or rate limit."""


def send_push(token: str, message: PushMessage) -> Delivery:
    """Send one push and say what Expo did with it.

    Raises ``PushTemporaryError`` when sending it again later may work. Any
    other refusal is logged and answered with ``rejected``.
    """
    headers = {"Accept": "application/json"}
    if settings.EXPO_ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {settings.EXPO_ACCESS_TOKEN}"
    try:
        response = requests.post(
            EXPO_PUSH_URL,
            json=[
                {
                    "to": token,
                    "title": message.title,
                    "body": message.body,
                    "data": message.data,
                    "sound": "default",
                }
            ],
            headers=headers,
            timeout=settings.UPSTREAM_HTTP_TIMEOUT,
        )
    except requests.RequestException as error:
        raise PushTemporaryError("Could not reach Expo's push service") from error

    if response.status_code == 429 or response.status_code >= 500:
        raise PushTemporaryError(
            f"Expo's push service answered {response.status_code}: {response.text}"
        )
    if not response.ok:
        logger.error(
            "Expo refused the push with %s: %s", response.status_code, response.text
        )
        return "rejected"
    try:
        ticket = response.json()["data"][0]
        status = ticket["status"]
    except ValueError, LookupError, TypeError:
        logger.exception("Expo answered the push with an unexpected body")
        return "rejected"

    if status == "ok":
        return "sent"
    details = ticket.get("details")
    reason = details.get("error") if isinstance(details, dict) else None
    if reason == "DeviceNotRegistered":
        return "device_not_registered"
    if reason == "MessageRateExceeded":
        raise PushTemporaryError("Expo is rate limiting pushes to this device")
    logger.error("Expo did not send the push: %s", ticket)
    return "rejected"
