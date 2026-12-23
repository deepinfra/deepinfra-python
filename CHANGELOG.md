# Changelog

## 0.5.0 (2026-12-23)

- New: `Sandbox.create()` / `acreate()` take `network`: `"public"` (the
  default), `"allowlist"` (only `api.deepinfra.com`, and DNS) or `"blocked"`.
  `create()` and `start()` wait until such a rule is in force.
- New: `Sandbox.set_network()` / `aset_network()` change the rule of a running
  or stopped sandbox, and wait until it is in force. They raise `SandboxError`
  if another call changes the rule meanwhile, and `SandboxFailedError` if the
  sandbox fails or is deleted meanwhile.
- New: `Sandbox.network` and `SandboxInfo.network` report the rule as the new
  `SandboxNetwork` model; `None` from a server older than network rules.
- New: `Sandbox.exec_stream()` / `aexec_stream()` run a command and yield its
  output while it runs, as the new `ExecEvent` model; the last event carries the
  exit code. Leaving the loop early does not stop the command, but the sandbox
  no longer counts it as activity, so the idle timeout can stop it.
- New: `fs` calls that the server refuses because of too many file transfers at
  once (429) repeat for up to a minute from the first refusal, then raise
  `RateLimitError`. A client with `max_retries=0` does not repeat them.
- Changed: with a custom image, `create()`, `start()` and `wait_until_running()`
  wait up to 720 s by default instead of 600 s, so that the server's reason for
  an image that does not start arrives first.
- Fixed: a failed status check (5xx, 429 or no response) no longer ends a wait
  for a sandbox. If the wait times out, the error names the last failure.
- Fixed: a connection lost before a command's exit code arrives raises
  `APIConnectionError` or `APITimeoutError`, not an `httpx` exception. One lost
  after it is ignored.
- Docs: `RateLimitError` covers both per-account caps, on active sandboxes and
  on all of them with stopped ones included. The examples use the default plan,
  `small`.

## 0.4.0 (2026-12-02)

- New: `Sandbox.create()` / `acreate()` take `image` again, now that the
  server accepts one: any public image from Docker Hub, `ghcr.io`, `quay.io`,
  `gcr.io`, `public.ecr.aws`, `mcr.microsoft.com` or `nvcr.io` that has
  `/bin/sh`. The server pins it to its linux/amd64 digest, which
  `Sandbox.image` reports. With an image, `create()`, `start()` and
  `wait_until_running()` wait up to 600 s by default instead of 300 s.
- New: `Sandbox.fail_reason`. `SandboxFailedError` carries it as
  `.fail_reason` and in its message, so a custom image that cannot start says
  why.

## 0.3.0 (2026-08-12)

- Breaking: `Sandbox.create()` / `acreate()` no longer take `image`. The server
  stopped accepting a caller-set image: sandboxes always run the managed base
  image, which now ships curl, wget, git, jq, build-essential, node and npm.
  `Sandbox.image` still reports which image a sandbox is running.
- Docs: examples used `/work/...`, which the server rejects — only `/workspace`
  is readable/writable through `fs`, and it is the only path that survives
  `stop()`/`start()` (or the idle auto-stop). Corrected throughout, with the
  persistence caveat spelled out in the README.

## 0.2.1 (2026-08-05)

- New: `Sandbox.catalog()` / `Sandbox.acatalog()` list the available sandbox
  plans (`GET /v1/sandboxes/catalog`), returned as the new `SandboxPlan` model
  (vCPU, RAM, disk, hourly price).

## 0.2.0 (2026-07-10)

- New feature: **Sandboxes** — `Sandbox.create/from_id/list`, `exec`,
  `run_python`, `fs.read/write`, `stop/start/terminate`, context managers, and
  async twins (`acreate`, `aexec`, ...) for everything. `stop()`/`start()`
  block until the state transition completes (`wait=False` to fire-and-forget),
  so `sb.stop(); sb.start()` never races the server.
- New unified `DeepInfraClient` built on httpx (sync + async, pooled
  connections, explicit timeouts, typed errors, retry policy: connect-error
  retries where marked, 502/503/504 retries only on GETs).
- Typed exception hierarchy under `deepinfra` /`deepinfra.exceptions`;
  `MaxRetriesExceededError` is now a subclass of `APIConnectionError`.
  429 maps to `RateLimitError` (`TooManySandboxesError` is an alias), and
  `SandboxTimeoutError`/`SandboxFailedError` carry `.sandbox_id` so a failed
  `Sandbox.create(wait=True)` can still be cleaned up.
- The inference wrappers (`TextGeneration`, `Embeddings`,
  `AutomaticSpeechRecognition`, `TextToImage`) keep their public API but now
  run on the unified client; `requests`/`requests-toolbelt` dependencies
  replaced by `httpx` + `pydantic`.
- `from deepinfra import TextGeneration` now works (it was missing from the
  package exports in 0.1.0).
- Packaging modernized: pyproject (hatchling), `py.typed`, Python >= 3.9.

Breaking (low impact):
- `DeepInfraClient(url, token)` positional constructor replaced by
  `DeepInfraClient(api_key=..., base_url=...)` with per-request paths.
- Network failures raise SDK exceptions instead of `requests` exceptions.

## 0.1.0 (2024-03-21)

- Initial release: inference API wrappers over `requests`.
