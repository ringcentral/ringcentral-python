from concurrent.futures import Future
from threading import Thread
from time import monotonic, sleep

from ringcentral.demos._messaging import DemoError, demo_png, load_settings, login, report_accepted_message, run_demo


FAX_TIMEOUT = 5 * 60
POLL_INTERVAL = 10
FINAL_POLL_BUDGET = 2


def remaining_time(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def read_status(platform, url, deadline):
    result = Future()

    def read():
        try:
            remaining_time(deadline)
            result.set_result(platform.get(url).json_dict().get("messageStatus"))
        except Exception as error:
            result.set_exception(error)

    # HTTP read timeouts measure inactivity. Enforce the wall-clock deadline
    # without waiting for an in-flight status read at process exit.
    Thread(target=read, daemon=True).start()
    return result.result(timeout=remaining_time(deadline))


def wait_until_sent(platform, message_id, status, deadline):
    url = f"/restapi/v1.0/account/~/extension/~/message-store/{message_id}"
    try:
        while True:
            remaining = remaining_time(deadline)
            if status == "Sent":
                return
            if status != "Queued":
                raise DemoError(f"Message ID {message_id}, final status {status or 'not returned'}")
            delay = min(POLL_INTERVAL, remaining)
            if remaining > FINAL_POLL_BUDGET:
                delay = min(delay, remaining - FINAL_POLL_BUDGET)
            sleep(delay)
            remaining_time(deadline)
            status = read_status(platform, url, deadline)
    except TimeoutError:
        raise DemoError(
            f"Message ID {message_id} reached the five-minute limit. "
            f"Last observed status {status or 'not returned'}."
        ) from None


def main():
    settings = load_settings("RINGCENTRAL_RECEIVER")
    sdk = login(settings)
    platform = sdk.platform()
    builder = sdk.create_multipart_builder()
    builder.set_body({
        "to": [{"phoneNumber": settings["RINGCENTRAL_RECEIVER"]}],
        "faxResolution": "High",
        "coverPageText": "This is a demo Fax page from Python",
    })
    builder.add(demo_png())

    response = platform.send_request(builder.request("/restapi/v1.0/account/~/extension/~/fax"))
    deadline = monotonic() + FAX_TIMEOUT
    message = report_accepted_message("Fax", response)
    message_id = message["id"]
    status = message.get("messageStatus")
    wait_until_sent(platform, message_id, status, deadline)
    print(f"Fax complete. Message ID {message_id}, status Sent.")


if __name__ == "__main__":
    run_demo("Fax", main)
