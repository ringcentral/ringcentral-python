#!/usr/bin/env python
# encoding: utf-8
import asyncio
import json
import uuid
from contextlib import suppress
from dataclasses import dataclass, field

from observable import EventNotFound, HandlerNotFound
from .events import WebSocketEvents
from .._observable import Observable

# _subscription format example: https://git.ringcentral.com/platform/wsg/-/blob/master/RingCentral_WebSocket_API.md#step-4-subscribing-to-rc-events


_RECOVERY_CONFIRMATION_TIMEOUT = 10
_OPERATION_ERROR_EVENTS = {
    "creation": WebSocketEvents.createSubscriptionError,
    "update": WebSocketEvents.updateSubscriptionError,
    "removal": WebSocketEvents.removeSubscriptionError,
}


@dataclass
class _PendingOperation:
    kind: str
    filters: list | None = None
    message_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    write_started: bool = False
    confirmation_loop: asyncio.AbstractEventLoop | None = None
    confirmation_timer: asyncio.TimerHandle | None = None


class WebSocketSubscription(Observable):
    def __init__(self, web_socket_client):
        Observable.__init__(self)
        self._web_socket_client = web_socket_client
        self._event_filters = []
        self._subscription = None
        self._pending_operation = None
        self._receive_message_listener_attached = False
        track_subscription = getattr(web_socket_client, "_track_subscription", None)
        if track_subscription is not None:
            track_subscription(self)

    def _operation_pending(self):
        return self._pending_operation is not None

    def _clear_pending(self):
        operation = self._pending_operation
        self._pending_operation = None
        if operation is not None and operation.confirmation_timer is not None:
            operation.confirmation_timer.cancel()

    def _detach_receive_listener(self):
        if self._receive_message_listener_attached:
            self._receive_message_listener_attached = False
            with suppress(EventNotFound, HandlerNotFound):
                self._web_socket_client.off(WebSocketEvents.receiveMessage, self.on_message)

    def _start_write(self, operation):
        if self._pending_operation is not operation:
            raise RuntimeError("WebSocket session changed before the subscription request could be sent")
        operation.write_started = True

    async def _send_operation(self, operation, request):
        self._pending_operation = operation
        newly_attached = False
        try:
            if not self._receive_message_listener_attached:
                self._web_socket_client.on(WebSocketEvents.receiveMessage, self.on_message)
                self._receive_message_listener_attached = True
                newly_attached = True

            send = getattr(self._web_socket_client, "_send_subscription_message", None)
            if send is None:
                await self._web_socket_client.send_message(request)
            else:
                await send(request, before_send=lambda: self._start_write(operation))
                operation.write_started = True
        except (Exception, asyncio.CancelledError):
            if self._pending_operation is operation and not operation.write_started:
                self._clear_pending()
                if newly_attached:
                    self._detach_receive_listener()
            raise

    def _reconcile_after_recovery(self):
        operation = self._pending_operation
        if operation is None or not operation.write_started:
            return

        loop = asyncio.get_running_loop()
        delay = _RECOVERY_CONFIRMATION_TIMEOUT
        if operation.confirmation_timer is not None:
            if operation.confirmation_loop is loop:
                return
            delay = max(0, operation.confirmation_timer.when() - operation.confirmation_loop.time())
            operation.confirmation_timer.cancel()

        operation.confirmation_loop = loop
        operation.confirmation_timer = loop.call_later(delay, self._report_unknown_outcome, operation)

    def _report_unknown_outcome(self, operation):
        if self._pending_operation is not operation:
            return
        self._clear_pending()
        if self._subscription is None:
            self._detach_receive_listener()
        error = TimeoutError(f"WebSocket subscription {operation.kind} outcome is unknown after recovery")
        self._web_socket_client.trigger(_OPERATION_ERROR_EVENTS[operation.kind], error)

    def on_message(self, message):
        message_json = json.loads(message)
        header = message_json[0]
        operation = self._pending_operation
        if (
            operation is not None
            and header.get("messageId") == operation.message_id
            and (operation.kind != "creation" or header.get("type") == "ClientRequest")
        ):
            timer = operation.confirmation_timer
            if timer is not None and asyncio.get_running_loop().time() >= timer.when():
                self._report_unknown_outcome(operation)
                return

            self._clear_pending()
            status = header.get("status", 0)
            if not 200 <= status < 300:
                error = Exception(f"WebSocket subscription {operation.kind} failed with status {status}")
                self._web_socket_client.trigger(_OPERATION_ERROR_EVENTS[operation.kind], error)
            elif operation.kind == "removal":
                self.reset()
                self._web_socket_client.trigger(WebSocketEvents.subscriptionRemoved)
            else:
                self.set_subscription(message_json)
                if operation.kind == "update":
                    self.set_events(operation.filters)
                    self._web_socket_client.trigger(WebSocketEvents.subscriptionUpdated, self)
                else:
                    self._web_socket_client.trigger(WebSocketEvents.subscriptionCreated, self)
        elif header.get("type") == "ServerNotification":
            self._web_socket_client.trigger(WebSocketEvents.receiveSubscriptionNotification, message_json)

    async def register(self, events=None):
        if not self._subscription:
            await self.subscribe(events=events)
        else:
            await self.update(events=events)

    def add_events(self, events):
        self._event_filters += events
        pass

    def set_events(self, events):
        self._event_filters = events

    async def subscribe(self, events=None):
        if self._operation_pending():
            raise Exception("Subscription creation is already in progress")

        if events:
            self.set_events(events)

        if not self._event_filters or len(self._event_filters) == 0:
            raise Exception("Events are undefined")

        try:
            operation = _PendingOperation("creation")
            requestBodyJson = [
                {
                    "type": "ClientRequest",
                    "messageId": operation.message_id,
                    "method": "POST",
                    "path": "/restapi/v1.0/subscription/",
                },
                {
                    "eventFilters": self._event_filters,
                    "deliveryMode": {"transportType": "WebSocket"},
                },
            ]
            await self._send_operation(operation, requestBodyJson)

        except Exception as e:
            print(e)
            raise

    async def update(self, events=None):
        if self._operation_pending():
            raise Exception("Subscription update is already in progress")

        proposed_filters = events if events else self._event_filters
        if not proposed_filters or len(proposed_filters) == 0:
            raise Exception("Events are undefined")

        try:
            subscriptionId = self._subscription[1]["id"]
            operation = _PendingOperation("update", filters=proposed_filters)
            requestBodyJson = [
                {
                    "type": "ClientRequest",
                    "messageId": operation.message_id,
                    "method": "PUT",
                    "path": f"/restapi/v1.0/subscription/{subscriptionId}",
                },
                {
                    "eventFilters": proposed_filters,
                    "deliveryMode": {"transportType": "WebSocket"},
                },
            ]
            await self._send_operation(operation, requestBodyJson)

        except Exception as e:
            print(e)
            raise

    async def remove(self):
        if self._operation_pending():
            raise Exception("Subscription removal is already in progress")

        subscriptionId = self._subscription[1]["id"]
        if not subscriptionId:
            raise Exception("Missing subscriptionId")

        try:
            operation = _PendingOperation("removal")
            requestBodyJson = [
                {
                    "type": "ClientRequest",
                    "messageId": operation.message_id,
                    "method": "DELETE",
                    "path": f"/restapi/v1.0/subscription/{subscriptionId}",
                }
            ]

            await self._send_operation(operation, requestBodyJson)

        except Exception as e:
            print(e)
            raise

    def set_subscription(self, data):
        self._subscription = data

    def get_subscription_info(self):
        return self._subscription

    def reset(self):
        """Discard the confirmed and pending state for this subscription."""
        self._subscription = None
        self._clear_pending()
        self._detach_receive_listener()

    def destroy(self):
        self.reset()
        self.off()


if __name__ == "__main__":
    pass
