import unittest

import requests
import requests_mock

from ..test import TestCase
from .api_response import ApiResponse
from .api_response_test import create_response
from .api_exception import ApiException
from .client import Client

json_headers = {'Content-Type': 'application/json'}


class TestApiException(TestCase):
    def test_simple(self):
        api_response = ApiResponse(response=create_response('{"error_description": "foo"}', 400, json_headers))
        ex = ApiException(api_response)
        self.assertIn('foo', str(ex))

        api_response = ApiResponse(response=create_response('{"description": "foo"}', 400, json_headers))
        ex = ApiException(api_response)
        self.assertIn('foo', str(ex))

        api_response = ApiResponse(response=create_response('{"message": "foo"}', 400, json_headers))
        ex = ApiException(api_response)
        self.assertIn('foo', str(ex))


    @requests_mock.Mocker()
    def test_http_error_limits_request_details(self, mock):
        url = 'https://example.invalid/restapi/v1.0/account?token=synthetic-query#synthetic-fragment'
        authorization = 'Bearer synthetic-authorization'
        request = requests.Request('GET', url, headers={'Authorization': authorization}).prepare()
        mock.get(url, status_code=401, text='{"message":"Access denied"}')

        with self.assertRaises(ApiException) as raised:
            Client().send(request)

        error = raised.exception
        message = str(error)
        self.assertIn('HTTP 401 {"message":"Access denied"}', message)
        self.assertIn('Method: GET', message)
        self.assertIn('Path: /restapi/v1.0/account', message)
        for value in ('Authorization', authorization, '?token=', 'synthetic-query', 'synthetic-fragment'):
            self.assertNotIn(value, message)
        self.assertIsInstance(error.__context__, requests.HTTPError)
        original_request = error.api_response().request()
        self.assertIs(original_request, request)
        self.assertEqual(original_request.url, url)
        self.assertEqual(original_request.headers['Authorization'], authorization)

    @requests_mock.Mocker()
    def test_transport_error_keeps_fallback_message(self, mock):
        url = 'https://example.invalid/restapi/v1.0/account'
        request = requests.Request('GET', url).prepare()
        failure = requests.ConnectTimeout('Connection timed out')
        mock.get(url, exc=failure)

        with self.assertRaises(ApiException) as raised:
            Client().send(request)

        error = raised.exception
        self.assertEqual(str(error), 'Unknown error')
        self.assertIs(error.__context__, failure)
        self.assertIsNone(error.api_response().response())
        self.assertIs(error.api_response().request(), request)


if __name__ == '__main__':
    unittest.main()
