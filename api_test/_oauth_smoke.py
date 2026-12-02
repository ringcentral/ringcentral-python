import json
import os
from argparse import ArgumentParser

from dotenv import load_dotenv

from ringcentral.http.api_exception import ApiException
from ringcentral.platform.events import Events


ACCOUNT_PATH = '/restapi/v2/accounts/~'


def load_user_config(*extra_required):
    load_dotenv()
    names = ('RC_SERVER_URL', 'RC_CLIENT_ID', 'RC_CLIENT_SECRET', *extra_required)
    values = tuple(os.getenv(name) for name in names)
    missing = [name for name, value in zip(names, values) if not value]
    if missing:
        raise SystemExit(f'Set {", ".join(missing)} in .env or export them in your shell.')
    return values


def renewal_requested():
    parser = ArgumentParser()
    parser.add_argument('--test-renewal', action='store_true', help='Simulate access token expiry and verify renewal.')
    return parser.parse_args().test_renewal


def run_smoke(platform, flow, login, *, test_renewal=False, requires_refresh_token=True):
    operation = f'{flow} login'
    try:
        login()
        operation = 'Account lookup'
        response = platform.get(ACCOUNT_PATH)
        account = response.json_dict()
        if not isinstance(account, dict) or not account.get('id'):
            raise SystemExit('The account response did not contain an account ID.')

        status = response.response().status_code
        print(f'{flow} login succeeded. Account lookup returned HTTP {status}.')
        print(json.dumps(account, indent=2))

        if test_renewal:
            operation = f'{flow} token renewal'
            verify_token_renewal(platform, flow, account['id'], requires_refresh_token)
    except ApiException as error:
        http_response = error.api_response().response()
        status = f' (HTTP {http_response.status_code})' if http_response is not None else ''
        raise SystemExit(f'{operation} failed{status}.') from None
    except Exception as error:
        raise SystemExit(f'{operation} failed ({type(error).__name__}).') from None


def verify_token_renewal(platform, flow, account_id, requires_refresh_token):
    auth = platform.auth()
    if requires_refresh_token and not auth.refresh_token_valid():
        raise SystemExit(f'The {flow} login must return a valid refresh token to test renewal.')

    renewals = []
    on_refresh = renewals.append
    platform.on(Events.refreshSuccess, on_refresh)
    try:
        auth.set_data({'expire_time': 0})
        response = platform.get(ACCOUNT_PATH)
        account = response.json_dict()
    finally:
        platform.off(Events.refreshSuccess, on_refresh)

    if len(renewals) != 1 or not isinstance(account, dict) or account.get('id') != account_id:
        raise SystemExit('Expected one token renewal and the same account after simulating expiry.')
    print(f'HTTP {response.response().status_code}. Automatic {flow} renewal succeeded.')
