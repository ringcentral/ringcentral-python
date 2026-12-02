import asyncio
import contextlib
import gc
import io
import json
import threading
import unittest
import uuid
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from requests import Response, Session
from requests.exceptions import ReadTimeout

from .. import SDK
from ..http.api_exception import ApiException
from ..platform.events import Events
from .events import WebSocketEvents
from .web_socket_client import WebSocketClient
from .web_socket_subscription import WebSocketSubscription


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.received = []
        self.closed = False
        self._fail_next_recv = False
        self._receive_error = None
        self._frames = asyncio.Queue()

    def fail_next_receive(self, error):
        self._fail_next_recv = True
        self._receive_error = error

    def push(self, frame):
        self._frames.put_nowait(frame)

    def has_pending_frames(self):
        return self._frames.qsize() > 0

    async def recv(self):
        if self._fail_next_recv:
            self._fail_next_recv = False
            raise self._receive_error
        frame = await self._frames.get()
        if frame is None:
            raise ConnectionResetError("connection closed")
        self.received.append(frame)
        return frame

    async def send(self, message):
        self.sent.append(message)

    async def close(self):
        self.closed = True
        self._frames.put_nowait(None)


class GatedSendWebSocket(FakeWebSocket):
    def __init__(self):
        super().__init__()
        self.send_started = asyncio.Event()
        self.send_gate = asyncio.Event()

    async def send(self, message):
        self.send_started.set()
        await self.send_gate.wait()
        await FakeWebSocket.send(self, message)


class FlakySendWebSocket(FakeWebSocket):
    def __init__(self, error):
        super().__init__()
        self._send_error = error

    async def send(self, message):
        if self._send_error is not None:
            error = self._send_error
            self._send_error = None
            await FakeWebSocket.send(self, message)
            raise error
        await FakeWebSocket.send(self, message)


class RecordingHandler:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, *args):
        self.calls.append(args)
        if self.error is not None:
            raise self.error


EVENT_FILTERS = ["/restapi/v1.0/account/~/extension/~/presence"]
OTHER_FILTERS = ["/restapi/v1.0/account/~/extension/~/message-store"]


def connection_details_frame(token=None, recovery_state=None):
    header = {"type": "ConnectionDetails", "status": 200}
    if token is not None:
        header["wsc"] = {"sequence": 1, "token": token}
    body = {"creationTime": "2026-12-01T12:00:00Z", "recoveryTimeout": 30, "recoveryBufferSize": 100}
    if recovery_state is not None:
        body["recoveryState"] = recovery_state
    return json.dumps([header, body])


def subscription_creation_frame(message_id, status=200, event_filters=EVENT_FILTERS):
    return json.dumps([
        {
            "type": "ClientRequest",
            "messageId": message_id,
            "status": status,
        },
        {
            "uri": "/restapi/v1.0/subscription/fake-subscription",
            "id": "fake-subscription",
            "status": "Active",
            "eventFilters": event_filters,
            "deliveryMode": {"transportType": "WebSocket"},
        },
    ])


def subscription_removal_frame(message_id):
    return json.dumps([
        {
            "type": "ClientRequest",
            "messageId": message_id,
            "status": 200,
        },
    ])


def server_notification_frame():
    return json.dumps([
        {
            "type": "ServerNotification",
            "messageId": str(uuid.uuid4()),
        },
        {
            "uri": "/restapi/v1.0/subscription/fake-subscription",
            "event": {"/restapi/v1.0/account/~/extension/~/presence": {"activeCalls": []}},
        },
    ])


class WebSocketClientTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = SDK("client", "secret", "https://example.test")
        self.sdk.platform().auth().set_data({
            "access_token": "access", "token_type": "bearer", "expires_in": 3600,
        })
        self.client = self.sdk.create_web_socket_client()

        def send_token(_session, request, **_kwargs):
            self.assertEqual(request.url, "https://example.test/restapi/oauth/wstoken")
            return web_socket_token_response(request)

        self.enterContext(mock.patch.object(Session, "send", send_token))

    async def test_close_returns_normally_without_a_socket(self):
        errors = RecordingHandler()
        self.client.on(WebSocketEvents.closeConnectionError, errors)

        await self.client.close_connection()
        await self.client.close_connection()

        self.assertIsNone(self.client.get_connection_info())
        self.assertEqual(errors.calls, [])

    async def test_sdk_setup_uses_private_open_path_and_direct_open_stays_public(self):
        original, recovered, direct = (FakeWebSocket() for _ in range(3))
        calls = []

        class CustomClient(WebSocketClient):
            async def open_connection(self, ws_uri, ws_access_token):
                calls.append((ws_uri, ws_access_token))
                return await super().open_connection(ws_uri, ws_access_token)

        self.client = CustomClient(self.sdk.platform())
        with mock.patch("websockets.connect", new=mock.AsyncMock(side_effect=[original, recovered, direct])) as dial:
            first = await self.start_connection(
                self.client.create_new_connection(), original, connection_details_frame("previous")
            )
            await self.client.close_connection()
            await first
            second = await self.start_connection(
                self.client.recover_connection(), recovered, connection_details_frame("latest", "Successful")
            )
            self.assertEqual(calls, [])
            await self.client.close_connection()
            await second
            await self.start_connection(
                self.client.open_connection("wss://direct", "direct-token"), direct, connection_details_frame()
            )

        self.assertEqual(calls, [("wss://direct", "direct-token")])
        self.assertEqual(parse_qs(urlsplit(dial.call_args_list[1].args[0]).query)["wsc"], ["previous"])
        dial.assert_awaited_with("wss://direct?access_token=direct-token")
        self.assertIs(self.client.get_connection(), direct)

    async def test_clients_created_from_one_sdk_own_independent_sockets(self):
        sdk = SDK("unused", "unused", "https://unused.invalid")
        first, second = sdk.create_web_socket_client(), sdk.create_web_socket_client()
        first_socket, second_socket = FakeWebSocket(), FakeWebSocket()
        with mock.patch("websockets.connect", new=mock.AsyncMock(side_effect=[first_socket, second_socket])):
            self.client = first
            first_task = await self.start_connection(
                first.open_connection("wss://first", "first-token"), first_socket, connection_details_frame()
            )
            self.client = second
            second_task = await self.start_connection(
                second.open_connection("wss://second", "second-token"), second_socket, connection_details_frame()
            )
            await first.close_connection()
            await asyncio.wait_for(first_task, 2)
            await second.send_message({"remaining": "second"})

        self.assertTrue(first_socket.closed)
        self.assertFalse(second_socket.closed)
        self.assertFalse(second_task.done())
        self.assertEqual(first_socket.sent, [])
        self.assertEqual([json.loads(message) for message in second_socket.sent], [{"remaining": "second"}])

    async def test_setup_claim_precedes_token_request_and_close_prevents_a_late_dial(self):
        loop = asyncio.get_running_loop()
        token_started = asyncio.Event()
        finish_token_request = threading.Event()
        ready = RecordingHandler()
        self.client.on(WebSocketEvents.connectionCreated, ready)

        def get_token(_session, request, **_kwargs):
            loop.call_soon_threadsafe(token_started.set)
            if not finish_token_request.wait(5):
                raise TimeoutError("test token request stalled")
            return web_socket_token_response(request, "late-token")

        with (
            mock.patch.object(Session, "send", autospec=True, side_effect=get_token) as token_request,
            mock.patch("websockets.connect", new_callable=mock.AsyncMock) as dial,
        ):
            first = asyncio.create_task(self.client.create_new_connection())
            try:
                await asyncio.wait_for(token_started.wait(), 2)
                with self.assertRaisesRegex(RuntimeError, "setup is already in progress"):
                    await self.client.create_new_connection()
                with self.assertRaisesRegex(RuntimeError, "setup is already in progress"):
                    await self.client.open_connection("wss://direct", "direct-token")
                await self.client.close_connection()
                await self.client.close_connection()
                finish_token_request.set()
                with self.assertRaisesRegex(RuntimeError, "setup was invalidated"):
                    await asyncio.wait_for(first, 2)
            finally:
                finish_token_request.set()
                await asyncio.gather(first, return_exceptions=True)

        token_request.assert_called_once()
        dial.assert_not_awaited()
        self.assertEqual(ready.calls, [])
        self.assertIsNone(self.client.get_connection_info())

    async def test_close_failure_reports_the_original_error(self):
        socket = FakeWebSocket()
        failure = OSError("socket close failed")
        errors = RecordingHandler(RuntimeError("observer failed"))
        self.client.on(WebSocketEvents.closeConnectionError, errors)
        with mock.patch("websockets.connect", new=mock.AsyncMock(return_value=socket)):
            task = await self.start_connection(
                self.client.create_new_connection(), socket, connection_details_frame()
            )
            with mock.patch.object(socket, "close", side_effect=failure):
                with self.assertRaises(OSError) as raised:
                    await self.client.close_connection()
            self.assertFalse(socket.closed)
            await self.client.close_connection()
            self.assertTrue(socket.closed)
            await asyncio.wait_for(task, 2)

        self.assertIs(raised.exception, failure)
        self.assertEqual(errors.calls, [(failure,)])

    async def test_recovery_uses_fresh_access_token_and_latest_connection_token(self):
        sockets = [FakeWebSocket(), FakeWebSocket(), FakeWebSocket()]
        dial = mock.AsyncMock(side_effect=sockets)
        tokens = iter(("initial access", "first recovery access", "second recovery access"))

        def send(_session, request, **_kwargs):
            return web_socket_token_response(request, next(tokens))

        with mock.patch("websockets.connect", dial), mock.patch.object(Session, "send", send):
            first = await self.start_connection(
                self.client.create_new_connection(), sockets[0], connection_details_frame("old+/=")
            )
            created = RecordingHandler()
            self.client.on(WebSocketEvents.subscriptionCreated, created)
            await self.client.create_subscription(EVENT_FILTERS)
            await self.deliver_creation_response(sockets[0])
            await self.wait_until(lambda: bool(created.calls))
            subscription = created.calls[0][0]
            confirmed = subscription.get_subscription_info()
            await self.client.close_connection()
            await first

            second = await self.start_connection(
                self.client.recover_connection(), sockets[1], connection_details_frame("new+/=", "Successful")
            )
            self.assertEqual(subscription.get_subscription_info(), confirmed)
            await self.stop_receive_loop(second)
            await self.start_connection(
                self.client.recover_connection(), sockets[2], connection_details_frame("newest", "Successful")
            )
            self.assertEqual(subscription.get_subscription_info(), confirmed)

        queries = [parse_qs(urlsplit(call.args[0]).query) for call in dial.call_args_list]
        self.assertEqual(queries, [
            {"access_token": ["initial access"]},
            {"access_token": ["first recovery access"], "wsc": ["old+/="]},
            {"access_token": ["second recovery access"], "wsc": ["new+/="]},
        ])
        self.assertEqual(sockets[1].sent, [])
        self.assertEqual(sockets[2].sent, [])

    async def test_recovery_retains_a_token_only_for_the_restored_session(self):
        initial, retained, lost, fresh = (FakeWebSocket() for _ in range(4))
        dial = mock.AsyncMock(side_effect=[initial, retained, lost, fresh])
        with mock.patch("websockets.connect", dial):
            running = await self.start_connection(
                self.client.create_new_connection(), initial, connection_details_frame("saved")
            )
            for socket, state in ((retained, "Successful"), (lost, "Failed"), (fresh, None)):
                await self.client.close_connection()
                await asyncio.wait_for(running, 2)
                running = await self.start_connection(
                    self.client.recover_connection(), socket, connection_details_frame(recovery_state=state)
                )

        queries = [parse_qs(urlsplit(call.args[0]).query) for call in dial.call_args_list]
        self.assertEqual([query.get("wsc") for query in queries], [None, ["saved"], ["saved"], None])

    async def test_lost_session_invalidates_queued_subscription_operations(self):
        for method in ("create_subscription", "update_subscription", "remove_subscription"):
            with self.subTest(method=method):
                self.client = self.sdk.create_web_socket_client()
                old_socket, new_socket = FakeWebSocket(), FakeWebSocket()
                with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[old_socket, new_socket])):
                    first = await self.start_connection(
                        self.client.create_new_connection(), old_socket, connection_details_frame("old")
                    )
                    subscription = None
                    if method != "create_subscription":
                        subscription = await self.confirm_subscription(old_socket)
                    await old_socket.close()
                    await first

                    if method == "create_subscription":
                        args = (EVENT_FILTERS,)
                    elif method == "update_subscription":
                        args = (subscription, OTHER_FILTERS)
                    else:
                        args = (subscription,)
                    operation = asyncio.create_task(getattr(self.client, method)(*args))
                    await asyncio.sleep(0)
                    self.assertFalse(operation.done())

                    state_at_readiness = []
                    self.client.on(
                        WebSocketEvents.connectionCreated,
                        lambda _: state_at_readiness.append(
                            subscription.get_subscription_info() if subscription is not None else None
                        ),
                    )
                    await self.start_connection(
                        self.client.recover_connection(), new_socket, connection_details_frame("new", "Failed")
                    )
                    with self.assertRaisesRegex(RuntimeError, "session changed"):
                        await operation

                    self.assertEqual(state_at_readiness, [None])
                    self.assertEqual(new_socket.sent, [])
                    await self.client.create_subscription(OTHER_FILTERS)
                    request = json.loads(new_socket.sent[0])
                    self.assertEqual(request[0]["method"], "POST")
                    self.assertEqual(request[1]["eventFilters"], OTHER_FILTERS)

    async def test_late_confirmations_after_recovery_commit_each_operation_once(self):
        cases = (
            ("POST", WebSocketEvents.subscriptionCreated),
            ("PUT", WebSocketEvents.subscriptionUpdated),
            ("DELETE", WebSocketEvents.subscriptionRemoved),
        )
        for method, event in cases:
            with self.subTest(method=method):
                self.client = self.sdk.create_web_socket_client()
                old_socket, new_socket = FakeWebSocket(), FakeWebSocket()
                with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[old_socket, new_socket])):
                    first = await self.start_connection(
                        self.client.create_new_connection(), old_socket, connection_details_frame("old")
                    )
                    subscription = await self.start_subscription_operation(old_socket, method)
                    confirmed = subscription.get_subscription_info() if subscription is not None else None
                    completed = RecordingHandler()
                    self.client.on(event, completed)
                    request = json.loads(old_socket.sent[-1])
                    self.assertEqual(request[0]["method"], method)

                    await old_socket.close()
                    await first
                    await self.start_connection(
                        self.client.recover_connection(), new_socket, connection_details_frame("new", "Successful")
                    )
                    self.assertEqual(completed.calls, [])
                    if subscription is not None:
                        self.assertEqual(subscription.get_subscription_info(), confirmed)

                    confirmation = self.confirmation_for(request)
                    new_socket.push(confirmation)
                    new_socket.push(confirmation)
                    await self.wait_until_frames_delivered(new_socket)
                    self.assertEqual(len(completed.calls), 1)
                    self.assertEqual(new_socket.sent, [])
                    if method == "POST":
                        self.assertEqual(completed.calls[0][0].get_subscription_info()[1]["id"], "fake-subscription")
                    elif method == "PUT":
                        self.assertEqual(subscription.get_subscription_info()[1]["eventFilters"], OTHER_FILTERS)
                    else:
                        self.assertIsNone(subscription.get_subscription_info())

    async def test_missing_confirmations_report_unknown_and_allow_next_operation(self):
        cases = (
            ("POST", WebSocketEvents.createSubscriptionError, WebSocketEvents.subscriptionCreated),
            ("PUT", WebSocketEvents.updateSubscriptionError, WebSocketEvents.subscriptionUpdated),
            ("DELETE", WebSocketEvents.removeSubscriptionError, WebSocketEvents.subscriptionRemoved),
        )
        for method, error_event, success_event in cases:
            with self.subTest(method=method):
                self.client = self.sdk.create_web_socket_client()
                old_socket, new_socket = FakeWebSocket(), FakeWebSocket()
                with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[old_socket, new_socket])):
                    first = await self.start_connection(
                        self.client.create_new_connection(), old_socket, connection_details_frame("old")
                    )
                    subscription = await self.start_subscription_operation(old_socket, method)
                    confirmed = subscription.get_subscription_info() if subscription is not None else None
                    failed, completed = RecordingHandler(), RecordingHandler()
                    self.client.on(error_event, failed)
                    self.client.on(success_event, completed)
                    request = json.loads(old_socket.sent[-1])

                    await old_socket.close()
                    await first
                    with self.control_loop_time() as advance:
                        await self.start_connection(
                            self.client.recover_connection(), new_socket, connection_details_frame("new", "Successful")
                        )
                        self.assertEqual(failed.calls, [])
                        advance(11)
                        await self.wait_until(lambda: bool(failed.calls))

                    self.assertEqual(len(failed.calls), 1)
                    self.assertIsInstance(failed.calls[0][0], TimeoutError)
                    self.assertIn("outcome is unknown", str(failed.calls[0][0]))
                    self.assertEqual(completed.calls, [])
                    self.assertEqual(new_socket.sent, [])
                    if subscription is not None:
                        self.assertEqual(subscription.get_subscription_info(), confirmed)

                    if subscription is None:
                        await self.client.create_subscription(OTHER_FILTERS)
                    else:
                        await self.client.update_subscription(subscription, EVENT_FILTERS)
                    retry = json.loads(new_socket.sent[0])
                    self.assertNotEqual(retry[0]["messageId"], request[0]["messageId"])

                    new_socket.push(self.confirmation_for(request))
                    await self.wait_until_frames_delivered(new_socket)
                    self.assertEqual(completed.calls, [])
                    if subscription is not None:
                        self.assertEqual(subscription.get_subscription_info(), confirmed)

    async def test_reconnect_without_a_recovery_token_clears_confirmed_and_pending_state(self):
        old_socket, fresh_socket = FakeWebSocket(), FakeWebSocket()
        dial = mock.AsyncMock(side_effect=[old_socket, fresh_socket])
        with mock.patch("websockets.connect", dial):
            first = await self.start_connection(
                self.client.create_new_connection(), old_socket, connection_details_frame()
            )
            subscription = await self.confirm_subscription(old_socket)
            await self.client.update_subscription(subscription, OTHER_FILTERS)
            await old_socket.close()
            await first

            await self.start_connection(
                self.client.recover_connection(), fresh_socket, connection_details_frame("new")
            )
            self.assertNotIn("wsc", parse_qs(urlsplit(dial.call_args.args[0]).query))
            self.assertIsNone(subscription.get_subscription_info())
            self.assertEqual(fresh_socket.sent, [])
            await self.client.create_subscription(OTHER_FILTERS)
            self.assertEqual(json.loads(fresh_socket.sent[0])[0]["method"], "POST")

    async def test_superseded_receiver_cannot_dispatch_or_clear_new_connection_readiness(self):
        old_socket, new_socket = FakeWebSocket(), FakeWebSocket()
        received = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, received)
        old_reading = asyncio.Event()
        release_old_read = asyncio.Event()
        read_initial = old_socket.recv

        async def receive_old_message():
            if not old_socket.received:
                return await read_initial()
            old_reading.set()
            await release_old_read.wait()
            return server_notification_frame()

        with (
            mock.patch("websockets.connect", new=mock.AsyncMock(side_effect=[old_socket, new_socket])),
            mock.patch.object(old_socket, "recv", side_effect=receive_old_message),
        ):
            first = await self.start_connection(
                self.client.create_new_connection(), old_socket, connection_details_frame("old")
            )
            await asyncio.wait_for(old_reading.wait(), 2)
            await self.client.close_connection()
            await self.start_connection(
                self.client.recover_connection(), new_socket, connection_details_frame("new", "Successful")
            )
            release_old_read.set()
            await asyncio.wait_for(first, 2)
            self.assertTrue(old_socket.closed)
            self.assertEqual(received.calls, [])
            await asyncio.wait_for(self.client.send_message({"type": "ClientRequest"}), 2)
            self.assertEqual(old_socket.sent, [])
            self.assertEqual([json.loads(message) for message in new_socket.sent], [{"type": "ClientRequest"}])

    async def test_json_heartbeat_uses_its_socket_and_stops_after_close(self):
        old_socket, new_socket = FakeWebSocket(), FakeWebSocket()
        with (
            mock.patch("websockets.connect", new=mock.AsyncMock(side_effect=[old_socket, new_socket])),
            self.control_loop_time() as advance,
        ):
            first = await self.start_connection(
                self.client.create_new_connection(), old_socket, connection_details_frame("old")
            )
            await asyncio.sleep(0)
            advance(600)
            await self.wait_until(lambda: bool(old_socket.sent))
            await self.client.close_connection()
            await asyncio.wait_for(first, 2)
            await self.start_connection(
                self.client.recover_connection(), new_socket, connection_details_frame("new", "Successful")
            )
            await asyncio.sleep(0)
            advance(600)
            await self.wait_until(lambda: bool(new_socket.sent))

        self.assertEqual(len(old_socket.sent), 1)
        self.assertEqual(len(new_socket.sent), 1)
        for socket in (old_socket, new_socket):
            heartbeat, = json.loads(socket.sent[0])
            self.assertEqual(heartbeat["type"], "Heartbeat")
            self.assertTrue(heartbeat["messageId"])

    async def test_lost_session_resets_state_after_failed_setup_observer(self):
        original, failed_setup, fresh = (FakeWebSocket() for _ in range(3))
        with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[original, failed_setup, fresh])):
            first = await self.start_connection(
                self.client.create_new_connection(), original, connection_details_frame("old")
            )
            subscription = await self.confirm_subscription(original)
            await original.close()
            await first

            observer = RecordingHandler(RuntimeError("setup observer failed"))
            self.client.on(WebSocketEvents.connectionCreated, observer)
            failed_setup.push(connection_details_frame("refreshed", "Successful"))
            with self.assertRaisesRegex(RuntimeError, "setup observer failed"):
                await self.client.recover_connection()
            self.assertTrue(failed_setup.closed)
            self.client.off(WebSocketEvents.connectionCreated, observer)

            await self.start_connection(
                self.client.recover_connection(), fresh, connection_details_frame("fresh", "Failed")
            )
            self.assertIsNone(subscription.get_subscription_info())
            await self.client.create_subscription(OTHER_FILTERS)
            self.assertEqual(json.loads(fresh.sent[0])[0]["method"], "POST")

    async def test_lost_session_allows_subscribe_after_public_receive_handlers_were_removed(self):
        original, fresh = FakeWebSocket(), FakeWebSocket()
        with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[original, fresh])):
            first = await self.start_connection(
                self.client.create_new_connection(), original, connection_details_frame("old")
            )
            subscription = await self.confirm_subscription(original)
            self.client.on(WebSocketEvents.receiveMessage, RecordingHandler())
            self.client.off(WebSocketEvents.receiveMessage)
            await original.close()
            await first

            await self.start_connection(
                self.client.recover_connection(), fresh, connection_details_frame("fresh", "Failed")
            )
            self.assertIsNone(subscription.get_subscription_info())
            raw = RecordingHandler()
            notifications = RecordingHandler()
            self.client.on(WebSocketEvents.receiveMessage, raw)
            self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)
            fresh_session_frame = server_notification_frame()
            fresh.push(fresh_session_frame)
            await self.wait_until_frames_delivered(fresh)
            self.assertEqual(raw.calls, [(fresh_session_frame,)])
            self.assertEqual(notifications.calls, [])

            created = RecordingHandler()
            self.client.on(WebSocketEvents.subscriptionCreated, created)
            await self.client.create_subscription(OTHER_FILTERS)
            await self.deliver_creation_response(fresh)
            await self.wait_until(lambda: bool(created.calls))
            self.assertEqual(len(created.calls), 1)

    async def test_clearing_raw_observers_during_update_keeps_managed_delivery(self):
        socket = FakeWebSocket()
        await self.start_receive_loop_with(socket)
        subscription = await self.confirm_subscription(socket)
        raw = RecordingHandler()
        updated = RecordingHandler()
        notifications = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, raw)
        self.client.on(WebSocketEvents.subscriptionUpdated, updated)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)

        await self.client.update_subscription(subscription, OTHER_FILTERS)
        self.assertEqual(updated.calls, [])
        self.client.off(WebSocketEvents.receiveMessage)
        confirmation = self.confirmation_for(json.loads(socket.sent[-1]))
        notification = server_notification_frame()
        socket.push(confirmation)
        socket.push(notification)
        await self.wait_until_frames_delivered(socket)

        self.assertEqual(raw.calls, [])
        self.assertEqual(updated.calls, [(subscription,)])
        self.assertEqual(subscription.get_subscription_info(), json.loads(confirmation))
        self.assertEqual(notifications.calls, [(json.loads(notification),)])

    async def test_manual_raw_event_cannot_confirm_subscription_and_real_frame_is_raw_first(self):
        socket = FakeWebSocket()
        await self.start_receive_loop_with(socket)
        deliveries = []
        self.client.on(
            WebSocketEvents.subscriptionCreated,
            lambda subscription: deliveries.append(("managed", subscription.get_subscription_info())),
        )

        await self.client.create_subscription(EVENT_FILTERS)
        confirmation = self.confirmation_for(json.loads(socket.sent[-1]))
        self.client.on(WebSocketEvents.receiveMessage, lambda frame: deliveries.append(("raw", frame)))

        self.client.trigger(WebSocketEvents.receiveMessage, confirmation)
        self.assertEqual(deliveries, [("raw", confirmation)])

        socket.push(confirmation)
        await self.wait_until_frames_delivered(socket)
        self.assertEqual(deliveries, [
            ("raw", confirmation),
            ("raw", confirmation),
            ("managed", json.loads(confirmation)),
        ])

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "requires Python 3.12 eager tasks")
    async def test_close_started_by_raw_observer_invalidates_managed_delivery(self):
        socket = FakeWebSocket()
        await self.start_receive_loop_with(socket)
        created = RecordingHandler()
        closing = []
        self.client.on(WebSocketEvents.subscriptionCreated, created)

        def close_on_raw(_):
            closing.append(asyncio.eager_task_factory(
                asyncio.get_running_loop(), self.client.close_connection()
            ))

        await self.client.create_subscription(EVENT_FILTERS)
        self.client.on(WebSocketEvents.receiveMessage, close_on_raw)
        socket.push(self.confirmation_for(json.loads(socket.sent[-1])))
        await self.wait_until(lambda: bool(closing))
        await asyncio.wait_for(closing[0], 2)

        self.assertTrue(socket.closed)
        self.assertEqual(created.calls, [])

    async def test_managed_subscription_uses_private_send_and_direct_send_stays_public(self):
        overridden = []

        class CustomClient(WebSocketClient):
            async def send_message(self, message):
                overridden.append(message)
                await super().send_message(message)

        self.client = CustomClient(self.sdk.platform())
        socket = FakeWebSocket()
        with mock.patch("websockets.connect", mock.AsyncMock(return_value=socket)):
            await self.start_connection(
                self.client.open_connection("wss://example.test", "token"),
                socket,
                connection_details_frame(),
            )
            subscription = await self.confirm_subscription(socket)
            await self.client.update_subscription(subscription, OTHER_FILTERS)
            socket.push(self.confirmation_for(json.loads(socket.sent[-1])))
            await self.wait_until_frames_delivered(socket)
            await self.client.remove_subscription(subscription)
            socket.push(self.confirmation_for(json.loads(socket.sent[-1])))
            await self.wait_until_frames_delivered(socket)

            message = [{"type": "Heartbeat", "messageId": "direct-request"}]
            await self.client.send_message(message)
            self.assertEqual(overridden, [message])
            self.assertEqual(
                [json.loads(raw)[0]["method"] for raw in socket.sent[:-1]],
                ["POST", "PUT", "DELETE"],
            )
            self.assertEqual(json.loads(socket.sent[-1]), message)

    async def test_close_invalidates_creation_queued_before_the_first_session(self):
        original, replacement = FakeWebSocket(), FakeWebSocket()
        dial = mock.AsyncMock(side_effect=[original, replacement])
        errors = RecordingHandler()
        self.client.on(WebSocketEvents.createSubscriptionError, errors)

        with mock.patch("websockets.connect", dial):
            setup = asyncio.create_task(self.client.open_connection("wss://example.test", "token"))
            await self.wait_until(lambda: dial.await_count == 1)
            creation = asyncio.create_task(self.client.create_subscription(EVENT_FILTERS))
            await asyncio.sleep(0)

            await self.client.close_connection()
            with self.assertRaises(ConnectionResetError):
                await setup
            await self.start_connection(
                self.client.open_connection("wss://example.test", "new-token"),
                replacement,
                connection_details_frame(),
            )

            with self.assertRaisesRegex(RuntimeError, "session changed") as error:
                await creation
            self.assertEqual(errors.calls, [(error.exception,)])
            self.assertEqual(original.sent, [])
            self.assertEqual(replacement.sent, [])
            await self.confirm_subscription(replacement)

    async def test_close_invalidates_update_queued_before_successful_recovery(self):
        original, abandoned, recovered = (FakeWebSocket() for _ in range(3))
        sockets = iter((original, abandoned, recovered))
        recovery_dialed = asyncio.Event()

        async def dial(uri):
            socket = next(sockets)
            if socket is abandoned:
                recovery_dialed.set()
            return socket

        with mock.patch("websockets.connect", dial):
            await self.start_connection(
                self.client.open_connection("wss://example.test", "token"),
                original,
                connection_details_frame("saved"),
            )
            subscription = await self.confirm_subscription(original)
            confirmed = subscription.get_subscription_info()
            await self.client.close_connection()

            recovery = asyncio.create_task(self.client.recover_connection())
            await asyncio.wait_for(recovery_dialed.wait(), 2)
            update = asyncio.create_task(self.client.update_subscription(subscription, OTHER_FILTERS))
            await asyncio.sleep(0)
            await self.client.close_connection()
            with self.assertRaises(ConnectionResetError):
                await recovery

            await self.start_connection(
                self.client.recover_connection(), recovered, connection_details_frame("renewed", "Successful")
            )
            with self.assertRaisesRegex(RuntimeError, "session changed"):
                await update
            self.assertEqual(len(original.sent), 1)
            self.assertEqual(abandoned.sent, [])
            self.assertEqual(recovered.sent, [])
            self.assertEqual(subscription.get_subscription_info(), confirmed)

    async def test_fresh_session_invalidates_creation_queued_after_recovery_observer_failure(self):
        original, failed, fresh = (FakeWebSocket() for _ in range(3))
        observer_error = RuntimeError("connectionCreated observer failed")
        observer = RecordingHandler(observer_error)
        errors = RecordingHandler()
        self.client.on(WebSocketEvents.createSubscriptionError, errors)

        with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[original, failed, fresh])):
            first = await self.start_connection(
                self.client.open_connection("wss://example.test", "token"),
                original,
                connection_details_frame("saved"),
            )
            subscription = await self.confirm_subscription(original)
            confirmed = subscription.get_subscription_info()
            await original.close()
            await first

            self.client.on(WebSocketEvents.connectionCreated, observer)
            failed.push(connection_details_frame("renewed", "Successful"))
            try:
                with self.assertRaises(RuntimeError) as error:
                    await self.client.recover_connection()
            finally:
                self.client.off(WebSocketEvents.connectionCreated, observer)
            self.assertIs(error.exception, observer_error)
            self.assertTrue(failed.closed)
            self.assertEqual(subscription.get_subscription_info(), confirmed)

            creation = asyncio.create_task(self.client.create_subscription(OTHER_FILTERS))
            await asyncio.sleep(0)
            await self.start_connection(
                self.client.recover_connection(), fresh, connection_details_frame("fresh", "Failed")
            )

            with self.assertRaisesRegex(RuntimeError, "session changed") as error:
                await creation
            self.assertEqual(errors.calls, [(error.exception,)])
            self.assertIsNone(subscription.get_subscription_info())
            self.assertEqual(fresh.sent, [])
            await self.confirm_subscription(fresh)

    async def test_client_rejects_foreign_and_separately_constructed_subscriptions(self):
        first_client = self.sdk.create_web_socket_client()
        second_client = self.sdk.create_web_socket_client()
        first_socket, second_socket = FakeWebSocket(), FakeWebSocket()

        with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[first_socket, second_socket])):
            self.client = first_client
            await self.start_connection(
                first_client.open_connection("wss://example.test", "first-token"),
                first_socket,
                connection_details_frame(),
            )
            first_subscription = await self.confirm_subscription(first_socket)
            self.client = second_client
            await self.start_connection(
                second_client.open_connection("wss://example.test", "second-token"),
                second_socket,
                connection_details_frame(),
            )
            await self.confirm_subscription(second_socket)

            separate = WebSocketSubscription(second_client)
            separate.set_subscription(first_subscription.get_subscription_info())
            update_errors, remove_errors = RecordingHandler(), RecordingHandler()
            second_client.on(WebSocketEvents.updateSubscriptionError, update_errors)
            second_client.on(WebSocketEvents.removeSubscriptionError, remove_errors)
            for subscription in (first_subscription, separate):
                with self.assertRaisesRegex(ValueError, "managed subscription") as error:
                    await second_client.update_subscription(subscription, OTHER_FILTERS)
                self.assertIs(update_errors.calls[-1][0], error.exception)
                with self.assertRaisesRegex(ValueError, "managed subscription") as error:
                    await second_client.remove_subscription(subscription)
                self.assertIs(remove_errors.calls[-1][0], error.exception)

            with self.assertRaisesRegex(ValueError, "managed subscription"):
                await WebSocketSubscription(second_client).subscribe(OTHER_FILTERS)

            self.assertEqual(len(update_errors.calls), 2)
            self.assertEqual(len(remove_errors.calls), 2)
            self.assertEqual(len(first_socket.sent), 1)
            self.assertEqual(len(second_socket.sent), 1)

    async def test_overlapping_setup_is_rejected_until_the_client_closes(self):
        old, recovered, next_socket = (FakeWebSocket() for _ in range(3))
        first_recovery_dialed = asyncio.Event()
        ready = asyncio.Event()
        dials = []
        sockets = iter((old, recovered, next_socket))

        async def dial(uri):
            dials.append(parse_qs(urlsplit(uri).query))
            socket = next(sockets)
            if socket is recovered:
                first_recovery_dialed.set()
            return socket

        with mock.patch("websockets.connect", dial):
            initial = await self.start_connection(
                self.client.create_new_connection(), old, connection_details_frame("old")
            )
            subscription = await self.confirm_subscription(old)
            confirmed = subscription.get_subscription_info()
            await old.close()
            await initial

            recovery_errors = RecordingHandler()
            self.client.on(WebSocketEvents.recoverConnectionError, recovery_errors)
            self.client.on(WebSocketEvents.connectionCreated, lambda _: ready.set())
            recovery = asyncio.create_task(self.client.recover_connection())
            self.addAsyncCleanup(self.stop_receive_loop, recovery)
            await asyncio.wait_for(first_recovery_dialed.wait(), 2)

            with self.assertRaisesRegex(RuntimeError, "setup is already in progress") as error:
                await asyncio.wait_for(self.client.recover_connection(), 1)
            self.assertEqual(recovery_errors.calls, [(error.exception,)])
            self.assertEqual(len(dials), 2)
            self.assertEqual(dials[1]["wsc"], ["old"])

            recovered.push(connection_details_frame("rotated", "Successful"))
            await asyncio.wait_for(ready.wait(), 2)
            self.assertIs(self.client.get_connection(), recovered)
            self.assertEqual(subscription.get_subscription_info(), confirmed)
            self.assertFalse(recovery.done())

            with self.assertRaisesRegex(RuntimeError, "already ready"):
                await self.client.recover_connection()
            with self.assertRaisesRegex(RuntimeError, "already ready"):
                await self.client.create_new_connection()
            with self.assertRaisesRegex(RuntimeError, "already ready"):
                await self.client.open_connection("wss://direct", "token")
            self.assertEqual(len(dials), 2)
            await self.client.close_connection()
            await asyncio.wait_for(recovery, 2)
            await self.start_connection(
                self.client.recover_connection(), next_socket, connection_details_frame("latest", "Successful")
            )
            self.assertEqual(dials[2]["wsc"], ["rotated"])
            self.assertEqual(subscription.get_subscription_info(), confirmed)
            self.assertIs(self.client.get_connection(), next_socket)

    async def test_cancelled_recovery_releases_claim_and_closes_unready_socket(self):
        original, cancelled_socket, retry_socket = (FakeWebSocket() for _ in range(3))
        dialed = asyncio.Event()
        sockets = iter((original, cancelled_socket, retry_socket))

        async def dial(_):
            socket = next(sockets)
            if socket is cancelled_socket:
                dialed.set()
            return socket

        with mock.patch("websockets.connect", dial):
            initial = await self.start_connection(
                self.client.create_new_connection(), original, connection_details_frame("old")
            )
            await original.close()
            await initial

            recovery = asyncio.create_task(self.client.recover_connection())
            self.addAsyncCleanup(self.stop_receive_loop, recovery)
            await asyncio.wait_for(dialed.wait(), 2)
            recovery.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await recovery
            self.assertTrue(cancelled_socket.closed)

            await self.start_connection(
                self.client.recover_connection(), retry_socket, connection_details_frame("retry", "Successful")
            )
            self.assertIs(self.client.get_connection(), retry_socket)

    async def test_close_during_recovery_invalidates_a_late_first_frame(self):
        for recovery_state in ("Successful", "Failed"):
            with self.subTest(recovery_state=recovery_state):
                self.client = self.sdk.create_web_socket_client()
                old_socket, recovering_socket, fresh_socket = (FakeWebSocket() for _ in range(3))
                recovery_reading = asyncio.Event()
                release_frame = asyncio.Event()

                async def late_details():
                    recovery_reading.set()
                    await release_frame.wait()
                    return connection_details_frame("superseded", recovery_state)

                with (
                    mock.patch("websockets.connect", new=mock.AsyncMock(side_effect=[old_socket, recovering_socket, fresh_socket])),
                    mock.patch.object(recovering_socket, "recv", side_effect=late_details),
                ):
                    initial = await self.start_connection(
                        self.client.create_new_connection(), old_socket, connection_details_frame("old")
                    )
                    await self.client.close_connection()
                    await asyncio.wait_for(initial, 2)
                    recovery = asyncio.create_task(self.client.recover_connection())
                    try:
                        await asyncio.wait_for(recovery_reading.wait(), 2)
                        await self.client.close_connection()
                        self.assertTrue(recovering_socket.closed)
                        await self.start_connection(
                            self.client.create_new_connection(), fresh_socket, connection_details_frame("fresh")
                        )
                        subscription = await self.confirm_subscription(fresh_socket)
                        confirmed = subscription.get_subscription_info()
                        release_frame.set()
                        with self.assertRaisesRegex(RuntimeError, "setup was invalidated"):
                            await asyncio.wait_for(recovery, 2)
                        self.assertIs(self.client.get_connection(), fresh_socket)
                        self.assertEqual(subscription.get_subscription_info(), confirmed)
                    finally:
                        release_frame.set()
                        await asyncio.gather(recovery, return_exceptions=True)

    async def start_subscription_operation(self, socket, method):
        if method == "POST":
            await self.client.create_subscription(EVENT_FILTERS)
            return None

        subscription = await self.confirm_subscription(socket)
        if method == "PUT":
            await self.client.update_subscription(subscription, OTHER_FILTERS)
        else:
            await self.client.remove_subscription(subscription)
        return subscription

    def confirmation_for(self, request):
        header = request[0]
        if header["method"] == "DELETE":
            return subscription_removal_frame(header["messageId"])
        return subscription_creation_frame(header["messageId"], event_filters=request[1]["eventFilters"])

    async def confirm_subscription(self, socket):
        created = RecordingHandler()
        self.client.on(WebSocketEvents.subscriptionCreated, created)
        try:
            await self.client.create_subscription(EVENT_FILTERS)
            await self.deliver_creation_response(socket)
            await self.wait_until(lambda: bool(created.calls))
            return created.calls[0][0]
        finally:
            self.client.off(WebSocketEvents.subscriptionCreated, created)

    async def start_connection(self, connect, socket, initial_frame):
        ready = asyncio.Event()

        def on_ready(_):
            ready.set()

        self.client.on(WebSocketEvents.connectionCreated, on_ready)
        socket.push(initial_frame)
        task = asyncio.create_task(connect)
        self.addAsyncCleanup(self.stop_receive_loop, task)
        try:
            await asyncio.wait_for(ready.wait(), 2)
        finally:
            self.client.off(WebSocketEvents.connectionCreated, on_ready)
        return task

    async def start_receive_loop(self):
        fake_socket = FakeWebSocket()

        async def connect(uri):
            return fake_socket

        patcher = mock.patch("websockets.connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        connection_task = asyncio.create_task(self.client.create_new_connection())
        return fake_socket, connection_task

    async def start_receive_loop_with(self, fake_socket):
        async def connect(uri):
            return fake_socket

        patcher = mock.patch("websockets.connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        connection_task = asyncio.create_task(self.client.create_new_connection())
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)
        return connection_task

    async def deliver_creation_response(self, fake_socket, status=200):
        request = json.loads(fake_socket.sent[0])
        fake_socket.push(subscription_creation_frame(request[0]["messageId"], status=status))

    async def wait_until(self, predicate, limit=100):
        for _ in range(limit):
            if predicate():
                return
            await asyncio.sleep(0)
        self.fail("condition was not met before the spin limit")

    async def wait_until_frames_delivered(self, fake_socket):
        await self.wait_until(lambda: not fake_socket.has_pending_frames())

    async def stop_receive_loop(self, connection_task):
        connection_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await connection_task

    @contextlib.contextmanager
    def control_loop_time(self):
        loop = asyncio.get_running_loop()
        now = loop.time()

        def advance(seconds):
            nonlocal now
            now += seconds

        debug = loop.get_debug()
        loop.set_debug(False)
        try:
            with mock.patch.object(loop, "time", side_effect=lambda: now):
                yield advance
        finally:
            loop.set_debug(debug)

    async def test_concurrent_sends_have_independent_readiness_deadlines(self):
        not_ready = RecordingHandler()
        send_errors = RecordingHandler()
        self.client.on(WebSocketEvents.connectionNotReady, not_ready)
        self.client.on(WebSocketEvents.sendMessageError, send_errors)
        with self.control_loop_time() as advance:
            first = asyncio.create_task(self.client.send_message({"id": "first"}))
            await asyncio.sleep(0)
            advance(4)
            second = asyncio.create_task(self.client.send_message({"id": "second"}))
            await asyncio.sleep(0)

            advance(6)
            await self.wait_until(first.done)
            with self.assertRaises(TimeoutError) as error:
                await first
            self.assertFalse(second.done())

            fake_socket, connection_task = await self.start_receive_loop()
            advance(3.99)
            fake_socket.push(connection_details_frame())
            await self.wait_until(second.done)
            await second

        await self.stop_receive_loop(connection_task)
        self.assertEqual([json.loads(frame) for frame in fake_socket.sent], [{"id": "second"}])
        self.assertEqual(not_ready.calls, [()])
        self.assertEqual(send_errors.calls, [(error.exception,)])

    async def test_send_on_ready_connection_attempts_transport_once(self):
        fake_socket = FakeWebSocket()
        connection_task = await self.start_receive_loop_with(fake_socket)

        await self.client.send_message({"type": "Heartbeat"})

        await self.stop_receive_loop(connection_task)
        self.assertEqual([json.loads(frame) for frame in fake_socket.sent], [{"type": "Heartbeat"}])

    def test_readiness_deadlines_survive_sequential_event_loops(self):
        async def expect_timeout():
            with self.control_loop_time() as advance:
                send = asyncio.create_task(self.client.send_message({"type": "Heartbeat"}))
                await asyncio.sleep(0)
                advance(10)
                await self.wait_until(send.done)
                with self.assertRaises(TimeoutError):
                    await send

        asyncio.run(expect_timeout())
        asyncio.run(expect_timeout())

    async def test_ready_before_deadline_even_if_connection_callback_delays_sender(self):
        with self.control_loop_time() as advance:
            self.client.on(WebSocketEvents.connectionCreated, lambda _: advance(0.02))
            send = asyncio.create_task(self.client.send_message({"type": "Heartbeat"}))
            await asyncio.sleep(0)
            advance(9.99)
            fake_socket, connection_task = await self.start_receive_loop()
            fake_socket.push(connection_details_frame())
            await self.wait_until(send.done)
            await send

        await self.stop_receive_loop(connection_task)
        self.assertEqual([json.loads(frame) for frame in fake_socket.sent], [{"type": "Heartbeat"}])

    async def test_raising_sdk_error_observers_cannot_replace_readiness_timeouts(self):
        for event in (WebSocketEvents.sendMessageError, WebSocketEvents.createSubscriptionError):
            with self.subTest(event=event):
                self.client = self.sdk.create_web_socket_client()
                not_ready = RecordingHandler(ValueError("readiness observer failure"))
                on_error = RecordingHandler(ValueError("operation observer failure"))
                self.client.on(WebSocketEvents.connectionNotReady, not_ready)
                self.client.on(event, on_error)
                with self.control_loop_time() as advance:
                    if event == WebSocketEvents.sendMessageError:
                        request = self.client.send_message({"type": "Heartbeat"})
                    else:
                        request = self.client.create_subscription(EVENT_FILTERS)
                    operation = asyncio.create_task(request)
                    await asyncio.sleep(0)
                    advance(10)
                    await self.wait_until(operation.done)
                    with self.assertRaisesRegex(TimeoutError, "did not become ready") as error:
                        await operation
                self.assertEqual(not_ready.calls, [()])
                self.assertEqual(on_error.calls, [(error.exception,)])

    async def test_send_error_propagates_without_retry(self):
        failure = RuntimeError("transport error")
        fake_socket = FakeWebSocket()
        fake_socket.send = mock.AsyncMock(side_effect=failure)
        send_errors = RecordingHandler(ValueError("send observer failure"))
        self.client.on(WebSocketEvents.sendMessageError, send_errors)
        connection_task = await self.start_receive_loop_with(fake_socket)

        with self.assertRaises(RuntimeError) as error:
            await self.client.send_message({"type": "Heartbeat"})

        await self.stop_receive_loop(connection_task)
        self.assertIs(error.exception, failure)
        self.assertEqual(send_errors.calls, [(failure,)])
        fake_socket.send.assert_awaited_once()

    async def test_cancelled_readiness_waits_do_not_send_when_the_socket_becomes_ready(self):
        send = asyncio.create_task(self.client.send_message({"id": "cancelled"}))
        creation = asyncio.create_task(self.client.create_subscription(EVENT_FILTERS))
        await asyncio.sleep(0)
        for method, operation in (("send_message", send), ("create_subscription", creation)):
            with self.subTest(method=method):
                operation.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await operation

        socket = FakeWebSocket()
        with mock.patch("websockets.connect", mock.AsyncMock(return_value=socket)):
            await self.start_connection(
                self.client.open_connection("wss://example.test", "token"),
                socket,
                connection_details_frame(),
            )
            self.assertEqual(socket.sent, [])
            await self.confirm_subscription(socket)

    async def test_subscription_creation_timeout_does_not_send_after_readiness(self):
        not_ready = RecordingHandler()
        creation_errors = RecordingHandler()
        self.client.on(WebSocketEvents.connectionNotReady, not_ready)
        self.client.on(WebSocketEvents.createSubscriptionError, creation_errors)

        with self.control_loop_time() as advance:
            creation = asyncio.create_task(self.client.create_subscription(events=EVENT_FILTERS))
            await asyncio.sleep(0)
            advance(10)
            await self.wait_until(creation.done)
            with self.assertRaises(TimeoutError) as error:
                await creation

        fake_socket = FakeWebSocket()
        connection_task = await self.start_receive_loop_with(fake_socket)
        await self.stop_receive_loop(connection_task)
        self.assertEqual(fake_socket.sent, [])
        self.assertEqual(not_ready.calls, [()])
        self.assertEqual(creation_errors.calls, [(error.exception,)])

    async def test_queued_creations_recheck_pending_state_when_connection_becomes_ready(self):
        creation_errors = RecordingHandler()
        self.client.on(WebSocketEvents.createSubscriptionError, creation_errors)
        first = asyncio.create_task(self.client.create_subscription(events=EVENT_FILTERS))
        await asyncio.sleep(0)
        second = asyncio.create_task(self.client.create_subscription(events=OTHER_FILTERS))
        await asyncio.sleep(0)

        fake_socket = GatedSendWebSocket()
        connection_task = await self.start_receive_loop_with(fake_socket)
        await self.wait_until(lambda: fake_socket.send_started.is_set() and second.done())
        with self.assertRaisesRegex(Exception, "creation is already in progress") as error:
            await second

        fake_socket.send_gate.set()
        await first
        await self.stop_receive_loop(connection_task)
        self.assertEqual(len(fake_socket.sent), 1)
        self.assertEqual(json.loads(fake_socket.sent[0])[1]["eventFilters"], EVENT_FILTERS)
        self.assertEqual(creation_errors.calls, [(error.exception,)])

    async def test_failing_handler_does_not_stop_delivery_to_remaining_handlers(self):
        failing = RecordingHandler(error=RuntimeError("handler failure"))
        healthy = RecordingHandler()
        receive_errors = RecordingHandler()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, failing)
        self.client.on(WebSocketEvents.receiveMessage, healthy)
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        fake_socket.push("raw-message")
        await self.wait_until_frames_delivered(fake_socket)
        await self.stop_receive_loop(connection_task)

        self.assertEqual(failing.calls, [("raw-message",)])
        self.assertEqual(healthy.calls, [("raw-message",)])
        self.assertEqual(len(receive_errors.calls), 1)
        self.assertEqual(len(receive_errors.calls[0]), 1)
        self.assertIs(receive_errors.calls[0][0], failing.error)
        self.assertEqual(connection_errors.calls, [])

    async def test_failing_handler_without_error_observers_does_not_stop_reception(self):
        failing = RecordingHandler(error=RuntimeError("handler failure"))
        healthy = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, failing)
        self.client.on(WebSocketEvents.receiveMessage, healthy)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        fake_socket.push("raw-message")
        await self.wait_until_frames_delivered(fake_socket)
        await self.stop_receive_loop(connection_task)

        self.assertEqual(healthy.calls, [("raw-message",)])

    async def test_future_messages_continue_and_failed_handler_remains_registered(self):
        failing = RecordingHandler(error=RuntimeError("handler failure"))
        healthy = RecordingHandler()
        receive_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, failing)
        self.client.on(WebSocketEvents.receiveMessage, healthy)
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        fake_socket.push("first-message")
        fake_socket.push("second-message")
        await self.wait_until_frames_delivered(fake_socket)
        await self.stop_receive_loop(connection_task)

        self.assertEqual(failing.calls, [("first-message",), ("second-message",)])
        self.assertEqual(healthy.calls, [("first-message",), ("second-message",)])
        self.assertEqual(
            [call[0] for call in receive_errors.calls],
            [failing.error, failing.error],
        )

    async def test_each_failing_handler_produces_its_own_error_event(self):
        first = RecordingHandler(error=RuntimeError("first failure"))
        second = RecordingHandler(error=ValueError("second failure"))
        healthy = RecordingHandler()
        receive_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, first)
        self.client.on(WebSocketEvents.receiveMessage, healthy)
        self.client.on(WebSocketEvents.receiveMessage, second)
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        fake_socket.push("raw-message")
        await self.wait_until_frames_delivered(fake_socket)
        await self.stop_receive_loop(connection_task)

        self.assertEqual(first.calls, [("raw-message",)])
        self.assertEqual(second.calls, [("raw-message",)])
        self.assertEqual(healthy.calls, [("raw-message",)])
        self.assertEqual(
            [call[0] for call in receive_errors.calls],
            [first.error, second.error],
        )

    async def test_raw_observer_and_parser_failures_are_isolated_and_reception_continues(self):
        first = RecordingHandler(error=RuntimeError("first observer failure"))
        second = RecordingHandler(error=ValueError("second observer failure"))
        raw_messages = RecordingHandler()
        receive_errors = RecordingHandler()
        notifications = RecordingHandler()
        subscription_created = RecordingHandler()
        connection_errors = RecordingHandler()
        connection_created = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, raw_messages)
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)
        self.client.on(WebSocketEvents.subscriptionCreated, subscription_created)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)
        self.client.on(WebSocketEvents.connectionCreated, connection_created)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: len(connection_created.calls) == 1)

        await self.client.create_subscription(events=EVENT_FILTERS)
        self.client.on(WebSocketEvents.receiveMessage, first, second)

        request = json.loads(fake_socket.sent[0])
        creation_frame = subscription_creation_frame(request[0]["messageId"])
        notification_frame = server_notification_frame()
        fake_socket.push(creation_frame)
        fake_socket.push("not-json")
        fake_socket.push("{}")
        fake_socket.push("[]")
        fake_socket.push(notification_frame)
        await self.wait_until_frames_delivered(fake_socket)
        await self.stop_receive_loop(connection_task)

        self.assertEqual(len(subscription_created.calls), 1)
        subscription = subscription_created.calls[0][0]
        self.assertEqual(subscription.get_subscription_info()[1]["id"], "fake-subscription")

        self.assertEqual(raw_messages.calls, [
            (creation_frame,),
            ("not-json",),
            ("{}",),
            ("[]",),
            (notification_frame,),
        ])
        self.assertEqual(first.calls, raw_messages.calls)
        self.assertEqual(second.calls, raw_messages.calls)
        errors = [error for error, in receive_errors.calls]
        self.assertEqual(len(errors), 13)
        self.assertEqual(
            [error for error in errors if error is first.error or error is second.error],
            [first.error, second.error] * len(raw_messages.calls),
        )
        self.assertEqual(
            [type(error) for error in errors if error is not first.error and error is not second.error],
            [json.JSONDecodeError, KeyError, IndexError],
        )
        self.assertEqual(len(notifications.calls), 1)
        self.assertEqual(notifications.calls[0][0], json.loads(notification_frame))
        self.assertEqual(connection_errors.calls, [])

    async def test_failing_error_observer_does_not_block_other_error_observers_or_reception(self):
        failing_receive = RecordingHandler(error=RuntimeError("handler failure"))
        healthy_receive = RecordingHandler()
        failing_error_observer = RecordingHandler(error=RuntimeError("observer failure"))
        recording_error_observer = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessage, failing_receive)
        self.client.on(WebSocketEvents.receiveMessage, healthy_receive)
        self.client.on(WebSocketEvents.receiveMessageError, failing_error_observer)
        self.client.on(WebSocketEvents.receiveMessageError, recording_error_observer)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        fake_socket.push("first-message")
        fake_socket.push("second-message")
        await self.wait_until_frames_delivered(fake_socket)
        await self.stop_receive_loop(connection_task)

        self.assertEqual(recording_error_observer.calls, [
            (failing_receive.error,),
            (failing_receive.error,),
        ])
        self.assertEqual(failing_receive.calls, [("first-message",), ("second-message",)])
        self.assertEqual(healthy_receive.calls, [("first-message",), ("second-message",)])

    async def test_unrelated_event_dispatch_semantics_remain_unchanged(self):
        failing = RecordingHandler(error=RuntimeError("unrelated failure"))
        healthy = RecordingHandler()
        self.client.on(WebSocketEvents.subscriptionCreated, failing)
        self.client.on(WebSocketEvents.subscriptionCreated, healthy)

        with self.assertRaises(RuntimeError):
            self.client.trigger(WebSocketEvents.subscriptionCreated, self.client)

        self.assertEqual(failing.calls, [(self.client,)])
        self.assertEqual(healthy.calls, [])

    async def test_create_subscription_requires_events_argument(self):
        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        with self.assertRaises(TypeError):
            await self.client.create_subscription()

        await self.stop_receive_loop(connection_task)
        self.assertEqual(fake_socket.sent, [])

    async def test_create_subscription_rejects_none_and_empty_events(self):
        creation_errors = RecordingHandler()
        created = RecordingHandler()
        notifications = RecordingHandler()
        self.client.on(WebSocketEvents.createSubscriptionError, creation_errors)
        self.client.on(WebSocketEvents.subscriptionCreated, created)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        for invalid_events in (None, []):
            with self.assertRaises(Exception) as ctx:
                await self.client.create_subscription(events=invalid_events)
            self.assertEqual(str(ctx.exception), "Events are undefined")

        fake_socket.push(server_notification_frame())
        await self.wait_until_frames_delivered(fake_socket)

        self.assertEqual(fake_socket.sent, [])
        self.assertEqual(created.calls, [])
        self.assertEqual(len(creation_errors.calls), 2)
        for call in creation_errors.calls:
            self.assertEqual(str(call[0]), "Events are undefined")
        self.assertEqual(notifications.calls, [])
        await self.stop_receive_loop(connection_task)

    async def test_second_creation_while_first_is_pending_is_rejected(self):
        creation_errors = RecordingHandler()
        created = RecordingHandler()
        notifications = RecordingHandler()
        self.client.on(WebSocketEvents.createSubscriptionError, creation_errors)
        self.client.on(WebSocketEvents.subscriptionCreated, created)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)

        fake_socket = GatedSendWebSocket()
        connection_task = await self.start_receive_loop_with(fake_socket)

        first_task = asyncio.create_task(self.client.create_subscription(events=EVENT_FILTERS))
        await self.wait_until(lambda: fake_socket.send_started.is_set())

        with self.assertRaises(Exception) as ctx:
            await self.client.create_subscription(events=OTHER_FILTERS)
        self.assertEqual(
            str(ctx.exception),
            "WebSocket subscription creation is already in progress; "
            "wait for subscriptionCreated or createSubscriptionError before retrying",
        )
        self.assertEqual(len(creation_errors.calls), 1)
        self.assertEqual(str(creation_errors.calls[0][0]), str(ctx.exception))

        fake_socket.send_gate.set()
        await first_task

        self.assertEqual(len(fake_socket.sent), 1)
        request = json.loads(fake_socket.sent[0])
        self.assertEqual(request[0]["method"], "POST")
        self.assertEqual(request[1]["eventFilters"], EVENT_FILTERS)

        fake_socket.push(subscription_creation_frame(request[0]["messageId"]))
        await self.wait_until(lambda: len(created.calls) == 1)

        fake_socket.push(server_notification_frame())
        await self.wait_until_frames_delivered(fake_socket)
        self.assertEqual(len(notifications.calls), 1)

        await self.stop_receive_loop(connection_task)
        self.assertEqual(len(created.calls), 1)
        self.assertEqual(len(creation_errors.calls), 1)

    async def test_second_creation_after_confirmed_creation_is_rejected(self):
        creation_errors = RecordingHandler()
        created = RecordingHandler()
        updated = RecordingHandler()
        notifications = RecordingHandler()
        self.client.on(WebSocketEvents.createSubscriptionError, creation_errors)
        self.client.on(WebSocketEvents.subscriptionCreated, created)
        self.client.on(WebSocketEvents.subscriptionUpdated, updated)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        await self.client.create_subscription(events=EVENT_FILTERS)
        await self.deliver_creation_response(fake_socket)
        await self.wait_until(lambda: len(created.calls) == 1)
        subscription = created.calls[0][0]

        with self.assertRaises(Exception) as ctx:
            await self.client.create_subscription(events=OTHER_FILTERS)
        self.assertEqual(
            str(ctx.exception),
            "A WebSocket subscription already exists; use update_subscription() "
            "to change its events or remove_subscription() before creating another",
        )
        self.assertEqual(len(creation_errors.calls), 1)
        self.assertEqual(str(creation_errors.calls[0][0]), str(ctx.exception))

        self.assertEqual(len(fake_socket.sent), 1)
        self.assertEqual(json.loads(fake_socket.sent[0])[0]["method"], "POST")
        self.assertEqual(len(created.calls), 1)
        self.assertEqual(updated.calls, [])
        self.assertEqual(subscription.get_subscription_info()[1]["id"], "fake-subscription")

        fake_socket.push(server_notification_frame())
        await self.wait_until_frames_delivered(fake_socket)
        self.assertEqual(len(notifications.calls), 1)

        await self.stop_receive_loop(connection_task)

    async def test_subscription_send_failures_raise_and_emit_without_printing(self):
        cases = (
            ("create_subscription", WebSocketEvents.createSubscriptionError),
            ("update_subscription", WebSocketEvents.updateSubscriptionError),
            ("remove_subscription", WebSocketEvents.removeSubscriptionError),
        )
        for method, event in cases:
            with self.subTest(method=method):
                self.client = self.sdk.create_web_socket_client()
                socket = FakeWebSocket()
                with mock.patch("websockets.connect", mock.AsyncMock(return_value=socket)):
                    await self.start_connection(
                        self.client.create_new_connection(), socket, connection_details_frame()
                    )
                if method == "create_subscription":
                    args = (EVENT_FILTERS,)
                else:
                    args = (await self.confirm_subscription(socket),)

                errors = RecordingHandler()
                self.client.on(event, errors)
                failure = RuntimeError("subscription send failed")
                stdout = io.StringIO()
                with (
                    mock.patch.object(socket, "send", side_effect=failure),
                    contextlib.redirect_stdout(stdout),
                    self.assertRaises(RuntimeError) as raised,
                ):
                    await getattr(self.client, method)(*args)

                self.assertIs(raised.exception, failure)
                self.assertEqual(errors.calls, [(failure,)])
                self.assertEqual(stdout.getvalue(), "")

    async def test_ambiguous_send_error_propagates_then_reconciles_without_replaying(self):
        failure = RuntimeError("send failure after write")
        old_socket, new_socket = FlakySendWebSocket(failure), FakeWebSocket()
        created = RecordingHandler()
        send_errors = RecordingHandler()
        notifications = RecordingHandler()
        self.client.on(WebSocketEvents.subscriptionCreated, created)
        self.client.on(WebSocketEvents.sendMessageError, send_errors)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)
        with mock.patch("websockets.connect", mock.AsyncMock(side_effect=[old_socket, new_socket])):
            first = await self.start_connection(
                self.client.create_new_connection(), old_socket, connection_details_frame("original")
            )
            with self.assertRaises(RuntimeError) as raised:
                await self.client.create_subscription(EVENT_FILTERS)
            self.assertIs(raised.exception, failure)
            self.assertEqual(send_errors.calls, [(failure,)])
            self.assertEqual(created.calls, [])
            self.assertEqual(len(old_socket.sent), 1)

            await old_socket.close()
            await first
            await self.start_connection(
                self.client.recover_connection(), new_socket, connection_details_frame("refreshed", "Successful")
            )
            request = json.loads(old_socket.sent[0])
            new_socket.push(subscription_creation_frame(request[0]["messageId"]))
            await self.wait_until(lambda: bool(created.calls))
            self.assertEqual(len(created.calls), 1)
            self.assertEqual(new_socket.sent, [])

            new_socket.push(server_notification_frame())
            await self.wait_until_frames_delivered(new_socket)
            self.assertEqual(len(notifications.calls), 1)

    async def test_retry_after_prewrite_error_uses_new_filters(self):
        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)
        created = RecordingHandler()
        self.client.on(WebSocketEvents.subscriptionCreated, created)

        with self.assertRaises(TypeError):
            await self.client.create_subscription([object()])
        self.assertEqual(fake_socket.sent, [])

        await self.client.create_subscription(OTHER_FILTERS)
        self.assertEqual(len(fake_socket.sent), 1)
        request = json.loads(fake_socket.sent[0])
        self.assertEqual(request[1]["eventFilters"], OTHER_FILTERS)
        fake_socket.push(subscription_creation_frame(request[0]["messageId"], event_filters=OTHER_FILTERS))
        await self.wait_until(lambda: bool(created.calls))
        await self.stop_receive_loop(connection_task)

    async def test_retry_after_rejected_creation_emits_one_confirmation_and_notification(self):
        creation_errors = RecordingHandler()
        created = RecordingHandler()
        notifications = RecordingHandler()
        self.client.on(WebSocketEvents.createSubscriptionError, creation_errors)
        self.client.on(WebSocketEvents.subscriptionCreated, created)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        await self.client.create_subscription(events=EVENT_FILTERS)
        await self.deliver_creation_response(fake_socket, status=403)
        await self.wait_until(lambda: len(creation_errors.calls) == 1)
        self.assertEqual(
            str(creation_errors.calls[0][0]),
            "WebSocket subscription creation failed with status 403",
        )
        self.assertEqual(created.calls, [])

        await self.client.create_subscription(events=OTHER_FILTERS)

        self.assertEqual(len(fake_socket.sent), 2)
        retry_request = json.loads(fake_socket.sent[1])
        self.assertEqual(retry_request[0]["method"], "POST")
        self.assertEqual(retry_request[1]["eventFilters"], OTHER_FILTERS)
        fake_socket.push(subscription_creation_frame(retry_request[0]["messageId"]))
        await self.wait_until(lambda: len(created.calls) == 1)

        fake_socket.push(server_notification_frame())
        await self.wait_until_frames_delivered(fake_socket)
        self.assertEqual(len(notifications.calls), 1)

        await self.stop_receive_loop(connection_task)
        self.assertEqual(len(created.calls), 1)
        self.assertEqual(len(creation_errors.calls), 1)

    async def test_socket_delivers_raw_messages_without_managed_subscription(self):
        created = RecordingHandler()
        removed = RecordingHandler()
        raw = RecordingHandler()
        errors = RecordingHandler()
        notifications = RecordingHandler()
        self.client.on(WebSocketEvents.subscriptionCreated, created)
        self.client.on(WebSocketEvents.subscriptionRemoved, removed)
        self.client.on(WebSocketEvents.receiveMessage, raw)
        self.client.on(WebSocketEvents.receiveMessageError, errors)
        self.client.on(WebSocketEvents.receiveSubscriptionNotification, notifications)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        first_notification = server_notification_frame()
        fake_socket.push(first_notification)
        await self.wait_until_frames_delivered(fake_socket)
        self.assertEqual(raw.calls, [(first_notification,)])
        self.assertEqual(notifications.calls, [])

        await self.client.create_subscription(events=EVENT_FILTERS)
        await self.deliver_creation_response(fake_socket)
        await self.wait_until(lambda: len(created.calls) == 1)
        subscription = created.calls[0][0]

        await self.client.remove_subscription(subscription)
        removal_request = json.loads(fake_socket.sent[1])
        self.assertEqual(removal_request[0]["method"], "DELETE")
        fake_socket.push(subscription_removal_frame(removal_request[0]["messageId"]))
        await self.wait_until(lambda: len(removed.calls) == 1)

        after_removal = server_notification_frame()
        fake_socket.push(after_removal)
        fake_socket.push("not-json")
        await self.wait_until_frames_delivered(fake_socket)
        self.assertEqual(raw.calls[-2:], [(after_removal,), ("not-json",)])
        self.assertEqual(notifications.calls, [])
        self.assertEqual(errors.calls, [])

        await self.client.create_subscription(events=OTHER_FILTERS)

        self.assertEqual(len(fake_socket.sent), 3)
        recreated_request = json.loads(fake_socket.sent[2])
        self.assertEqual(recreated_request[0]["method"], "POST")
        self.assertEqual(recreated_request[1]["eventFilters"], OTHER_FILTERS)
        fake_socket.push(subscription_creation_frame(recreated_request[0]["messageId"]))
        await self.wait_until(lambda: len(created.calls) == 2)

        fake_socket.push(server_notification_frame())
        await self.wait_until_frames_delivered(fake_socket)
        self.assertEqual(len(notifications.calls), 1)

        await self.stop_receive_loop(connection_task)
        self.assertEqual(len(created.calls), 2)
        self.assertIs(created.calls[1][0], subscription)
        self.assertEqual(len(removed.calls), 1)

    async def test_successful_creation_returns_none_and_delivers_subscription_via_event(self):
        created = RecordingHandler()
        self.client.on(WebSocketEvents.subscriptionCreated, created)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        result = await self.client.create_subscription(events=EVENT_FILTERS)
        self.assertIsNone(result)

        await self.deliver_creation_response(fake_socket)
        await self.wait_until(lambda: len(created.calls) == 1)

        self.assertEqual(len(created.calls), 1)
        subscription = created.calls[0][0]
        self.assertEqual(subscription.get_subscription_info()[1]["id"], "fake-subscription")

        await self.stop_receive_loop(connection_task)

    async def test_recv_failure_after_handshake_reports_receive_error_and_cleans_up(self):
        receive_error = RuntimeError("receive failure")
        receive_errors = RecordingHandler()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        sockets = []

        def on_connected(*_):
            sockets[0].fail_next_receive(receive_error)

        self.client.on(WebSocketEvents.connectionCreated, on_connected)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        sockets.append(fake_socket)

        result = await connection_task

        self.assertIsNone(result)
        self.assertEqual(len(receive_errors.calls), 1)
        self.assertEqual(len(receive_errors.calls[0]), 1)
        self.assertIs(receive_errors.calls[0][0], receive_error)
        self.assertEqual(connection_errors.calls, [])
        self.assertFalse(self.client._is_ready)
        self.assertTrue(fake_socket.closed)

    @unittest.skipUnless(hasattr(asyncio, "eager_task_factory"), "requires asyncio eager tasks")
    async def test_receive_error_observer_can_start_recovery_immediately(self):
        first, recovered = FakeWebSocket(), FakeWebSocket()
        failure = OSError("receive failure")
        recoveries = []
        loop = asyncio.get_running_loop()

        def on_receive_error(error):
            self.assertIs(error, failure)
            factory = loop.get_task_factory()
            loop.set_task_factory(asyncio.eager_task_factory)
            try:
                recoveries.append(asyncio.create_task(self.client.recover_connection()))
            finally:
                loop.set_task_factory(factory)

        self.client.on(WebSocketEvents.receiveMessageError, on_receive_error)
        first.push(connection_details_frame("old"))
        original_receive = first.recv

        async def receive():
            if first.received:
                raise failure
            return await original_receive()

        recovered.push(connection_details_frame("new", "Successful"))
        dial = mock.AsyncMock(side_effect=[first, recovered])
        with mock.patch("websockets.connect", dial), mock.patch.object(first, "recv", side_effect=receive):
            await self.client.create_new_connection()
            self.assertEqual(len(recoveries), 1)
            recovery = recoveries[0]
            try:
                await self.wait_until(lambda: self.client.get_connection() is recovered or recovery.done())
                if recovery.done():
                    await recovery
                self.assertIs(self.client.get_connection(), recovered)
            finally:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
        self.assertTrue(first.closed)
        self.assertEqual(dial.await_count, 2)

    async def test_receive_loop_cancellation_marks_client_not_ready_and_cancels_heartbeat(self):
        receive_errors = RecordingHandler()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)
        self.assertTrue(self.client._is_ready)

        await self.stop_receive_loop(connection_task)

        self.assertFalse(self.client._is_ready)
        self.assertTrue(fake_socket.closed)
        self.assertEqual(receive_errors.calls, [])
        self.assertEqual(connection_errors.calls, [])

    async def test_intentional_close_performs_cleanup_without_receive_error(self):
        receive_errors = RecordingHandler()
        connection_errors = RecordingHandler()
        close_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)
        self.client.on(WebSocketEvents.closeConnectionError, close_errors)

        fake_socket, connection_task = await self.start_receive_loop()
        fake_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        await self.client.close_connection()
        result = await connection_task

        self.assertIsNone(result)
        self.assertTrue(fake_socket.closed)
        self.assertFalse(self.client._is_ready)
        self.assertEqual(receive_errors.calls, [])
        self.assertEqual(connection_errors.calls, [])
        self.assertEqual(close_errors.calls, [])

    async def test_receive_failure_on_reconnected_client_is_reported_after_intentional_close(self):
        receive_error = RuntimeError("receive failure after reconnect")
        receive_errors = RecordingHandler()
        connection_errors = RecordingHandler()
        close_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)
        self.client.on(WebSocketEvents.closeConnectionError, close_errors)

        sockets = []

        def fail_latest_socket(*_):
            sockets[-1].fail_next_receive(receive_error)

        self.client.on(WebSocketEvents.connectionCreated, fail_latest_socket)

        first_socket, connection_task = await self.start_receive_loop()
        sockets.append(first_socket)
        first_socket.push(connection_details_frame())
        await self.wait_until(lambda: self.client._is_ready)

        await self.client.close_connection()
        await connection_task
        self.assertTrue(first_socket.closed)

        second_socket = FakeWebSocket()
        sockets.append(second_socket)

        async def connect_again(uri):
            return second_socket

        with mock.patch("websockets.connect", connect_again):
            recovery_task = asyncio.create_task(self.client.recover_connection())
            second_socket.push(connection_details_frame())
            await self.wait_until(lambda: self.client._is_ready)
            result = await recovery_task

        self.assertIsNone(result)
        self.assertEqual(len(receive_errors.calls), 1)
        self.assertEqual(len(receive_errors.calls[0]), 1)
        self.assertIs(receive_errors.calls[0][0], receive_error)
        self.assertEqual(connection_errors.calls, [])
        self.assertEqual(close_errors.calls, [])
        self.assertFalse(self.client._is_ready)

    async def test_connection_establishment_failure_retains_create_connection_error(self):
        connect_error = RuntimeError("connect failure")
        receive_errors = RecordingHandler()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        async def connect(uri):
            raise connect_error

        with mock.patch("websockets.connect", connect):
            with self.assertRaises(RuntimeError):
                await self.client.create_new_connection()

        self.assertEqual(connection_errors.calls, [(connect_error,)])
        self.assertEqual(receive_errors.calls, [])

    async def test_initial_handshake_failure_retains_create_connection_error(self):
        handshake_error = RuntimeError("handshake failure")
        receive_errors = RecordingHandler()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.receiveMessageError, receive_errors)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        fake_socket = FakeWebSocket()
        fake_socket.fail_next_receive(handshake_error)

        async def connect(uri):
            return fake_socket

        with mock.patch("websockets.connect", connect):
            with self.assertRaises(RuntimeError):
                await self.client.create_new_connection()

        self.assertEqual(connection_errors.calls, [(handshake_error,)])
        self.assertTrue(fake_socket.closed)
        self.assertIsNone(self.client.get_connection_info())
        self.assertEqual(receive_errors.calls, [])
        self.assertFalse(self.client._is_ready)


    async def test_first_frame_timeout_closes_socket_and_reports_creation_error(self):
        fake_socket = FakeWebSocket()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        async def connect(uri):
            return fake_socket

        with (
            mock.patch("websockets.connect", connect),
            mock.patch("ringcentral.websocket.web_socket_client._CONNECTION_DETAILS_TIMEOUT", 0),
        ):
            async with asyncio.timeout(5):
                with self.assertRaises(TimeoutError) as failure:
                    await self.client.open_connection("wss://fake-websocket", "fake-ws-token")

        self.assertTrue(fake_socket.closed)
        self.assertIsNone(self.client.get_connection_info())
        self.assertEqual(connection_errors.calls, [(failure.exception,)])

    async def test_cancel_while_waiting_for_first_frame_closes_socket(self):
        fake_socket = FakeWebSocket()
        receive_started = asyncio.Event()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        async def connect(uri):
            return fake_socket

        receive = fake_socket.recv

        async def wait_for_frame():
            receive_started.set()
            return await receive()

        with mock.patch("websockets.connect", connect), mock.patch.object(fake_socket, "recv", wait_for_frame):
            task = asyncio.create_task(self.client.create_new_connection())
            try:
                async with asyncio.timeout(5):
                    await receive_started.wait()
                task.cancel("cancel setup")
                with self.assertRaisesRegex(asyncio.CancelledError, "cancel setup"):
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        self.assertTrue(fake_socket.closed)
        self.assertIsNone(self.client.get_connection_info())
        self.assertEqual(connection_errors.calls, [])

    async def test_raising_token_error_observer_preserves_original_recovery_error(self):
        failure = ReadTimeout("token request timed out")
        token_errors = RecordingHandler(ValueError("token observer failure"))
        recovery_errors = RecordingHandler()
        self.client.on(WebSocketEvents.getTokenError, token_errors)
        self.client.on(WebSocketEvents.recoverConnectionError, recovery_errors)
        with mock.patch.object(Session, "send", side_effect=failure):
            with self.assertRaises(ApiException) as error:
                await self.client.recover_connection()

        self.assertIs(error.exception.__context__, failure)
        self.assertEqual(token_errors.calls, [(error.exception,)])
        self.assertEqual(recovery_errors.calls, [(error.exception,)])

    async def test_recovery_handshake_failure_reports_only_recovery_error(self):
        fake_socket = FakeWebSocket()
        handshake_error = RuntimeError("handshake failure")
        fake_socket.fail_next_receive(handshake_error)

        creation_errors = RecordingHandler()
        recovery_errors = RecordingHandler()
        self.client.on(WebSocketEvents.createConnectionError, creation_errors)
        self.client.on(WebSocketEvents.recoverConnectionError, recovery_errors)

        async def connect(uri):
            return fake_socket

        with mock.patch("websockets.connect", connect):
            with self.assertRaises(RuntimeError) as failure:
                await self.client.recover_connection()

        self.assertIs(failure.exception, handshake_error)
        self.assertTrue(fake_socket.closed)
        self.assertIsNone(self.client.get_connection_info())
        self.assertEqual(creation_errors.calls, [])
        self.assertEqual(recovery_errors.calls, [(handshake_error,)])


    async def test_wrong_first_frame_does_not_publish_ready_connection(self):
        fake_socket = FakeWebSocket()
        fake_socket.push(json.dumps([{"type": "Heartbeat"}]))
        connected = RecordingHandler()
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.connectionCreated, connected)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        with mock.patch("websockets.connect", new=mock.AsyncMock(return_value=fake_socket)):
            async with asyncio.timeout(5):
                with self.assertRaisesRegex(ValueError, "ConnectionDetails") as failure:
                    await self.client.create_new_connection()

        self.assertTrue(fake_socket.closed)
        self.assertIsNone(self.client.get_connection_info())
        self.assertEqual(connected.calls, [])
        self.assertEqual(connection_errors.calls, [(failure.exception,)])

    async def test_connection_created_handler_failure_closes_socket(self):
        fake_socket = FakeWebSocket()
        fake_socket.push(connection_details_frame())
        handler_error = RuntimeError("connectionCreated failure")
        connected = RecordingHandler(handler_error)
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.connectionCreated, connected)
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)

        with mock.patch("websockets.connect", new=mock.AsyncMock(return_value=fake_socket)):
            with self.assertRaises(RuntimeError) as failure:
                await self.client.create_new_connection()

        self.assertIs(failure.exception, handler_error)
        self.assertEqual(connection_errors.calls, [(handler_error,)])
        self.assertTrue(fake_socket.closed)
        self.assertIsNone(self.client.get_connection_info())

    async def test_cancel_during_setup_failure_cleanup_still_closes_socket(self):
        fake_socket = FakeWebSocket()
        handshake_error = RuntimeError("handshake failure")
        fake_socket.fail_next_receive(handshake_error)
        connection_errors = RecordingHandler()
        self.client.on(WebSocketEvents.createConnectionError, connection_errors)
        close_started = asyncio.Event()
        close_gate = asyncio.Event()
        close = fake_socket.close

        async def wait_to_close():
            close_started.set()
            await close_gate.wait()
            await close()

        with (
            mock.patch("websockets.connect", new=mock.AsyncMock(return_value=fake_socket)),
            mock.patch.object(fake_socket, "close", wait_to_close),
        ):
            task = asyncio.create_task(self.client.create_new_connection())
            try:
                async with asyncio.timeout(5):
                    await close_started.wait()
                    task.cancel()
                    await asyncio.sleep(0)
                    close_gate.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            finally:
                close_gate.set()
                await asyncio.gather(task, return_exceptions=True)

        self.assertTrue(fake_socket.closed)
        self.assertIsNone(self.client.get_connection_info())
        self.assertEqual(connection_errors.calls, [(handshake_error,)])


