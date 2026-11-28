"""The server entrypoints import cleanly and expose a callable application.

Docker runs ``hypercorn settledown.asgi:application``; a broken import there
would only surface at container start without this check.
"""

import asyncio
import importlib
import inspect
from unittest.mock import AsyncMock, patch

import pytest

from settledown import asgi


@pytest.mark.parametrize("module", ["settledown.asgi", "settledown.wsgi"])
def test_entrypoint_exposes_application(module):
    application = importlib.import_module(module).application

    assert callable(application)


def _channel(*incoming):
    """An ASGI receive that hands out ``incoming``, and the messages sent back."""
    messages = iter(incoming)
    sent: list[dict] = []

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    return receive, send, sent


class TestAsgiApplication:
    def test_hypercorn_sees_an_asgi_application(self):
        """It picks ASGI over WSGI from a coroutine function's signature."""
        assert inspect.iscoroutinefunction(asgi.application)

    def test_the_lifespan_protocol_is_answered(self):
        """Django refuses lifespan, so hypercorn warned at every start."""
        receive, send, sent = _channel(
            {"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}
        )

        asyncio.run(asgi.application({"type": "lifespan"}, receive, send))

        assert sent == [
            {"type": "lifespan.startup.complete"},
            {"type": "lifespan.shutdown.complete"},
        ]

    @pytest.mark.parametrize("scope_type", ["http", "websocket"])
    def test_every_other_scope_goes_to_django(self, scope_type):
        scope = {"type": scope_type, "path": "/api/docs"}
        receive, send, sent = _channel()

        with patch.object(asgi, "django_application", new=AsyncMock()) as django:
            asyncio.run(asgi.application(scope, receive, send))

        django.assert_awaited_once_with(scope, receive, send)
        assert sent == []
