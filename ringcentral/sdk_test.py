import unittest

import requests
import requests_mock

from .http import ApiException
from .test import TestCase
from . import SDK
from .core import clean_decrypted, is_third, tostr


class TestSDK(TestCase):
    def test_instance(self):
        sdk = SDK('whatever', 'whatever', 'https://whatever')
        self.assertEqual(sdk.platform().create_url('/foo', add_server=True), 'https://whatever/restapi/v1.0/foo')

    @requests_mock.Mocker()
    def test_timeouts_reach_http_transport(self, mock):
        self.authentication_mock(mock)
        self.add(mock, 'GET', '/restapi/v2/accounts/~', {'id': 'account'})
        self.add(mock, 'POST', '/restapi/oauth/wstoken', {'ws_access_token': 'token'})

        for options, expected in (
            ({}, (5, 30)),
            ({'connect_timeout': 2.5, 'read_timeout': 10}, (2.5, 10)),
            ({'connect_timeout': None, 'read_timeout': 10}, (5, 10)),
            ({'connect_timeout': 2.5, 'read_timeout': None}, (2.5, 30)),
        ):
            with self.subTest(options=options):
                mock.reset_mock()
                sdk = SDK('whatever', 'whatever', 'https://whatever', **options)

                sdk.platform().login(jwt='jwt-token')
                sdk.platform().get('/restapi/v2/accounts/~')
                sdk.create_web_socket_client().get_web_socket_token()

                self.assertEqual([expected] * 3, [
                    request.timeout for request in mock.request_history
                ])

    def test_http_timeouts_raise_api_exception_without_retrying(self):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        path = '/restapi/v2/accounts/~/messages'

        for failure in (requests.ConnectTimeout(), requests.ReadTimeout()):
            with self.subTest(failure=type(failure)), requests_mock.Mocker() as mock:
                mock.post('https://whatever' + path, exc=failure)

                with self.assertRaises(ApiException) as raised:
                    platform.post(path, body={'value': 'data'}, skip_auth_check=True)

                self.assertIs(raised.exception.__context__, failure)
                self.assertEqual(mock.call_count, 1)

    def test_is_third(self):
        self.assertIs(is_third(), True)

    def test_tostr_decodes_utf8(self):
        self.assertEqual('café', tostr(b'caf\xc3\xa9'))

    def test_clean_decrypted_removes_control_characters_and_trims(self):
        self.assertEqual('foo bar\x11', clean_decrypted(' \x01foo \x10bar\x11 \n'))


if __name__ == '__main__':
    unittest.main()
