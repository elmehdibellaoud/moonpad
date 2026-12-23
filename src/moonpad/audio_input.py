"""Audio sink routing (PipeWire/PulseAudio) and /dev/uinput touch/stylus diagnostics."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

UINPUT_PATH = Path("/dev/uinput")
UINPUT_UDEV_RULE_PATH = Path("/etc/udev/rules.d/60-moonpad-uinput.rules")
UINPUT_UDEV_RULE = (
    'KERNEL=="uinput", SUBSYSTEM=="misc", OPTIONS+="static_node=uinput", '
    'GROUP="input", MODE="0660", TAG+="uaccess"\n'
)

VALID_AUDIO_MODES = ("auto", "laptop", "tablet")


@dataclass(frozen=True)
class UinputStatus:
    exists: bool
    readable: bool
    writable: bool
    hint: str = ""

    @property
    def ok(self) -> bool:
        return self.exists and self.readable and self.writable


@dataclass(frozen=True)
class AudioSink:
    id: str
    name: str
    description: str
    is_default: bool = False
    is_sunshine: bool = False


class AudioError(RuntimeError):
    """Raised when audio sink routing fails."""


def check_uinput_access(path: Path = UINPUT_PATH) -> UinputStatus:
    """Check whether /dev/uinput is accessible for Moonlight touch & Apple Pencil input."""
    if not path.exists():
        return UinputStatus(
            exists=False,
            readable=False,
            writable=False,
            hint="Load uinput (`sudo modprobe uinput`) so Moonlight touch/stylus input works.",
        )
    readable = os.access(path, os.R_OK)
    writable = os.access(path, os.W_OK)
    if readable and writable:
        return UinputStatus(exists=True, readable=True, writable=True)
    return UinputStatus(
        exists=True,
        readable=readable,
        writable=writable,
        hint=(
            "Grant uinput access for touch/Apple Pencil input: add your user to the `input` group "
            "(`sudo usermod -aG input $USER`) or install a udev rule with `TAG+=\"uaccess\"`."
        ),
    )


def detect_audio_backend() -> str:
    """Detect available audio CLI backend ('pactl', 'wpctl', or 'none')."""
    # Prefer pactl when available (works on both pipewire-pulse and PulseAudio with stable sink names)
    if shutil.which("pactl"):
        return "pactl"
    if shutil.which("wpctl"):
        return "wpctl"
    return "none"


def parse_pactl_sinks(short_output: str, default_sink: str = "") -> list[AudioSink]:
    """Parse `pactl list short sinks` lines."""
    sinks: list[AudioSink] = []
    for line in short_output.splitlines():
        parts = line.strip().split("\t")
        if len(parts) < 2:
            parts = line.strip().split()
        if len(parts) < 2:
            continue
        sink_id = parts[0]
        name = parts[1]
        is_sun = "sunshine" in name.lower()
        sinks.append(
            AudioSink(
                id=sink_id,
                name=name,
                description=name,
                is_default=(name == default_sink.strip()),
                is_sunshine=is_sun,
            )
        )
    return sinks


def parse_wpctl_status_sinks(status_output: str) -> list[AudioSink]:
    """Parse Audio -> Sinks section of `wpctl status`."""
    sinks: list[AudioSink] = []
    in_audio = False
    in_sinks = False

    for raw_line in status_output.splitlines():
        stripped = raw_line.strip()
        if stripped == "Audio":
            in_audio = True
            in_sinks = False
            continue
        if in_audio and stripped in ("Video", "Settings"):
            break
        if not in_audio:
            continue

        cleaned = re.sub(r"^[│├└─\s]+", "", raw_line).strip()
        if cleaned.startswith("Sinks:"):
            in_sinks = True
            continue
        if in_sinks and (cleaned.endswith(":") or not cleaned):
            if cleaned.endswith(":"):
                in_sinks = False
            continue
        if in_sinks:
            is_default = cleaned.startswith("*")
            body = cleaned.lstrip("* ").strip()
            m = re.match(r"^(\d+)\.\s+(.+?)(?:\s+\[vol:[^\]]*\])?$", body)
            if m:
                sid = m.group(1)
                desc = m.group(2).strip()
                sinks.append(
                    AudioSink(
                        id=sid,
                        name=sid,
                        description=desc,
                        is_default=is_default,
                        is_sunshine=("sunshine" in desc.lower()),
                    )
                )
    return sinks


def list_audio_sinks(backend: str | None = None) -> list[AudioSink]:
    be = backend or detect_audio_backend()
    if be == "pactl":
        def_proc = subprocess.run(
            ["pactl", "get-default-sink"], capture_output=True, text=True, check=False
        )
        default_name = def_proc.stdout.strip() if def_proc.returncode == 0 else ""
        proc = subprocess.run(
            ["pactl", "list", "short", "sinks"], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            return []
        return parse_pactl_sinks(proc.stdout, default_sink=default_name)

    if be == "wpctl":
        proc = subprocess.run(["wpctl", "status"], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        return parse_wpctl_status_sinks(proc.stdout)

    return []


def get_default_sink(backend: str | None = None) -> AudioSink | None:
    sinks = list_audio_sinks(backend=backend)
    for s in sinks:
        if s.is_default:
            return s
    return None


def set_default_sink(
    target: str,
    *,
    backend: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Set the default PipeWire/PulseAudio audio sink by name (pactl) or node ID (wpctl)."""
    be = backend or detect_audio_backend()
    if be == "pactl":
        cmd = ["pactl", "set-default-sink", target]
    elif be == "wpctl":
        cmd = ["wpctl", "set-default", target]
    else:
        return []

    if not dry_run:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise AudioError(f"Failed setting default sink to {target!r}: {err}")
    return [shlex.join(cmd)]


def apply_audio_routing(
    mode: str,
    *,
    dry_run: bool = False,
    backend: str | None = None,
) -> tuple[str, list[str]]:
    """Route audio for a MoonPad session ('auto' | 'laptop' | 'tablet').

    Returns `(previous_sink_identifier, executed_commands)`.
    """
    m = (mode or "auto").lower()
    if m not in VALID_AUDIO_MODES:
        raise AudioError(f"Invalid audio mode {mode!r}; expected one of {VALID_AUDIO_MODES}")
    if m == "auto":
        return "", []

    be = backend or detect_audio_backend()
    if be == "none":
        return "", []

    sinks = list_audio_sinks(backend=be)
    current = next((s for s in sinks if s.is_default), None)
    prev_id = current.name if current else ""

    if m == "tablet":
        target = next((s for s in sinks if s.is_sunshine), None)
        if not target:
            if dry_run:
                return prev_id, [f"{be} set-default <sunshine-sink>"]
            return prev_id, []
        if current and target.name == current.name:
            return prev_id, []
        cmds = set_default_sink(target.name, backend=be, dry_run=dry_run)
        return prev_id, cmds

    if m == "laptop":
        target = next((s for s in sinks if not s.is_sunshine), None)
        if not target:
            return prev_id, []
        if current and target.name == current.name:
            return prev_id, []
        cmds = set_default_sink(target.name, backend=be, dry_run=dry_run)
        return prev_id, cmds

    return prev_id, []


def restore_audio_routing(
    previous_sink: str,
    *,
    dry_run: bool = False,
    backend: str | None = None,
) -> list[str]:
    """Restore the pre-session default audio sink if one was saved."""
    if not previous_sink:
        return []
    be = backend or detect_audio_backend()
    if be == "none":
        return []
    try:
        return set_default_sink(previous_sink, backend=be, dry_run=dry_run)
    except AudioError:
        return []
