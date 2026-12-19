import copy
import json
import math
import os
import re
import uuid

STATE_VERSION = 1
DEFAULT_PRESET_ID = "default"
DEFAULT_VOLUME = 0.5


class StatePersistenceError(Exception):
    pass


def _finite_number(value, fallback):
    if value is None:
        return float(fallback)
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else float(fallback)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            number = float(text)
            return number if math.isfinite(number) else float(fallback)
        except ValueError:
            return float(fallback)
    return float(fallback)


def clamp_volume(value, fallback=0.0):
    return max(0.0, min(1.0, _finite_number(value, fallback)))


def clean_name(value, fallback):
    if value is None:
        return fallback
    name = re.sub(r"\s+", " ", str(value).strip())
    return name[:80] if name else fallback


def _normalize_map(value, transform):
    if not isinstance(value, dict):
        return {}
    return {str(key): transform(item) for key, item in value.items()}


def _normalize_preset(raw, index):
    raw_dict = raw if isinstance(raw, dict) else {}
    raw_id = clean_name(raw_dict.get("id"), DEFAULT_PRESET_ID if index == 0 else f"preset-{index}")
    preset_id = re.sub(r"[^A-Za-z0-9._-]", "-", raw_id)
    return {
        "id": preset_id,
        "name": clean_name(raw_dict.get("name"), "Default" if index == 0 else f"Preset {index + 1}"),
        "hideInactive": bool(raw_dict.get("hideInactive", False)),
        "volumes": _normalize_map(raw_dict.get("volumes"), lambda item: clamp_volume(item)),
        "mutes": _normalize_map(raw_dict.get("mutes"), bool),
    }


def default_state():
    return {
        "schemaVersion": STATE_VERSION,
        "playing": False,
        "masterVolume": 1,
        "startPaused": False,
        "inhibitSuspension": False,
        "activePresetId": DEFAULT_PRESET_ID,
        "presets": [_normalize_preset({}, 0)],
        "customSounds": [],
    }


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def normalize_state(raw):
    if not isinstance(raw, dict):
        raise ValueError("Saved state must be a JSON object")
    schema_version = raw.get("schemaVersion")
    if not _is_number(schema_version) or schema_version != STATE_VERSION:
        if _is_number(schema_version) and schema_version > STATE_VERSION:
            raise ValueError(
                f"Saved state uses a newer state schema ({schema_version}); this build supports {STATE_VERSION}"
            )
        raise ValueError(f"Saved state has an unsupported schema version; this build supports {STATE_VERSION}")

    state = default_state()
    state["playing"] = bool(raw.get("playing", False))
    state["masterVolume"] = clamp_volume(raw.get("masterVolume", 1), 1)
    state["startPaused"] = bool(raw.get("startPaused", False))
    state["inhibitSuspension"] = bool(raw.get("inhibitSuspension", False))

    source_presets = raw.get("presets") if isinstance(raw.get("presets"), list) else []
    seen_preset_ids = set()
    presets = []
    for index, preset in enumerate(source_presets):
        normalized = _normalize_preset(preset, index)
        if normalized["id"] in seen_preset_ids:
            continue
        seen_preset_ids.add(normalized["id"])
        presets.append(normalized)
    if not presets:
        presets = [_normalize_preset({}, 0)]
    if not any(preset["id"] == DEFAULT_PRESET_ID for preset in presets):
        presets.insert(0, _normalize_preset({}, 0))
    state["presets"] = presets

    active_id = raw.get("activePresetId")
    state["activePresetId"] = (
        active_id if any(preset["id"] == active_id for preset in presets) else DEFAULT_PRESET_ID
    )

    source_custom = raw.get("customSounds") if isinstance(raw.get("customSounds"), list) else []
    seen_sound_ids = set()
    custom_sounds = []
    for index, sound in enumerate(source_custom):
        sound_dict = sound if isinstance(sound, dict) else {}
        sound_id = re.sub(
            r"[^A-Za-z0-9._-]",
            "-",
            clean_name(sound_dict.get("id"), f"custom-{index}"),
        )
        sound_path = str(sound_dict.get("path") or "").strip()
        if not sound_path or sound_id in seen_sound_ids:
            continue
        seen_sound_ids.add(sound_id)
        custom_sounds.append(
            {
                "id": sound_id,
                "name": clean_name(sound_dict.get("name"), f"Custom Sound {index + 1}"),
                "path": sound_path,
            }
        )
    state["customSounds"] = custom_sounds
    state["schemaVersion"] = STATE_VERSION
    return state


def apply_launch_playback(state, power_saver_enabled=False):
    if (state.get("startPaused") or power_saver_enabled) and state.get("playing"):
        state["playing"] = False
        return True
    return False


def state_path():
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "relaxy", "state.json")