def token_response(request, payload):
    response = Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response.request = request
    response._content = json.dumps(payload).encode()
    return response


def web_socket_token_response(request, token="fake-ws-token"):
    return token_response(request, {
        "uri": "wss://fake-websocket",
        "ws_access_token": token,
    })


class WebSocketTokenRequestTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = SDK("client", "secret", "https://example.test")
        self.platform = self.sdk.platform()
        self.platform.auth().set_data({
            "access_token": "expired", "token_type": "bearer", "expire_time": 0,
            "refresh_token": "refresh", "refresh_token_expires_in": 3600,
        })

    async def test_token_http_does_not_block_initial_connection_or_recovery(self):
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        self.platform.auth().set_data({
            "access_token": "access", "token_type": "bearer", "expires_in": 3600,
        })

        for method in ("create_new_connection", "recover_connection"):
            with self.subTest(method=method):
                client = self.sdk.create_web_socket_client()
                started = asyncio.Event()
                release = threading.Event()
                ready = asyncio.Event()
                dialed = mock.AsyncMock(return_value=FakeWebSocket())
                dialed.return_value.push(connection_details_frame())
                client.on(WebSocketEvents.connectionCreated, lambda _: ready.set())

                def send(_session, request, **kwargs):
                    self.assertNotEqual(threading.get_ident(), loop_thread)
                    self.assertEqual(kwargs["timeout"], (5, 30))
                    self.assertEqual(request.headers["Authorization"], "bearer access")
                    self.assertEqual(request.url, "https://example.test/restapi/oauth/wstoken")
                    loop.call_soon_threadsafe(started.set)
                    self.assertTrue(release.wait(5), "event loop did not resume during token HTTP")
                    return token_response(request, {
                        "uri": "wss://example.test/ws", "ws_access_token": "socket-token",
                    })

                with mock.patch.object(Session, "send", send), mock.patch("websockets.connect", dialed):
                    task = asyncio.create_task(getattr(client, method)())
                    try:
                        async with asyncio.timeout(5):
                            await started.wait()
                            dialed.assert_not_called()
                            release.set()
                            await ready.wait()
                            await client.close_connection()
                            await task
                    finally:
                        release.set()
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                dialed.assert_awaited_once_with("wss://example.test/ws?access_token=socket-token")

    async def test_refresh_success_runs_on_the_loop_before_websocket_token_request(self):
        client = self.sdk.create_web_socket_client()
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        refreshed = []
        ready = asyncio.Event()
        self.platform.on(Events.refreshSuccess, lambda _: refreshed.append(asyncio.get_running_loop()))
        client.on(WebSocketEvents.connectionCreated, lambda _: ready.set())
        socket = FakeWebSocket()
        socket.push(connection_details_frame())

        def send(_session, request, **kwargs):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            self.assertEqual(kwargs["timeout"], (5, 30))
            if request.url.endswith("/oauth/token"):
                self.assertEqual(request.headers["Authorization"], "Basic Y2xpZW50OnNlY3JldA==")
                self.assertEqual(parse_qs(request.body)["refresh_token"], ["refresh"])
                return token_response(request, {"access_token": "refreshed", "expires_in": 3600})
            self.assertEqual(request.headers["Authorization"], "bearer refreshed")
            self.assertEqual(refreshed, [loop])
            return token_response(request, {
                "uri": "wss://example.test/ws", "ws_access_token": "socket-token",
            })

        with (
            mock.patch.object(Session, "send", send),
            mock.patch("websockets.connect", new=mock.AsyncMock(return_value=socket)),
        ):
            task = asyncio.create_task(client.create_new_connection())
            try:
                async with asyncio.timeout(5):
                    await ready.wait()
                    await client.close_connection()
                    await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(refreshed, [loop])

    async def test_refresh_and_recovery_errors_run_on_the_loop(self):
        client = self.sdk.create_web_socket_client()
        loop = asyncio.get_running_loop()
        seen = []

        def record(source):
            return lambda error: seen.append((source, asyncio.get_running_loop(), error))

        self.platform.on(Events.refreshError, record("refresh"))
        client.on(WebSocketEvents.getTokenError, record("token"))
        client.on(WebSocketEvents.recoverConnectionError, record("recovery"))
        client.on(WebSocketEvents.createConnectionError, record("creation"))

        with (
            mock.patch.object(Session, "send", side_effect=ReadTimeout("refresh request timed out")),
            mock.patch("websockets.connect") as dialed,
        ):
            with self.assertRaises(ApiException) as failure:
                await client.recover_connection()
        dialed.assert_not_called()
        self.assertEqual(seen, [(event, loop, failure.exception) for event in ("refresh", "token", "recovery")])

    async def test_sdk_setup_uses_builtin_auth_while_direct_calls_honor_overrides(self):
        client = self.sdk.create_web_socket_client()
        ready = asyncio.Event()
        client.on(WebSocketEvents.connectionCreated, lambda _: ready.set())
        socket = FakeWebSocket()
        socket.push(connection_details_frame())
        refresh_requests = []

        def send(_session, request, **_kwargs):
            if request.url.endswith("/oauth/token"):
                refresh_requests.append(request)
                return token_response(request, {"access_token": "refreshed", "expires_in": 3600})
            self.assertEqual(request.headers["Authorization"], "bearer refreshed")
            return token_response(request, {
                "uri": "wss://example.test/ws", "ws_access_token": "socket-token",
            })

        with contextlib.ExitStack() as patches:
            token_getter = patches.enter_context(mock.patch.object(
                client, "get_web_socket_token", wraps=client.get_web_socket_token,
            ))
            platform_methods = [
                patches.enter_context(mock.patch.object(self.platform, name, wraps=getattr(self.platform, name)))
                for name in ("post", "send_request", "inflate_request", "refresh")
            ]
            patches.enter_context(mock.patch.object(Session, "send", send))
            patches.enter_context(mock.patch("websockets.connect", new=mock.AsyncMock(return_value=socket)))
            task = asyncio.create_task(client.create_new_connection())
            try:
                async with asyncio.timeout(5):
                    await ready.wait()
                    await client.close_connection()
                    await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            token_getter.assert_not_called()
            for method in platform_methods:
                method.assert_not_called()
            self.assertEqual(len(refresh_requests), 1)

            self.platform.refresh()
            self.assertEqual(client.get_web_socket_token()["ws_access_token"], "socket-token")
            token_getter.assert_called_once_with()
            for method in platform_methods:
                method.assert_called()

    async def test_throwing_refresh_error_observer_preserves_original_http_error(self):
        loop = asyncio.get_running_loop()
        observed = []

        def fail_after_refresh_error(error):
            observed.append(("refresh", asyncio.get_running_loop(), error))
            raise RuntimeError("observer failed")

        self.platform.on(Events.refreshError, fail_after_refresh_error)
        client = self.sdk.create_web_socket_client()
        client.on(WebSocketEvents.getTokenError, lambda error: observed.append(("token", asyncio.get_running_loop(), error)))
        client.on(WebSocketEvents.recoverConnectionError, lambda error: observed.append(("setup", asyncio.get_running_loop(), error)))
        with (
            mock.patch.object(Session, "send", side_effect=ReadTimeout("refresh request timed out")),
            mock.patch("websockets.connect") as dialed,
        ):
            with self.assertRaises(ApiException) as failure:
                await client.recover_connection()
        dialed.assert_not_called()
        self.assertEqual(observed, [(event, loop, failure.exception) for event in ("refresh", "token", "setup")])

        with self.assertRaisesRegex(RuntimeError, "observer failed"):
            self.platform.trigger(Events.refreshError, RuntimeError("manual event"))

    async def test_refresh_from_a_superseded_login_cannot_open_a_websocket(self):
        await self.assert_refresh_from_previous_session_cannot_open_websocket(
            lambda: self.platform.login(jwt="jwt"), "new-login",
        )

    async def test_refresh_pending_at_logout_cannot_restore_credentials(self):
        await self.assert_refresh_from_previous_session_cannot_open_websocket(self.platform.logout, "")

    async def assert_refresh_from_previous_session_cannot_open_websocket(self, change_session, access_token):
        client = self.sdk.create_web_socket_client()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        errors = []
        self.platform.on(Events.refreshError, lambda error: errors.append((asyncio.get_running_loop(), error)))

        def send(_session, request, **_kwargs):
            if request.url.endswith("/oauth/revoke"):
                return token_response(request, {})
            grant = parse_qs(request.body)["grant_type"]
            if grant == ["refresh_token"]:
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(release.wait(5), "new login did not complete")
                return token_response(request, {"access_token": "stale", "expires_in": 3600})
            self.assertEqual(grant, ["urn:ietf:params:oauth:grant-type:jwt-bearer"])
            return token_response(request, {"access_token": "new-login", "token_type": "bearer", "expires_in": 3600})

        with mock.patch.object(Session, "send", send), mock.patch("websockets.connect") as dialed:
            task = asyncio.create_task(client.create_new_connection())
            try:
                async with asyncio.timeout(5):
                    await started.wait()
                    change_session()
                    release.set()
                    with self.assertRaisesRegex(RuntimeError, "Authentication changed during token refresh") as failure:
                        await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        dialed.assert_not_called()
        self.assertEqual(self.platform.auth().access_token(), access_token)
        self.assertEqual(errors, [(loop, failure.exception)])

    async def test_concurrent_connections_share_the_refreshed_access_token(self):
        clients = [self.sdk.create_web_socket_client(), self.sdk.create_web_socket_client()]
        loop = asyncio.get_running_loop()
        refresh_started = asyncio.Event()
        second_started = asyncio.Event()
        release = threading.Event()
        refresh_requests = []
        ready = [asyncio.Event(), asyncio.Event()]
        sockets = [FakeWebSocket(), FakeWebSocket()]
        for client, ready_event, socket in zip(clients, ready, sockets):
            socket.push(connection_details_frame())
            client.on(WebSocketEvents.connectionCreated, lambda _, event=ready_event: event.set())

        def send(_session, request, **_kwargs):
            if request.url.endswith("/oauth/token"):
                refresh_requests.append(request)
                self.assertEqual(len(refresh_requests), 1, "both callers attempted the same token refresh")
                loop.call_soon_threadsafe(refresh_started.set)
                self.assertTrue(release.wait(5), "second caller did not start")
                return token_response(request, {"access_token": "refreshed", "expires_in": 3600})
            self.assertEqual(request.headers["Authorization"], "bearer refreshed")
            return token_response(request, {
                "uri": "wss://example.test/ws", "ws_access_token": "socket-token",
            })

        async def recover_second_client():
            second_started.set()
            await clients[1].recover_connection()

        with (
            mock.patch.object(Session, "send", send),
            mock.patch("websockets.connect", new=mock.AsyncMock(side_effect=sockets)),
        ):
            tasks = [asyncio.create_task(clients[0].create_new_connection())]
            try:
                async with asyncio.timeout(5):
                    await refresh_started.wait()
                    tasks.append(asyncio.create_task(recover_second_client()))
                    await second_started.wait()
                    release.set()
                    await asyncio.gather(*(event.wait() for event in ready))
                    await asyncio.gather(*(client.close_connection() for client in clients))
                    await asyncio.gather(*tasks)
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(len(refresh_requests), 1)

    async def test_cancelled_setup_preserves_a_rotated_refresh_token_for_another_setup(self):
        cancelled_client = self.sdk.create_web_socket_client()
        recovering_client = self.sdk.create_web_socket_client()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        recovering = asyncio.Event()
        ready = asyncio.Event()
        release = threading.Event()
        refresh_requests = []
        events = []
        for event in (WebSocketEvents.getTokenError, WebSocketEvents.createConnectionError):
            cancelled_client.on(event, events.append)
        recovering_client.on(WebSocketEvents.connectionCreated, lambda _: ready.set())
        socket = FakeWebSocket()
        socket.push(connection_details_frame())

        def send(_session, request, **_kwargs):
            if request.url.endswith("/oauth/token"):
                refresh_requests.append(parse_qs(request.body)["refresh_token"])
                if len(refresh_requests) > 1:
                    response = token_response(request, {"error": "invalid_grant"})
                    response.status_code = 400
                    return response
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(release.wait(5), "cancelled setup did not return promptly")
                return token_response(request, {
                    "access_token": "refreshed", "expires_in": 3600,
                    "refresh_token": "rotated", "refresh_token_expires_in": 3600,
                })
            self.assertEqual(request.headers["Authorization"], "bearer refreshed")
            return token_response(request, {
                "uri": "wss://example.test/ws", "ws_access_token": "socket-token",
            })

        async def recover():
            recovering.set()
            await recovering_client.recover_connection()

        with (
            mock.patch.object(Session, "send", send),
            mock.patch("websockets.connect", new=mock.AsyncMock(return_value=socket)) as dialed,
        ):
            initial = asyncio.create_task(cancelled_client.create_new_connection())
            tasks = [initial]
            try:
                async with asyncio.timeout(5):
                    await started.wait()
                    initial.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await initial
                    dialed.assert_not_called()
                    recovery = asyncio.create_task(recover())
                    tasks.append(recovery)
                    await recovering.wait()
                    release.set()
                    connected = asyncio.create_task(ready.wait())
                    tasks.append(connected)
                    done, _ = await asyncio.wait((recovery, connected), return_when=asyncio.FIRST_COMPLETED)
                    if recovery in done:
                        await recovery
                        self.fail("recovery ended before connecting")
                    await recovering_client.close_connection()
                    await recovery
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        dialed.assert_awaited_once()
        self.assertEqual(refresh_requests, [["refresh"]])
        self.assertEqual(self.platform.auth().refresh_token(), "rotated")
        self.assertEqual(events, [])

    async def test_delayed_websocket_token_from_a_previous_login_cannot_dial(self):
        client = self.sdk.create_web_socket_client()
        self.platform.auth().set_data({"access_token": "old-login", "expires_in": 3600})
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def send(_session, request, **_kwargs):
            if request.url.endswith("/oauth/wstoken"):
                self.assertEqual(request.headers["Authorization"], "bearer old-login")
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(release.wait(5), "new login did not complete")
                return token_response(request, {
                    "uri": "wss://example.test/ws", "ws_access_token": "old-socket-token",
                })
            return token_response(request, {"access_token": "new-login", "token_type": "bearer", "expires_in": 3600})

        with (
            mock.patch.object(Session, "send", send),
            mock.patch("websockets.connect", side_effect=AssertionError("superseded setup dialed")) as dialed,
        ):
            task = asyncio.create_task(client.create_new_connection())
            try:
                async with asyncio.timeout(5):
                    await started.wait()
                    self.platform.login(jwt="jwt")
                    release.set()
                    with self.assertRaisesRegex(RuntimeError, "Authentication changed during WebSocket token request"):
                        await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        dialed.assert_not_called()
        self.assertEqual(self.platform.auth().access_token(), "new-login")

    async def test_shared_refresh_error_is_consumed_when_every_setup_has_cancelled(self):
        client = self.sdk.create_web_socket_client()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        reported = asyncio.Event()
        release = threading.Event()
        unhandled = []
        self.platform.on(Events.refreshError, lambda _: reported.set())
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        loop.set_exception_handler(lambda _, context: unhandled.append(context))

        def send(_session, _request, **_kwargs):
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(release.wait(5), "cancelled setup did not return promptly")
            raise ReadTimeout("refresh timed out")

        with mock.patch.object(Session, "send", send), mock.patch("websockets.connect") as dialed:
            task = asyncio.create_task(client.create_new_connection())
            try:
                async with asyncio.timeout(5):
                    await started.wait()
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    release.set()
                    await reported.wait()
                    await asyncio.sleep(0)
                    gc.collect()
                    await asyncio.sleep(0)
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        dialed.assert_not_called()
        self.assertEqual(unhandled, [])


if __name__ == "__main__":
    unittest.main()
