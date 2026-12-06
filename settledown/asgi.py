"""
ASGI config for settledown project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/
"""

import os
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settledown.settings")

Scope = dict[str, Any]
Message = Mapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

django_application = get_asgi_application()


async def application(scope: Scope, receive: Receive, send: Send) -> None:
    """Django, plus the ASGI lifespan protocol Django does not speak.

    Hypercorn opens a lifespan scope at every start, which Django refuses with
    an error, and Hypercorn then logs a warning. There is nothing to start or
    stop, so startup and shutdown are acknowledged here; every other scope
    goes to Django. ``lifespan.shutdown`` is the only lifespan message other
    than ``lifespan.startup``, so any other message ends the scope.
    """
    if scope["type"] != "lifespan":
        await django_application(scope, receive, send)
        return
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        else:
            await send({"type": "lifespan.shutdown.complete"})
            return
