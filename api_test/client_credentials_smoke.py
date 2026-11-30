import os

from dotenv import load_dotenv

from ringcentral import SDK

from ._oauth_smoke import renewal_requested, run_smoke


def main():
    test_renewal = renewal_requested()
    load_dotenv()
    server = os.getenv('RINGCENTRAL_SERVER_URL')
    client_id = os.getenv('RINGCENTRAL_CLIENT_ID')
    client_secret = os.getenv('RINGCENTRAL_CLIENT_SECRET')
    if not all((server, client_id, client_secret)):
        raise SystemExit(
            'Set RINGCENTRAL_SERVER_URL, RINGCENTRAL_CLIENT_ID, and '
            'RINGCENTRAL_CLIENT_SECRET in .env or export them in your shell.'
        )

    platform = SDK(client_id, client_secret, server).platform()
    run_smoke(platform, 'Client credentials', platform.login, test_renewal=test_renewal, requires_refresh_token=False)


if __name__ == '__main__':
    main()
