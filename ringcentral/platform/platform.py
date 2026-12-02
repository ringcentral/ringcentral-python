import asyncio
import sys
import urllib.parse
from contextlib import suppress
from threading import Lock, RLock
from urllib.parse import urlparse
from .._observable import Observable
from functools import reduce

from requests import PreparedRequest

from .auth import Auth, CLIENT_CREDENTIALS
from .events import Events
from ..core import base64encode
from ..http.api_exception import ApiException
import warnings

ACCOUNT_ID = '~'
ACCOUNT_PREFIX = '/account/'
URL_PREFIX = '/restapi'
TOKEN_ENDPOINT = '/restapi/oauth/token'
REVOKE_ENDPOINT = '/restapi/oauth/revoke'
AUTHORIZE_ENDPOINT = '/restapi/oauth/authorize'
API_VERSION = 'v1.0'
ACCESS_TOKEN_TTL = 3600  # 60 minutes
REFRESH_TOKEN_TTL = 604800  # 1 week
KNOWN_PREFIXES = [
    URL_PREFIX,
    '/rcvideo',
    '/video',
    '/webinar',
    '/analytics',
    '/ai',
    '/team-messaging',
    '/scim',
    '/cx/'
]


class Platform(Observable):
    def __init__(self, client, key='', secret='', server='', name='', version='', redirect_uri='',
                 known_prefixes=None):

        Observable.__init__(self)
        if(server == None):
            raise Exception("SDK init error: RINGCENTRAL_SERVER_URL value not found.")
        if(key == None):
            raise Exception("SDK init error: RINGCENTRAL_CLIENT_ID value not found.")
        if(secret == None):
            raise Exception("SDK init error: RINGCENTRAL_CLIENT_SECRET value not found.")

        self._server = server
        self._key = key
        self._name = name if name else 'Unnamed'
        self._version = version if version else '0.0.0'
        self._redirect_uri = redirect_uri
        self._secret = secret
        self._client = client
        self._auth = Auth()
        self._auth_lock = Lock()
        self._login_generation = 0
        self._async_refresh_tasks = {}
        self._app_token_generation = 0
        self._request_refresh_lock = RLock()
        self._account = ACCOUNT_ID
        self._known_prefixes = known_prefixes if known_prefixes else KNOWN_PREFIXES
        self._userAgent = ((self._name + ('/' + self._version if self._version else '') + ' ') if self._name else '') + \
                          sys.platform + '/VERSION' + ' ' + \
                          'PYTHON/VERSION ' + \
                          'RCPYTHONSDK/VERSION'

    def auth(self):
        return self._auth

    def create_url(self, url, add_server=False, add_method=None, add_token=False):
        """
            Creates a complete URL based on the provided URL and additional parameters.

            Args:
                url (str): The base URL.
                add_server (bool): Whether to prepend the server URL if the provided URL doesn't contain 'http://' or 'https://'.
                add_method (str, optional): The HTTP method to append as a query parameter.
                add_token (bool): Whether to append the access token as a query parameter.

            Returns:
                str: The complete URL.

            Note:
                - If `add_server` is True and the provided URL doesn't start with 'http://' or 'https://', the server URL will be prepended.
                - If the provided URL doesn't contain known prefixes or 'http://' or 'https://', the URL_PREFIX and API_VERSION will be appended.
                - If the provided URL contains ACCOUNT_PREFIX followed by ACCOUNT_ID, it will be replaced with ACCOUNT_PREFIX and the account ID associated with the SDK instance.
                - If `add_method` is provided, it will be appended as a query parameter '_method'.
                - If `add_token` is True, the access token associated with the SDK instance will be appended as a query parameter 'access_token'.
        """
        built_url = ''
        has_http = url.startswith('http://') or url.startswith('https://')

        if add_server and not has_http:
            built_url += self._server

        if not reduce(lambda res, prefix: res if res else url.find(prefix) == 0, self._known_prefixes, False) and not has_http:
            built_url += URL_PREFIX + '/' + API_VERSION

        if url.find(ACCOUNT_PREFIX) >= 0:
            built_url = built_url.replace(ACCOUNT_PREFIX + ACCOUNT_ID, ACCOUNT_PREFIX + self._account)

        built_url += url

        if add_method:
            built_url += ('&' if built_url.find('?') >= 0 else '?') + '_method=' + add_method

        if add_token:
            built_url += ('&' if built_url.find('?') >= 0 else '?') + 'access_token=' + self._auth.access_token()

        return built_url

    def logged_in(self):
        """
        Checks if the user is currently logged in.

        Returns:
            bool: True if the user is logged in, False otherwise.

        Note:
            - This method checks if the access token is valid.
            - If the access token is not valid, it attempts to refresh it by calling the `refresh` method.
            - If any exceptions occur during the process, it returns False.
        """
        try:
            with self._request_refresh_lock:
                return self._auth.access_token_valid() or self.refresh()
        except:
            return False

    def login_url(self, redirect_uri, state='', challenge='', challenge_method='S256'):
        """
        Generates the URL for initiating the login process.

        Args:
            redirect_uri (str): The URI to which the user will be redirected after authentication.
            state (str, optional): A value to maintain state between the request and the callback. Default is ''.
            challenge (str, optional): The code challenge for PKCE (Proof Key for Code Exchange). Default is ''.
            challenge_method (str, optional): The code challenge method for PKCE. Default is 'S256'.

        Returns:
            str: The login URL.
        """
        built_url = self.create_url( AUTHORIZE_ENDPOINT, add_server=True )
        built_url += '?response_type=code&client_id=' + self._key + '&redirect_uri=' + urllib.parse.quote(redirect_uri)
        if state:
            built_url += '&state=' + urllib.parse.quote(state)
        if challenge:
            built_url += '&code_challenge=' + urllib.parse.quote(challenge) + '&code_challenge_method=' + challenge_method
        return built_url

    def login(self, username='', extension='', password='', code='', redirect_uri='', jwt='', verifier=''):
        """
            Authenticates a user or application. Call without arguments to use the
            client ID and secret configured on the SDK for the client credentials grant.
            A successful login replaces the previous authentication data, including any
            refresh token absent from the new response. Failed requests and malformed
            responses preserve the previous authentication data.

            Args:
                username (str, optional): The username for authentication. Required if password is provided. Default is ''.
                extension (str, optional): The extension associated with the username. Default is ''.
                password (str, optional): The password for authentication. Required if username is provided. Default is ''.
                code (str, optional): The authorization code for authentication. Default is ''.
                redirect_uri (str, optional): The URI to redirect to after authentication. Default is ''.
                jwt (str, optional): The JWT (JSON Web Token) for authentication. Default is ''.
                verifier (str, optional): The code verifier for PKCE (Proof Key for Code Exchange). Default is ''.

            Returns:
                Response: The response object containing authentication data if successful.

            Raises:
                ApiException: If the token request fails or times out.
                Exception: If the login attempt fails or invalid parameters are provided.

            Note:
                - This method supports password, authorization code, JWT, and client credentials grants.
                - Authenticated requests automatically renew client credentials tokens.
                - It checks for the presence of required parameters and raises an exception if necessary.
                - Deprecation warning is issued for username-password login; recommend using JWT or OAuth instead.
                - Constructs the appropriate request body based on the provided parameters.
                - Uses `create_url` to build the token endpoint URL, adding the server URL if required.
                - Sends the authentication request using `_request_token`.
                - Triggers the loginSuccess or loginError event based on the outcome of the login attempt.
        """
        try:
            if username and password:
                warnings.warn("username-password login will soon be deprecated. Please use jwt or OAuth instead.")
            if jwt:
                body = {
                    'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                    'assertion': jwt
                }
            elif code:
                body = {
                    'grant_type': 'authorization_code',
                    'redirect_uri': redirect_uri if redirect_uri else self._redirect_uri,
                    'code': code
                }
                if verifier:
                    body['code_verifier'] = verifier
            elif username or password:
                body = {
                    'grant_type': 'password',
                    'username': username,
                    'password': password,
                    'access_token_ttl': ACCESS_TOKEN_TTL,
                    'refresh_token_ttl': REFRESH_TOKEN_TTL
                }
                if extension:
                    body['extension'] = extension
            elif extension or redirect_uri or verifier:
                raise Exception('Either code, or username with password, or jwt has to be provided')
            else:
                body = {'grant_type': CLIENT_CREDENTIALS}

            token_url = self.create_url(TOKEN_ENDPOINT, add_server=True)
            response = self._request_token(token_url, body=body)
            auth_data = self._replacement_auth_data(response, body['grant_type'])
            with self._auth_lock:
                self._auth.set_data(auth_data)
                self._login_generation += 1
            self.trigger(Events.loginSuccess, response)
            return response
        except Exception as e:
            self.trigger(Events.loginError, e)
            raise e

    def refresh(self):
        """
            Renews the access token using the active session's OAuth grant.
            A new login during refresh supersedes the pending response and causes
            the refresh to raise an error.

            Returns:
                Response: The response object containing refreshed authentication data if successful.

            Raises:
                ApiException: If the refresh request fails or times out.
                Exception: If the refresh token has expired or if any error occurs during the refresh process.

            Note:
                - Client credentials sessions repeat the client credentials exchange.
                - User sessions use their existing refresh token.
                - Triggers the refreshSuccess or refreshError event based on the outcome of the refresh attempt.
        """
        login_generation = app_generation = None
        try:
            with self._auth_lock:
                body, login_generation, app_generation = self._prepare_refresh()
            response = self._request_token(TOKEN_ENDPOINT, body=body)
            return self._finish_refresh(response, login_generation, app_generation)
        except Exception as error:
            self._report_refresh_error(error, login_generation, app_generation)
            raise

    def _report_refresh_error(self, error, login_generation, app_generation):
        if app_generation is not None:
            with self._auth_lock:
                if (login_generation, app_generation) == (self._login_generation, self._app_token_generation):
                    self._auth.reset()
                    self._auth.set_data({'grant_type': CLIENT_CREDENTIALS})
        with suppress(Exception):
            self.trigger(Events.refreshError, error)

    def _prepare_refresh(self):
        # The caller holds _auth_lock while taking this snapshot.
        if self._auth.grant_type() == CLIENT_CREDENTIALS:
            return {'grant_type': CLIENT_CREDENTIALS}, self._login_generation, self._app_token_generation
        if not self._auth.refresh_token_valid():
            raise Exception('Refresh token has expired')
        return {
            'grant_type': 'refresh_token',
            'refresh_token': self._auth.refresh_token(),
            'access_token_ttl': ACCESS_TOKEN_TTL,
            'refresh_token_ttl': REFRESH_TOKEN_TTL,
        }, self._login_generation, None

    def _finish_refresh(self, response, login_generation, app_generation):
        auth_data = (
            self._replacement_auth_data(response, CLIENT_CREDENTIALS)
            if app_generation is not None else response.json_dict()
        )
        with self._auth_lock:
            if login_generation != self._login_generation:
                raise RuntimeError('Authentication changed during token refresh')
            self._auth.set_data(auth_data)
            if app_generation is not None:
                self._app_token_generation += 1
        self.trigger(Events.refreshSuccess, response)
        return response

    async def _refresh_for_web_socket(self, login_generation):
        loop = asyncio.get_running_loop()
        key = (loop, login_generation)
        with self._auth_lock:
            task = self._async_refresh_tasks.get(key)
        if task is None:
            # Only this event loop can start a task for this key.
            task = loop.create_task(self._run_web_socket_refresh(login_generation))
            with self._auth_lock:
                self._async_refresh_tasks[key] = task
            task.add_done_callback(lambda done: self._clear_web_socket_refresh_task(key, done))

        # asyncio.wait leaves the refresh running when this setup cancels.
        await asyncio.wait((task,))
        task.result()

    async def _run_web_socket_refresh(self, login_generation):
        app_generation = None
        try:
            with self._auth_lock:
                if login_generation != self._login_generation:
                    raise RuntimeError('Authentication changed during token refresh')
                if self._auth.access_token_valid():
                    return
                body, current_generation, app_generation = self._prepare_refresh()
            request = self._create_token_request(TOKEN_ENDPOINT, body)
            self._inflate_request(request, include_auth=False)
            response = await asyncio.to_thread(self._client.send, request)
            self._finish_refresh(response, current_generation, app_generation)
        except Exception as error:
            self._report_refresh_error(error, login_generation, app_generation)
            raise

    def _clear_web_socket_refresh_task(self, key, task):
        with self._auth_lock:
            del self._async_refresh_tasks[key]
        if not task.cancelled():
            # A cancelled setup may leave this task with no waiters.
            task.exception()

    def logout(self):
        """
            Logs out the user by revoking the access token.

            Returns:
                Response: The response object containing logout confirmation if successful.

            Raises:
                ApiException: If the revoke request fails or times out.
                Exception: If any error occurs during the logout process.

            Note:
                - Constructs the request body with the access token to be revoked.
                - Sends the token revoke request using `_request_token` at this /restapi/oauth/revoke end point.
                - Resets the authentication data using `_auth.reset()` upon successful logout.
                - Triggers the logoutSuccess or logoutError event based on the outcome of the logout attempt.
        """
        try:
            response = self._request_token(REVOKE_ENDPOINT, body={
                'token': self._auth.access_token()
            })
            with self._auth_lock:
                self._auth.reset()
                self._login_generation += 1
            self.trigger(Events.logoutSuccess, response)
            return response
        except Exception as e:
            self.trigger(Events.logoutError, e)
            raise e

    def inflate_request(self, request, skip_auth_check=False):
        """
            Inflates the provided request object with necessary headers and URL modifications.

            Args:
                request (Request): The request object to be inflated.
                skip_auth_check (bool, optional): Whether to skip the authentication check and header addition. Default is False.

            Note:
                - If `skip_auth_check` is False (default), it ensures authentication by calling `_ensure_authentication` and adds the 'Authorization' header.
                - Sets the 'User-Agent' and 'X-User-Agent' headers to the value specified in `_userAgent`.
                - Modifies the request URL using `create_url`, adding the server URL if necessary.
        """
        if not skip_auth_check:
            self._ensure_authentication()
            with self._auth_lock:
                return self._inflate_request(request, include_auth=True)
        return self._inflate_request(request, include_auth=False)

    def _inflate_request(self, request, include_auth):
        if include_auth:
            request.headers['Authorization'] = self._auth_header()

        request.headers['User-Agent'] = self._userAgent
        request.headers['X-User-Agent'] = self._userAgent
        request.url = self.create_url(request.url, add_server=True)

        return request

    def send_request(self, request, skip_auth_check=False):
        """Send an API request and raise ApiException on an HTTP failure or timeout."""
        request = self.inflate_request(request, skip_auth_check=skip_auth_check)
        if skip_auth_check:
            return self._client.send(request)

        with self._auth_lock:
            login_generation = self._login_generation
            app_generation = None
            if (self._auth.grant_type() == CLIENT_CREDENTIALS
                    and request.headers.get('Authorization') == self._auth_header()):
                app_generation = self._app_token_generation

        try:
            return self._client.send(request)
        except ApiException as error:
            api_response = error.api_response()
            if app_generation is None or api_response is None:
                raise
            response = api_response.response()
            if response is None or response.status_code != 401:
                raise

            prepared = api_response.request()
            # In-memory bodies can be replayed without rereading files or consuming streams.
            if not isinstance(prepared, PreparedRequest) or not isinstance(prepared.body, (type(None), str, bytes)):
                raise

            retry = prepared.copy()
            with self._request_refresh_lock:
                with self._auth_lock:
                    if login_generation != self._login_generation or self._auth.grant_type() != CLIENT_CREDENTIALS:
                        raise
                    if app_generation == self._app_token_generation:
                        self._auth.set_data({'expire_time': 0})
                self._ensure_authentication()
                with self._auth_lock:
                    if login_generation != self._login_generation:
                        raise
                    retry.headers['Authorization'] = self._auth_header()
            return self._client.send(retry)

    def get(self, url, query_params=None, headers=None, skip_auth_check=False):
        request = self._client.create_request('GET', url, query_params=query_params, headers=headers)
        return self.send_request(request, skip_auth_check=skip_auth_check)

    def post(self, url, body=None, query_params=None, headers=None, skip_auth_check=False):
        request = self._client.create_request('POST', url, query_params=query_params, headers=headers, body=body)
        return self.send_request(request, skip_auth_check=skip_auth_check)

    async def _post_web_socket_token(self, path):
        # Keep the transport off-loop and auth callbacks on the caller's loop.
        with self._auth_lock:
            login_generation = self._login_generation
            needs_refresh = not self._auth.access_token_valid()
        if needs_refresh:
            await self._refresh_for_web_socket(login_generation)

        request = self._client.create_request('POST', path, body={})
        with self._auth_lock:
            self._validate_web_socket_token_generation(login_generation)
            self._inflate_request(request, include_auth=True)
        response = await asyncio.to_thread(self._client.send, request)

        with self._auth_lock:
            self._validate_web_socket_token_generation(login_generation)
        return response

    def _validate_web_socket_token_generation(self, login_generation):
        # The caller holds _auth_lock while validating the current login.
        if login_generation != self._login_generation:
            raise RuntimeError('Authentication changed during WebSocket token request')

    def put(self, url, body=None, query_params=None, headers=None, skip_auth_check=False):
        request = self._client.create_request('PUT', url, query_params=query_params, headers=headers, body=body)
        return self.send_request(request, skip_auth_check=skip_auth_check)

    def patch(self, url, body=None, query_params=None, headers=None, skip_auth_check=False):
        request = self._client.create_request('PATCH', url, query_params=query_params, headers=headers, body=body)
        return self.send_request(request, skip_auth_check=skip_auth_check)

    def delete(self, url, body=None, query_params=None, headers=None, skip_auth_check=False):
        request = self._client.create_request('DELETE', url, query_params=query_params, headers=headers, body=body)
        return self.send_request(request, skip_auth_check=skip_auth_check)

    def _request_token(self, path='', body=None):
        request = self._create_token_request(path, body)
        return self.send_request(request, skip_auth_check=True)

    def _create_token_request(self, path, body):
        if body and body.get('grant_type') == CLIENT_CREDENTIALS and (not self._key or not self._secret):
            raise ValueError('Client credentials login requires a client ID and client secret')
        headers = {
            'Authorization': 'Basic ' + self._api_key(),
            'Content-Type': 'application/x-www-form-urlencoded'
        }
        return self._client.create_request('POST', path, body=body, headers=headers)

    @staticmethod
    def _replacement_auth_data(response, grant_type):
        auth_data = response.json_dict()
        access_token = auth_data.get('access_token') if isinstance(auth_data, dict) else None
        if not isinstance(access_token, str) or not access_token.strip():
            raise ValueError('Malformed OAuth response: missing access token')
        replacement = Auth().set_data({**auth_data, 'grant_type': None})
        token_type = replacement.token_type()
        if not isinstance(token_type, str) or not token_type.strip():
            raise ValueError('Malformed OAuth response: missing token type')
        if not replacement.access_token_valid():
            raise ValueError('Malformed OAuth response: access token has expired or has no expiry')
        if grant_type == CLIENT_CREDENTIALS:
            replacement.set_data({'grant_type': CLIENT_CREDENTIALS})
        return replacement.data()

    def _api_key(self):
        return base64encode(self._key + ':' + self._secret)

    def _auth_header(self):
        return self._auth.token_type() + ' ' + self._auth.access_token()

    def _ensure_authentication(self):
        if not self._auth.access_token_valid():
            with self._request_refresh_lock:
                if not self._auth.access_token_valid():
                    self.refresh()
