#!/usr/bin/env python3

import copy
import getpass
import json
import math
import os
import signal
import stat
import sys
import tempfile
import time

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("GLibUnix", "2.0")
from gi.repository import Gio, GLib, GLibUnix

if __package__:
    from .catalog import all_sound_specs
    from .mixer import AmbientMixer
    from .model import (
        StatePersistenceError,
        active_preset,
        add_custom_sound,
        add_preset,
        apply_launch_playback,
        default_state,
        inspect_state,
        mutate_and_persist,
        recover_state_file,
        remove_custom_sound,
        remove_preset,
        rename_custom_sound,
        rename_preset,
        reset_volumes,
        save_state,
        set_active_preset,
        set_sound_playing,
        set_sound_volume,
        state_path,
        step_preset,
        write_private_file,
    )
else:
    from catalog import all_sound_specs
    from mixer import AmbientMixer
    from model import (
        StatePersistenceError,
        active_preset,
        add_custom_sound,
        add_preset,
        apply_launch_playback,
        default_state,
        inspect_state,
        mutate_and_persist,
        recover_state_file,
        remove_custom_sound,
        remove_preset,
        rename_custom_sound,
        rename_preset,
        reset_volumes,
        save_state,
        set_active_preset,
        set_sound_playing,
        set_sound_volume,
        state_path,
        step_preset,
        write_private_file,
    )

BUS_NAME = "org.mpris.MediaPlayer2.Relaxy"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_ROOT_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
</node>"""
MPRIS_PLAYER_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="PlayPause"/>
    <method name="Play"/>
    <method name="Pause"/>
    <method name="Stop"/>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Position" type="x" access="read"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>"""

MAX_REQUEST_BYTES = 64 * 1024
READ_CHUNK_BYTES = 8192
MAX_ID_LENGTH = 128
MAX_NAME_LENGTH = 512
MAX_PATH_LENGTH = 4096
MAX_SOCKET_PATH_BYTES = 107
COMMAND_TIMEOUT_SECONDS = 8
STALE_BACKEND_WAIT_SECONDS = 2.0


def _json_line(value):
    return f"{json.dumps(value, separators=(',', ':'))}\n"


def _printerr(message):
    sys.stderr.write(f"{message}\n")
    sys.stderr.flush()


def _power_saver_enabled(monitor):
    if monitor is None:
        return False
    if hasattr(monitor, "get_power_saver_enabled"):
        return bool(monitor.get_power_saver_enabled())
    return bool(getattr(monitor, "power_saver_enabled", False))


# The socket directory is the trust boundary for local IPC: only the owning
# user may traverse it, so another local account can neither connect to the
# backend nor squat the socket path.
def ensure_private_directory(path):
    if os.path.lexists(path):
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"Not a private directory: {path}")
    else:
        os.makedirs(path, mode=0o700, exist_ok=True)
        info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"Not a private directory: {path}")
    if info.st_uid != os.geteuid():
        raise RuntimeError(f"Not owned by the current user: {path}")
    os.chmod(path, 0o700)
    mode = os.lstat(path).st_mode & 0o777
    if (mode & 0o077) != 0:
        raise RuntimeError(f"Could not secure directory: {path}")


def _current_user_name():
    return os.environ.get("USER") or getpass.getuser()


def default_socket_directory():
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return runtime
    # The shell UI mirrors this fallback with $TMPDIR (or /tmp) and $USER, so
    # both sides derive the same path when the session has no runtime dir.
    return os.path.join(tempfile.gettempdir(), f"relaxy-{_current_user_name()}")


def default_socket_path():
    return os.path.join(default_socket_directory(), f"relaxy-{_current_user_name()}.sock")


