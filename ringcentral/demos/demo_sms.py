from ringcentral.demos._messaging import load_settings, login, report_accepted_message, run_demo


def main():
    settings = load_settings("RINGCENTRAL_SENDER", "RINGCENTRAL_RECEIVER")
    platform = login(settings).platform()
    body = {
        "from": {"phoneNumber": settings["RINGCENTRAL_SENDER"]},
        "to": [{"phoneNumber": settings["RINGCENTRAL_RECEIVER"]}],
        "text": "SMS message",
    }

    response = platform.post("/restapi/v1.0/account/~/extension/~/sms", body)
    report_accepted_message("SMS", response)


if __name__ == "__main__":
    run_demo("SMS", main)
