# Codex SDK for Blood

[![CI](https://github.com/jimmystridh/codex-sdk-blood/actions/workflows/ci.yml/badge.svg)](https://github.com/jimmystridh/codex-sdk-blood/actions/workflows/ci.yml)

An unofficial port of the [OpenAI Codex Python SDK](https://github.com/openai/codex/tree/cc8ab2ea5654c15673ca3095fee461c88429a0c3/sdk/python) to [Blood](https://github.com/anomalyco/blood).
It starts `codex app-server` and handles threads, turns, streaming, approvals and logins.
See [UPSTREAM.md](UPSTREAM.md) for version and feature coverage. OpenAI does not maintain or endorse this port.

## Install

Use Blood 0.0.30, Clang 18 or newer (Apple Clang 17 on a Mac) and the Codex CLI. From the directory containing your app's `package.blood`, run

```sh
blood pkg add https://github.com/jimmystridh/codex-sdk-blood.git \
  --branch main --name codex --caps Clock,Env,Fs,Process,Random
```

Blood records the chosen commit in `package.lock`. Commit that file with your app and use `blood pkg update codex` to pick up changes.
The SDK uses the environment and filesystem to find and configure the CLI, starts it as a child process, and uses the clock and randomness for retries.

## Quickstart

This program starts a read-only turn using your Codex login.
The [approval handler](#approvals) in this example accepts any command or file change requests it receives.

```blood
namespace app

pub fn main() -> u8 needs { std.sys.Host } {
    try {
        let launch = codex.Config {}.launch()?
        provide { codex.Approvals.Accept, codex.AppServer.Open(launch) } {
            let thread = codex.thread_start(codex.ThreadStartOptions { sandbox: .Some(.ReadOnly) })?
            let result = thread.run("Say hello in one sentence.")?
            std.sys.Stdio.eprintln(result.final_response ?? "Codex had nothing to say.")
        }
        0
    } catch {
        error => {
            std.sys.Stdio.eprintln(error.message())
            1
        },
    }
}
```

`Config.launch` uses `Config.codex_bin`, then `CODEX_BINARY`, then `codex` on the `PATH`.
The connection opens at `provide` and the app server stops when that block ends.

`examples/` has three programs that start your real Codex with your own login:

```sh
export PATH="$HOME/.blood/bin:$PATH"
blood run examples.hello.main -- "Say hello"
blood run examples.approvals.main     # decide about each command yourself
blood run examples.concurrent.main    # two turns at once
```

## Follow a turn

`Thread.run` waits for the result. `Thread.turn` gives a handle to read events from, steer and interrupt:

```blood
let turn = thread.turn("Write a haiku.")?
defer codex.TurnHandle.close(move turn)
while turn.next()? is .Some(event) {
    if event.payload is .AgentMessageDelta(update) { std.sys.Stdio.eprintln(update.delta) }
}
```

A handle has to be closed; the compiler sees to that. Another task that wants the same turn calls `thread.follow(turn_id)` and gets its own handle.

An event or a name that this version doesn't know isn't an error. An unknown event arrives as `.Raw { params }`, an unknown enum value as `.Unrecognized { name }`.
`codex.call<T>(method, params)` sends any request of the protocol, also those without a function here.

## Many tasks, one client

Python has `Codex` and `AsyncCodex`. Blood has no `async`, so there's one client, and tasks share it:

```blood
provide { std.tasks.PoolTasks, codex.Approvals.Accept, codex.AppServer.Open(launch) } {
    let (river, mountain) = all { ask("Name a river.")?, ask("Name a mountain.")? }
}
```

No thread reads in the background. Whichever task waits for something reads for all of them and hands each message to its owner.
So while no task waits, nothing is read, and an approval request stays unanswered until one does.

## Approvals

In Python you pass a function as the approval handler. A Blood closure can't be stored in a field or a variable, so nothing could keep it until a request arrives.
The handler is a service instead, and you provide your own layer for it:

```blood
layer Careful: codex.Approvals {
    fn answer(request: codex.ServerRequest) -> std.json.Value {
        if request.is_approval() { codex.decision("decline") } else { std.json.object().finish() }
    }
}

provide { Careful, codex.AppServer.Open(launch) } { ... }
```

A layer can hold state and need other services, as `examples/approvals.blood` does to ask on the terminal.
Two limits: `answer` runs in the task that reads, so every other message waits for it, and it can't call the SDK.

**`codex.Approvals.Accept` says yes to every command and file change that it's asked about**, like Python's default handler.
How much is asked depends on the thread. The default `ApprovalMode.AutoReview` leaves requests to Codex's own reviewer, `DenyAll` refuses them.

## Errors

Calls report failures as `codex.Error`. Use `retry_on_overload` to retry while the app server is overloaded.

```blood
let result = codex.retry_on_overload(codex.RetryOptions {}) { try thread.run("Hello") }?
```

Login RPC errors keep the error code and kind but discard the server's message and data.
The SDK hides login URLs and codes when printing handles and replaces login completion error text with `[hidden]`.
Connection errors can include the end of the CLI's stderr until the first login request. From then on the SDK hides stderr for the rest of that connection.

## Test

```sh
blood check && blood lint && blood test --skip-tag real_codex
uv run --no-project upstream/sync_upstream.py --check
```

The offline tests use a fake app server and small shell scripts. The upstream check fetches the pinned Python SDK from GitHub.
GitHub Actions runs the offline tests and builds all three examples on Linux and on macOS, which runs in [iDroid](https://github.com/tiann/iDroid) on Linux. Runs that are started by hand also use a real Mac. A separate job checks the upstream contract.

To check the real CLI without starting a model turn, run `RUN_REAL_CODEX_TESTS=1 blood test -k "real initialize and model list"`.
To run all seven CLI tests, use `RUN_REAL_CODEX_TESTS=1 blood test --tag real_codex`. The other six use your login and can incur model charges.
Without that variable the seven tests return early, so use `--skip-tag real_codex` for an accurate offline count.

## Differences from the Python SDK

- Options are records (`ThreadStartOptions`, `TurnOptions`, ...) instead of keyword arguments.
- `thread_archive`, `set_name`, `compact`, `interrupt` and `logout` return nothing. Python returns an empty object.
- `metadata()` returns a `Metadata` record that is always filled in.
- Python installs a CLI with the package. This port uses the one you have.
- An overloaded app server is recognised by its error code, `-32001`. Python looks for a word in the error's data that the app server doesn't send, so it doesn't retry.
- A retry never waits longer than `max_delay`. In Python the random part comes on top.
- After the connection breaks, every call fails. In Python some wait forever.
- Of the notifications that belong to no turn or login, the latest 4,096 unread ones are kept. Python keeps all.
- A field that may be null may also be missing.
- A message whose display instructions can't be read counts as moderated, as in Python. The port also keeps the instructions, as `.Unrecognized`.

## License

Apache-2.0, like the Python SDK. See `LICENSE` and `NOTICE`.
