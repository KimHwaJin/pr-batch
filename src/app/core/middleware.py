"""Request size limit and write-request audit log."""

import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.exceptions import detail, error_response

logger = logging.getLogger(__name__)


class RequestSizeLimit:
    """Bound chunked and multipart bodies before the form parser runs.

    The chunks are kept as received and handed on one by one, so the body
    is held once (not joined into a second copy), and each chunk is let go
    as the app reads it.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def too_large(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        response = error_response(
            413,
            "REQUEST_TOO_LARGE",
            "Body too large.",
            [detail(["body"], "too_large", limit=self.max_bytes)],
        )
        await response(scope, receive, send)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for name, value in scope["headers"]:
            if name == b"content-length":
                if value.isdigit() and int(value) > self.max_bytes:
                    await self.too_large(scope, receive, send)
                    return
                break
        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > self.max_bytes:
                messages.clear()
                await self.too_large(scope, receive, send)
                return
            messages.append(message)
            if not message.get("more_body", False):
                break
        messages.reverse()

        async def buffered_receive() -> Message:
            if messages:
                return messages.pop()
            return await receive()

        await self.app(scope, buffered_receive, send)


WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class AuditWrites:
    """One log line per authenticated write request: who, as which
    tenant and user, what, and the response status.

    The values are in the message itself (key=value), as the internal
    logger prints the message only. The caller and identity
    dependencies fill them in (app.core.security.audit); requests
    refused before a key matched are not logged. Never the body or key.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http" or scope["method"] not in WRITE_METHODS:
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        status = 500

        async def recording_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, recording_send)
        finally:
            client = state.get("audit_client")
            if client is not None:
                logger.info(
                    "Caller write request client=%s tenant=%s user=%s "
                    "method=%s path=%s status=%s",
                    client,
                    state.get("audit_tenant", "-"),
                    state.get("audit_user", "-"),
                    scope["method"],
                    scope["path"],
                    status,
                )
