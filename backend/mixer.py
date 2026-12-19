import json
import os
import re

import gi

gi.require_version("GLib", "2.0")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

AUDIO_CAPS_TEXT = "audio/x-raw,format=S16LE,rate=44100,channels=2,layout=interleaved"
NOISE_WAVE_ENUM = {"white-noise": 5, "pink-noise": 6}
END_WATCH_INTERVAL_MS = 250
END_WATCH_TOLERANCE = Gst.SECOND // 10
END_WATCH_STALL_TICKS = 3


def select_audio_sink():
    requested = os.environ.get("RELAXY_AUDIO_SINK")
    candidates = [requested] if requested else ["pipewiresink", "autoaudiosink", "pulsesink", "alsasink"]
    for candidate in candidates:
        # The override flows into a Gst.parse_launch() description, so it must be
        # a bare element name and nothing that parses as pipeline syntax.
        if not re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
            raise ValueError(f"Invalid GStreamer element name: {candidate}")
        if Gst.ElementFactory.find(candidate):
            return candidate
    raise RuntimeError(f"Could not find a GStreamer audio sink (tried: {', '.join(candidates)})")


def _launch_string(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _branch_element_name(prefix, sound_id):
    return f"{prefix}-{re.sub(r'[^A-Za-z0-9_-]', '-', str(sound_id))}"


class AmbientMixer:
    def __init__(self, on_event=None):
        Gst.init(None)
        self.on_event = on_event or (lambda _event: None)
        self.audio_sink_factory = select_audio_sink()
        self.pipeline = None
        self.mixer = None
        self.master = None
        self.sink = None
        self.bus = None
        self._bus_handler_id = 0
        self.branches = {}
        self.failed_sounds = set()
        self.topology_key = ""
        self.active_specs = []
        self.eos_recovery_source = 0
        self.error_recovery_source = 0
        self.end_watch_source = 0
        self.branch_progress = {}
        self.last_specs = []
        self.last_state = {"playing": False, "masterVolume": 1, "presets": [{"volumes": {}, "mutes": {}}]}
        self.master_volume = 1.0
        self.playing = False

    def _error_message(self, error):
        return getattr(error, "message", None) or str(error)

    def _is_owned_by(self, element, owner):
        current = element
        while current is not None:
            if current == owner:
                return True
            current = current.get_parent()
        return False

    def handle_message(self, message):
        if message.type == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            branch = next(
                (
                    item
                    for item in self.branches.values()
                    if self._is_owned_by(message.src, item["source"] or item["volume"])
                ),
                None,
            )
            event = {
                "type": "error",
                "soundId": branch["id"] if branch else None,
                "message": self._error_message(error),
                "debug": debug or "",
            }
            self.on_event(event)
            if branch is not None:
                self.failed_sounds.add(branch["id"])
                self.schedule_error_recovery()
        elif message.type == Gst.MessageType.ASYNC_DONE:
            # Dynamic file decoders can finish linking after the initial properties
            # are applied. Reapply levels once the pipeline has completed preroll.
            self.apply_volumes()
        elif message.type == Gst.MessageType.EOS:
            # Defer recovery out of the bus callback. State changes and pipeline
            # teardown can wait for streaming work that is still handling EOS.
            self.schedule_eos_recovery()

    def schedule_eos_recovery(self):
        if self.eos_recovery_source or self.pipeline is None:
            return
        eos_pipeline = self.pipeline

        def _recover():
            self.eos_recovery_source = 0
            if self.pipeline is not eos_pipeline or not self.active_specs:
                return GLib.SOURCE_REMOVE
            try:
                # Rebuilding the active topology is reliable for both file-only mixes
                # and mixes that also contain live noise sources. Sounds that already
                # failed are excluded so recovery does not retry them on its own.
                specs = [spec for spec in self.active_specs if spec["id"] not in self.failed_sounds]
                self.install_pipeline(specs)
                self.on_event({"type": "pipeline-ready"})
            except Exception as error:
                self.on_event({"type": "error", "soundId": None, "message": self._error_message(error), "debug": ""})
            return GLib.SOURCE_REMOVE

        self.eos_recovery_source = GLib.idle_add(_recover, priority=GLib.PRIORITY_DEFAULT_IDLE)

    def schedule_error_recovery(self):
        if self.error_recovery_source or self.pipeline is None:
            return
        error_pipeline = self.pipeline

        def _recover():
            self.error_recovery_source = 0
            if self.pipeline is not error_pipeline:
                return GLib.SOURCE_REMOVE
            # Deferred out of the bus callback for the same reason as EOS recovery:
            # rebuilding waits for streaming work and can stall a PipeWire sink.
            self.rebuild_pipeline()
            return GLib.SOURCE_REMOVE

        self.error_recovery_source = GLib.idle_add(_recover, priority=GLib.PRIORITY_DEFAULT_IDLE)

    def clear_failure(self, sound_id):
        self.failed_sounds.discard(sound_id)

    def apply_volumes(self):
        if self.pipeline is None:
            return
        self.master.set_property("volume", self.master_volume)
        for branch in self.branches.values():
            branch["volume"].set_property("volume", self.level_for(branch["spec"]))

    def branch_description(self, spec):
        volume_name = _branch_element_name("volume", spec["id"])
        if spec["type"] == "noise":
            wave = NOISE_WAVE_ENUM.get(spec.get("wave"), NOISE_WAVE_ENUM["white-noise"])
            return (
                f"audiotestsrc is-live=true wave={wave} ! audioconvert ! audioresample "
                f"! capsfilter caps={AUDIO_CAPS_TEXT} ! volume name={volume_name} ! mixer."
            )
        source_name = _branch_element_name("source", spec["id"])
        uri = _launch_string(GLib.filename_to_uri(spec["path"], None))
        return (
            f'uridecodebin name={source_name} uri="{uri}" ! audioconvert ! audioresample '
            f"! capsfilter caps={AUDIO_CAPS_TEXT} ! volume name={volume_name} ! mixer."
        )

    def pipeline_description(self, specs):
        output = " ".join(
            [
                "audiomixer name=mixer",
                "! audioconvert",
                "! audioresample",
                "! volume name=master-volume",
                f"! {self.audio_sink_factory} name=output",
            ]
        )
        return " ".join([output, *[self.branch_description(spec) for spec in specs]])

    def topology_for(self, specs):
        return json.dumps(
            [
                {
                    "id": spec["id"],
                    "type": spec["type"],
                    "path": spec.get("path", ""),
                    "wave": spec.get("wave", ""),
                }
                for spec in specs
            ],
            separators=(",", ":"),
        )

    def dispose_pipeline(self):
        if self.eos_recovery_source:
            GLib.source_remove(self.eos_recovery_source)
            self.eos_recovery_source = 0
        if self.error_recovery_source:
            GLib.source_remove(self.error_recovery_source)
            self.error_recovery_source = 0
        self.stop_end_watch()
        if self.pipeline is None:
            return
        if self.bus is not None:
            if self._bus_handler_id:
                self.bus.disconnect(self._bus_handler_id)
                self._bus_handler_id = 0
            self.bus.remove_signal_watch()
        self.pipeline.set_state(Gst.State.NULL)
        self.pipeline = None
        self.mixer = None
        self.master = None
        self.sink = None
        self.bus = None
        self.branches = {}

    def install_pipeline(self, specs):
        self.dispose_pipeline()
        if not specs:
            self.topology_key = self.topology_for(specs)
            return

        pipeline = Gst.parse_launch(self.pipeline_description(specs))
        if pipeline is None:
            raise RuntimeError("Could not create the Relaxy audio pipeline")
        mixer = pipeline.get_by_name("mixer")
        master = pipeline.get_by_name("master-volume")
        sink = pipeline.get_by_name("output")
        if mixer is None or master is None or sink is None:
            raise RuntimeError("Could not inspect the Relaxy audio pipeline")

        self.pipeline = pipeline
        self.mixer = mixer
        self.master = master
        self.sink = sink
        self.bus = pipeline.get_bus()
        self.bus.add_signal_watch()
        self._bus_handler_id = self.bus.connect("message", lambda _bus, message: self.handle_message(message))
        self.topology_key = self.topology_for(specs)

        for spec in specs:
            volume = pipeline.get_by_name(_branch_element_name("volume", spec["id"]))
            if volume is None:
                raise RuntimeError(f"Could not inspect the {spec['id']} volume control")
            source = None if spec["type"] == "noise" else pipeline.get_by_name(_branch_element_name("source", spec["id"]))
            self.branches[spec["id"]] = {"id": spec["id"], "spec": spec, "volume": volume, "source": source}
        self.start_end_watch()
        self.apply_volumes()
        self.sync_pipeline()

    def start_end_watch(self):
        if self.end_watch_source:
            return
        self.branch_progress = {}
        self.end_watch_source = GLib.timeout_add(END_WATCH_INTERVAL_MS, self.check_branch_ends)

    def stop_end_watch(self):
        if self.end_watch_source:
            GLib.source_remove(self.end_watch_source)
            self.end_watch_source = 0
        self.branch_progress = {}

    # The audiomixer only forwards end of stream when every input has ended, so
    # finite files inside a mix are detected here instead of relying on a
    # pipeline-level EOS message. Pad probes are avoided so no Python callbacks
    # execute on GStreamer streaming threads.
    def check_branch_ends(self):
        if self.pipeline is None or not self.playing:
            self.branch_progress.clear()
            return GLib.SOURCE_CONTINUE
        for branch in self.branches.values():
            source = branch["source"]
            if source is None:
                continue
            pos_ok, position = source.query_position(Gst.Format.TIME)
            if not pos_ok or position <= 0:
                continue
            dur_ok, duration = source.query_duration(Gst.Format.TIME)
            if not dur_ok:
                duration = -1
            progress = self.branch_progress.get(branch["id"], {"position": -1, "stalled": 0})
            progress["stalled"] = progress["stalled"] + 1 if position == progress["position"] else 0
            progress["position"] = position
            self.branch_progress[branch["id"]] = progress
            ended = duration > 0 and position >= duration - END_WATCH_TOLERANCE
            if ended or progress["stalled"] >= END_WATCH_STALL_TICKS:
                self.schedule_eos_recovery()
                return GLib.SOURCE_CONTINUE
        return GLib.SOURCE_CONTINUE

    def level_for(self, spec):
        presets = self.last_state.get("presets") or []
        active_id = self.last_state.get("activePresetId")
        preset = next((item for item in presets if item.get("id") == active_id), presets[0] if presets else {})
        raw_volume = preset.get("volumes", {}).get(spec["id"], 0)
        try:
            level = float(raw_volume)
        except (TypeError, ValueError):
            level = 0.0
        return max(0.0, min(1.0, level))

    def rebuild_pipeline(self):
        specs = [spec for spec in self.active_specs if spec["id"] not in self.failed_sounds]
        try:
            self.install_pipeline(specs)
            self.on_event({"type": "pipeline-ready"})
        except Exception as error:
            self.on_event({"type": "error", "soundId": None, "message": self._error_message(error), "debug": ""})

    def sync(self, specs, state):
        self.last_specs = specs
        self.last_state = state
        try:
            master_vol = float(state.get("masterVolume", 0))
        except (TypeError, ValueError):
            master_vol = 0.0
        self.master_volume = max(0.0, min(1.0, master_vol))
        self.playing = bool(state.get("playing", False))

        available_ids = {spec["id"] for spec in specs}
        self.failed_sounds.intersection_update(available_ids)

        presets = state.get("presets") or []
        active_id = state.get("activePresetId")
        preset = next((item for item in presets if item.get("id") == active_id), presets[0] if presets else {})
        volumes = preset.get("volumes") or {}
        mutes = preset.get("mutes") or {}

        desired = []
        for spec in specs:
            try:
                level = float(volumes.get(spec["id"], 0))
            except (TypeError, ValueError):
                level = 0.0
            level = max(0.0, min(1.0, level))
            muted = mutes.get(spec["id"]) is not False
            if not muted and level > 0 and spec["id"] not in self.failed_sounds:
                desired.append(spec)
        self.active_specs = desired

        next_topology_key = self.topology_for(desired)
        if next_topology_key != self.topology_key:
            try:
                self.install_pipeline(desired)
            except Exception as error:
                self.on_event({"type": "error", "soundId": None, "message": self._error_message(error), "debug": ""})
        elif self.pipeline is not None:
            self.apply_volumes()
        self.sync_pipeline()

    def sync_pipeline(self):
        if self.pipeline is None:
            return
        if not self.branches:
            target = Gst.State.NULL
        else:
            target = Gst.State.PLAYING if self.playing else Gst.State.PAUSED
        self.pipeline.set_state(target)

    def stop(self):
        self.dispose_pipeline()
        self.active_specs = []
        self.topology_key = ""
