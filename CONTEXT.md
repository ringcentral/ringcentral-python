# RingCentral Python SDK

The SDK lets Python applications call RingCentral APIs and receive RingCentral event notifications.

## WebSocket terminology

### WebSocket client

An SDK object that manages one WebSocket connection at a time. An application can create multiple WebSocket clients from one SDK instance.

### WebSocket connection

A single socket between the application and RingCentral’s WebSocket server.

### Raw WebSocket message

A WebSocket message in the form received from the server. Applications can observe it through the `receiveMessage` event.

### WebSocket session

The state RingCentral maintains for a connection, including its subscription state. A successful session recovery carries that state over to a new connection.

### Subscription

A registration on a WebSocket session for notifications that match a set of event filters. RingCentral allows at most one active subscription per connection and replaces it when the server accepts another create request.

### Subscription confirmation

RingCentral’s successful reply to a submitted request to create, update, or remove a subscription. Submission and confirmation occur separately.

### Heartbeat

A RingCentral JSON message of type `Heartbeat` used to check whether a WebSocket connection is alive.
