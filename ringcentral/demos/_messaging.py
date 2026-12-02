import os
from pathlib import Path

from dotenv import dotenv_values

from ringcentral import SDK
from ringcentral.http.api_exception import ApiException


class DemoError(Exception):
    """A demo failure that can be reported without printing an API payload."""


def load_settings(*message_settings):
    env_file = dotenv_values(".env")
    names = (
        "RINGCENTRAL_CLIENT_ID",
        "RINGCENTRAL_CLIENT_SECRET",
        "RINGCENTRAL_SERVER_URL",
        "RINGCENTRAL_JWT_TOKEN",
        *message_settings,
    )
    settings = {name: env_file.get(name, os.getenv(name)) or "" for name in names}
    missing = [name for name in names if not settings[name].strip()]
    if missing:
        raise DemoError(f"Missing settings in .env or the environment: {', '.join(missing)}")
    return settings


def login(settings):
    sdk = SDK(
        settings["RINGCENTRAL_CLIENT_ID"],
        settings["RINGCENTRAL_CLIENT_SECRET"],
        settings["RINGCENTRAL_SERVER_URL"],
    )
    sdk.platform().login(jwt=settings["RINGCENTRAL_JWT_TOKEN"])
    return sdk


def demo_png():
    image = Path(__file__).with_name("demo-message.png")
    return image.name, image.read_bytes(), "image/png"


def report_accepted_message(name, response):
    http_status = response.response().status_code
    if not 200 <= http_status < 300:
        raise DemoError(f"Message submission returned HTTP {http_status}")
    message = response.json_dict()
    if not isinstance(message, dict) or not message.get("id"):
        raise DemoError("The response did not include a message ID")
    status = message.get("messageStatus") or "not returned"
    print(f"{name} accepted (HTTP {http_status}). Message ID {message['id']}, status {status}.", flush=True)
    return message


def failure_detail(error):
    if isinstance(error, DemoError):
        return str(error)
    if isinstance(error, ApiException):
        api_response = error.api_response()
        response = api_response.response() if api_response is not None else None
        return f"HTTP {response.status_code}" if response is not None else "HTTP request failed"
    return type(error).__name__


def run_demo(name, main):
    try:
        main()
    except Exception as error:
        raise SystemExit(f"{name} failed: {failure_detail(error)}") from None