def _process_command_line(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return handle.read().replace(b"\x00", b" ").decode("utf-8", errors="replace")
    except OSError:
        return ""


def _is_relaxy_process_pid(pid):
    if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
        return False
    cmdline = _process_command_line(pid)
    return "relaxy.py" in cmdline or "relaxy.js" in cmdline


def _send_signal(pid, sig):
    try:
        os.kill(pid, sig)
    except OSError:
        # The process may already be gone.
        pass


def _list_process_ids():
    pids = []
    try:
        for name in os.listdir("/proc"):
            if name.isdigit():
                pid = int(name)
                if pid > 1:
                    pids.append(pid)
    except OSError:
        # /proc may be unavailable in restricted environments.
        pass
    return pids


def _stale_relaxy_pids(status_path, socket_path):
    pids = set()
    try:
        with open(status_path, "r", encoding="utf-8") as handle:
            pid = json.load(handle).get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool):
            if _is_relaxy_process_pid(pid) and "--command" not in _process_command_line(pid):
                pids.add(pid)
    except (OSError, ValueError, AttributeError):
        # A missing or corrupt status file just means there is no recorded pid.
        pass
    if socket_path:
        for pid in _list_process_ids():
            if not _is_relaxy_process_pid(pid):
                continue
            cmdline = _process_command_line(pid)
            if socket_path in cmdline and "--command" not in cmdline:
                pids.add(pid)
    return sorted(pids)


# Plugin reloads and uninstalls can leave a previous backend alive. If it
# is stuck inside a GStreamer state change, SIGTERM never reaches the main
# loop, so a new instance replaces it with TERM then KILL before binding.
def replace_stale_backend(status_path, socket_path):
    pids = _stale_relaxy_pids(status_path, socket_path)
    for pid in pids:
        _send_signal(pid, signal.SIGTERM)
    deadline = time.monotonic() + STALE_BACKEND_WAIT_SECONDS
    while time.monotonic() < deadline and any(_is_relaxy_process_pid(pid) for pid in pids):
        time.sleep(0.05)
    for pid in pids:
        if _is_relaxy_process_pid(pid):
            _send_signal(pid, signal.SIGKILL)


ACTION_SCHEMAS = {
    "get-state": {},
    "play": {},
    "pause": {},
    "toggle-playing": {},
    "stop": {},
    "set-master-volume": {"volume": "number"},
    "set-sound-volume": {"soundId": "id", "volume": "number"},
    "toggle-sound": {"soundId": "id", "playing": "boolean"},
    "set-preset": {"presetId": "id"},
    "next-preset": {},
    "previous-preset": {},
    "reset-volumes": {},
    "add-preset": {"name": "name"},
    "rename-preset": {"presetId": "id", "name": "name"},
    "remove-preset": {"presetId": "id"},
    "add-custom-sound": {"path": "path", "name": "name"},
    "rename-custom-sound": {"soundId": "id", "name": "name"},
    "remove-custom-sound": {"soundId": "id"},
    "set-start-paused": {"value": "boolean"},
    "set-inhibit-suspension": {"value": "boolean"},
    "set-hide-inactive": {"value": "boolean"},
    "recover-state": {},
    "dismiss-error": {},
}


def _check_field_string(name, value, maximum):
    if not isinstance(value, str) or len(value) == 0 or len(value) > maximum:
        raise ValueError(f"Invalid {name}")


def _validate_field(name, kind, value):
    if kind == "number":
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            raise ValueError(f"Invalid {name}")
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"Invalid {name}")
    elif kind == "id":
        _check_field_string(name, value, MAX_ID_LENGTH)
    elif kind == "name":
        _check_field_string(name, value, MAX_NAME_LENGTH)
    elif kind == "path":
        _check_field_string(name, value, MAX_PATH_LENGTH)


