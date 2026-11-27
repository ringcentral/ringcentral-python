from ringcentral import SDK

from ._oauth_smoke import load_user_config, run_smoke


def main():
    server, client_id, client_secret, jwt = load_user_config('RC_JWT')
    platform = SDK(client_id, client_secret, server).platform()
    run_smoke(platform, 'JWT', lambda: platform.login(jwt=jwt))


if __name__ == '__main__':
    main()
