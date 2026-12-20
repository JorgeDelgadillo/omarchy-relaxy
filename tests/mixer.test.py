#!/usr/bin/env python3

import json
import os
import shutil
import sys
import tempfile

import gi

gi.require_version("GLib", "2.0")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_DIR, "backend"))

from mixer import AmbientMixer

Gst.init(None)


def fail(message):
    raise AssertionError(message)


def pump_loop(seconds):
    loop = GLib.MainLoop()

    def _quit():
        loop.quit()
        return GLib.SOURCE_REMOVE

    source = GLib.timeout_add(max(1, round(seconds * 1000)), _quit)
    loop.run()
    return source


def wait_until(predicate, timeout_seconds):
    loop = GLib.MainLoop()
    state = {"interval_alive": True, "timeout_alive": True, "satisfied": False, "timeout": 0}

    def _check():
        if not predicate():
            return GLib.SOURCE_CONTINUE
        state["interval_alive"] = False
        state["satisfied"] = True
        if state["timeout_alive"]:
            GLib.source_remove(state["timeout"])
            state["timeout_alive"] = False
        loop.quit()
        return GLib.SOURCE_REMOVE

    def _timeout():
        state["timeout_alive"] = False
        loop.quit()
        return GLib.SOURCE_REMOVE

    interval = GLib.timeout_add(25, _check)
    state["timeout"] = GLib.timeout_add_seconds(timeout_seconds, _timeout)
    loop.run()
    if state["interval_alive"]:
        GLib.source_remove(interval)
    if state["timeout_alive"]:
        GLib.source_remove(state["timeout"])
    return state["satisfied"]


def create_short_file(path):
    writer = Gst.parse_launch(
        f"audiotestsrc num-buffers=8 samplesperbuffer=11025 ! audioconvert ! audioresample ! vorbisenc ! oggmux ! filesink location={path}"
    )
    if writer is None:
        fail("Could not create the short test file pipeline")
    bus = writer.get_bus()
    loop = GLib.MainLoop()
    bus.add_signal_watch()

    def _on_message(_bus, message):
        if message.type in (Gst.MessageType.EOS, Gst.MessageType.ERROR):
            loop.quit()

    watch = bus.connect("message", _on_message)
    writer.set_state(Gst.State.PLAYING)
    loop.run()
    bus.disconnect(watch)
    bus.remove_signal_watch()
    writer.set_state(Gst.State.NULL)


def state_with(volumes):
    mutes = {sound_id: False for sound_id in volumes}
    return {
        "playing": True,
        "masterVolume": 1,
        "activePresetId": "default",
        "presets": [{"id": "default", "volumes": volumes, "mutes": mutes}],
    }


