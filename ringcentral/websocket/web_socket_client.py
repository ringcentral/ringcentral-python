#!/usr/bin/env python
# encoding: utf-8
from .._observable import Observable, _offload_with_callbacks
import websockets
from .web_socket_subscription import WebSocketSubscription
from .events import WebSocketEvents
import json
import asyncio
import uuid
from contextlib import suppress


_CONNECTION_DETAILS_TIMEOUT = 10
_WEBSOCKET_TOKEN_ENDPOINT = "/restapi/oauth/wstoken"


_READINESS_TIMEOUT = 10


class WebSocketClient(Observable):
    def __init__(self, platform):
        Observable.__init__(self)
        self._platform = platform
        self._web_socket = None
        self._done = False
        self._ready_since = None
        self._readiness_waiters = {}
        self._heartbeat_task = None
        self._subscription = None

    async def create_new_connection(self):
        """
        Creates a new WebSocket connection.

        Returns:
            Any: Response object containing the result of the connection creation.

        Raises:
            Exception: If any error occurs during the process.

        Note:
            - Fetches the WebSocket token off the event loop. SDK callbacks run on that loop.
            - Attempts to open a WebSocket connection using the retrieved token's URI and access token.
            - Reports a connection setup failure once through createConnectionError and raises the original exception.
            - Waits up to 10 seconds for the initial ConnectionDetails frame after opening the socket.
            - Timeout, setup failure, and cancellation before readiness close the socket if it opened.
            - Cancellation during token acquisition prevents dialing. The HTTP request may already be in flight.
        """
        ws_uri, ws_access_token = await self._get_connection_parameters(WebSocketEvents.createConnectionError)
        return await self.open_connection(ws_uri, ws_access_token)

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
            self.trigger(WebSocketEvents.getTokenError, e)
            raise

    _default_token_getter = get_web_socket_token

    async def _get_web_socket_token_async(self):
        get_token = self.get_web_socket_token
        if getattr(get_token, "__func__", None) is not WebSocketClient._default_token_getter:
            return await _offload_with_callbacks(get_token)

        try:
            if getattr(type(self._platform), "_post_web_socket_token", None) is None:
                response = await _offload_with_callbacks(
                    lambda: self._platform.post(_WEBSOCKET_TOKEN_ENDPOINT, body={})
                )
            else:
                response = await self._platform._post_web_socket_token(_WEBSOCKET_TOKEN_ENDPOINT)
            return response.json_dict()
        except Exception as error:
            self.trigger(WebSocketEvents.getTokenError, error)
            raise

    async def _get_connection_parameters(self, setup_error_event):
        try:
            token = await self._get_web_socket_token_async()
            return token["uri"], token["ws_access_token"]
        except Exception as error:
            self._report_setup_error(setup_error_event, error)
            raise

    async def open_connection(self, ws_uri, ws_access_token):
        """
            Opens a WebSocket connection.

            Args:
                ws_uri (str): The WebSocket URI.
                ws_access_token (str): The access token for WebSocket authentication.

            Raises:
                Exception: If any error occurs during the process.

            Note:
                - Attempts to establish a WebSocket connection to the provided URI with the given access token.
                - Upon successful connection, sets up a heartbeat mechanism to maintain the connection.
                - Triggers the connectionCreated event upon successful connection establishment.
                - Listens for incoming messages and triggers the receiveMessage event for each received message.
                - Isolates receive-message handler failures so a handler that raises does not stop delivery to the remaining handlers or reception of future messages; each failure triggers the receiveMessageError event with the original exception.
                - Waits up to 10 seconds for the initial ConnectionDetails frame after opening the socket.
                - Closes the opened socket if setup fails, times out, or is cancelled before readiness.
                - Reports a setup failure once through createConnectionError and raises the original error. Cancellation propagates to the calling task.
                - A failure from receiving messages after the initial handshake triggers the receiveMessageError event once; it is not reported as a connection-creation error and does not propagate to the connection-setup or recovery wrappers.
                - When the receive loop terminates (receive failure, cancellation, or intentional closure), the client is marked not ready and its heartbeat task is cancelled.
                - An intentional closure does not trigger the receiveMessageError event.
        """
        return await self._open_connection(ws_uri, ws_access_token, WebSocketEvents.createConnectionError)

    async def _open_connection(self, ws_uri, ws_access_token, setup_error_event):
        websocket = None
        connection_info = None
        try:
            websocket = await websockets.connect(
                f"{ws_uri}?access_token={ws_access_token}"
            )
            async with asyncio.timeout(_CONNECTION_DETAILS_TIMEOUT):
                connection_message = await websocket.recv()
            connection_details = json.loads(connection_message)
            if (
                not isinstance(connection_details, list)
                or not connection_details
                or not isinstance(connection_details[0], dict)
                or connection_details[0].get("type") != "ConnectionDetails"
            ):
                raise ValueError("Expected an initial WebSocket ConnectionDetails frame")

            self._done = False
            connection_info = {
                "connection": websocket,
                "connection_details": connection_message,
            }
            self._web_socket = connection_info
            self._is_ready = True
            self.trigger(WebSocketEvents.connectionCreated, self)
        except (Exception, asyncio.CancelledError) as error:
            if connection_info is not None and self._web_socket is connection_info:
                self._is_ready = False
                self._web_socket = None
            try:
                if websocket is not None:
                    await self._close_failed_setup_socket(websocket)
            finally:
                if not isinstance(error, asyncio.CancelledError):
                    self._report_setup_error(setup_error_event, error)
            raise

        # heartbeat every 10 minutes
        async def timer_function():
            while True:
                if self._done:
                    timer.cancel()
                    break
                await asyncio.sleep(600)
                await self.send_message([{"type": "Heartbeat", "messageId": str(uuid.uuid4())}])
        timer = asyncio.create_task(timer_function())
        self._heartbeat_task = timer

        try:
            await asyncio.sleep(0)
            while True:
                message = await websocket.recv()
                self.trigger(WebSocketEvents.receiveMessage, message)
                await asyncio.sleep(0)
        except Exception as e:
            if not self._done:
                self.trigger(WebSocketEvents.receiveMessageError, e)
        finally:
            self._is_ready = False
            timer.cancel()

    async def _close_failed_setup_socket(self, websocket):
        async def close():
            with suppress(Exception):
                await websocket.close()

        close_task = asyncio.create_task(close())
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            # Let the close handshake finish before propagating cancellation.
            await asyncio.shield(close_task)
            raise

    def _report_setup_error(self, event, error):
        # Keep a failing observer from replacing the connection error.
        with suppress(Exception):
            self.trigger(event, error)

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
        return self._web_socket

    def get_connection(self):
        return self._web_socket["connection"]

    async def close_connection(self):
        """
            Closes the WebSocket connection.

            Raises:
                Exception: If any error occurs during the process.

            Note:
                - Sets the `_done` flag to True to signal the termination of the heartbeat mechanism.
                - Sets the `_is_ready` flag to False to indicate that the connection is no longer ready.
                - Retrieves the WebSocket connection using `get_connection`.
                - Closes the WebSocket connection.
                - Triggers the closeConnectionError event if an error occurs during the closing process and raises the exception.
        """
        try:
            self._done = True
            self._is_ready = False
            ws_connection = self.get_connection()
            await ws_connection.close()
        except Exception as e:
            self.trigger(WebSocketEvents.closeConnectionError, e)
            raise

    async def recover_connection(self):
        """Reconnect and report setup failures through recoverConnectionError.

        The WebSocket token is fetched off the event loop, with SDK callbacks on that loop.
        The opened socket is closed if waiting for the initial ConnectionDetails frame fails,
        exceeds 10 seconds, or is cancelled. The original error or cancellation
        propagates to the calling task.
        """
        ws_uri, ws_access_token = await self._get_connection_parameters(WebSocketEvents.recoverConnectionError)
        return await self._open_connection(ws_uri, ws_access_token, WebSocketEvents.recoverConnectionError)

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
            self.trigger(WebSocketEvents.connectionNotReady)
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
            await self.get_connection().send(json.dumps(message))
        except Exception as e:
            self.trigger(WebSocketEvents.sendMessageError, e)
            raise

    async def create_subscription(self, events):
        """
            Creates a subscription to WebSocket events.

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
                - Waits for connection readiness before checking subscription state and registering a request. A readiness timeout triggers connectionNotReady without submitting a request.
        """
        try:
            if not events or len(events) == 0:
                raise Exception("Events are undefined")

            await self._wait_until_ready()
            if self._subscription is None:
                self._subscription = WebSocketSubscription(self)
            subscription = self._subscription

            if subscription._pending_creation_message_id is not None:
                raise Exception("WebSocket subscription creation is already in progress; wait for subscriptionCreated or createSubscriptionError before retrying")
            if subscription.get_subscription_info() is not None:
                raise Exception("A WebSocket subscription already exists; use update_subscription() to change its events or remove_subscription() before creating another")

            await subscription.register(events)

        except Exception as e:
            self.trigger(WebSocketEvents.createSubscriptionError, e)
            raise

    async def update_subscription(self, subscription, events=None):
        """
            Updates an existing WebSocket subscription with new events.

            Args:
                subscription : The WebSocket subscription to update.
                events (list, optional): A list of events to update the subscription with. Default is None.

            Returns:
                WebSocketSubscription: The updated WebSocket subscription.

            Raises:
                Exception: If any error occurs during the process.

            Note:
                - Updates the specified WebSocket subscription with the new events provided.
                - If the update is successful, returns the updated WebSocket subscription.
                - If an error occurs during the update process, triggers the updateSubscriptionError event and raises an exception.
        """
        try:
            await subscription.update(events)
            return subscription
        except Exception as e:
            self.trigger(WebSocketEvents.updateSubscriptionError, e)
            raise

    async def remove_subscription(self, subscription):
        """
            Removes an existing WebSocket subscription.

            Args:
                subscription : The WebSocket subscription to remove.

            Raises:
                Exception: If any error occurs during the removal process.

            Note:
                - Removes the specified WebSocket subscription.
                - If the removal is successful, the subscription is effectively unsubscribed from the events it was subscribed to.
                - If an error occurs during the removal process, triggers the removeSubscriptionError event and raises an exception.
        """
        try:
            await subscription.remove()
        except Exception as e:
            self.trigger(WebSocketEvents.removeSubscriptionError, e)
            raise


if __name__ == "__main__":
    pass
