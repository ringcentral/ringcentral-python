import unittest
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

from ..test import TestCase
from .client import Client

body = {'foo': 'bar', 'baz': 'qux'}


class TestClient(TestCase):
    def test_create_request_with_query_string(self):
        req = Client().create_request(url='http://whatever', query_params={'foo': 'bar', 'baz': 'qux'})
        self.assertEqual('http://whatever?foo=bar&baz=qux', req.url)

        req = Client().create_request(url='http://whatever', query_params={'a2z':['abc','xyz']})
        self.assertEqual('http://whatever?a2z=abc&a2z=xyz', req.url)

    def test_prepared_request_preserves_existing_and_repeated_query_values(self):
        query_params = {'search': 'a+b & c?#=/', 'filter+': ['café/té', 'x&y', '']}
        original_params = deepcopy(query_params)

        request = Client().create_request(
            'GET', 'https://whatever/example?existing=old%2Bvalue#details', query_params=query_params
        ).prepare()

        url_parts = urlsplit(request.url)
        self.assertEqual({
            'existing': ['old+value'],
            'search': ['a+b & c?#=/'],
            'filter+': ['café/té', 'x&y', ''],
        }, parse_qs(url_parts.query, keep_blank_values=True))
        self.assertEqual('details', url_parts.fragment)
        self.assertEqual(original_params, query_params)

    def test_create_request_encode_body_url(self):
        r = Client().create_request(body=body, headers={'Content-Type': 'application/x-www-form-urlencoded'})
        self.assertEqual('foo=bar&baz=qux', r.data)

    def test_create_request_encode_body_json(self):
        r = Client().create_request(body=body, headers={'Content-Type': 'application/json'})
        self.assertEqual('{"foo": "bar", "baz": "qux"}', r.data)

    def test_create_request_encode_body_json_default(self):
        headers = {'X-Content-Type-Options': 'nosniff', 'Accept-Language': 'en-US'}
        request = Client().create_request('POST', 'https://whatever', body=body, headers=headers).prepare()
        self.assertEqual('application/json', request.headers['Content-Type'])
        self.assertEqual('nosniff', request.headers['X-Content-Type-Options'])
        self.assertNotIn('Accept', request.headers)
        self.assertEqual('{"foo": "bar", "baz": "qux"}', request.body)
        self.assertEqual({'X-Content-Type-Options': 'nosniff', 'Accept-Language': 'en-US'}, headers)

    def test_create_request_encode_body_alternative(self):
        r = Client().create_request(body='foo-encoded-text', headers={'content-type': 'foo'})
        self.assertEqual('foo-encoded-text', r.data)


if __name__ == '__main__':
    unittest.main()
