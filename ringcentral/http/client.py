#!/usr/bin/env python
# encoding: utf-8
import json
from urllib.parse import urlencode

import requests
from requests.structures import CaseInsensitiveDict

from .api_response import ApiResponse
from .api_exception import ApiException


DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_READ_TIMEOUT = 30


class Client:
    def __init__(self, *, connect_timeout=DEFAULT_CONNECT_TIMEOUT, read_timeout=DEFAULT_READ_TIMEOUT):
        self._timeout = (
            DEFAULT_CONNECT_TIMEOUT if connect_timeout is None else connect_timeout,
            DEFAULT_READ_TIMEOUT if read_timeout is None else read_timeout,
        )

    def send(self, request):
        """
            Send the HTTP request and handle the response.

            Args:
                request (obj): The HTTP request object.

            Returns:
                obj: The HTTP response object.

            Raises:
                ApiException: On a timeout or other request handling failure.
        """
        response = None

        try:
            prepared = request
            if isinstance(prepared, requests.models.Request): # not a prepared request
                prepared = request.prepare()
            response = self.load_response(prepared)

            if response.ok():
                return response
            else:
                response.response().raise_for_status()

        except Exception as e:
            if response is None:
                response = ApiResponse(request)

            raise ApiException(response, e)

    def load_response(self, request):
        # TODO Persist between requests?
        session = None

        try:
            session = requests.sessions.Session()
            response = session.send(request, timeout=self._timeout)
            session.close()

            return ApiResponse(request, response)

        except Exception:
            if session:
                session.close()
            raise

    def create_request(self, method='', url='', query_params=None, body=None, headers=None):
        """
            Create an HTTP request object.

            Args:
                method (str): The HTTP method (e.g., GET, POST).
                url (str): The URL for the request.
                query_params (dict, optional): Query values to encode and append to the URL.
                    List values produce repeated parameters.
                body (dict, optional): Request body data.
                headers (dict, optional): Request headers, matched case-insensitively.
                    The caller's dictionary is left intact. Content-Type defaults to application/json.

            Returns:
                requests.Request: The HTTP request object.

            """
        query = urlencode(query_params, doseq=True) if query_params else ''
        if query:
            base_url, fragment_separator, fragment = url.partition('#')
            query_separator = '&' if '?' in base_url else '?'
            url = f'{base_url}{query_separator}{query}{fragment_separator}{fragment}'

        headers = CaseInsensitiveDict(headers)
        content_type = headers.setdefault('Content-Type', 'application/json').lower()

        if 'application/json' in content_type:
            body = json.dumps(body) if body else None
        elif 'application/x-www-form-urlencoded' in content_type:
            body = urlencode(body) if body else None

        return requests.Request(method, url, headers=headers, data=body)