def main():
    events = []
    mixer = None

    def _on_event(event):
        events.append(event)
        if event.get("type") == "pipeline-ready" and mixer and mixer.sink is not None:
            mixer.sink.set_property("sync", True)

    mixer = AmbientMixer(_on_event)

    def sync_sink():
        if mixer.sink is not None:
            mixer.sink.set_property("sync", True)

    def assert_recovered(label, base_index, previous_pipeline, sound_id):
        new_events = events[base_index:]
        errors = [event for event in new_events if event.get("type") == "error"]
        if errors:
            print(json.dumps(errors))
            fail(f"{label}: recovery emitted an error")
        if mixer.pipeline is previous_pipeline:
            fail(f"{label}: pipeline was not rebuilt")
        branch = mixer.branches.get(sound_id)
        if not branch or branch["volume"] is None:
            fail(f"{label}: {sound_id} branch is missing after recovery")
        if abs(branch["volume"].get_property("volume") - 0.2) >= 0.001:
            fail(f"{label}: {sound_id} level was not restored")
        if not wait_until(lambda: mixer.pipeline.get_state(0)[1] == Gst.State.PLAYING, 5):
            fail(f"{label}: pipeline did not resume PLAYING after recovery")
        rendered_before = mixer.sink.get_property("stats").get_value("rendered")
        pump_loop(0.5)
        rendered_after = mixer.sink.get_property("stats").get_value("rendered")
        if rendered_after <= rendered_before:
            fail(f"{label}: pipeline did not render audio after recovery")

    temp_dir = tempfile.mkdtemp(prefix="relaxy-mixer-test-")
    short_path = os.path.join(temp_dir, "short.ogg")
    rain_path = os.path.join(REPO_DIR, "assets", "sounds", "rain.ogg")

    try:
        create_short_file(short_path)

        mixer.sync([{"id": "pink-noise", "type": "noise", "wave": "pink-noise"}], state_with({"pink-noise": 0.2}))
        if mixer.pipeline is None or mixer.mixer is None or mixer.master is None:
            fail("Mixer pipeline was not created")
        if "pink-noise" not in mixer.branches:
            fail("Noise branch was not attached")
        mixer.master.set_property("volume", 0.25)
        mixer.sync([], {**state_with({"pink-noise": 0.2}), "playing": False})
        if mixer.pipeline is not None:
            fail("An empty mix should release the pipeline")

        rain = [{"id": "rain", "type": "file", "path": rain_path}]
        playing = state_with({"rain": 0.2})
        paused = {**playing, "playing": False}
        mixer.sync(rain, paused)
        if mixer.sink is not None:
            fail("Launching paused with a saved mix opened the audio output")
        mixer.sync(rain, playing)
        sync_sink()
        if not wait_until(lambda: mixer.pipeline.get_state(0)[1] == Gst.State.PLAYING, 5):
            fail("A saved mix could not start after a paused launch")
        mixer.sync(rain, paused)
        if mixer.sink is not None or mixer.pipeline is not None or mixer.end_watch_source:
            fail("Pausing did not release the audio output and branch watcher")
        mixer.sync(rain, playing)
        sync_sink()
        if not wait_until(lambda: mixer.pipeline.get_state(0)[1] == Gst.State.PLAYING, 5):
            fail("Resuming the same mix did not reopen the audio output")
        if not mixer.branches.get("rain", {}).get("source"):
            fail("File branch was not attached")
        pump_loop(1)
        if any(event.get("type") == "error" and event.get("soundId") == "rain" for event in events):
            print(json.dumps(events))
            fail("File branch emitted an error")

        base_index = len(events)
        mixer.sync([{"id": "short", "type": "file", "path": short_path}], state_with({"short": 0.2}))
        sync_sink()
        previous_pipeline = mixer.pipeline
        if not wait_until(lambda: any(event.get("type") == "pipeline-ready" for event in events[base_index:]), 15):
            fail("Single file did not recover after end of stream")
        assert_recovered("single file", base_index, previous_pipeline, "short")

        # The audiomixer only posts EOS when every input has ended, so a finite file
        # inside a mixed topology must be recycled from its own branch.
        base_index = len(events)
        mixer.sync(
            [
                {"id": "rain", "type": "file", "path": rain_path},
                {"id": "short", "type": "file", "path": short_path},
            ],
            state_with({"rain": 0.2, "short": 0.2}),
        )
        sync_sink()
        previous_pipeline = mixer.pipeline
        bus_eos = {"count": 0}

        def _count_eos(_bus, message):
            if message.type == Gst.MessageType.EOS:
                bus_eos["count"] += 1

        mixer.bus.connect("message", _count_eos)
        if not wait_until(lambda: any(event.get("type") == "pipeline-ready" for event in events[base_index:]), 15):
            fail("Mixed files did not recycle the ended branch")
        if bus_eos["count"] != 0:
            fail(f"Mixed files reported pipeline EOS while rain was still playing: {bus_eos['count']}")
        assert_recovered("mixed files", base_index, previous_pipeline, "short")

        # The same applies when a live noise source never ends.
        base_index = len(events)
        mixer.sync(
            [
                {"id": "pink-noise", "type": "noise", "wave": "pink-noise"},
                {"id": "short", "type": "file", "path": short_path},
            ],
            state_with({"pink-noise": 0.2, "short": 0.2}),
        )
        sync_sink()
        previous_pipeline = mixer.pipeline
        if not wait_until(lambda: any(event.get("type") == "pipeline-ready" for event in events[base_index:]), 15):
            fail("File plus live noise did not recycle the ended branch")
        assert_recovered("file plus live noise", base_index, previous_pipeline, "short")

        # A broken branch is reported once and removed from the mix. Automatic
        # recovery must not retry it, but an explicit user action must.
        broken_path = os.path.join(temp_dir, "missing.ogg")
        base_index = len(events)
        mixer.sync(
            [
                {"id": "short", "type": "file", "path": short_path},
                {"id": "broken", "type": "file", "path": broken_path},
            ],
            state_with({"short": 0.2, "broken": 0.2}),
        )
        sync_sink()
        if not wait_until(
            lambda: any(event.get("type") == "error" and event.get("soundId") == "broken" for event in events[base_index:]),
            10,
        ):
            fail("Broken branch did not report an error")
        if "broken" not in mixer.failed_sounds:
            fail("Broken branch was not marked as failed")
        if not wait_until(lambda: "broken" not in mixer.branches and "short" in mixer.branches, 5):
            fail("Broken branch was not removed while the healthy branch remained")

        failures_before_recovery = sum(1 for event in events[base_index:] if event.get("type") == "error")
        if not wait_until(
            lambda: sum(1 for event in events[base_index:] if event.get("type") == "pipeline-ready") >= 2,
            10,
        ):
            fail("Mix with a failed branch did not recover")
        if "broken" in mixer.branches:
            fail("Recovery retried a failed branch without user action")
        if sum(1 for event in events[base_index:] if event.get("type") == "error") != failures_before_recovery:
            fail("Recovery reported the broken branch again")

        mixer.clear_failure("broken")
        base_index = len(events)
        mixer.sync(
            [
                {"id": "short", "type": "file", "path": short_path},
                {"id": "broken", "type": "file", "path": broken_path},
            ],
            state_with({"short": 0.2, "broken": 0.2}),
        )
        sync_sink()
        if not wait_until(
            lambda: any(event.get("type") == "error" and event.get("soundId") == "broken" for event in events[base_index:]),
            10,
        ):
            fail("Cleared failure was not retried")
    finally:
        mixer.stop()
        shutil.rmtree(temp_dir, ignore_errors=True)

    print("Mixer tests passed.")


if __name__ == "__main__":
    main()
