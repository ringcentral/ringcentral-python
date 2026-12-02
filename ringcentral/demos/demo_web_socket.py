import asyncio
import json
from uuid import uuid4

from ringcentral.websocket.events import WebSocketEvents

from ringcentral.demos._websocket_demo import (
    DemoError, authenticated_sdk, connected_demo, demo_deadline, run_demo,
)


async def main():
    client = authenticated_sdk().create_web_socket_client()
    request_id = str(uuid4())
    reply = asyncio.get_running_loop().create_future()

    def receive_message(raw_message):
        header, *parts = json.loads(raw_message)
        if header.get("type") == "ClientRequest" and header.get("messageId") == request_id and not reply.done():
            reply.set_result((header, parts[0] if parts else {}))

    client.on(WebSocketEvents.receiveMessage, receive_message)
    async with connected_demo(client):
        async with demo_deadline("WebSocket GET submission and reply", 30):
            await client.send_message([{
                "type": "ClientRequest",
                "messageId": request_id,
                "method": "GET",
                "path": "/restapi/v1.0/account/~/extension/~",
            }])
            header, body = await reply
        status = header.get("status")
        if status != 200:
            received = f"HTTP {status}" if isinstance(status, int) else "no HTTP status"
            raise DemoError(f"WebSocket GET {request_id} returned {received}, expected HTTP 200.")
        if not isinstance(body, dict) or not body.get("id"):
            raise DemoError(f"WebSocket GET {request_id} returned HTTP 200 without an extension ID.")

        print(f"WebSocket GET {request_id} matched HTTP 200 with an extension ID.")

    print("PASS WebSocket GET verified, socket closed.")


if __name__ == "__main__":
    run_demo(main)
