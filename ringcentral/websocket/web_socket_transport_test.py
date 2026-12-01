import asyncio
import json
import os
import unittest
from unittest.mock import patch

import websockets

from ringcentral import SDK

from .events import WebSocketEvents


class WebSocketTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_and_returned_connection_exchange_messages_and_close(self):
        connection_details = json.dumps([{"type": "ConnectionDetails", "status": 200}, {}])

        async def echo(connection):
            await connection.send(connection_details)
            async for message in connection:
                await connection.send(message)

        client = SDK("unused", "unused", "https://unused.invalid").create_web_socket_client()
        connected = asyncio.get_running_loop().create_future()
        messages = asyncio.Queue()
        receive_errors = []
        client.on(WebSocketEvents.connectionCreated, connected.set_result)
        client.on(WebSocketEvents.createConnectionError, connected.set_exception)
        client.on(WebSocketEvents.receiveMessage, messages.put_nowait)
        client.on(WebSocketEvents.receiveMessageError, receive_errors.append)

        with patch.dict(os.environ, {"no_proxy": "127.0.0.1"}):
            async with asyncio.timeout(10), websockets.serve(echo, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                task = asyncio.create_task(
                    client.open_connection(f"ws://127.0.0.1:{port}", "local-token")
                )
                try:
                    self.assertIs(await connected, client)
                    connection = client.get_connection()
                    info = client.get_connection_info()
                    self.assertIs(info["connection"], connection)
                    self.assertEqual(info["connection_details"], connection_details)

                    await client.send_message({"type": "Heartbeat"})
                    self.assertEqual(json.loads(await messages.get()), {"type": "Heartbeat"})

                    await connection.send(b"direct message", text=True)
                    self.assertEqual(await messages.get(), "direct message")

                    await client.close_connection()
                    await task
                    self.assertEqual(connection.close_code, 1000)
                    self.assertEqual(receive_errors, [])
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
