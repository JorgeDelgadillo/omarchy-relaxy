# Changelog

## 0.1.3 - 2026-12-20

- Relaxy now releases the audio output when paused and leaves it closed
  when starting paused. This prevents a saved mix from stalling other apps
  on affected PipeWire systems. Resuming restarts recordings from the
  beginning at their saved levels.

## 0.1.2 - 2026-12-06

- Migrated the audio, state, socket, and MPRIS backend from GJS to Python 3
  with PyGObject (`python-gobject`), which ships with Omarchy 4.6 out of the
  box (invoked with `python3 -B` to avoid triggering plugin hot-reloads).
- Updated QML for Omarchy 4.6 / Qt 6.12 compatibility: qualified all
  `Commons.Color.*` references, added vertical and transparent bar support in
  `BarWidget.qml`, refreshed service injection on panel open, and enforced
  `Text.PlainText` across panel text elements.
- Handled failed process launches in `Service.qml` and `ui/Panel.qml` so
  `CommandQueue` never stalls when a command process fails to start.

## 0.1.1 - 2026-09-21

- Fixed first-run silence: enabling a sound or raising its volume starts
  playback, and the panel play control uses play/pause icons instead of add.
- Fixed a hung one-shot command client when GStreamer blocked the backend
  socket; mixer sync now runs after the response, and command I/O times out.
- Replaced leftover Relaxy processes on backend start so a reload or
  uninstall cannot leave a frozen mixer occupying the socket.
- Added a root marketplace preview and a longer listing description.

## 0.1.0 - 2026-09-17

- Added an Omarchy schema-version-1 bar widget and persistent service.
- Added the fourteen attributed ambient recordings from Blanket's catalog.
- Added GStreamer mixing for file sounds, pink noise, and white noise.
- Added presets, custom sounds, master/per-track volume, and playback controls.
- Added MPRIS support, power-saver pause, and optional suspend inhibition.
- Added state normalization, checksums, shell contracts, and integration tests.
- Fixed initial volume application after dynamic file decoder preroll.
- Fixed mixed-track end-of-stream recovery, including the non-blocking backend
  recovery path required by PipeWire playback.
- Fixed finite sounds stopping silently when mixed with other active sounds;
  branch end detection now avoids streaming-thread callbacks.
- Fixed error-driven pipeline rebuilds to run outside the GStreamer bus
  callback; failed sounds are retried after an explicit user action.
- Added panel error reporting backed by a runtime status file and shell-log
  diagnostics.
- Added a catalog parity check across the JSON, backend, and UI definitions.
- Added regression coverage for file-only and file-plus-live-noise mixes.
- Fixed launch playback so start-paused and an already-active power-saver
  profile persist a paused state before the first mixer sync.
- Added plugin identity, license, and sound attribution to the About dialog.
