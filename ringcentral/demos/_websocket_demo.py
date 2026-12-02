import asyncio
import os
import sys
from contextlib import asynccontextmanager

from dotenv import load_dotenv

from ringcentral import SDK
from ringcentral.http.api_exception import ApiException
from ringcentral.websocket.events import WebSocketEvents


class DemoError(Exception):
    pass


def authenticated_sdk():
    load_dotenv(override=True)
    names = ("RINGCENTRAL_CLIENT_ID", "RINGCENTRAL_CLIENT_SECRET", "RINGCENTRAL_SERVER_URL", "RINGCENTRAL_JWT_TOKEN")
    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise DemoError(f"Set {', '.join(missing)} in .env or export them in your shell.")
    client_id, client_secret, server, jwt = (os.environ[name] for name in names)
    sdk = SDK(client_id, client_secret, server)
    try:
        sdk.platform().login(jwt=jwt)
    except Exception as error:
        raise DemoError(f"JWT login failed ({failure_summary(error)}).") from None
    return sdk


def failure_summary(error):
    if isinstance(error, DemoError):
        return str(error)
    if isinstance(error, ApiException):
        api_response = error.api_response()
        response = api_response.response() if api_response is not None else None
        if response is not None:
            return f"HTTP {response.status_code}"
    return type(error).__name__


def run_demo(main):
    try:
        asyncio.run(main())
    except (Exception, KeyboardInterrupt) as error:
        raise SystemExit(f"FAIL {failure_summary(error)}") from None


@asynccontextmanager
async def demo_deadline(operation, seconds):
    try:
        async with asyncio.timeout(seconds):
            yield
    except TimeoutError:
        raise DemoError(f"Timed out during {operation}.") from None


@asynccontextmanager
async def connected_demo(client):
    ready = asyncio.get_running_loop().create_future()
    errors = []
    client.on(WebSocketEvents.connectionCreated, lambda _: ready.set_result(None))
    for event in (
        WebSocketEvents.getTokenError,
        WebSocketEvents.createConnectionError,
        WebSocketEvents.closeConnectionError,
        WebSocketEvents.connectionNotReady,
        WebSocketEvents.sendMessageError,
        WebSocketEvents.receiveMessageError,
        WebSocketEvents.createSubscriptionError,
        WebSocketEvents.removeSubscriptionError,
    ):
        client.on(event, lambda error=None, *, event=event: errors.append(
            f"{event} ({failure_summary(error)})" if error is not None else event
        ))

    receive = asyncio.create_task(client.create_new_connection())
    try:
        async with demo_deadline("WebSocket setup", 60):
            done, _ = await asyncio.wait((ready, receive), return_when=asyncio.FIRST_COMPLETED)
            if receive in done:
                await receive
                raise DemoError("WebSocket closed before setup completed.")
        yield
        if receive.done():
            await receive
            raise DemoError("WebSocket closed before cleanup.")
    finally:
        # The SDK can defer cancellation while waiting for the transport to close.
        close = asyncio.create_task(client.close_connection())
        try:
            async with demo_deadline("WebSocket socket closure", 15):
                await asyncio.wait((close,))
                close.result()
        except Exception as error:
            errors.append(f"Socket closure failed ({failure_summary(error)})")
            receive.cancel()
        finally:
            if not close.done():
                close.cancel()
            elif not close.cancelled():
                # Observe a close failure that became ready at the deadline.
                close.exception()
        try:
            async with demo_deadline("WebSocket receive task shutdown", 15):
                await asyncio.wait((receive,))
            if not receive.cancelled():
                receive.result()
        except Exception as error:
            receive.cancel()
            errors.append(f"Receive task failed ({failure_summary(error)})")
        if errors:
            # Preserve operation diagnostics that are already propagating.
            if sys.exception() is not None:
                print(f"WebSocket errors — {', '.join(errors)}", file=sys.stderr)
            else:
                raise DemoError(", ".join(errors))