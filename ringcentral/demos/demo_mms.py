from ringcentral.demos._messaging import demo_png, load_settings, login, report_accepted_message, run_demo


def main():
    settings = load_settings("RINGCENTRAL_SENDER", "RINGCENTRAL_RECEIVER")
    sdk = login(settings)
    builder = sdk.create_multipart_builder()
    builder.set_body({
        "from": {"phoneNumber": settings["RINGCENTRAL_SENDER"]},
        "to": [{"phoneNumber": settings["RINGCENTRAL_RECEIVER"]}],
        "text": "MMS from Python",
    })
    builder.add(demo_png())

    response = sdk.platform().send_request(builder.request("/account/~/extension/~/sms"))
    report_accepted_message("MMS", response)


if __name__ == "__main__":
    run_demo("MMS", main)