# Every request is validated before it can change state: unknown actions,
# unexpected fields, wrong types, and oversized strings are rejected here so
# a peer that reaches the socket cannot smuggle anything past the schema.
def validate_request(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid request")
    req_id = value.get("id")
    if req_id is None or req_id == "":
        req_id = None
    elif not isinstance(req_id, str) or len(req_id) > MAX_ID_LENGTH:
        raise ValueError("Invalid request id")

    action = value.get("action")
    if not isinstance(action, str) or action not in ACTION_SCHEMAS:
        raise ValueError(f"Unknown action: {action}")

    payload = value.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError("Invalid payload")

    schema = ACTION_SCHEMAS[action]
    if set(payload.keys()) != set(schema.keys()):
        raise ValueError("Invalid payload fields")
    for key, kind in schema.items():
        _validate_field(key, kind, payload[key])
    return {"id": req_id, "action": action, "payload": payload}


class MprisAdapter:
    def __init__(self, backend):
        self.backend = backend
        self.bus = None
        self.registration_ids = []
        self._root_info = Gio.DBusNodeInfo.new_for_xml(MPRIS_ROOT_XML).interfaces[0]
        self._player_info = Gio.DBusNodeInfo.new_for_xml(MPRIS_PLAYER_XML).interfaces[0]
        self.owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._on_bus_acquired,
            None,
            None,
        )

    def _on_bus_acquired(self, connection, _name):
        self.bus = connection
        self.registration_ids.append(
            connection.register_object(
                OBJECT_PATH,
                self._root_info,
                self._handle_method_call,
                self._handle_get_property,
                self._handle_set_property,
            )
        )
        self.registration_ids.append(
            connection.register_object(
                OBJECT_PATH,
                self._player_info,
                self._handle_method_call,
                self._handle_get_property,
                self._handle_set_property,
            )
        )

    def _handle_method_call(
        self,
        _connection,
        _sender,
        _object_path,
        interface_name,
        method_name,
        _parameters,
        invocation,
    ):
        try:
            if interface_name == "org.mpris.MediaPlayer2":
                if method_name == "Raise":
                    try:
                        Gio.Subprocess.new(
                            ["omarchy-shell", "shell", "summon", "jdelgadillo.relaxy"],
                            Gio.SubprocessFlags.NONE,
                        )
                    except Exception:
                        # The bar remains usable when the shell summon command is unavailable.
                        pass
                elif method_name == "Quit":
                    self.backend.set_playing(False)
            elif interface_name == "org.mpris.MediaPlayer2.Player":
                if method_name == "Next":
                    self.backend.mutate(lambda state: step_preset(state, 1))
                elif method_name == "Previous":
                    self.backend.mutate(lambda state: step_preset(state, -1))
                elif method_name == "PlayPause":
                    self.backend.set_playing(not self.backend.state["playing"])
                elif method_name == "Play":
                    self.backend.set_playing(True)
                elif method_name == "Pause":
                    self.backend.set_playing(False)
                elif method_name == "Stop":
                    self.backend.set_playing(False)
            invocation.return_value(None)
        except Exception as error:
            invocation.return_dbus_error("org.mpris.MediaPlayer2.Relaxy.Error", str(error))

    def _handle_get_property(self, _connection, _sender, _object_path, interface_name, property_name):
        return self.property_value(interface_name, property_name)

    def _handle_set_property(self, _connection, _sender, _object_path, interface_name, property_name, value):
        if interface_name == "org.mpris.MediaPlayer2.Player":
            if property_name == "Volume":
                self.backend.set_master_volume(float(value.unpack()))
                return True
            if property_name == "Rate":
                # Ambient sounds do not support variable playback rate.
                return True
        return False

    def property_value(self, interface_name, property_name):
        state = self.backend.state
        preset = active_preset(state)
        if interface_name == "org.mpris.MediaPlayer2":
            values = {
                "CanQuit": GLib.Variant("b", True),
                "CanRaise": GLib.Variant("b", True),
                "HasTrackList": GLib.Variant("b", False),
                "Identity": GLib.Variant("s", "Relaxy"),
                "DesktopEntry": GLib.Variant("s", "jdelgadillo.relaxy"),
                "SupportedUriSchemes": GLib.Variant("as", []),
                "SupportedMimeTypes": GLib.Variant("as", []),
            }
            if property_name in values:
                return values[property_name]
        if interface_name == "org.mpris.MediaPlayer2.Player":
            presets = state["presets"]
            active_index = next(
                (i for i, item in enumerate(presets) if item["id"] == state["activePresetId"]),
                0,
            )
            values = {
                "PlaybackStatus": GLib.Variant("s", "Playing" if state["playing"] else "Paused"),
                "Metadata": GLib.Variant(
                    "a{sv}",
                    {
                        "mpris:trackid": GLib.Variant("o", "/org/mpris/MediaPlayer2/Track/1"),
                        "xesam:title": GLib.Variant("s", preset["name"]),
                        "xesam:album": GLib.Variant("s", "Ambient Sounds"),
                        "xesam:artist": GLib.Variant("as", ["Relaxy"]),
                    },
                ),
                "Position": GLib.Variant("x", 0),
                "Rate": GLib.Variant("d", 1.0),
                "MinimumRate": GLib.Variant("d", 1.0),
                "MaximumRate": GLib.Variant("d", 1.0),
                "Volume": GLib.Variant("d", float(state["masterVolume"])),
                "CanSeek": GLib.Variant("b", False),
                "CanGoNext": GLib.Variant("b", active_index < len(presets) - 1),
                "CanGoPrevious": GLib.Variant("b", active_index > 0),
                "CanPlay": GLib.Variant("b", True),
                "CanPause": GLib.Variant("b", True),
                "CanControl": GLib.Variant("b", True),
            }
            if property_name in values:
                return values[property_name]
        raise ValueError(f"Unknown MPRIS property: {interface_name}.{property_name}")

    def emit_changes(self):
        if self.bus is None:
            return
        changed = {
            prop: self.property_value("org.mpris.MediaPlayer2.Player", prop)
            for prop in ("PlaybackStatus", "Metadata", "Volume", "CanGoNext", "CanGoPrevious")
        }
        try:
            self.bus.emit_signal(
                None,
                OBJECT_PATH,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                GLib.Variant("(sa{sv}as)", ("org.mpris.MediaPlayer2.Player", changed, [])),
            )
        except Exception:
            pass

    def dispose(self):
        if self.bus is not None:
            for reg_id in self.registration_ids:
                self.bus.unregister_object(reg_id)
            self.registration_ids = []
            self.bus = None
        if self.owner_id:
            Gio.bus_unown_name(self.owner_id)
            self.owner_id = 0


