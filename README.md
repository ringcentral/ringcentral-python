# RingCentral SDK for Python

[![Unit Tests](https://github.com/ringcentral/ringcentral-python/actions/workflows/unit-tests.yml/badge.svg)](https://github.com/ringcentral/ringcentral-python/actions/workflows/unit-tests.yml)
[![Coverage Status](https://coveralls.io/repos/github/ringcentral/ringcentral-python/badge.svg?branch=master)](https://coveralls.io/github/ringcentral/ringcentral-python?branch=master)
[![Code Document](https://img.shields.io/badge/pythondoc-reference-blue?branch=master&service=github)](https://ringcentral.github.io/ringcentral-python/ringcentral.html)
[![Twitter](https://img.shields.io/twitter/follow/ringcentraldevs.svg?style=social&label=follow)](https://twitter.com/RingCentralDevs)

__[RingCentral Developers](https://developer.ringcentral.com/api-products)__ is a cloud communications platform which can be accessed via more than 70 APIs. The platform's main capabilities include technologies that enable:
__[Voice](https://developer.ringcentral.com/api-products/voice), [SMS/MMS](https://developer.ringcentral.com/api-products/sms), [Fax](https://developer.ringcentral.com/api-products/fax), [Glip Team Messaging](https://developer.ringcentral.com/api-products/team-messaging), [Data and Configurations](https://developer.ringcentral.com/api-products/configuration)__.

## Additional resources

* [RingCentral API Reference](https://developer.ringcentral.com/api-docs/latest/index.html) - an interactive reference for the RingCentral API that allows developers to make API calls with no code.
* [Document](https://ringcentral.github.io/ringcentral-python/ringcentral.html) - an interactive reference for the SDK code documentation.


## Important change logs

### 1.0.0

- The SDK requires CPython 3.11 or later. CI tests CPython 3.11 through 3.15.
- WebSocket subscriptions match server responses to requests, report changes after the server confirms them, and prevent duplicate subscription creation.
- The WebSocket client reports receive-handler errors without interrupting other handlers and clears its ready state when the receive loop ends.
- The SDK supports `websockets` versions 15 through 17. See [Subscribing for server events](#subscribing-for-server-events) if you use the underlying connection directly.
- Upgraded to `observable` 1.x while preserving SDK callback registration and dispatch behavior.
- Apps configured for the OAuth client credentials grant can call `login()` without arguments.
- This release carries forward the 0.9.3 certificate bundle fix by requiring `certifi>=2026.10.19`.
- Installation requires Requests 2.33.0 or later and urllib3 2.8.0 or later within their 2.x series to pick up security fixes in existing environments.
- Development defaults to Python 3.15. Development and release checks use a locked uv environment.

### Earlier releases

- In version 0.9.0, we removed PubNub support. If you need subscription to events, please use WebSocket instead. Please refer to [demo_subscription.py](./ringcentral/demos/demo_subscription.py) for more information.
  - If you still need PubNub support, please use version 0.8.x.


## Installation

This SDK requires [CPython 3.11 or later](https://www.python.org/downloads/).

```sh
$ pip3 install ringcentral
```

## Usage

Take a look at a sample code.

```py
from ringcentral import SDK

sdk = SDK('CLIENT_ID', 'CLIENT_SECRET', 'SERVER')
platform = sdk.platform()
platform.login(jwt='JWT_TOKEN')
res = platform.get('/account/~/extension/~')
print('User loaded ' + res.json().name)
```

### Client credentials

For an app configured for the OAuth client credentials grant, call `login()` with
no arguments. Call `login()` again when the access token expires.

```py
from ringcentral import SDK

platform = SDK('CLIENT_ID', 'CLIENT_SECRET', 'SERVER').platform()
platform.login()
account = platform.get('/restapi/v2/accounts/~').json_dict()
print(account['id'])
```


## Subscribing for server events

Please refer to [demo_subscription.py](./ringcentral/demos/demo_subscription.py)

The SDK supports `websockets` versions 15 through 17. `get_connection()` exposes
the underlying `websockets` connection. To send bytes as a text frame on that
connection, use `send(data, text=True)`. Version 17 requires `text` as a keyword.
[websockets 17 migration notes](https://websockets.readthedocs.io/en/17.4/project/changelog.html#backwards-incompatible-changes)


## Send sms
```py
import time
from ringcentral import SDK

database = []
database.append({"Customer":"Tyler","Payment":"Due","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Chen","Payment":"Paid","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Anne","Payment":"Paid","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Brown","Payment":"Due","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Peter","Payment":"Due","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"White","Payment":"Paid","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Lisa","Payment":"Paid","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Dan","Payment":"Paid","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Stephanie","Payment":"Due","PhoneNumber":"xxxxxxxxxxx"})
database.append({"Customer":"Lukas","Payment":"Due","PhoneNumber":"xxxxxxxxxxx"})

sdk = SDK('CLIENT_ID', 'CLIENT_SECRET', 'SERVER')
platform = sdk.platform()
platform.login(jwt='JWT_TOKEN')

def sendSMS(message, number):
    params = {'from': {'phoneNumber': 'USERNAME'},'to': [{'phoneNumber': number}],'text': message}
    response = platform.post('/restapi/v1.0/account/~/extension/~/sms', params)
    print('Sent payment reminder to ' + number)

def main():
    for i in range(len(database)):
        customer = database[i]
        if customer['Payment'] == "Due":
            sendSMS("Hi " + customer['Customer'] + ". Your payment is due.", customer['PhoneNumber'])
        time.sleep(5)
    print("Send payment reminder done.")

if __name__ == '__main__':
    main()
```


## dev-notes

https://github.com/ringcentral/ringcentral-python/blob/master/dev-notes.md
