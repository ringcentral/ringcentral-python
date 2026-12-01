# Give each WebSocket client one connection lifecycle

The SDK coordinates WebSocket setup across public method overrides today, which makes it possible for setup and close to disagree about which socket belongs to a client. Each `WebSocketClient` will own one connection at a time and one SDK-managed subscription. The SDK can create multiple clients, each with its own connection and subscription.

## Consequences

- Creation and recovery share private setup, and each active socket owns its receive loop and JSON heartbeat. A client with a ready socket or pending setup rejects another setup request. Close invalidates pending setup, closes the client’s socket if present, and can be repeated. A later explicit recovery can try the saved session token.
- The client creates the `WebSocketSubscription` object supplied through `subscriptionCreated`. The existing create, update, and remove methods keep their submission and confirmation semantics. Duplicate creation with an active subscription is rejected. Each client tracks one outstanding subscription request. Successful recovery preserves confirmed state and allows a bounded wait for a pending reply. A fresh session clears old subscription state.
- Applications can still send their own WebSocket messages and access the underlying socket. SDK-managed setup, token acquisition, and subscription sends use private paths and built-in Platform authentication. Public methods remain callable directly. SDK callbacks for asynchronous setup run on the application’s event loop.