class Backend:
    def __init__(self, *, asset_directory, socket_path, settings_path, status_path):
        self.asset_directory = asset_directory
        self.socket_path = socket_path
        self.settings_path = settings_path
        self.status_path = status_path
        ensure_private_directory(os.path.dirname(self.settings_path) or ".")
        self.state_inspection = inspect_state(settings_path)
        self.state = self.state_inspection["state"]
        self.state_recovery_source = self.state_inspection if self.state_inspection["canRecover"] else None
        if self.state_inspection["status"] in ("missing", "ok"):
            self.state_recovery = None
        else:
            self.state_recovery = {
                "status": self.state_inspection["status"],
                "message": self.state_inspection["message"],
                "path": self.settings_path,
                "canRecover": self.state_inspection["canRecover"],
            }
        self.state_save_error = None
        self.clients = set()
        self.loop = GLib.MainLoop()
        self.inhibitor = None
        self.response_client = None
        self.last_error = None
        self.sync_source = 0
        self.pid = os.getpid()
        self.power_monitor = Gio.PowerProfileMonitor.dup_default()
        launch_state = copy.deepcopy(self.state)
        if apply_launch_playback(launch_state, _power_saver_enabled(self.power_monitor)):
            try:
                self.state = save_state(launch_state, self.settings_path)
            except Exception as error:
                # Keep safe launch-time pausing in memory, but never replace the saved
                # file or discard its last-known-good copy when persistence fails.
                self.state = launch_state
                self.note_state_save_error(error)
        self.mixer = AmbientMixer(self.handle_mixer_event)
        self.mpris = MprisAdapter(self)
        self.server = Gio.SocketService()
        self.power_monitor.connect("notify::power-saver-enabled", self._on_power_saver_changed)

    def _on_power_saver_changed(self, _monitor, _pspec):
        if _power_saver_enabled(self.power_monitor) and self.state["playing"]:
            self.set_playing(False)
            self.broadcast({"type": "power-saver-paused"})

    def start(self):
        ensure_private_directory(os.path.dirname(self.socket_path) or ".")
        replace_stale_backend(self.status_path, self.socket_path)
        self.bind_socket()
        self.server.connect("incoming", self._on_incoming)
        self.server.start()
        self.write_status()
        self.broadcast({"type": "ready", "state": self.state})
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_unix_signal)
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_unix_signal)
        # Apply the mixer after the main loop is running. pipewiresink state
        # changes can wait for GLib dispatch, so doing this before loop.run()
        # (or inside a request handler) can freeze the Unix socket.
        self.schedule_sync()
        self.loop.run()

    def _on_unix_signal(self):
        self.stop()
        return GLib.SOURCE_REMOVE

    def _on_incoming(self, _service, connection, _source_object):
        self.accept(connection)
        return True

    def bind_socket(self):
        if len(self.socket_path.encode("utf-8")) > MAX_SOCKET_PATH_BYTES:
            raise RuntimeError(f"Socket path is too long: {self.socket_path}")
        if os.path.lexists(self.socket_path):
            existing = os.lstat(self.socket_path)
            # Never unlink a foreign file: in a shared directory that would be a
            # squatting vector, and in a private directory it signals corruption.
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
                raise RuntimeError(f"Refusing to replace unexpected file: {self.socket_path}")
            os.unlink(self.socket_path)
        address = Gio.UnixSocketAddress.new(self.socket_path)
        self.server.add_address(address, Gio.SocketType.STREAM, Gio.SocketProtocol.DEFAULT, None)
        os.chmod(self.socket_path, 0o600)
        created = os.lstat(self.socket_path)
        if not stat.S_ISSOCK(created.st_mode):
            raise RuntimeError(f"Socket was not created: {self.socket_path}")
        if created.st_uid != os.geteuid():
            raise RuntimeError(f"Socket is not owned by the current user: {self.socket_path}")
        if (created.st_mode & 0o777) != 0o600:
            raise RuntimeError(f"Could not secure socket: {self.socket_path}")

    def accept(self, connection):
        client = _Client(connection)
        self.clients.add(client)
        self.read_more(client)

    # Requests are read with an explicit byte ceiling so a peer cannot exhaust
    # backend memory with an unbounded line. Oversized or undecodable input
    # closes the connection without a state-changing response.
    def read_more(self, client):
        def _on_read(stream, result):
            if client not in self.clients:
                return
            try:
                gbytes = stream.read_bytes_finish(result)
                chunk = gbytes.get_data() or b""
            except Exception:
                self.close_client(client)
                return
            if len(chunk) == 0:
                self.close_client(client)
                return
            client.pending.extend(chunk)
            if len(client.pending) > MAX_REQUEST_BYTES + READ_CHUNK_BYTES:
                _printerr("relaxy: closing oversized request")
                self.close_client(client)
                return
            while True:
                newline = client.pending.find(b"\n")
                if newline < 0:
                    break
                line_bytes = bytes(client.pending[:newline])
                del client.pending[: newline + 1]
                if len(line_bytes) > MAX_REQUEST_BYTES:
                    _printerr("relaxy: closing oversized request")
                    self.close_client(client)
                    return
                self.handle_line(client, line_bytes)
                if client not in self.clients:
                    return
            self.read_more(client)

        client.input.read_bytes_async(READ_CHUNK_BYTES, GLib.PRIORITY_DEFAULT, None, _on_read)

    def handle_line(self, client, line_bytes):
        try:
            if line_bytes.endswith(b"\r"):
                line_bytes = line_bytes[:-1]
            text = line_bytes.decode("utf-8")
        except UnicodeDecodeError:
            self.respond(client, {"type": "error", "ok": False, "error": "Invalid request encoding"})
            self.close_client(client)
            return
        try:
            request = validate_request(json.loads(text))
        except Exception as error:
            self.respond(client, {"type": "error", "ok": False, "error": str(error)})
            self.close_client(client)
            return
        self.handle_request(client, request)

    def close_client(self, client):
        self.clients.discard(client)
        try:
            client.connection.close(None)
        except Exception:
            # Already closed.
            pass

    def respond(self, client, response):
        try:
            client.output.write_all(_json_line(response).encode("utf-8"), None)
            client.output.flush(None)
        except Exception:
            self.close_client(client)

    def broadcast(self, message):
        for client in list(self.clients):
            if client is self.response_client:
                continue
            self.respond(client, {**message, "state": message.get("state") or self.state})

    def handle_mixer_event(self, event):
        if event.get("type") == "error":
            self.last_error = {
                "soundId": event.get("soundId"),
                "message": event.get("message", ""),
                "debug": event.get("debug", ""),
                "at": int(time.time() * 1000),
            }
            self.write_status()
            prefix = f"sound {event['soundId']}" if event.get("soundId") else "pipeline"
            debug = f" ({event['debug']})" if event.get("debug") else ""
            _printerr(f"relaxy: {prefix} error: {event.get('message', '')}{debug}")
        self.broadcast({"type": "event", "event": event})

    def write_status(self):
        document = {
            "schemaVersion": 1,
            "pid": self.pid,
            "lastError": self.last_error,
            "stateRecovery": self.state_recovery,
            "stateSaveError": self.state_save_error,
        }
        try:
            write_private_file(self.status_path, f"{json.dumps(document, indent=2)}\n")
        except Exception as error:
            _printerr(f"relaxy: could not write the status file: {error}")

    def note_state_save_error(self, error):
        if not isinstance(error, StatePersistenceError):
            return
        self.state_save_error = {"message": str(error), "at": int(time.time() * 1000)}
        _printerr(f"relaxy: state was not changed because persistence failed: {error}")

    def clear_sound_error(self, sound_id):
        if not self.last_error or self.last_error.get("soundId") != sound_id:
            return
        self.dismiss_error()

    def dismiss_error(self):
        if not self.last_error:
            return
        self.last_error = None
        self.write_status()

    def handle_request(self, client, request):
        self.response_client = client
        try:
            result = self.handle_action(request["action"], request.get("payload") or {})
            self.respond(
                client,
                {"id": request.get("id"), "type": "response", "ok": True, "result": result, "state": self.state},
            )
        except Exception as error:
            self.respond(
                client,
                {"id": request.get("id"), "type": "response", "ok": False, "error": str(error), "state": self.state},
            )
        self.response_client = None

    def handle_action(self, action, payload):
        if action == "get-state":
            return self.state
        if action == "play":
            self.set_playing(True)
        elif action == "pause":
            self.set_playing(False)
        elif action == "toggle-playing":
            self.set_playing(not self.state["playing"])
        elif action == "stop":
            self.set_playing(False)
        elif action == "set-master-volume":
            self.set_master_volume(payload["volume"])
        elif action == "set-sound-volume":
            self.clear_sound_error(payload["soundId"])
            self.mixer.clear_failure(payload["soundId"])
            self.mutate(lambda state: set_sound_volume(state, payload["soundId"], payload["volume"]))
        elif action == "toggle-sound":
            self.clear_sound_error(payload["soundId"])
            self.mixer.clear_failure(payload["soundId"])
            self.mutate(lambda state: set_sound_playing(state, payload["soundId"], payload["playing"]))
        elif action == "set-preset":
            self.mutate(lambda state: set_active_preset(state, payload["presetId"]))
        elif action == "next-preset":
            self.mutate(lambda state: step_preset(state, 1))
        elif action == "previous-preset":
            self.mutate(lambda state: step_preset(state, -1))
        elif action == "reset-volumes":
            self.mutate(reset_volumes)
        elif action == "add-preset":
            self.mutate(lambda state: add_preset(state, payload["name"]))
        elif action == "rename-preset":
            self.mutate(lambda state: rename_preset(state, payload["presetId"], payload["name"]))
        elif action == "remove-preset":
            self.mutate(lambda state: remove_preset(state, payload["presetId"]))
        elif action == "add-custom-sound":
            self.mutate(lambda state: add_custom_sound(state, payload["path"], payload["name"]))
        elif action == "rename-custom-sound":
            self.mutate(lambda state: rename_custom_sound(state, payload["soundId"], payload["name"]))
        elif action == "remove-custom-sound":
            self.mutate(lambda state: remove_custom_sound(state, payload["soundId"]))
        elif action == "set-start-paused":
            self.mutate(lambda state: _set_key(state, "startPaused", bool(payload["value"])))
        elif action == "set-inhibit-suspension":
            self.mutate(lambda state: _set_key(state, "inhibitSuspension", bool(payload["value"])))
        elif action == "set-hide-inactive":
            self.mutate(lambda state: _set_hide_inactive(state, bool(payload["value"])))
        elif action == "recover-state":
            self.recover_state()
        elif action == "dismiss-error":
            self.dismiss_error()
        else:
            raise ValueError(f"Unknown action: {action}")
        return self.state

    def mutate(self, mutator):
        try:
            next_state = mutate_and_persist(self.state, mutator, self.settings_path)
        except Exception as error:
            self.note_state_save_error(error)
            self.write_status()
            raise
        self.state = next_state
        self.state_save_error = None
        self.publish_state()

    def set_playing(self, value):
        self.mutate(lambda state: _set_key(state, "playing", bool(value)))

    def set_master_volume(self, value):
        try:
            level = float(value)
        except (TypeError, ValueError):
            level = 0.0
        clamped = max(0.0, min(1.0, level))
        self.mutate(lambda state: _set_key(state, "masterVolume", clamped))

    def recover_state(self):
        if not self.state_recovery_source or not self.state_recovery_source.get("canRecover"):
            raise RuntimeError(
                "The saved state cannot be recovered automatically; fix its file permissions and restart Relaxy."
            )
        try:
            recovered = recover_state_file(default_state(), self.settings_path, self.state_recovery_source)
        except Exception as error:
            self.note_state_save_error(error)
            self.write_status()
            raise
        self.state = recovered["state"]
        self.state_recovery_source = None
        self.state_recovery = {
            "status": "recovered",
            "message": f"The previous state was preserved at {recovered['backupPath']}. Default settings are now in use.",
            "path": self.settings_path,
            "backupPath": recovered["backupPath"],
            "canRecover": False,
        }
        self.state_save_error = None
        self.publish_state()

    def publish_state(self):
        self.mpris.emit_changes()
        self.write_status()
        self.broadcast({"type": "state-changed"})
        self.schedule_sync()

    def schedule_sync(self):
        if self.sync_source:
            return

        def _run_sync():
            self.sync_source = 0
            self.sync()
            return GLib.SOURCE_REMOVE

        self.sync_source = GLib.idle_add(_run_sync, priority=GLib.PRIORITY_DEFAULT_IDLE)

    def sync(self):
        specs = all_sound_specs(self.asset_directory, self.state["customSounds"])
        if self.last_error and self.last_error.get("soundId"):
            if not any(spec["id"] == self.last_error["soundId"] for spec in specs):
                self.dismiss_error()
        self.mixer.sync(specs, self.state)
        if self.state["playing"] and self.state["inhibitSuspension"]:
            self.start_inhibitor()
        else:
            self.stop_inhibitor()

    def start_inhibitor(self):
        if self.inhibitor is not None:
            return
        try:
            self.inhibitor = Gio.Subprocess.new(
                [
                    "systemd-inhibit",
                    "--what=sleep",
                    "--who=Relaxy",
                    "--why=Ambient playback in progress",
                    "--mode=block",
                    "sleep",
                    "infinity",
                ],
                Gio.SubprocessFlags.NONE,
            )
        except Exception as error:
            self.handle_mixer_event(
                {"type": "error", "soundId": None, "message": f"Could not inhibit suspension: {error}", "debug": ""}
            )

    def stop_inhibitor(self):
        if self.inhibitor is None:
            return
        self.inhibitor.force_exit()
        self.inhibitor = None

    def stop(self):
        if self.sync_source:
            GLib.source_remove(self.sync_source)
            self.sync_source = 0
        self.stop_inhibitor()
        self.mixer.stop()
        self.mpris.dispose()
        for client in list(self.clients):
            self.close_client(client)
        self.server.stop()
        for path in (self.socket_path, self.status_path):
            try:
                os.unlink(path)
            except OSError:
                # The file may already be gone.
                pass
        if self.loop.is_running():
            self.loop.quit()


