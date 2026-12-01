
class ApiException(Exception):
    def __init__(self, api_response, previous=None):
        self.__apiResponse = api_response

        message = previous.message if previous and hasattr(previous, 'message') else 'Unknown error'

        if api_response:

            if api_response.error():
                message = api_response.error()

        super(ApiException, self).__init__(message)

    def api_response(self):
        return self.__apiResponse