## Install uv

This repository uses [uv](https://docs.astral.sh/uv/) for Python interpreter management, dependency locking, command execution, and package building. CI and the release workflow use uv 0.13.10. Install uv with:

```
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## Install Python

The repository defaults to CPython 3.15, the newest stable series, in `.python-version`. The SDK supports CPython 3.11 and later, and CI tests CPython 3.11 through 3.15. Install the project interpreter with uv:

```
uv python install
```

If you already have an older 3.15 patch installed, upgrade it and check the
project interpreter:

```
uv python upgrade 3.15
uv run --locked python --version
```

When a new stable CPython series ships, update the local default, CI test matrix,
single-interpreter jobs, and these instructions together.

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

CI runs this check on CPython 3.11 through 3.15. Add `--python 3.11` after
`uv run --locked` in both commands to exercise the oldest supported version locally.

```
uv run --locked coverage run -m unittest discover . --pattern '*test.py'

uv run --locked coverage report
```

## Generate API documentation

Generate and check the API reference in a fresh directory.

```sh
docs_dir=$(mktemp -d) &&
uv run --locked pdoc --template-directory .github/pdoc --output "$docs_dir" ./ringcentral &&
test -s "$docs_dir/ringcentral.html" &&
test -s "$docs_dir/ringcentral/test/testcase.html" &&
grep -q 'id="WebSocketClient.on"' "$docs_dir/ringcentral/websocket/web_socket_client.html" &&
test ! -e "$docs_dir/agents"
```

Open `$docs_dir/ringcentral.html` to preview the result. The Pages workflow runs
these checks and publishes the generated directory. Contributor instructions
are maintained under `docs/agents` in the repository.

## Build distributions

Build the source distribution, then build a wheel from that archive with uv-specific source overrides disabled:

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

- After a declared constraint in `pyproject.toml` changes, refresh the lockfile:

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

Unit tests and the local WebSocket transport check require no RingCentral credentials.
The transport check opens a real connection to a loopback server through the SDK.
When changing the supported websockets range, run the WebSocket tests for each
proposed major on the supported stable CPython series. For example, to check websockets 16.1.1 on Python 3.11:

```bash
uv run --locked --python 3.11 --with 'websockets==16.1.1' python -m unittest discover -s ringcentral/websocket -t . -p '*test.py'
```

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

Edit `.env` to specify credentials. Values in `.env` take precedence over
exported environment variables. To use shell exports, leave those keys out of
`.env`.

### HTTP, video bridge, and greeting demos

Run these commands from the repository root with
`RINGCENTRAL_SERVER_URL`, `RINGCENTRAL_CLIENT_ID`, `RINGCENTRAL_CLIENT_SECRET`,
and `RINGCENTRAL_JWT_TOKEN` set in `.env` or exported in the shell.
Each command exits zero after its checks pass and nonzero on failure.

#### Extension lookup and multipart presence

Use an app with `ReadAccounts` and `ReadPresence`. This demo reads the
authenticated extension, then requests two presence results in one multipart call.

```sh
uv run --locked python ringcentral/demos/demo.py
```

A pass prints the extension ID, the lookup's HTTP status, and two successful
presence statuses.

#### Temporary video bridge

Use an app with the `Video` scope and an extension that can create RingCentral
Video meetings. This demo creates one instant bridge named `Python SDK Live Demo`
for the authenticated extension and deletes that same bridge.

```sh
uv run --locked python ringcentral/demos/demo_platform.py
```

A pass prints the bridge ID, HTTP 201 for creation, and HTTP 204 for deletion.

#### Unassigned voicemail greeting

Use an app with the `EditExtensions` scope and an extension that can manage its
voicemail greetings on an account using the newer call handling features.
This demo uploads the bundled `greeting.wav` tone once as a voicemail greeting
for the authenticated extension.

```sh
uv run --locked python ringcentral/demos/demo_multipart_mixed.py
```

A pass prints the upload status and greeting ID. The upload uses `apply=false`,
so the new greeting stays unassigned and the active greeting stays in use.
See [RingCentral's migration guidance](https://developers.ringcentral.com/guide/voice/call-routing/user-call-handling/migration-guide#section-create-custom-user-greetings).

### SMS, MMS, and fax

Set `RINGCENTRAL_RECEIVER` to the test destination in `.env`. For SMS and MMS,
set `RINGCENTRAL_SENDER` to a number on the test account that supports the
message type and use an app with the `SMS` scope.
MMS also requires the sender number's `MmsSender` feature. [Messaging requirements](https://developers.ringcentral.com/guide/messaging/sms/sms-requirements)

Fax uses the authenticated extension's outbound fax
settings and requires the `Faxes` scope and `ReadMessages` access for status
polling. These commands each send one real message and leave its record in the
account's Message Store. [RingCentral app scopes](https://developers.ringcentral.com/guide/basics/permissions)

```sh
uv run --locked python ringcentral/demos/demo_sms.py
```

Sends one SMS with the text `SMS message` to `RINGCENTRAL_RECEIVER`.

```sh
uv run --locked python ringcentral/demos/demo_mms.py
```

Sends one MMS with the text `MMS from Python` and the bundled
`demo-message.png` to `RINGCENTRAL_RECEIVER`. SMS and MMS pass when RingCentral
accepts the send and print the message ID and returned status. Carrier delivery
can follow later.

```sh
uv run --locked python ringcentral/demos/demo_fax.py
```

Sends one high-resolution fax with cover-page text
`This is a demo Fax page from Python` and the bundled `demo-message.png` to
`RINGCENTRAL_RECEIVER`. The demo reads the fax's Message Store record and
reports its ID and final observed status. It passes only when RingCentral
reports `Sent` within five minutes.

### WebSocket demos

Both commands require the JWT credentials above and the WebSocket Subscriptions
permission. [WebSocket subscription setup](https://developers.ringcentral.com/guide/notifications/websockets/subscribing)

```sh
uv run --locked python ringcentral/demos/demo_web_socket.py
```

Reads the authenticated extension over WebSocket with the ReadAccounts scope.
Passes after a matching HTTP 200 reply containing an extension ID and socket
closure. [Account scopes](https://developers.ringcentral.com/guide/account)

```sh
uv run --locked python ringcentral/demos/demo_subscription.py
```

Requires ReadMessages and InternalMessages. [App scopes](https://developers.ringcentral.com/guide/basics/permissions)
Creates one temporary Message Store subscription. Sends one company pager with
the text `Python SDK WebSocket subscription demo` from the authenticated
extension to itself. The pager triggers the notification and stays in the
Message Store. Passes after the notification contains the exact pager ID,
RingCentral confirms subscription removal, and the socket closes. The demo
waits at most 60 seconds for the matching notification.


## Release

### Verify the release candidate

After the integrated checks pass, use a clean checkout of the tested commit on
`master`. Confirm that the README and release notes describe the changes in that
commit. Use uv 0.13.10 and CPython 3.15, as in the tag workflow. Set the intended
version below, run the release tests, build both artifacts into a fresh directory,
and check both artifacts with strict Twine validation and the shared verifier.

```sh
release_version=1.0.1
release_commit=$(git rev-parse HEAD) &&
release_dist=$(mktemp -d) &&
uv sync --locked --python 3.15 &&
uv run --locked coverage run -m unittest discover . --pattern '*test.py' &&
uv run --locked coverage report &&
uv build --no-sources --out-dir "$release_dist" &&
uv run --locked twine check --strict "$release_dist"/* &&
uv run --locked python -E scripts/verify_dist.py "$release_dist" --version "$release_version"
```

Hosted CI and the rehearsal both verify the project name, version, Python
requirement, all declared dependencies and required HTTP dependency constraints,
classifiers, and project URLs. They also check that both archives contain the
same SDK files, including the test helpers and tests, and exclude demos. CI
uses the version in `pyproject.toml`. The rehearsal checks the intended version
against `pyproject.toml`, both archives' metadata, and both filenames.

The verifier requires exactly one RingCentral wheel and one RingCentral source
archive. If it reports missing or duplicate artifacts, build again in a fresh
directory and rerun the checks there.

### Publish and verify

After the maintainer authorizes publication, create the tag on the verified
commit. Before pushing it, confirm that it resolves to the commit you built.
If you start a new shell, restore the intended version and the original commit
SHA as `release_version` and `release_commit`. Restore `release_dist` to the
directory containing the verified artifacts before running the package checks
below.

```sh
tag_commit=$(git rev-parse --verify "refs/tags/${release_version:?}^{commit}") &&
test "$tag_commit" = "${release_commit:?}"
```

Pushing the verified tag triggers the GitHub Actions release workflow. It runs
the tests, rebuilds both distributions with `uv build --no-sources`, and uploads
them using Twine. Once it succeeds, confirm that the wheel and source distribution
are both on the [PyPI release page](https://pypi.org/project/ringcentral/#history).
Check a fresh install from PyPI outside the repository.

```sh
(
  cd "${release_dist:?}" &&
  uv run --no-project --isolated --python 3.15 --with "ringcentral==${release_version:?}" \
    python -I -c 'from importlib.metadata import version; import ringcentral; print(version("ringcentral"))'
)
```

For an authorized manual upload, configure Twine in `~/.pypirc`:

```
[distutils]
index-servers = pypi

[pypi]
repository = https://upload.pypi.org/legacy/
username = __token__
password = pypi-<your-token>
```

Upload the verified artifacts through Twine:

```
uv run --locked twine upload \
  "${release_dist:?}"/ringcentral-"${release_version:?}"-*.whl \
  "$release_dist/ringcentral-$release_version.tar.gz"
```
