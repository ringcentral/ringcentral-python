from .platform import Platform
from .websocket import WebSocketClient
from .http import Client, MultipartBuilder
from .http.client import DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT


class SDK:
    def __init__(
        self, key, secret, server, name='', version='', redirect_uri=None, known_prefixes=None,
        *, connect_timeout=DEFAULT_CONNECT_TIMEOUT, read_timeout=DEFAULT_READ_TIMEOUT,
    ):
        """Create an SDK with configurable HTTP timeouts.

        Set connect_timeout to the connection timeout in seconds (default 5)
        and read_timeout to the maximum wait for more response data in seconds
        (default 30). These settings apply to ordinary API and token requests.
        Omit either value or pass None to use its default.
        """
        self._client = Client(connect_timeout=connect_timeout, read_timeout=read_timeout)
        self._platform = Platform(self._client, key, secret, server, name, version, redirect_uri, known_prefixes)

    def platform(self):
        return self._platform

    def create_web_socket_client(self):
        return WebSocketClient(self._platform)

    def create_multipart_builder(self):
        return MultipartBuilder(self._platform)