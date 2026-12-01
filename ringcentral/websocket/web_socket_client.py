#!/usr/bin/env python
# encoding: utf-8
from .._observable import Observable, _offload_web_socket_token
import websockets
from .web_socket_subscription import WebSocketSubscription
from .events import WebSocketEvents
import json
import asyncio
import uuid
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from weakref import WeakSet


_CONNECTION_DETAILS_TIMEOUT = 10
_HEARTBEAT_INTERVAL = 600
_WEBSOCKET_TOKEN_ENDPOINT = "/restapi/oauth/wstoken"


_READINESS_TIMEOUT = 10
_subscription_write = ContextVar("_subscription_write", default=None)


@dataclass
class _ConnectionSetup:
    socket: websockets.ClientConnection | None = None


class WebSocketClient(Observable):
    def __init__(self, platform):
        Observable.__init__(self)
        self._platform = platform
        self._connection_info = None
        self._owned_socket = None
        self._recovery_token = None
        self._setup_attempt = None
        self._session_generation = 0
        self._ready_since = None
        self._readiness_waiters = {}
        self._subscription = None
        self._session_subscriptions = WeakSet()

    async def create_new_connection(self):
        """Open a fresh connection and receive messages until it closes.

        SDK-managed setup fetches its token off the event loop. SDK callbacks
        run on the event loop. Use a separate client for a second live connection.
        This call raises if the client is ready, closing, or already setting up.

        Setup waits up to 10 seconds for the first ConnectionDetails frame.
        Setup failures raise the original exception and emit createConnectionError.
        Cancellation propagates and closes the provisional socket if one opened.
        OAuth refresh can finish separately after cancellation during token acquisition.
        """
        return await self._run_connection(WebSocketEvents.createConnectionError)

    def get_web_socket_token(self):
        """
            Retrieves a WebSocket token.

            Returns:
                dict: WebSocket token containing URI and access token.

            Raises:
                ApiException: If the HTTP token request fails or times out.
                Exception: If any error occurs during the process.

            Note:
                - Sends a POST request to the '/restapi/oauth/wstoken' endpoint to obtain the WebSocket token.
                - Returns the WebSocket token as a dictionary containing the URI and access token.
                - Triggers the getTokenError event if an error occurs and raises the exception.
        """
        try:
            response = self._platform.post(_WEBSOCKET_TOKEN_ENDPOINT, body={})
            return response.json_dict()
        except Exception as e:
            self._report_error_event(WebSocketEvents.getTokenError, e)
            raise

    _default_token_getter = get_web_socket_token

    async def _get_web_socket_token_async(self):
        get_token = self.get_web_socket_token
        if getattr(get_token, "__func__", None) is not WebSocketClient._default_token_getter:
            if getattr(type(self._platform), "_run_custom_web_socket_token", None) is not None:
                return await self._platform._run_custom_web_socket_token(get_token)
            return await _offload_web_socket_token(self._platform, get_token)

        try:
            if getattr(type(self._platform), "_post_web_socket_token", None) is None:
                response = await _offload_web_socket_token(
                    self._platform, lambda: self._platform.post(_WEBSOCKET_TOKEN_ENDPOINT, body={})
                )
            else:
                response = await self._platform._post_web_socket_token(_WEBSOCKET_TOKEN_ENDPOINT)
            return response.json_dict()
        except Exception as error:
            self._report_error_event(WebSocketEvents.getTokenError, error)
            raise

    async def open_connection(self, ws_uri, ws_access_token):
        """Open a socket with the supplied token and receive messages until close.

        Call this method directly when you already have a WebSocket URI and token.
        Setup raises if this client is ready, closing, or already setting up.
        A valid ConnectionDetails frame must arrive within 10 seconds of opening
        the socket. Setup failures close the provisional socket and emit
        createConnectionError with the original exception. Caller cancellation
        propagates.

        A receive error on the active socket emits receiveMessageError. When the
        connection ends, its readiness and JSON heartbeat end with it.
        """
        return await self._run_connection(
            WebSocketEvents.createConnectionError, address=(ws_uri, ws_access_token)
        )

    async def _run_connection(self, error_event, *, address=None, recover=False):
        if self._owned_socket is not None or self._setup_attempt is not None:
            error = RuntimeError("A WebSocket connection is already ready, closing, or setup is already in progress")
            self._report_error_event(error_event, error)
            raise error

        setup = _ConnectionSetup()
        self._setup_attempt = setup
        recovery_token = self._recovery_token if recover else None
        connection_info = None
        try:
            if address is None:
                token = await self._get_web_socket_token_async()
                address = token["uri"], token["ws_access_token"]
            self._ensure_pending_setup(setup)

            ws_uri, ws_access_token = address
            uri = urlsplit(ws_uri)
            query = [
                (name, value) for name, value in parse_qsl(uri.query, keep_blank_values=True)
                if name not in ("access_token", "wsc")
            ]
            query.append(("access_token", ws_access_token))
            if recovery_token is not None:
                query.append(("wsc", recovery_token))
            websocket = await websockets.connect(urlunsplit(uri._replace(query=urlencode(query))))
            setup.socket = websocket
            self._ensure_pending_setup(setup)
            async with asyncio.timeout(_CONNECTION_DETAILS_TIMEOUT):
                connection_message = await websocket.recv()
            self._ensure_pending_setup(setup)

            connection_details = json.loads(connection_message)
            if (
                not isinstance(connection_details, list)
                or not connection_details
                or not isinstance(connection_details[0], dict)
                or connection_details[0].get("type") != "ConnectionDetails"
            ):
                raise ValueError("Expected an initial WebSocket ConnectionDetails frame")

            self._apply_connection_details(connection_details, recovery_token)
            connection_info = {
                "connection": websocket,
                "connection_details": connection_message,
            }
            self._connection_info = connection_info
            self._owned_socket = websocket
            setup.socket = None
            self._setup_attempt = None
            self._is_ready = True
            self.trigger(WebSocketEvents.connectionCreated, self)
        except (Exception, asyncio.CancelledError) as error:
            socket_to_close = setup.socket
            if self._setup_attempt is setup:
                self._owned_socket = socket_to_close
            if connection_info is not None and self._is_current_connection(connection_info):
                self._is_ready = False
                self._connection_info = None
                socket_to_close = connection_info["connection"]
            try:
                if socket_to_close is not None:
                    with suppress(Exception):
                        await self._close_socket(socket_to_close)
            finally:
                if self._setup_attempt is setup:
                    self._setup_attempt = None
                if isinstance(error, Exception):
                    self._report_error_event(error_event, error)
            raise

        await self._receive_messages(connection_info)

    def _ensure_pending_setup(self, setup):
        if self._setup_attempt is not setup:
            raise RuntimeError("WebSocket connection setup was invalidated")

    def _is_current_connection(self, connection_info):
        return self._connection_info is connection_info and self._is_ready

    async def _receive_messages(self, connection_info):
        if not self._is_current_connection(connection_info):
            return
        websocket = connection_info["connection"]
        heartbeat = asyncio.create_task(self._send_heartbeat(connection_info))
        receive_error = None
        try:
            await asyncio.sleep(0)
            while self._is_current_connection(connection_info):
                message = await websocket.recv()
                if self._is_current_connection(connection_info):
                    self.trigger(WebSocketEvents.receiveMessage, message)
                    await asyncio.sleep(0)
        except Exception as error:
            if self._is_current_connection(connection_info):
                receive_error = error
        finally:
            heartbeat.cancel()
            if self._is_current_connection(connection_info):
                self._is_ready = False
                with suppress(Exception):
                    await self._close_socket(websocket)
            await asyncio.gather(heartbeat, return_exceptions=True)

        if receive_error is not None and self._connection_info is connection_info:
            self.trigger(WebSocketEvents.receiveMessageError, receive_error)

    async def _send_heartbeat(self, connection_info):
        websocket = connection_info["connection"]
        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL)
            if not self._is_current_connection(connection_info):
                return
            message = [{"type": "Heartbeat", "messageId": str(uuid.uuid4())}]
            try:
                await websocket.send(json.dumps(message))
            except Exception as error:
                if self._is_current_connection(connection_info):
                    self._report_error_event(WebSocketEvents.sendMessageError, error)
                return

    def _apply_connection_details(self, details, recovery_token):
        body = details[1] if len(details) > 1 else None
        recovered = (
            recovery_token is not None
            and isinstance(body, dict)
            and body.get("recoveryState") == "Successful"
        )
        connection_token = details[0].get("wsc")
        token = connection_token.get("token") if isinstance(connection_token, dict) else None
        self._recovery_token = recovery_token if recovered else None
        if isinstance(token, str) and token:
            self._recovery_token = token

        if recovered:
            for subscription in self._session_subscriptions:
                subscription._reconcile_after_recovery()
        else:
            if self._session_generation:
                for subscription in self._session_subscriptions:
                    subscription.reset()
            self._session_generation += 1

    def _track_subscription(self, subscription):
        self._session_subscriptions.add(subscription)

    async def _close_socket(self, websocket):
        async def close():
            await websocket.close()
            if self._owned_socket is websocket:
                self._owned_socket = None

        close_task = asyncio.create_task(close())
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            # Let the close handshake finish before propagating cancellation.
            with suppress(Exception):
                await asyncio.shield(close_task)
            raise

    def _report_error_event(self, event, *args):
        # Keep an error observer from replacing the error reported to the caller.
        with suppress(Exception):
            self.trigger(event, *args)

    def trigger(self, event, *args, **kw):
        """
            Triggers the handlers registered for an event.

            Args:
                event (str): The event to trigger.
                args: The event arguments.
                kw: The event keyword arguments.

            Returns:
                bool: True if any handler was triggered, False if the event has no handlers.

            Note:
                - receiveMessage handlers are invoked independently: if one raises, the remaining handlers still receive the same raw message and one receiveMessageError event is triggered with the original exception.
                - receiveMessageError handlers are also invoked independently: a failing error handler is contained so error reporting and reception continue.
                - Every other event keeps the default dispatch behavior.
        """
        if event == WebSocketEvents.receiveMessage:
            return self._trigger_receive_message(*args, **kw)
        if event == WebSocketEvents.receiveMessageError:
            return self._trigger_receive_message_error(*args, **kw)
        return Observable.trigger(self, event, *args, **kw)

    def _trigger_receive_message(self, *args, **kw):
        handlers = list(self.events.get(WebSocketEvents.receiveMessage) or [])
        if not handlers:
            return False
        for handler in handlers:
            try:
                handler(*args, **kw)
            except Exception as e:
                self.trigger(WebSocketEvents.receiveMessageError, e)
        return True

    def _trigger_receive_message_error(self, *args, **kw):
        handlers = list(self.events.get(WebSocketEvents.receiveMessageError) or [])
        if not handlers:
            return False
        for handler in handlers:
            try:
                handler(*args, **kw)
            except Exception:
                pass
        return True

    def get_connection_info(self):
        return self._connection_info

    def get_connection(self):
        return self._connection_info["connection"]

    async def close_connection(self):
        """Invalidate pending setup and close this client's socket if present.

        This method can also be called when setup has not opened a socket or
        when the connection has already closed. Socket close failures emit
        closeConnectionError and raise the original exception.
        """
        setup = self._setup_attempt
        self._setup_attempt = None
        if setup is not None:
            self._owned_socket = setup.socket
            setup.socket = None
        self._is_ready = False
        if self._owned_socket is not None:
            try:
                await self._close_socket(self._owned_socket)
            except Exception as error:
                self._report_error_event(WebSocketEvents.closeConnectionError, error)
                raise

    async def recover_connection(self):
        """Attempt explicit session recovery and receive messages until close.

        After close or disconnect, use this method to try the saved recovery
        token with a fresh WebSocket access token. SDK callbacks run on the event
        loop. This call raises if the client is ready, closing, or already setting up.
        The recovery outcome is applied before connectionCreated. A recovered
        session retains confirmed subscriptions, and a fresh session clears
        them so the application can subscribe again.

        A possibly transmitted subscription request has up to 10 seconds after
        successful recovery to receive its confirmation. An unresolved request
        reports an unknown outcome through its subscription error event.

        Setup waits up to 10 seconds for the first ConnectionDetails frame.
        Failures emit recoverConnectionError and raise the original exception.
        Caller cancellation propagates, and a discarded setup closes its socket.
        """
        return await self._run_connection(WebSocketEvents.recoverConnectionError, recover=True)

    @property
    def _is_ready(self):
        return self._ready_since is not None

    @_is_ready.setter
    def _is_ready(self, ready):
        if ready:
            self._ready_since = asyncio.get_running_loop().time()
            for waiter in self._readiness_waiters:
                if not waiter.done():
                    waiter.set_result(None)
        else:
            self._ready_since = None

    async def _wait_until_ready(self):
        if self._is_ready:
            return

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _READINESS_TIMEOUT
        try:
            async with asyncio.timeout_at(deadline):
                while not self._is_ready:
                    # A waiter belongs to its caller's loop rather than the client.
                    waiter = loop.create_future()
                    self._readiness_waiters[waiter] = None
                    try:
                        await waiter
                    finally:
                        self._readiness_waiters.pop(waiter)
                if self._ready_since >= deadline:
                    raise TimeoutError()
        except TimeoutError:
            self._report_error_event(WebSocketEvents.connectionNotReady)
            raise TimeoutError(
                f"WebSocket connection did not become ready within {_READINESS_TIMEOUT} seconds"
            ) from None

    async def send_message(self, message):
        """Send a message once the WebSocket connection is ready.

        Args:
            message (Any): The message to be sent.

        Raises:
            TimeoutError: If this call waits 10 seconds without a ready connection.
            Exception: If encoding or sending the message fails.

        A readiness timeout triggers connectionNotReady before any send attempt.
        Once ready, the client attempts to send once and propagates any error
        through sendMessageError so the caller can decide whether to retry.
        """
        try:
            await self._wait_until_ready()
            send = self.get_connection().send
            payload = json.dumps(message)
            write = _subscription_write.get()
            if write is not None:
                client, message_id, before_send = write
                if (
                    client is self
                    and isinstance(message, (list, tuple))
                    and message
                    and isinstance(message[0], dict)
                    and message[0].get("messageId") == message_id
                ):
                    before_send()
            await send(payload)
        except Exception as e:
            self._report_error_event(WebSocketEvents.sendMessageError, e)
            raise

    async def _send_subscription_message(self, request, before_send):
        # The public send override can delegate to the normal transport guard.
        token = _subscription_write.set((self, request[0]["messageId"], before_send))
        try:
            await self.send_message(request)
        finally:
            _subscription_write.reset(token)

    async def create_subscription(self, events):
        """
            Submits a request to create a WebSocket subscription.

            Awaiting this method completes request submission. A matching server
            response is reported through subscriptionCreated or createSubscriptionError.

            Args:
                events (list): A required, non-empty list of events to subscribe to.

            Raises:
                TimeoutError: If this call waits 10 seconds without a ready connection.
                Exception: If any error occurs during the process, if events are omitted, None, or empty, if a subscription creation is already in progress, or if a subscription already exists.

            Note:
                - Events are required: an omitted argument is rejected by ordinary Python argument checking, and None or empty events raise "Events are undefined" before any request is sent or any receive listener is attached.
                - The client retains and reuses a single subscription object; a retry after a failed creation and a creation after removal reuse the retained object's existing registration flow with the newly supplied events.
                - Rejects a call while a subscription creation is already in progress with "WebSocket subscription creation is already in progress; wait for subscriptionCreated or createSubscriptionError before retrying".
                - Rejects a call after a subscription has been created with "A WebSocket subscription already exists; use update_subscription() to change its events or remove_subscription() before creating another".
                - Rejections are delivered through the createSubscriptionError event and raised to the caller.
                - Waits for connection readiness before checking subscription state and registering a request. A readiness timeout triggers connectionNotReady without submitting a request. A session change invalidates a waiting request.
        """
        try:
            if not events or len(events) == 0:
                raise Exception("Events are undefined")

            generation = self._session_generation
            await self._wait_until_ready()
            if generation and self._session_generation != generation:
                raise RuntimeError("WebSocket session changed before the subscription request could be sent")
            if self._subscription is None:
                self._subscription = WebSocketSubscription(self)
            subscription = self._subscription

            if subscription._operation_pending() and subscription.get_subscription_info() is None:
                raise Exception("WebSocket subscription creation is already in progress; wait for subscriptionCreated or createSubscriptionError before retrying")
            if subscription.get_subscription_info() is not None:
                raise Exception("A WebSocket subscription already exists; use update_subscription() to change its events or remove_subscription() before creating another")

            await subscription.register(events)

        except Exception as e:
            self._report_error_event(WebSocketEvents.createSubscriptionError, e)
            raise

    async def update_subscription(self, subscription, events=None):
        """
            Submits a request to update an existing WebSocket subscription.

            Awaiting this method completes request submission. A matching server
            response is reported through subscriptionUpdated or updateSubscriptionError.

            Args:
                subscription : The WebSocket subscription to update.
                events (list, optional): A list of events to update the subscription with. Default is None.

            Returns:
                WebSocketSubscription: The supplied subscription object. Its confirmed state
                changes after a matching successful response.

            Raises:
                Exception: If any error occurs during the process.

            Note:
                - Updates the specified WebSocket subscription with the new events provided.
                - If sending fails, triggers updateSubscriptionError and raises the original error. After recovery, an uncertain pending update may report a separate unknown-outcome error.
        """
        try:
            await subscription.update(events)
            return subscription
        except Exception as e:
            self._report_error_event(WebSocketEvents.updateSubscriptionError, e)
            raise

    async def remove_subscription(self, subscription):
        """
            Submits a request to remove an existing WebSocket subscription.

            Awaiting this method completes request submission. A matching server
            response is reported through subscriptionRemoved or removeSubscriptionError.

            Args:
                subscription : The WebSocket subscription to remove.

            Raises:
                Exception: If any error occurs during the removal process.

            Note:
                - Removes the specified WebSocket subscription.
                - If sending fails, triggers removeSubscriptionError and raises the original error. After recovery, an uncertain pending removal may report a separate unknown-outcome error.
        """
        try:
            await subscription.remove()
        except Exception as e:
            self._report_error_event(WebSocketEvents.removeSubscriptionError, e)
            raise
