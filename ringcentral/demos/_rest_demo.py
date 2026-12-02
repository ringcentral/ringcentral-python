"""Shared setup and diagnostics for the HTTP, video, and greeting demos."""

import os

from dotenv import load_dotenv

from ringcentral import SDK
from ringcentral.http.api_exception import ApiException


class DemoFailure(RuntimeError):
    """A failed check with a message safe to print."""


def failure_detail(error):
    if isinstance(error, ApiException):
        api_response = error.api_response()
        response = api_response.response() if api_response is not None else None
        if response is not None:
            return f"HTTP {response.status_code}"
    return type(error).__name__


def run_demo(check):
    load_dotenv(override=True)
    names = ("RINGCENTRAL_CLIENT_ID", "RINGCENTRAL_CLIENT_SECRET", "RINGCENTRAL_SERVER_URL", "RINGCENTRAL_JWT_TOKEN")
    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise SystemExit(f"Set {', '.join(missing)} in .env or export them before running the demo.")

    client_id, client_secret, server_url, jwt = (os.environ[name] for name in names)
    operation = "JWT login"
    try:
        sdk = SDK(client_id, client_secret, server_url)
        sdk.platform().login(jwt=jwt)
        operation = "Demo"
        check(sdk)
    except DemoFailure as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(f"{operation} failed ({failure_detail(error)}).") from None