import json
import os

from dotenv import load_dotenv

from ringcentral.http.api_exception import ApiException


def load_user_config(*extra_required):
    load_dotenv()
    names = ('RC_SERVER_URL', 'RC_CLIENT_ID', 'RC_CLIENT_SECRET', *extra_required)
    values = tuple(os.getenv(name) for name in names)
    missing = [name for name, value in zip(names, values) if not value]
    if missing:
        raise SystemExit(f'Set {", ".join(missing)} in .env or export them in your shell.')
    return values


def run_smoke(platform, flow, login):
    operation = f'{flow} login'
    try:
        login()
        operation = 'Account lookup'
        response = platform.get('/restapi/v2/accounts/~')
        account = response.json_dict()
    except ApiException as error:
        http_response = error.api_response().response()
        status = f' (HTTP {http_response.status_code})' if http_response is not None else ''
        raise SystemExit(f'{operation} failed{status}.') from None
    except Exception as error:
        raise SystemExit(f'{operation} failed ({type(error).__name__}).') from None

    if not isinstance(account, dict) or not account.get('id'):
        raise SystemExit('The account response did not contain an account ID.')

    status = response.response().status_code
    print(f'{flow} login succeeded. Account lookup returned HTTP {status}.')
    print(json.dumps(account, indent=2))