class _Client:
    def __init__(self, connection):
        self.connection = connection
        self.input = connection.get_input_stream()
        self.output = connection.get_output_stream()
        self.pending = bytearray()


def _set_key(state, key, value):
    state[key] = value
    return state


def _set_hide_inactive(state, value):
    active_preset(state)["hideInactive"] = value
    return state


def _parse_arguments(argv):
    result = {
        "mode": "serve",
        "socket_path": "",
        "settings_path": state_path(),
        "asset_directory": "",
        "command": None,
    }
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--command":
            index += 1
            result["mode"] = "command"
            result["command"] = json.loads(argv[index])
        elif argument == "--socket":
            index += 1
            result["socket_path"] = argv[index]
        elif argument == "--state":
            index += 1
            result["settings_path"] = argv[index]
        elif argument == "--assets":
            index += 1
            result["asset_directory"] = argv[index]
        index += 1

    if not result["socket_path"]:
        result["socket_path"] = default_socket_path()
    if not result["asset_directory"]:
        result["asset_directory"] = os.path.abspath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets", "sounds")
        )
    if result["socket_path"].endswith(".sock"):
        result["status_path"] = f"{result['socket_path'][:-5]}.status.json"
    else:
        result["status_path"] = f"{result['socket_path']}.status.json"
    return result


