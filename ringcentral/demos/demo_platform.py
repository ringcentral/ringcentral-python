"""Create and delete a temporary video bridge for the current extension."""

from urllib.parse import quote

from ringcentral.demos._rest_demo import DemoFailure, failure_detail, run_demo


def main(sdk):
    platform = sdk.platform()
    response = platform.post(
        "/rcvideo/v2/account/~/extension/~/bridges",
        body={"name": "Python SDK Live Demo", "type": "Instant"},
    )
    status = response.response().status_code
    bridge_id = response.json_dict().get("id")
    if not bridge_id:
        raise DemoFailure(f"Bridge creation returned HTTP {status} without an ID.")

    try:
        print(f"Bridge {bridge_id} creation: HTTP {status}.")
        if status != 201:
            raise DemoFailure("Bridge creation expected HTTP 201.")
    finally:
        try:
            response = platform.delete(f"/rcvideo/v2/bridges/{quote(str(bridge_id), safe='')}")
        except Exception as error:
            raise DemoFailure(f"Bridge {bridge_id} cleanup failed ({failure_detail(error)}).") from None
        status = response.response().status_code
        if status != 204:
            raise DemoFailure(f"Bridge {bridge_id} cleanup expected HTTP 204, got HTTP {status}.")
        print(f"Bridge {bridge_id} deleted: HTTP {status}.")


if __name__ == "__main__":
    run_demo(main)