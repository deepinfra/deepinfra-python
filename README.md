# deepinfra

[![CI](https://github.com/deepinfra/deepinfra-python/actions/workflows/ci.yml/badge.svg)](https://github.com/deepinfra/deepinfra-python/actions/workflows/ci.yml)
[![PyPI version](https://badge.fury.io/py/deepinfra.svg)](https://pypi.org/project/deepinfra/)
[![Python Version](https://img.shields.io/pypi/pyversions/deepinfra.svg)](https://pypi.org/project/deepinfra/)
[![License](https://img.shields.io/github/license/deepinfra/deepinfra-python.svg)](LICENSE)

The official Python SDK for the [DeepInfra](https://deepinfra.com) API:
**Sandboxes** (isolated microVMs for running untrusted code) and inference.

## Installation

```bash
pip install deepinfra
```

Authentication uses your DeepInfra API key — pass `api_key=` or set the
`DEEPINFRA_API_KEY` environment variable (the same key you use for inference,
from [deepinfra.com/dash/api_keys](https://deepinfra.com/dash/api_keys)).

## Sandboxes

Create an isolated Linux microVM, run bash/python inside it, move files in and
out, and tear it down — in a few lines:

```python
from deepinfra import Sandbox

sb = Sandbox.create(plan="small", timeout="10m")      # blocks until running

r = sb.exec("bash", "-c", "pip install --break-system-packages pandas && python3 -c 'import pandas; print(pandas.__version__)'")
print(r.stdout, r.stderr, r.returncode)

out = sb.run_python("print(21 * 2)").check()          # .check() raises on non-zero exit
print(out.stdout)                                     # "42"

sb.fs.write("/workspace/in.csv", b"a,b\n1,2\n")
data = sb.fs.read("/workspace/in.csv")

sb.stop()        # frees compute, keeps disk; blocks until stopped
sb.start()       # resumes on the same disk; blocks until running
sb.terminate()   # deletes the sandbox (stays fetchable by id as "deleted" briefly)
```

`/workspace` is the only location `fs` accepts, and the only one that survives
`stop()`/`start()` — the rest of the filesystem comes back from the sandbox's image, so
packages installed at runtime are gone after a restart. Sandboxes also auto-stop
once idle for `timeout` (1 hour by default), which has the same effect.

### Custom images

Boot from a public container image instead of the default one:

```python
sb = Sandbox.create(image="python:3.12-slim")
print(sb.image)   # docker.io/library/python:3.12-slim@sha256:...
```

The image comes from Docker Hub, `ghcr.io`, `quay.io`, `gcr.io`,
`public.ecr.aws`, `mcr.microsoft.com` or `nvcr.io`. It needs `/bin/sh`
(busybox is enough) and may be at most 4 GiB compressed and 20 GB unpacked.
It is pinned to its linux/amd64 digest at create, so `start()` later runs the
same image. Commands run as root, and the image's `ENTRYPOINT` and `CMD` are
not run. A first pull can take minutes, so with an image `create()` waits up
to 720 s by default. An image that cannot start leaves the sandbox `failed`,
and `SandboxFailedError.fail_reason` (or `sb.fail_reason`) says why.

### Network rules

A sandbox can reach the public internet by default. A network rule limits that:

```python
sb = Sandbox.create(network="blocked")     # reaches nothing
sb = Sandbox.create(network="allowlist")   # reaches only api.deepinfra.com, and DNS
print(sb.network)                          # mode='allowlist' allow=['api.deepinfra.com'] status='applied'

sb.set_network("public")                   # works on a running or a stopped sandbox
```

`create()` returns once the rule is in force. On a running sandbox
`set_network()` waits for that too, for about 60 seconds (`wait_timeout=`), then
raises `SandboxTimeoutError`. With `wait=False` it returns after one call, and
the rule may still be `pending`: until it is `applied`, the earlier rule may
still hold, and unless the new rule is `public`, `exec` and `fs` calls raise
`ConflictError` (409). Call `set_network()` again to wait for it. If another call
changes the rule meanwhile, `set_network()` raises `SandboxError`; if the sandbox
fails or is deleted meanwhile, `SandboxFailedError`. A sandbox with a rule other
than `public` takes longer to create.

`allowlist` limits where a sandbox connects, not what leaves it. Keep unrestricted
keys and keys with the `compute:sandbox` scope out of it: such a key can change
the rule, or create a sandbox without one.

### Live output

`exec()` returns when the command ends. `exec_stream()` yields the output while
the command runs; the last event carries the exit code:

```python
for event in sb.exec_stream("bash", "-c", "for i in 1 2 3; do echo step $i; sleep 1; done"):
    if event.type == "exit":
        print("exit code", event.returncode)
    else:   # "stdout" or "stderr"
        print(event.data, end="", flush=True)
```

Leaving the loop early does not stop the command: it runs in the sandbox until
it exits or reaches its `timeout` (60 s by default). But the sandbox no longer
counts it as activity, so the sandbox's idle `timeout` (the one of `create()`)
can stop it: keep that one longer than the command.

### Docker

`docker` and `docker compose` work in the default image, through `exec()`:

```python
print(sb.exec("docker", "run", "--rm", "hello-world", timeout="5m").stdout)
```

See the [docs](https://docs.deepinfra.com/sandboxes/overview#docker).

### Async, patterns and errors

Every method that calls the API has an async twin prefixed with `a`:

```python
sb = await Sandbox.acreate(plan="small")
r = await sb.aexec("uname", "-a")
async for event in sb.aexec_stream("uname", "-a"):   # no await here
    print(event.type, event.data)
await sb.aterminate()
```

The zero-config async calls share one process-wide client whose connection
pool binds to the first event loop that uses it. If your program calls
`asyncio.run()` more than once, create a `DeepInfraClient` per loop and pass
it via `client=` (closing it with `await client.aclose()` before the loop
exits), instead of relying on the default client.

Useful patterns:

```python
# Auto-terminate with a context manager
with Sandbox.create(plan="small") as sb:
    sb.run_python("open('/workspace/out.txt', 'w').write('hi')")
    print(sb.fs.read("/workspace/out.txt"))

# Find existing sandboxes
sb = Sandbox.from_id("sb_...")
etl_boxes = Sandbox.list(tags={"job": "etl-42"})

# List available plans (id, vcpu, ram_gb, disk_gb, price_per_hour)
for plan in Sandbox.catalog():
    print(plan.id, plan.vcpu, plan.ram_gb, plan.price_per_hour)

# Large scripts: upload, then run
sb.fs.write("/workspace/script.py", open("script.py").read())
sb.exec("python3", "/workspace/script.py", timeout="30m")
```

Errors are typed: `AuthenticationError` (401), `NotFoundError` (404),
`ConflictError` (409, e.g. exec on a stopped sandbox), `RateLimitError`
(429; for sandboxes that's one of the per-account caps, on active sandboxes or
on all of them with stopped ones included — `TooManySandboxesError` is an
alias; `fs` calls raise it when there are too many file transfers at once, after
retrying for up to a minute from the first refusal, so try again later),
`CapacityError` (503), plus SDK-side `SandboxTimeoutError` /
`SandboxFailedError` / `CommandFailedError`. If `Sandbox.create(wait=True)`
fails while waiting, the raised error carries `.sandbox_id` so you can
inspect or terminate the sandbox it created; `SandboxFailedError` also
carries the server's `.fail_reason`.

Roadmap (API designed, lands in an upcoming release): `snapshot()` /
`Sandbox.from_snapshot()`, `expose_port()`, `fs.upload_dir()`.

## Inference

The inference wrappers predate the SDK's OpenAI-compatible endpoints and remain
supported:

### Automatic Speech Recognition

```python
from deepinfra import AutomaticSpeechRecognition

asr = AutomaticSpeechRecognition("openai/whisper-base")

body = {"audio": "path/to/audio/file"}  # or a URL, or raw bytes
transcription = asr.generate(body)
print(transcription.text)
```

### Text Generation

```python
from deepinfra import TextGeneration

llm = TextGeneration("mistralai/Mixtral-8x22B-Instruct-v0.1")
res = llm.generate({"input": "What is the capital of France?"})
print(res.results[0].generated_text)
```

`Embeddings` and `TextToImage` work the same way. For chat-style LLM usage you
can also point the official OpenAI client at
`https://api.deepinfra.com/v1/openai`.

## Development

```bash
pip install -e ".[dev]"
pytest tests          # unit tests (no network)
mypy && ruff check .  # types + lint
```
