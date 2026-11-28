"""Form and multipart bodies on PUT, parsed only when a route reads them.

Django parses a ``multipart/form-data`` or form-encoded body into
``request.POST`` and ``request.FILES`` only for POST
(https://code.djangoproject.com/ticket/12635), so the scan upload
(``PUT /api/v1/receipts/scans/{scan_id}``) would find no file. ninja's own
``fix_request_files_middleware`` parses every non-JSON PUT, PATCH and DELETE
body up front, on any URL and before the bearer check, and so consumes the
body a JSON route then reads: a multipart ``PUT /push-token`` became a 500.

This middleware parses nothing itself. It makes a PUT parse its body as
Django parses a POST's, the first time ``request.POST`` or ``request.FILES``
is read: by ninja's form and file parameters, after the bearer check. A route
that reads the raw body (JSON) never parses it as a form.
"""

from collections.abc import Awaitable, Callable
from typing import cast

from asgiref.sync import iscoroutinefunction
from django.http import HttpRequest, HttpResponseBase
from django.utils.decorators import sync_and_async_middleware

GetResponse = Callable[[HttpRequest], HttpResponseBase]
GetResponseAsync = Callable[[HttpRequest], Awaitable[HttpResponseBase]]


def _parse_put_body_as_post(request: HttpRequest) -> None:
    """Make ``request.POST`` and ``request.FILES`` parse a PUT body on first read.

    Django loads them through ``_load_post_and_files``, which reads a body only
    for POST; this wraps it to run as POST, then puts the method back.
    """
    if request.method != "PUT":
        return
    load = request._load_post_and_files

    def load_as_post() -> None:
        method = request.method
        request.method = "POST"
        try:
            load()
        finally:
            request.method = method

    request._load_post_and_files = load_as_post  # type: ignore[method-assign]


@sync_and_async_middleware
def put_form_bodies(
    get_response: GetResponse | GetResponseAsync,
) -> GetResponse | GetResponseAsync:
    if iscoroutinefunction(get_response):
        get_response_async = cast(GetResponseAsync, get_response)

        async def async_middleware(request: HttpRequest) -> HttpResponseBase:
            _parse_put_body_as_post(request)
            return await get_response_async(request)

        return async_middleware

    get_response_sync = cast(GetResponse, get_response)

    def middleware(request: HttpRequest) -> HttpResponseBase:
        _parse_put_body_as_post(request)
        return get_response_sync(request)

    return middleware
