import asyncio
import re
import sys

from ringcentral.websocket.events import WebSocketEvents

from ringcentral.demos._websocket_demo import (
    DemoError, authenticated_sdk, connected_demo, demo_deadline, failure_summary, run_demo,
)

MESSAGE_STORE = "/restapi/v1.0/account/~/extension/~/message-store"
MESSAGE_STORE_PATH = re.compile(r"(~|[0-9]+)".join(map(re.escape, MESSAGE_STORE.split("~"))))
PAGER_TEXT = "Python SDK WebSocket subscription demo"


async def send_self_pager(platform, owner_id):
    owner = {"extensionId": owner_id}
    try:
        response = await asyncio.to_thread(platform.post, "/account/~/extension/~/company-pager", {
            "from": owner,
            "to": [owner],
            "text": PAGER_TEXT,
        })
    except Exception as error:
        raise DemoError(f"Self-pager POST to company-pager failed ({failure_summary(error)}).") from None
    body = response.json_dict()
    message_id = body.get("id")
    status = response.response().status_code
    if not response.ok() or body.get("type") != "Pager" or not message_id:
        raise DemoError(f"Self-pager POST returned HTTP {status} without a pager ID.")
    print(f"Self-pager accepted (HTTP {status}), message ID {message_id}.")
    return str(message_id)


async def wait_for_pager(notifications, subscription_id, account_id, owner_id, pager_id):
    async with demo_deadline(f"Message Store notification for pager {pager_id}", 60):
        while True:
            header, payload = await notifications.get()
            if header.get("type") != "ServerNotification" or str(payload.get("subscriptionId")) != subscription_id:
                continue
            event = payload.get("event")
            if not isinstance(event, str):
                continue
            route = MESSAGE_STORE_PATH.fullmatch(event)
            if route is None or route[2] not in ("~", owner_id):
                continue
            if account_id != "~" and route[1] not in ("~", account_id):
                continue
            for change in payload.get("body", {}).get("changes", []):
                ids = change.get("newMessageIds")
                if change.get("type") == "Pager" and isinstance(ids, list) and pager_id in map(str, ids):
                    return


async def main():
    sdk = authenticated_sdk()
    platform = sdk.platform()
    owner_id = str(platform.auth().data()["owner_id"])
    if not owner_id.isdecimal():
        raise DemoError("JWT login did not return an extension owner ID.")
    client = sdk.create_web_socket_client()
    notifications = asyncio.Queue()
    created = asyncio.Event()
    removed = asyncio.Event()
    subscription = None

    def on_created(value):
        nonlocal subscription
        subscription = value
        created.set()

    client.on(WebSocketEvents.subscriptionCreated, on_created)
    client.on(WebSocketEvents.subscriptionRemoved, removed.set)
    client.on(WebSocketEvents.receiveSubscriptionNotification, notifications.put_nowait)
    async with connected_demo(client):
        try:
            async with demo_deadline("subscription submission and creation confirmation", 30):
                await client.create_subscription([MESSAGE_STORE])
                await created.wait()
            confirmation = subscription.get_subscription_info()[1]
            subscription_id = confirmation.get("id")
            if not subscription_id:
                raise DemoError("Subscription creation confirmation did not include an ID.")
            event_filters = confirmation.get("eventFilters", [MESSAGE_STORE])
            route = None
            if isinstance(event_filters, list) and len(event_filters) == 1 and isinstance(event_filters[0], str):
                route = MESSAGE_STORE_PATH.fullmatch(event_filters[0])
            if route is None or route[2] not in ("~", owner_id):
                raise DemoError("Subscription confirmation did not match the Message Store filter.")
            print("Subscription creation confirmed.")
            pager_id = await send_self_pager(platform, owner_id)
            await wait_for_pager(notifications, str(subscription_id), route[1], owner_id, pager_id)
            print(f"Managed notification matched pager ID {pager_id}.")
        finally:
            if subscription is not None:
                failed = sys.exception() is not None
                try:
                    async with demo_deadline("subscription removal", 15):
                        await client.remove_subscription(subscription)
                        await removed.wait()
                    print("Subscription removal confirmed.")
                except Exception as error:
                    reason = f"Subscription removal was not confirmed ({failure_summary(error)})."
                    if not failed:
                        raise DemoError(reason) from None
                    print(reason, file=sys.stderr)

    print("PASS Subscription verified, socket closed.")


if __name__ == "__main__":
    run_demo(main)
