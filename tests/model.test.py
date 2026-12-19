#!/usr/bin/env python3

import os
import re
import shutil
import sys
import tempfile

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_DIR, "backend"))

from model import (
    DEFAULT_PRESET_ID,
    DEFAULT_VOLUME,
    add_custom_sound,
    add_preset,
    apply_launch_playback,
    default_state,
    load_state,
    normalize_state,
    remove_custom_sound,
    remove_preset,
    rename_custom_sound,
    rename_preset,
    save_state,
    set_sound_playing,
    set_sound_volume,
    state_path,
)


def assert_throws(callback, pattern, message):
    try:
        callback()
    except Exception as error:
        if not pattern or re.search(pattern, str(error), re.IGNORECASE):
            return
        raise AssertionError(f"{message}: unexpected error {error}") from error
    raise AssertionError(message)


def main():
    state = default_state()
    set_sound_playing(state, "rain", True)
    set_sound_volume(state, "rain", 0.75)
    assert state["presets"][0]["volumes"]["rain"] == 0.75, "volume should be stored"
    assert state["presets"][0]["mutes"]["rain"] is False, "playing sound should be unmuted"

    add_preset(state, "Focus")
    assert len(state["presets"]) == 2 and state["activePresetId"] != DEFAULT_PRESET_ID, (
        "preset should be created and selected"
    )
    rename_preset(state, state["activePresetId"], "Deep Focus")
    remove_preset(state, state["activePresetId"])
    assert len(state["presets"]) == 1 and state["activePresetId"] == DEFAULT_PRESET_ID, (
        "preset should be removed safely"
    )

    add_custom_sound(state, "/tmp/example.ogg", "Example")
    custom_id = state["customSounds"][0]["id"]
    rename_custom_sound(state, custom_id, "Renamed Example")
    remove_custom_sound(state, custom_id)
    assert len(state["customSounds"]) == 0, "custom sound should be removed"

    normalized = normalize_state(
        {
            "schemaVersion": 1,
            "masterVolume": 9,
            "presets": [{"id": "default", "name": "", "volumes": {"rain": 2}}, {"id": "default", "name": "Duplicate"}],
        }
    )
    assert normalized["schemaVersion"] == 1, "supported state schema should be preserved"
    assert normalized["masterVolume"] == 1, "master volume should be clamped"
    assert len(normalized["presets"]) == 1, "duplicate preset ids should be discarded"
    assert_throws(
        lambda: normalize_state({"schemaVersion": 99}),
        r"newer state schema",
        "future state versions must not be normalized or downgraded",
    )

    start_paused = default_state()
    start_paused["startPaused"] = True
    start_paused["playing"] = True
    assert apply_launch_playback(start_paused) is True, "start-paused should pause playback on launch"
    assert start_paused["playing"] is False, "start-paused launch should leave playback paused"
    assert apply_launch_playback(start_paused) is False, "an already paused start-paused state should stay unchanged"

    power_saver = default_state()
    power_saver["playing"] = True
    assert apply_launch_playback(power_saver, True) is True, "power-saver should pause playback on launch"
    assert power_saver["playing"] is False, "power-saver launch should leave playback paused"

    keep_playing = default_state()
    keep_playing["playing"] = True
    assert apply_launch_playback(keep_playing) is False, "launch should keep playback when start-paused is off"
    assert keep_playing["playing"] is True, "launch should not pause active playback by default"

    fresh_install = default_state()
    assert fresh_install["playing"] is False, "a new state should start paused until a sound is enabled"
    set_sound_playing(fresh_install, "rain", True)
    assert fresh_install["playing"] is True, "enabling a sound should start playback"
    assert fresh_install["presets"][0]["volumes"]["rain"] == DEFAULT_VOLUME, (
        "enabling a muted sound should assign the default volume"
    )

    volume_starts_playback = default_state()
    set_sound_volume(volume_starts_playback, "rain", 0.4)
    assert volume_starts_playback["playing"] is True, "raising a sound volume should start playback"
    set_sound_volume(volume_starts_playback, "rain", 0)
    assert volume_starts_playback["playing"] is True, "muting a sound should not change master playback"

    test_dir = tempfile.mkdtemp(prefix="relaxy-model-test-")
    try:
        test_path = os.path.join(test_dir, "state.json")
        save_state(state, test_path)
        loaded = load_state(test_path)
        assert loaded["schemaVersion"] == 1, "saved state should load"
        assert state_path().endswith(os.path.join("relaxy", "state.json")), (
            "default state path should use the Relaxy directory"
        )
    finally:
        shutil.rmtree(test_dir, ignore_errors=True)

    print("Model tests passed.")


if __name__ == "__main__":
    main()
