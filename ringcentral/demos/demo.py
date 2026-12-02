"""Check the current extension and both parts of its batch presence response."""

from ringcentral.demos._rest_demo import DemoFailure, run_demo


def main(sdk):
    platform = sdk.platform()
    response = platform.get("/account/~/extension/~")
    status = response.response().status_code
    extension_id = response.json_dict().get("id")
    if not 200 <= status < 300 or not extension_id:
        raise DemoFailure(f"Expected a successful extension lookup with an ID (received HTTP {status}).")
    print(f"Extension {extension_id}: HTTP {status}.")

    response = platform.get(f"/account/~/extension/{extension_id},{extension_id}/presence")
    batch_status = response.response().status_code
    try:
        parts = response.multipart()
    except Exception:
        raise DemoFailure(f"Could not parse multipart presence response (HTTP {batch_status}).") from None
    if len(parts) != 2:
        raise DemoFailure(f"Multipart presence returned {len(parts)} parts after HTTP {batch_status}; expected two.")
    first, second = (part.response().status_code for part in parts)
    result = f"Multipart presence: HTTP {first} and {second} (batch HTTP {batch_status})."
    if not all(200 <= status < 300 for status in (batch_status, first, second)):
        raise DemoFailure(result)
    print(result)


if __name__ == "__main__":
    run_demo(main)
