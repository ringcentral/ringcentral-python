from ringcentral import SDK

from ._oauth_smoke import load_user_config, renewal_requested, run_smoke


def main():
    test_renewal = renewal_requested()
    server, client_id, client_secret, jwt = load_user_config('RC_JWT')
    platform = SDK(client_id, client_secret, server).platform()
    run_smoke(platform, 'JWT', lambda: platform.login(jwt=jwt), test_renewal=test_renewal)


if __name__ == '__main__':
    main()