# The one-shot client bounds the response the same way the server bounds
# requests, so a rogue peer on an explicitly chosen socket cannot exhaust it.
def _read_response_line(input_stream):
    pending = bytearray()
    while True:
        newline = pending.find(b"\n")
        if newline >= 0:
            if newline > MAX_REQUEST_BYTES:
                raise RuntimeError("Response is too large")
            return bytes(pending[:newline]).decode("utf-8")
        if len(pending) > MAX_REQUEST_BYTES + READ_CHUNK_BYTES:
            raise RuntimeError("Response is too large")
        gbytes = input_stream.read_bytes(READ_CHUNK_BYTES, None)
        chunk = gbytes.get_data() or b""
        if len(chunk) == 0:
            if len(pending) == 0:
                return None
            raise RuntimeError("Incomplete response")
        pending.extend(chunk)


def main(argv=None):
    options = _parse_arguments(sys.argv[1:] if argv is None else argv)
    if options["mode"] == "command":
        try:
            client = Gio.SocketClient()
            client.set_timeout(COMMAND_TIMEOUT_SECONDS)
            connection = client.connect(Gio.UnixSocketAddress.new(options["socket_path"]), None)
            connection.get_socket().set_timeout(COMMAND_TIMEOUT_SECONDS)
            output = connection.get_output_stream()
            output.write_all(_json_line(options["command"]).encode("utf-8"), None)
            output.flush(None)
            line = _read_response_line(connection.get_input_stream())
            if line:
                print(line)
            else:
                print(json.dumps({"ok": False, "error": "No response from Relaxy backend"}))
        except Exception as error:
            print(json.dumps({"ok": False, "error": str(error)}))
            sys.exit(1)
    else:
        Backend(
            asset_directory=options["asset_directory"],
            socket_path=options["socket_path"],
            settings_path=options["settings_path"],
            status_path=options["status_path"],
        ).start()


if __name__ == "__main__":
    main()
