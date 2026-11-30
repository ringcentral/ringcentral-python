import os
from base64 import urlsafe_b64encode
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from secrets import token_urlsafe
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from ringcentral import SDK

from ._oauth_smoke import load_user_config, renewal_requested, run_smoke


DEFAULT_REDIRECT_URI = 'http://localhost:5000/oauth2callback'


def get_authorization_code(platform, redirect_uri, challenge):
    invalid_redirect = f'Set RC_REDIRECT_URI to a registered HTTP loopback URL with a port, such as {DEFAULT_REDIRECT_URI}.'
    try:
        callback = urlsplit(redirect_uri)
        port = callback.port
    except ValueError:
        raise SystemExit(invalid_redirect) from None

    if (callback.scheme != 'http' or callback.hostname not in ('localhost', '127.0.0.1')
            or not port or callback.username is not None or callback.query or callback.fragment):
        raise SystemExit(invalid_redirect)

    state = token_urlsafe(32)
    login_url = platform.login_url(redirect_uri, state=state, challenge=challenge)
    code = None

    class CallbackHandler(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self):
            nonlocal code
            target = urlsplit(self.path)
            if target.path != (callback.path or '/'):
                self.send_error(404)
                return

            params = parse_qs(target.query, keep_blank_values=True)
            if params.get('state') != [state]:
                self.send_error(400, 'OAuth state did not match. Open the URL printed in the terminal.')
                return

            codes = params.get('code', [])
            if 'error' in params or len(codes) != 1 or not codes[0]:
                code = ''
                self.send_error(400, 'Authorization failed. See the terminal for the smoke test result.')
                return

            code = codes[0]
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(b'Authorization received. Return to the terminal for the smoke test result.')

        def log_message(self, format, *args):
            # The request line contains the authorization code.
            pass

    try:
        server = HTTPServer(('127.0.0.1', port), CallbackHandler)
    except OSError:
        raise SystemExit(f'Could not start the authorization callback on port {port}.') from None

    with server:
        print(f'Open this URL in your browser and authorize the app.\n{login_url}', flush=True)
        deadline = monotonic() + 300
        while code is None:
            server.timeout = deadline - monotonic()
            if server.timeout <= 0:
                raise SystemExit('Timed out waiting for the authorization callback.')
            server.handle_request()

    if not code:
        raise SystemExit('The authorization callback did not return a usable authorization code.')
    return code


def main():
    test_renewal = renewal_requested()
    server, client_id, client_secret = load_user_config()
    redirect_uri = os.getenv('RC_REDIRECT_URI') or DEFAULT_REDIRECT_URI
    platform = SDK(client_id, client_secret, server, redirect_uri=redirect_uri).platform()

    def login():
        verifier = token_urlsafe(32)
        challenge = urlsafe_b64encode(sha256(verifier.encode('ascii')).digest()).decode('ascii').rstrip('=')
        code = get_authorization_code(platform, redirect_uri, challenge)
        platform.login(code=code, verifier=verifier)

    run_smoke(platform, 'Authorization-code', login, test_renewal=test_renewal)


if __name__ == '__main__':
    main()
