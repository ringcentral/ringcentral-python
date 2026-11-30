## Install uv

This repository uses [uv](https://docs.astral.sh/uv/) for Python interpreter management, dependency locking, command execution, and package building. Install it with:

```
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## Install Python

The repository requests CPython 3.11 (the package's minimum supported version) in `.python-version`. Install it with uv — it is managed by uv and kept separate from your operating-system Python:

```
uv python install
```

## Synchronize dependencies

uv owns the project virtual environment (`.venv/`); manual activation is optional and not part of the canonical workflow. Install the locked dependencies with:

```
uv sync --locked
```

Locked synchronization installs exactly the versions recorded in `uv.lock`. If project metadata and the lockfile disagree, it fails instead of silently resolving new versions.

## Run unit tests

```
uv run --locked python -m unittest discover . --pattern '*test.py'
```

## Run unit tests with coverage report

```
uv run --locked coverage run -m unittest discover . --pattern '*test.py'

uv run --locked coverage report
```

## Generate API documentation

```
uv run --locked pdoc --output ./docs ./ringcentral
```

## Build distributions

Build the source distribution and wheel the way publish-style builds do, with uv-specific source overrides disabled:

```
uv build --no-sources
```

## Recreate the environment

To recreate the environment from scratch:

```
rm -rf .venv
uv sync --locked
```

## Update dependencies

Dependency updates are intentional, reviewable changes — ordinary setup and commands never modify the lockfile.

- After a declared constraint in `pyproject.toml` or a legacy requirements file changes, refresh the lockfile:

  ```
  uv lock
  ```

- To upgrade all eligible packages to their latest allowed versions:

  ```
  uv lock --upgrade
  ```

- To upgrade one named package:

  ```
  uv lock --upgrade-package <package>
  ```

Then synchronize and commit the updated `uv.lock`:

```
uv sync --locked
```

### Note

Unit tests, including the WebSocket subscription tests, use mocks. They are deterministic and require no RingCentral credentials.

## Run the OAuth smoke tests

Each test gets an access token, calls `GET /restapi/v2/accounts/~`, and prints the
HTTP status and account JSON. The test fails if the response has no account ID.
Use an app configured for the grant you are testing and authorized to read account details.

### Client credentials

Copy `.env.sample` to `.env` and set `RINGCENTRAL_SERVER_URL`,
`RINGCENTRAL_CLIENT_ID`, and `RINGCENTRAL_CLIENT_SECRET` for a client credentials
app with access to `GET /restapi/v2/accounts/~`. You can also export the variables
in your shell.

```
uv run --locked python -m api_test.client_credentials_smoke
```

Add `--test-renewal` to any OAuth smoke command to simulate local access token
expiry and verify that one automatic renewal succeeds and returns the same account.
Client credentials renew through a fresh exchange. JWT and authorization-code
renewal require a valid refresh token from the initial login.

```
uv run --locked python -m api_test.client_credentials_smoke --test-renewal
```

### JWT and authorization code

These tests use the same environment variables as the JavaScript SDK smoke tests.
Set `RC_SERVER_URL`, `RC_CLIENT_ID`, and `RC_CLIENT_SECRET` in `.env` or export them
in your shell. For the JWT test, also set `RC_JWT` to the JWT for your JWT-enabled app.

```
uv run --locked python -m api_test.jwt_smoke
```

For the authorization-code test, use the authorization-code app's client ID and
secret. Register `http://localhost:5000/oauth2callback` as a redirect URI for the
app, or set `RC_REDIRECT_URI` to another registered HTTP loopback URL with an explicit
port. Open the URL printed by the command and approve the request in your browser.

```
uv run --locked python -m api_test.auth_code_smoke
```

## Run demos

Copy `.env.sample` to `.env`.

Edit `.env` to specify credentials. Live demos read credentials from this local environment file created from the existing sample.

Run a demo file like this:

```
uv run --locked python ringcentral/demos/demo_fax.py
```

The WebSocket subscription demo (`demo_subscription.py`) requires an application with the "WebSocket Subscriptions" permission.


## Release

Release is done by GitHub Action once a tag is pushed to the remote repo.

GitHub Action runs the following commands to release:

```
uv build --no-sources
uv run --locked twine upload dist/*
```

If you want to release it from your laptop, you need to have a ~/.pypirc file like this:

```
[distutils]
index-servers = pypi

[pypi]
repository = https://upload.pypi.org/legacy/
username = __token__
password = pypi-<your-token>
```

Then run the same release commands locally:

```
uv build --no-sources
uv run --locked twine upload dist/*
```
