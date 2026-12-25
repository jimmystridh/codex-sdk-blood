# Upstream

| | |
|---|---|
| Source | `sdk/python` in https://github.com/openai/codex |
| Version | tag `rust-v0.180.0`, commit `cc8ab2ea5654c15673ca3095fee461c88429a0c3` |
| Compared on | 2026-12-24 |
| Codex CLI that the SDK asks for | 0.153.4 |
| Also used, for its design | the Rust port `codex-sdk-rs` 0.1.1, which follows commit `1396b2e0e72648cb63530dd2e968ee8dd8508da3` |

Where the Rust port and the Python SDK disagree, this port follows Python.

## How it's tracked

```sh
uv run --no-project upstream/sync_upstream.py --check               # the pinned commit
uv run --no-project upstream/sync_upstream.py --check --ref main    # what has changed since
```

The script exits with 1 on any difference and with 2 if it can't get the source. It compares four files with the source and with this package:

- `upstream/contract.json`: Python's exports, classes, signatures, request names, notification models, a hash of each group of files and a hash of each test.
- `upstream/exports.json`: the Blood name of each public Python name and option, or why there's none.
- `upstream/tests.json`: what became of each of Python's 196 tests. A Blood test named there has to exist.
- `models.blood`: must be what `upstream/generate_models.py` makes of the source.

## To move to a newer version

1. Run `--check --ref TAG` and read the difference.
2. Check out that version. Run `uv run --no-project upstream/generate_models.py --source PATH`, then `blood check`.
3. Port what changed in `src/openai_codex/*.py`. A changed hash under `tests` names each test to look at again.
4. Bring `exports.json` and `tests.json` up to date.
5. Look for new validators in `generated/v2_all.py` (`model_validator`, `_missing_`). The generator copies fields, not behaviour; `moderation.blood` holds the one correction so far.
6. Run `--write --source PATH`, change the table above, and run everything under "Test" in the README.

## What works

| Python capability | Blood |
|---|---|
| Sync and async clients | One client for both. Tasks share it |
| Initialize metadata validation | Yes |
| API key, browser and device-code login | Yes |
| Account read and logout | Yes |
| Thread start, list, resume, fork, archive, unarchive | Yes |
| Thread read, rename and compact | Yes |
| String, image, local image, skill and mention inputs | Yes |
| Untrusted external messages with tool authority | Yes |
| Turn options, and approval and sandbox overrides that last | Yes |
| Turn stream, steer, interrupt and result collection | Yes |
| Concurrent requests and per-turn routing | Yes. The task that waits reads for all |
| Early notification buffering | Yes |
| Several subscriptions to one active turn | Yes, with `Thread.follow` or a second `turn` |
| Approval requests from the server | Yes, through the `Approvals` service. Answered only while a task waits |
| JSON-RPC error mapping and overload retry | Yes. It also recognises the code that the app server sends |
| Unknown notifications and enum values | Kept, as `.Raw` and `.Unrecognized` |

## Typed models and raw JSON

The Python SDK has 1,219 generated models. `generate_models.py` takes these, and everything they refer to:

- the models that Python's `types.py` exports,
- every notification that can belong to a turn,
- `account/login/completed`, and the answer to a login request.

Everything else stays JSON. Other notifications arrive as `.Raw { params }`, and `codex.call` sends any request and reads the answer as `std.json.Value` or as a type of your own.

Reading is more lenient than in Python. A nullable field may be missing, and an unknown enum value or item is kept where Python would give up on the whole notification.
Display instructions of a message are the exception: if any part is unknown, the message counts as moderated.

## What changed upstream since the Rust port

The public API is the same at both commits. What differs:

- The generated models: 1,154 became 1,219. This port is generated from the newer ones, which brings the reshaped image generation item, new plan types and new error kinds.
- `test_compact_feature_rows_preserve_stage_and_wire_shape` is new. It tests a model on the raw side of the line.
- The private goal test and its harness use a namespace for the goal tools.
- `scripts/update_sdk_artifacts.py`, which generates Python code.

## Tests

| Status in `tests.json` | Tests | Meaning |
|---|---|---|
| `ported` | 39 | a Blood test checks the same |
| `adapted` | 64 | a Blood test checks the SDK's part; the note says what differs |
| `script` | 8 | `sync_upstream.py --check` checks it |
| `opt-in` | 8 | mapped to seven Blood tests that use the real Codex CLI |
| `none` | 77 | not ported |

The initialization and model list test passed with Codex CLI 0.179.0 in an isolated home directory. The six tests that send model turns remain unverified.

44 of the adapted ones differ in one way. Python runs them against the real app server with a fake model behind it.
Here a fake app server answers, so they check what the SDK sends and what it makes of the answers, not what the app server does.

Why 77 have no Blood test:

- 51 test how the Python package is built, released or generated.
- 5 test models on the raw side of the line.
- 5 are the compiler's work here, such as refusing a sandbox given as text.
- 5 run or read Python's notebook and examples.
- 4 test private internals: goals and the low-level clients.
- 2 test star imports, which Blood doesn't have.
- 5 have a reason of their own, given in `tests.json`.

## Not ported

- Goals (`_goal.py`). They have no public entry point in Python at this version.
- The low-level clients `CodexClient` and `AsyncCodexClient`, which Python doesn't export. `codex.call` takes their place.
- The bundled CLI package.
- Windows: not tested. The process tests need `/bin/sh`.

## Problems found in the Python SDK

Line numbers are those of the pinned commit, under `src/openai_codex`.

- `errors.py:101`: overload is recognised by `server_overloaded` in the error's data. The app server sends code `-32001` without data (`codex-rs/app-server-transport/src/transport/mod.rs:240`), so `retry_on_overload` doesn't retry.
- `client.py:382`: once the reader thread has ended, a new request to a process that still runs waits forever. One line that isn't JSON is enough, or an exception in an approval handler (`client.py:869`).
- `client.py:870` and `client.py:899`: the reader thread answers approval requests under the lock that callers write under. If a caller is blocked on a large write while the app server is blocked on its output, both wait forever.
- `retry.py:38`: the random part is added after the limit, so a wait can be longer than `max_delay_s`.
- `_login.py:38`, `55`, `72`, `92` and `client.py:916`: error messages quote the login response or the whole line, which can hold login links and codes. The login handles show them in their `repr` too.
- `_message_router.py:311`: notifications outside turns pile up without limit. No public function reads them.

These come from reading the code. They weren't reproduced with Python.

## Blood versions

The workspace pins Blood 0.0.23. Its `Mutex.with` propagates failures, so it handles both fallible and infallible operations.

### Problems met while porting with Blood 0.0.19

- A closure can't be stored in a field or a variable, or called inside another closure. That's why approvals are a service.
- Providing a `priv layer Owner.Name` from another file of the same package fails with "unsupported construct: provide", which doesn't say that the name is private to its file. An undotted name works.
- An explicit `linear struct` can't be state of a shareable layer, but a plain struct that holds a `Mutex` can.
- `std.sys.Env` isn't shareable, so `AppServer.Open` can't read the environment. `Config.launch` does it first.
- `std.sys.Fs` has no `chmod`. The tests create programs with `open_mode_os`.
