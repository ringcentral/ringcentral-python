"""Upload an unassigned voicemail greeting using multipart/mixed."""

from pathlib import Path

from ringcentral.demos._rest_demo import DemoFailure, run_demo


def main(sdk):
    audio = Path(__file__).with_name("greeting.wav")
    builder = sdk.create_multipart_builder()
    builder.set_body({"type": "Voicemail"})
    builder.add((audio.name, audio.read_bytes(), "audio/wav"), name="binary")
    builder.set_multipart_mixed(True)

    request = builder.request("/account/~/extension/~/greeting?apply=false")
    response = sdk.platform().send_request(request)
    status = response.response().status_code
    greeting_id = response.json_dict().get("id")
    if not 200 <= status < 300 or not greeting_id:
        raise DemoFailure(f"Expected a successful greeting upload with an ID (received HTTP {status}).")
    print(f"Unassigned greeting {greeting_id} uploaded: HTTP {status}.")


if __name__ == "__main__":
    run_demo(main)
