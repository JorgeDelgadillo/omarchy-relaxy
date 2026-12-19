# Development guide

This file records the working context for contributors and agents maintaining
Relaxy.

## Project scope

Relaxy is an unofficial Omarchy schema-version-1 plugin. The repository root
contains the plugin manifest, QML entry points, Python 3 + PyGObject backend,
bundled audio, and tests. Runtime installation belongs in:

```text
$HOME/.config/omarchy/plugins/jdelgadillo.relaxy/
```

Never edit `/usr/share/omarchy/`; it is managed by the Omarchy package. The
user-owned plugin is installed and enabled with `omarchy plugin` commands,
removed with `omarchy plugin remove jdelgadillo.relaxy`, and the shell can be
reloaded with `omarchy restart shell`.

## Collaboration rules

- Keep source code, comments, tests, and documentation in English.
- Do not add a root `AGENTS.md`. The plugin tree is installed into user
  directories, where agent tools treat that filename as trusted instructions.
  Contributor guidance lives in this file, and `scripts/check.sh` rejects a
  root `AGENTS.md`.
- Make one local Git commit for each implementation step.
- Do not add `Co-authored-by` trailers or list Cursor, the agent, or any
  assistant as a Git author or co-author. Commits belong to the repository
  owner only.
- Never run `git push`. The repository may have a remote, but publication is a
  deliberate user action.
- Preserve unrelated user changes and preserve
  `$XDG_STATE_HOME/relaxy/state.json` unless a state reset is explicitly
  requested.
- Before handing off work, run the relevant checks and leave the worktree
  clean when possible.

## Runtime architecture

`Service.qml` owns the long-lived Python 3 + PyGObject backend process
(invoked with `python3 -B` so bytecode caches never write into the watched
plugin directory). `BarWidget.qml` loads `ui/Panel.qml`, which sends
newline-delimited JSON commands through the local Unix socket.
`backend/relaxy.py` owns persistent state, MPRIS, power-saver handling, and
`AmbientMixer` from `backend/mixer.py`.

The mixer builds one GStreamer pipeline. File branches use `uridecodebin`,
while pink and white noise use live `audiotestsrc`. Only unmuted sounds with a
positive level are included in the active topology. Volume properties are
applied after decoder preroll as well as during normal synchronization.

### Critical GStreamer invariant

Do not call `set_state()`, `seek_simple()`, pipeline teardown, or pipeline
rebuild directly from `AmbientMixer.handle_message()` while handling a bus
`EOS` message. With `pipewiresink`, those operations can wait for streaming
work that is still processing the message and deadlock the backend socket.

The current implementation calls `schedule_eos_recovery()`, which defers the
operation to the GLib main loop and rebuilds `active_specs`. Keep the recovery
coalesced to one pending idle source, cancel it when disposing the pipeline,
and do not substitute `last_specs` for `active_specs`.

The same deferral applies to command handling. `mutate()` / `publish_state()`
must save state and respond first, then `schedule_sync()` applies the mixer on
an idle source. Calling `mixer.sync()` inside `handle_request()` can freeze the
Unix socket while `pipewiresink` waits for GLib dispatch. One-shot `--command`
clients time out instead of waiting forever.

Because the audiomixer only forwards EOS when every input has ended, finite
files inside a mix are detected by `check_branch_ends()`, a GLib timeout that
watches file branch positions and durations on the main loop. Do not replace it
with pad probes on GStreamer streaming threads. Cancel the watcher together
with the recovery source when disposing the pipeline.

Error recovery follows the same deferral rule: `handle_message()` only marks
the branch as failed and schedules `schedule_error_recovery()`. A failed sound
stays out of automatic EOS recovery until an explicit user action clears it
through `clear_failure()`, which avoids retry loops for permanently broken
files.

## Validation commands

Run the complete documented verification suite from the repository root:

```bash
./scripts/test.sh
```

The runner labels every required check as `[RUN]`, `[PASS]`, or `[FAIL]` and
stops on the first failure. The MPRIS integration is an optional skip only when
`gdbus` or a session bus is unavailable; if a session bus is present but Relaxy
does not answer over MPRIS, the integration check fails.

Individual checks are:

```bash
./scripts/check.sh
./tests/check_catalog.sh
(cd assets && sha256sum -c SHA256SUMS)
python3 -B tests/model.test.py
python3 -B tests/state_recovery.test.py
RELAXY_AUDIO_SINK=fakesink python3 -B tests/mixer.test.py
./tests/ui_contract.sh
node tests/command_queue.test.js
node tests/recovery_policy.test.js
./tests/test_runner.test.sh
./tests/service_contract.sh
./tests/integration.sh
./tests/socket_security.sh
```

`tests/mixer.test.py` generates a short OGG file and drives recovery in a
single-file topology, a file mixed with a bundled recording, and a file mixed
with live noise. It sets `sync` on the fake sink so each phase runs in real
time and finishes in a few seconds. `tests/integration.sh` creates a temporary
D-Bus session and may require a normal user session rather than a restricted
sandbox.

The panel sends commands through `ui/CommandQueue.js` in arrival order. Pending
volume updates may replace an earlier update for the same target only before a
discrete command barrier; request IDs keep delayed responses from reconciling a
newer optimistic volume value.

Command failures are shown separately from mixer playback errors. Invalid or
missing command output and nonzero process exits receive a retry-oriented
message; backend validation errors retain their specific message. Preset and
custom-sound editor submissions remain open with their draft intact on failure,
and the save controls stay disabled until that request settles.

The service supervisor allows five automatic backend restarts, with progressive
delays of 1, 2, 4, 8, and 15 seconds. It enters an unavailable state after the
budget is exhausted and exposes a manual retry action through the plugin's
scoped service API. A 30-second ready uptime resets the retry budget; intentional
service destruction cancels both timers and suppresses restart. `ui/RecoveryPolicy.js`
contains the deterministic policy covered by `tests/recovery_policy.test.js`.

Saved state is loaded through `inspectState()` so absent, corrupt, unreadable,
and future-version files remain distinct. Unsupported/corrupt files are never
silently normalized or overwritten; the explicit `recover-state` action first
archives the exact invalid contents, then switches to defaults. Each ordinary
save atomically keeps the previous supported file at `state.json.bak`, validates
the private temporary file before checking the rename result, and only publishes
a candidate model after persistence succeeds. A failed save returns an error
with the old in-memory and on-disk state intact.

## Recent audio recovery history

The current recovery behavior was introduced in these local commits:

- `c9e0a51` — recover mixed playback after end of stream.
- `5001abf` — cover mixed live-source looping with a regression test.
- `808074b` — keep the backend responsive during audio recovery.
- `21e209d` — recycle finite files mixed with other sounds.
- `8724a15` — defer mixer error recovery and allow sound retries.
- `d040983` — surface backend sound errors in the shell and panel.
- `c46fb8c` — check catalog parity across JSON, backend, and UI.

When debugging a future regression, first check whether a GStreamer bus
callback is performing synchronous state work and whether commands sent to the
Unix socket still receive responses. A `--command` client that never exits is
a sign that mixer synchronization ran on the request path instead of the idle
source.