def _state_read_error(path, status, message, raw_text=None, raw_bytes=None):
    return {
        "state": default_state(),
        "status": status,
        "message": message,
        "path": path,
        "rawText": raw_text,
        "rawBytes": raw_bytes,
        "canRecover": status in ("corrupt", "future-version") and (raw_text is not None or raw_bytes is not None),
    }


def inspect_state(path=None):
    target_path = path if path is not None else state_path()
    try:
        with open(target_path, "rb") as handle:
            raw_bytes = handle.read()
    except FileNotFoundError:
        return {
            "state": default_state(),
            "status": "missing",
            "message": "",
            "path": target_path,
            "rawText": None,
            "rawBytes": None,
            "canRecover": False,
        }
    except OSError as error:
        return _state_read_error(
            target_path,
            "unreadable",
            f"Could not read saved state at {target_path}: {error}",
        )

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        return _state_read_error(
            target_path,
            "corrupt",
            f"Saved state at {target_path} is not valid UTF-8: {error}",
            None,
            raw_bytes,
        )

    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as error:
        return _state_read_error(
            target_path,
            "corrupt",
            f"Saved state at {target_path} is not valid JSON: {error}",
            raw_text,
            raw_bytes,
        )

    if not isinstance(raw, dict):
        return _state_read_error(
            target_path,
            "corrupt",
            f"Saved state at {target_path} must be a JSON object.",
            raw_text,
            raw_bytes,
        )

    schema_version = raw.get("schemaVersion")
    if _is_number(schema_version) and schema_version > STATE_VERSION:
        return _state_read_error(
            target_path,
            "future-version",
            f"Saved state at {target_path} uses schema version {schema_version}; this build supports {STATE_VERSION}. The file was left untouched.",
            raw_text,
            raw_bytes,
        )

    try:
        return {
            "state": normalize_state(raw),
            "status": "ok",
            "message": "",
            "path": target_path,
            "rawText": raw_text,
            "rawBytes": raw_bytes,
            "canRecover": False,
        }
    except Exception as error:
        return _state_read_error(
            target_path,
            "corrupt",
            f"Saved state at {target_path} cannot be used: {error}",
            raw_text,
            raw_bytes,
        )


def load_state(path=None):
    result = inspect_state(path)
    if result["status"] in ("missing", "ok"):
        return result["state"]
    raise ValueError(result["message"])


def _persistence_error(message, cause=None):
    return StatePersistenceError(f"{message}: {cause}" if cause else message)


# State, backups, and status files are written owner-only: the process umask
# is not trusted to keep another local account from reading them.
def write_private_file(path, data, io=None):
    hooks = io or {}
    directory = os.path.dirname(path) or "."
    temporary_path = f"{path}.tmp-{uuid.uuid4()}"
    payload = data if isinstance(data, bytes) else str(data).encode("utf-8")
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if "write_contents" in hooks:
            wrote = hooks["write_contents"](temporary_path, payload)
            if wrote is False:
                raise OSError("temporary write returned false")
        else:
            fd = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise

        if "set_private_mode" in hooks:
            mode_set = hooks["set_private_mode"](temporary_path)
            if mode_set is False:
                raise OSError("could not set owner-only permissions")
        else:
            os.chmod(temporary_path, 0o600)

        if "query_mode" in hooks:
            mode = hooks["query_mode"](temporary_path)
        else:
            mode = os.lstat(temporary_path).st_mode
        if (mode & 0o077) != 0:
            raise OSError(f"could not secure temporary file: {temporary_path}")

        if "rename" in hooks:
            moved = hooks["rename"](temporary_path, path)
            if moved is False:
                raise OSError(f"atomic rename failed for {path}")
        else:
            os.replace(temporary_path, path)
    except Exception as error:
        try:
            if "remove" in hooks:
                hooks["remove"](temporary_path)
            elif os.path.lexists(temporary_path):
                os.unlink(temporary_path)
        except Exception:
            # Keep the original failure; a leftover private temporary file is safer than masking it.
            pass
        raise _persistence_error(f"Could not safely write {path}", error) from error


def save_state(state, path=None, io=None):
    target_path = path if path is not None else state_path()
    normalized = normalize_state(state)
    existing = inspect_state(target_path)
    if existing["status"] == "unreadable":
        raise _persistence_error(f"{existing['message']} The existing file was not replaced.")
    if existing["status"] in ("corrupt", "future-version"):
        raise _persistence_error(
            f"{existing['message']} The file is preserved; use the explicit recover-state action to replace it."
        )
    if existing["status"] == "ok":
        write_private_file(f"{target_path}.bak", existing["rawText"], io)
    write_private_file(target_path, f"{json.dumps(normalized, indent=2)}\n", io)
    return normalized


def mutate_and_persist(current_state, mutator, path=None, io=None):
    candidate = copy.deepcopy(current_state)
    result = mutator(candidate)
    return save_state(result if result is not None else candidate, path, io)


