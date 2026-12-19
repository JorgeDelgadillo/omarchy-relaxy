#!/usr/bin/env python3

import json
import os
import re
import shutil
import sys
import tempfile

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_DIR, "backend"))

from model import (
    default_state,
    inspect_state,
    load_state,
    mutate_and_persist,
    recover_state_file,
    save_state,
)


def assert_throws(callback, pattern, message):
    try:
        callback()
    except Exception as error:
        if not pattern or re.search(pattern, str(error), re.IGNORECASE):
            return
        raise AssertionError(f"{message}: unexpected error {error}") from error
    raise AssertionError(message)


def read_text(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def mode(path):
    return os.lstat(path).st_mode & 0o777


def main():
    test_dir = tempfile.mkdtemp(prefix="relaxy-state-recovery-test-")
    try:
        state_file = os.path.join(test_dir, "state.json")

        missing = inspect_state(state_file)
        assert missing["status"] == "missing", "an absent state file should be distinguished from a broken file"
        assert missing["state"]["schemaVersion"] == 1, "missing state should use defaults in memory"

        corrupt_raw = "{ this is not valid json\n"
        with open(state_file, "w", encoding="utf-8") as handle:
            handle.write(corrupt_raw)
        corrupt = inspect_state(state_file)
        assert corrupt["status"] == "corrupt" and corrupt["canRecover"], "malformed JSON should be recoverable but flagged"
        assert read_text(state_file) == corrupt_raw, "loading malformed data must leave the original file untouched"
        rejected_corrupt_save = False
        try:
            save_state(default_state(), state_file)
        except Exception:
            rejected_corrupt_save = True
        assert rejected_corrupt_save and read_text(state_file) == corrupt_raw, (
            "ordinary saves must not overwrite malformed data"
        )

        future_path = os.path.join(test_dir, "future.json")
        future_raw = json.dumps({"schemaVersion": 99, "futureData": {"keep": True}}, indent=2) + "\n"
        with open(future_path, "w", encoding="utf-8") as handle:
            handle.write(future_raw)
        future = inspect_state(future_path)
        assert future["status"] == "future-version" and future["canRecover"], "future schemas should be identified separately"
        assert read_text(future_path) == future_raw, "future schema input must not be rewritten during load"
        assert_throws(
            lambda: load_state(future_path),
            r"schema version 99",
            "load_state must not silently return defaults for a future schema",
        )
        assert_throws(
            lambda: save_state(default_state(), future_path),
            r"preserved",
            "normal save must reject a future schema file",
        )
        assert read_text(future_path) == future_raw, "failed save must keep future-version input intact"

        directory_as_file = os.path.join(test_dir, "not-a-file")
        os.makedirs(directory_as_file, mode=0o700, exist_ok=True)
        unreadable = inspect_state(directory_as_file)
        assert unreadable["status"] == "unreadable" and not unreadable["canRecover"], (
            "read errors must not be confused with a missing file"
        )

        valid_path = os.path.join(test_dir, "valid.json")
        original = default_state()
        save_state(original, valid_path)
        original_text = read_text(valid_path)
        updated = {**original, "masterVolume": 0.25}
        save_state(updated, valid_path)
        backup_path = f"{valid_path}.bak"
        assert read_text(backup_path) == original_text, "the previous valid state must be retained as last-known-good"
        assert mode(backup_path) == 0o600 and mode(valid_path) == 0o600, "state and recovery files must remain private"

        committed_text = read_text(valid_path)
        committed_state = load_state(valid_path)

        def fail_rename(source, destination):
            if destination == valid_path:
                return False
            os.replace(source, destination)
            return True

        rejected_mutation = False
        try:
            def mutate(draft):
                draft["masterVolume"] = 0.9
                return draft

            mutate_and_persist(committed_state, mutate, valid_path, {"rename": fail_rename})
        except Exception:
            rejected_mutation = True
        assert rejected_mutation, "a deterministic atomic-rename failure must reject the mutation"
        assert committed_state["masterVolume"] == 0.25, "failed persistence must not publish the candidate in-memory state"
        assert read_text(valid_path) == committed_text, "failed atomic replacement must preserve the current state file"
        assert read_text(backup_path) == committed_text, "failed replacement must retain the last-known-good copy"

        recovery_path = os.path.join(test_dir, "recover-me.json")
        with open(recovery_path, "w", encoding="utf-8") as handle:
            handle.write(corrupt_raw)
        recovery_input = inspect_state(recovery_path)
        recovered = recover_state_file(default_state(), recovery_path, recovery_input)
        assert read_text(recovered["backupPath"]) == corrupt_raw, "explicit recovery must archive the exact invalid input"
        assert mode(recovered["backupPath"]) == 0o600, "the archived invalid input must be owner-only"
        assert inspect_state(recovery_path)["status"] == "ok", "explicit recovery should write a fresh supported state"

        invalid_encoding_path = os.path.join(test_dir, "invalid-encoding.json")
        invalid_encoding = bytes([0x7B, 0xFF, 0x00, 0x7D])
        with open(invalid_encoding_path, "wb") as handle:
            handle.write(invalid_encoding)
        invalid_encoding_inspection = inspect_state(invalid_encoding_path)
        assert invalid_encoding_inspection["status"] == "corrupt" and invalid_encoding_inspection["canRecover"], (
            "invalid UTF-8 is corrupt input, not a missing/unreadable file"
        )
        invalid_encoding_recovery = recover_state_file(
            default_state(), invalid_encoding_path, invalid_encoding_inspection
        )
        assert read_bytes(invalid_encoding_recovery["backupPath"]) == invalid_encoding, (
            "invalid UTF-8 bytes must be preserved exactly during explicit recovery"
        )

        changed_path = os.path.join(test_dir, "changed.json")
        with open(changed_path, "w", encoding="utf-8") as handle:
            handle.write(corrupt_raw)
        stale_recovery_input = inspect_state(changed_path)
        with open(changed_path, "w", encoding="utf-8") as handle:
            handle.write("new invalid data\n")
        assert_throws(
            lambda: recover_state_file(default_state(), changed_path, stale_recovery_input),
            r"changed since it was loaded",
            "recovery must not overwrite input that changed after inspection",
        )
        assert read_text(changed_path) == "new invalid data\n", "changed state data must remain untouched"
    finally:
        shutil.rmtree(test_dir, ignore_errors=True)

    print("State recovery and persistence tests passed.")


if __name__ == "__main__":
    main()
