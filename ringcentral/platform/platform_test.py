import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from time import time
from urllib.parse import parse_qs

import requests_mock

from .. import SDK
from ..http.api_exception import ApiException
from ..test import TestCase
from .events import Events


@requests_mock.Mocker()
class TestPlatform(TestCase):
    def test_key(self, mock):
        sdk = self.get_sdk(mock)
        self.assertEqual('d2hhdGV2ZXI6d2hhdGV2ZXI=', sdk.platform()._api_key())

    def test_jwt_login(self, mock):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        self.authentication_mock(mock)
        self.add(mock, 'GET', '/restapi/v2/accounts/~', {'id': '123'})

        platform.login(jwt='jwt-token')

        self.assertEqual({
            'grant_type': ['urn:ietf:params:oauth:grant-type:jwt-bearer'],
            'assertion': ['jwt-token'],
        }, parse_qs(mock.last_request.text))
        self.assertTrue(platform.auth().refresh_token_valid())
        self.assertEqual('123', platform.get('/restapi/v2/accounts/~').json_dict()['id'])
        self.assertEqual('bearer ACCESS_TOKEN', mock.last_request.headers['Authorization'])

    def test_login_url(self, mock):
        platform = SDK('client-id', 'secret', 'https://whatever').platform()
        redirect_uri = 'http://localhost:5000/oauth2callback?source=a%2Fb'
        expected_url = (
            'https://whatever/restapi/oauth/authorize?response_type=code&client_id=client-id'
            '&redirect_uri=http%3A//localhost%3A5000/oauth2callback%3Fsource%3Da%252Fb'
        )

        self.assertEqual(expected_url, platform.login_url(redirect_uri))
        self.assertEqual(
            expected_url + '&state=a%2Bb%20%26%20c&code_challenge=pkce-challenge&code_challenge_method=S256',
            platform.login_url(redirect_uri, state='a+b & c', challenge='pkce-challenge'),
        )

    def test_login_code_with_pkce(self, mock):
        redirect_uri = 'http://localhost:5000/oauth2callback'
        platform = SDK('whatever', 'whatever', 'https://whatever', redirect_uri=redirect_uri).platform()
        self.authentication_mock(mock)
        self.add(mock, 'GET', '/restapi/v2/accounts/~', {'id': '123'})

        platform.login(code='one-time-code', verifier='pkce-verifier')

        self.assertEqual({
            'grant_type': ['authorization_code'],
            'redirect_uri': [redirect_uri],
            'code': ['one-time-code'],
            'code_verifier': ['pkce-verifier'],
        }, parse_qs(mock.last_request.text))
        self.assertTrue(platform.auth().refresh_token_valid())
        self.assertEqual('123', platform.get('/restapi/v2/accounts/~').json_dict()['id'])
        self.assertEqual('bearer ACCESS_TOKEN', mock.last_request.headers['Authorization'])

    def test_login_code(self, mock):
        sdk = self.get_sdk(mock)
        self.logout_mock(mock)
        sdk.platform().logout()
        self.authentication_mock(mock)
        sdk.platform().login(code='foo')
        text = str(mock.request_history[-1].text)
        if sys.version_info[0] == 3:
            self.assertEqual(text, 'grant_type=authorization_code&redirect_uri=https%3A%2F%2Fwhatever-redirect&code=foo')
        else:
            self.assertEqual(text, 'code=foo&grant_type=authorization_code&redirect_uri=https%3A%2F%2Fwhatever-redirect')

    def test_client_credentials_login(self, mock):
        platform = self.get_sdk(mock).platform()
        auth = platform.auth()
        events = []
        platform.on(Events.loginSuccess, events.append)
        self.add(mock, 'POST', '/restapi/oauth/token', {
            'access_token': 'APP_TOKEN',
            'token_type': 'Bearer',
            'expires_in': 3600
        })
        self.add(mock, 'GET', '/restapi/v2/accounts/~', {'id': '123'})

        response = platform.login()
        token_request = mock.last_request
        self.assertEqual({'grant_type': ['client_credentials']}, parse_qs(token_request.text))
        self.assertEqual('Basic d2hhdGV2ZXI6d2hhdGV2ZXI=', token_request.headers['Authorization'])
        self.assertEqual('application/x-www-form-urlencoded', token_request.headers['Content-Type'])
        self.assertEqual([response], events)
        self.assertIs(platform.auth(), auth)
        self.assertEqual('', auth.refresh_token())
        self.assertEqual('', auth.data()['owner_id'])
        self.assertFalse(auth.refresh_token_valid())
        self.assertTrue(platform.logged_in())
        self.assertEqual('123', platform.get('/restapi/v2/accounts/~').json_dict()['id'])
        self.assertEqual('Bearer APP_TOKEN', mock.last_request.headers['Authorization'])

    def app_token_mock(self, mock, access_token='APP_TOKEN'):
        return self.add(mock, 'POST', '/restapi/oauth/token', {
            'access_token': access_token,
            'token_type': 'Bearer',
            'expires_in': 3600,
        })

    def test_restored_app_token_renews_once_for_concurrent_requests(self, mock):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        self.app_token_mock(mock)
        platform.login()
        platform.auth().set_data({'expire_time': time() + 30})

        restored = SDK('whatever', 'whatever', 'https://whatever').platform()
        restored.auth().set_data(platform.auth().data())
        renewals = []
        restored.on(Events.refreshSuccess, renewals.append)
        token_request = self.app_token_mock(mock, 'RENEWED_APP_TOKEN')
        self.add(mock, 'GET', '/restapi/v2/accounts/~', {'id': '123'})

        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(restored.get, '/restapi/v2/accounts/~') for _ in range(2)]
            self.assertEqual(['123', '123'], [request.result().json_dict()['id'] for request in requests])

        self.assertEqual(1, len(renewals))
        self.assertEqual(1, token_request.call_count)
        self.assertEqual({'grant_type': ['client_credentials']}, parse_qs(token_request.last_request.text))
        self.assertEqual('Basic d2hhdGV2ZXI6d2hhdGV2ZXI=', token_request.last_request.headers['Authorization'])
        self.assertEqual(['Bearer RENEWED_APP_TOKEN'] * 2, [
            request.headers['Authorization'] for request in mock.request_history if request.method == 'GET'
        ])

    def test_app_request_retries_after_unauthorized(self, mock):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        self.app_token_mock(mock)
        platform.login()
        token_request = self.app_token_mock(mock, 'RENEWED_APP_TOKEN')
        endpoint = mock.post('https://whatever/restapi/v2/accounts/~/test', [
            {'status_code': 401, 'json': {'message': 'Rejected token'}},
            {'json': {'id': '123'}, 'headers': {'Content-Type': 'application/json'}},
        ])

        self.assertEqual('123', platform.post('/restapi/v2/accounts/~/test', {'example': 'body'}).json_dict()['id'])

        self.assertEqual(1, token_request.call_count)
        self.assertEqual({'grant_type': ['client_credentials']}, parse_qs(token_request.last_request.text))
        self.assertEqual(['Bearer APP_TOKEN', 'Bearer RENEWED_APP_TOKEN'], [
            request.headers['Authorization'] for request in endpoint.request_history
        ])
        self.assertEqual([{'example': 'body'}] * 2, [request.json() for request in endpoint.request_history])

    def test_app_request_retries_only_once_after_unauthorized(self, mock):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        self.app_token_mock(mock)
        platform.login()
        token_request = self.app_token_mock(mock, 'RENEWED_APP_TOKEN')
        endpoint = self.add(mock, 'GET', '/restapi/v2/accounts/~', {'message': 'Rejected token'}, status=401)

        with self.assertRaises(ApiException):
            platform.get('/restapi/v2/accounts/~')

        self.assertEqual(1, token_request.call_count)
        self.assertEqual(2, endpoint.call_count)

    def test_app_renewal_failure_can_be_retried_on_a_later_request(self, mock):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        self.app_token_mock(mock)
        platform.login()
        platform.auth().set_data({'expire_time': 0})
        errors = []
        platform.on(Events.refreshError, errors.append)
        token_request = self.add(mock, 'POST', '/restapi/oauth/token', {'error': 'invalid_client'}, status=401)
        endpoint = self.add(mock, 'GET', '/restapi/v2/accounts/~', {'id': '123'})

        with self.assertRaises(ApiException) as failure:
            platform.get('/restapi/v2/accounts/~')

        self.assertEqual(1, token_request.call_count)
        self.assertFalse(endpoint.called)
        self.assertEqual([failure.exception], errors)
        self.assertEqual('', platform.auth().access_token())
        self.app_token_mock(mock, 'RENEWED_APP_TOKEN')
        self.assertEqual('123', platform.get('/restapi/v2/accounts/~').json_dict()['id'])
        self.assertEqual('Bearer RENEWED_APP_TOKEN', endpoint.last_request.headers['Authorization'])

    def test_refresh_uses_the_grant_for_the_active_session(self, mock):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        self.app_token_mock(mock)
        platform.login()
        self.app_token_mock(mock, 'RENEWED_APP_TOKEN')
        self.assertEqual('RENEWED_APP_TOKEN', platform.refresh().json_dict()['access_token'])
        self.assertEqual({'grant_type': ['client_credentials']}, parse_qs(mock.last_request.text))

        self.authentication_mock(mock)
        platform.login(jwt='jwt-token')
        self.assertNotIn('grant_type', platform.auth().data())
        self.refresh_mock(mock)
        platform.refresh()
        body = parse_qs(mock.last_request.text)
        self.assertEqual(['refresh_token'], body['grant_type'])
        self.assertEqual(['REFRESH_TOKEN'], body['refresh_token'])

    def test_app_logout_clears_renewal_state(self, mock):
        platform = SDK('whatever', 'whatever', 'https://whatever').platform()
        token_request = self.app_token_mock(mock)
        platform.login()
        self.logout_mock(mock)

        platform.logout()

        self.assertFalse(platform.logged_in())
        self.assertNotIn('grant_type', platform.auth().data())
        self.assertEqual(1, token_request.call_count)

    def test_client_credentials_requires_client_id_and_secret(self, mock):
        for key, secret in [('', 'secret'), ('key', '')]:
            with self.subTest(key=key, secret=secret):
                platform = SDK(key, secret, 'https://whatever').platform()
                errors = []
                platform.on(Events.loginError, errors.append)
                with self.assertRaisesRegex(ValueError, 'requires a client ID and client secret') as failure:
                    platform.login()
                self.assertEqual([failure.exception], errors)

        self.assertFalse(mock.called)

    def test_client_credentials_rejects_missing_access_token(self, mock):
        platform = self.get_sdk(mock).platform()
        previous_auth = platform.auth().data()
        events = []
        errors = []
        platform.on(Events.loginSuccess, events.append)
        platform.on(Events.loginError, errors.append)
        self.add(mock, 'POST', '/restapi/oauth/token', {'token_type': 'Bearer', 'expires_in': 3600})

        with self.assertRaisesRegex(ValueError, 'Malformed OAuth response') as failure:
            platform.login()

        self.assertEqual([], events)
        self.assertEqual([failure.exception], errors)
        self.assertEqual(previous_auth, platform.auth().data())

    def test_login_code_redirect(self, mock):
        sdk = self.get_sdk(mock)
        self.logout_mock(mock)
        sdk.platform().logout()
        self.authentication_mock(mock)
        sdk.platform().login(code='foo', redirect_uri='bar')
        text = str(mock.request_history[-1].text)
        if sys.version_info[0] == 3:
            self.assertEqual(text, 'grant_type=authorization_code&redirect_uri=bar&code=foo')
        else:
            self.assertEqual(text, 'code=foo&grant_type=authorization_code&redirect_uri=bar')

    def test_refresh_with_outdated_token(self, mock):
        sdk = self.get_sdk(mock)

        self.refresh_mock(mock)

        sdk.platform().auth().set_data({
            'refresh_token_expires_in': 1,
            'refresh_token_expire_time': 1
        })

        self.assertEqual(1, sdk.platform().auth().data()['refresh_token_expires_in'])
        self.assertEqual(1, sdk.platform().auth().data()['refresh_token_expire_time'])

        caught = False
        try:
            sdk.platform().refresh()
        except Exception as e:
            caught = True
            self.assertEqual('Refresh token has expired', str(e))

        self.assertTrue(caught)

    def test_logged_in(self, mock):
        sdk = self.get_sdk(mock)

        self.assertTrue(sdk.platform().logged_in())

    def test_manual_refresh(self, mock):
        sdk = self.get_sdk(mock)

        self.refresh_mock(mock)
        self.add(mock, 'GET', '/foo', {'foo': 'bar'})

        self.assertEqual('ACCESS_TOKEN', sdk.platform().auth().data()['access_token'])

        sdk.platform().refresh()

        self.assertEqual('ACCESS_TOKEN_FROM_REFRESH', sdk.platform().auth().data()['access_token'])

    def skip_test_automatic_refresh(self, mock):  # FIXME Put it back
        sdk = self.get_sdk(mock)

        self.add(mock, 'GET', '/foo', {'foo': 'bar'})
        self.refresh_mock(mock)

        self.assertEqual('ACCESS_TOKEN', sdk.platform().auth().data()['access_token'])

        sdk.platform().auth().set_data({
            'expires_in': 0,
            'expire_time': 0
        })

        self.assertEqual('bar', sdk.platform().get('/foo').json().foo)
        self.assertEqual('ACCESS_TOKEN_FROM_REFRESH', sdk.platform().auth().data()['access_token'])

    def test_logout(self, mock):
        sdk = self.get_sdk(mock)

        self.logout_mock(mock)

        self.assertEqual('ACCESS_TOKEN', sdk.platform().auth().data()['access_token'])

        sdk.platform().logout()

        self.assertEqual('', sdk.platform().auth().data()['access_token'])
        self.assertEqual('', sdk.platform().auth().data()['refresh_token'])
        self.assertFalse(sdk.platform().logged_in())

    def test_api_url(self, mock):
        sdk = self.get_sdk(mock)

        exp1 = 'https://whatever/restapi/v1.0/account/~/extension/~?_method=POST&access_token=ACCESS_TOKEN'
        act1 = sdk.platform().create_url('/account/~/extension/~', add_server=True, add_method='POST', add_token=True)
        self.assertEqual(exp1, act1)

        exp2 = 'https://foo/account/~/extension/~?_method=POST&access_token=ACCESS_TOKEN'
        url2 = 'https://foo/account/~/extension/~'
        act2 = sdk.platform().create_url(url2, add_server=True, add_method='POST', add_token=True)
        self.assertEqual(exp2, act2)

    def test_api_url_custom_prefixes(self, mock):
        sdk = self.get_sdk(mock)
        exp = 'https://whatever/scim/v2/foo'
        url = '/scim/v2/foo'
        act = sdk.platform().create_url(url, add_server=True)
        self.assertEqual(exp, act)

        exp = 'https://whatever/analytics/phone/foo'
        url = '/analytics/phone/foo'
        act = sdk.platform().create_url(url, add_server=True)
        self.assertEqual(exp, act)

    def test_delete_with_body(self,mock):
        sdk = self.get_sdk(mock)
        self.delete_mock_with_body(mock)
        res = sdk.platform().delete(url='/restapi/v2/accounts/~/extensions',body={"keepAssetsInInventory": True,"records": [{"id": "123"}]})
        self.assertTrue(mock.called)

    def test_delete_without_body(self, mock):
        sdk = self.get_sdk(mock)
        self.delete_mock_without_body(mock)
        sdk.platform().delete(url='/restapi/v2/accounts/~/extensions')
        self.assertTrue(mock.called)

if __name__ == '__main__':
    unittest.main()