def recover_state_file(state, path, expected_inspection, io=None):
    current = inspect_state(path)
    if (
        not current["canRecover"]
        or not expected_inspection
        or not isinstance(current["rawBytes"], bytes)
        or not isinstance(expected_inspection.get("rawBytes"), bytes)
        or current["rawBytes"] != expected_inspection["rawBytes"]
    ):
        raise _persistence_error(
            f"Saved state at {path} changed since it was loaded or cannot be recovered; it was left untouched."
        )
    normalized = normalize_state(state)
    backup_path = f"{path}.recovery-{uuid.uuid4()}.json"
    write_private_file(backup_path, current["rawBytes"], io)
    write_private_file(path, f"{json.dumps(normalized, indent=2)}\n", io)
    return {"state": normalized, "backupPath": backup_path}


def active_preset(state):
    for preset in state["presets"]:
        if preset["id"] == state["activePresetId"]:
            return preset
    return state["presets"][0]


def set_active_preset(state, preset_id):
    if any(preset["id"] == preset_id for preset in state["presets"]):
        state["activePresetId"] = preset_id
    return state


def set_sound_volume(state, sound_id, volume):
    preset = active_preset(state)
    clamped = clamp_volume(volume)
    preset["volumes"][sound_id] = clamped
    preset["mutes"][sound_id] = clamped <= 0
    if not preset["mutes"][sound_id]:
        state["playing"] = True
    return state


def set_sound_playing(state, sound_id, playing):
    preset = active_preset(state)
    is_playing = bool(playing)
    preset["mutes"][sound_id] = not is_playing
    if is_playing and clamp_volume(preset["volumes"].get(sound_id, 0)) <= 0:
        preset["volumes"][sound_id] = DEFAULT_VOLUME
    if is_playing:
        state["playing"] = True
    return state


def reset_volumes(state):
    preset = active_preset(state)
    preset["volumes"] = {}
    preset["mutes"] = {}
    return state


def add_preset(state, name):
    normalized_name = clean_name(name, "")
    if not normalized_name:
        raise ValueError("Preset name cannot be empty")
    preset_id = f"preset-{uuid.uuid4()}"
    current = active_preset(state)
    state["presets"].append(
        {
            "id": preset_id,
            "name": normalized_name,
            "hideInactive": current["hideInactive"],
            "volumes": dict(current["volumes"]),
            "mutes": dict(current["mutes"]),
        }
    )
    state["activePresetId"] = preset_id
    return state


def rename_preset(state, preset_id, name):
    normalized_name = clean_name(name, "")
    if not normalized_name:
        raise ValueError("Preset name cannot be empty")
    for preset in state["presets"]:
        if preset["id"] == preset_id:
            preset["name"] = normalized_name
            return state
    raise ValueError("Preset not found")


def remove_preset(state, preset_id):
    if preset_id == DEFAULT_PRESET_ID:
        raise ValueError("The default preset cannot be removed")
    if len(state["presets"]) <= 1:
        raise ValueError("At least one preset is required")
    for index, preset in enumerate(state["presets"]):
        if preset["id"] == preset_id:
            state["presets"].pop(index)
            if state["activePresetId"] == preset_id:
                state["activePresetId"] = state["presets"][max(0, index - 1)]["id"]
            return state
    raise ValueError("Preset not found")


def step_preset(state, direction):
    index = next(
        (i for i, item in enumerate(state["presets"]) if item["id"] == state["activePresetId"]),
        0,
    )
    next_index = max(0, min(len(state["presets"]) - 1, index + (-1 if direction < 0 else 1)))
    state["activePresetId"] = state["presets"][next_index]["id"]
    return state


def add_custom_sound(state, path, name):
    source_path = str(path if path is not None else "").strip()
    if not source_path:
        raise ValueError("Sound path cannot be empty")
    if any(sound["path"] == source_path for sound in state["customSounds"]):
        raise ValueError("Sound already added")
    sound_id = f"custom-{uuid.uuid4()}"
    state["customSounds"].append(
        {
            "id": sound_id,
            "path": source_path,
            "name": clean_name(name, os.path.basename(source_path)),
        }
    )
    return state


def rename_custom_sound(state, sound_id, name):
    normalized_name = clean_name(name, "")
    if not normalized_name:
        raise ValueError("Sound name cannot be empty")
    for sound in state["customSounds"]:
        if sound["id"] == sound_id:
            sound["name"] = normalized_name
            return state
    raise ValueError("Custom sound not found")


def remove_custom_sound(state, sound_id):
    for index, sound in enumerate(state["customSounds"]):
        if sound["id"] == sound_id:
            state["customSounds"].pop(index)
            for preset in state["presets"]:
                preset["volumes"].pop(sound_id, None)
                preset["mutes"].pop(sound_id, None)
            return state
    raise ValueError("Custom sound not found")
