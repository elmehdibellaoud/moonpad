"""Hardware, DRM connector, GPU encoder, and desktop environment discovery."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_CONNECTOR_RE = re.compile(r"^card(\d+)-(.+)$")
_INTERNAL_PREFIXES = ("eDP-", "LVDS-", "DSI-")


@dataclass(frozen=True)
class DrmConnector:
    card: str
    card_num: int
    name: str
    status: str  # connected | disconnected | unknown
    enabled: str  # enabled | disabled | unknown
    status_path: Path
    edid_override_path: Path
    is_internal: bool
    is_vkms: bool


@dataclass(frozen=True)
class GpuEncoderInfo:
    vendor: str  # intel | amd | nvidia | software
    encoder: str  # vaapi | nvenc | software
    render_node: str | None
    libva_driver: str | None
    notes: str


def _read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return default


def _is_vkms_card(card_dir: Path) -> bool:
    uevent = _read_text(card_dir / "device" / "uevent")
    if "vkms" in uevent.lower():
        return True
    try:
        driver_link = os.readlink(card_dir / "device" / "driver")
        return "vkms" in driver_link.lower()
    except OSError:
        return False


def discover_drm_connectors(
    sys_drm: Path = Path("/sys/class/drm"),
    debugfs_dri: Path = Path("/sys/kernel/debug/dri"),
) -> list[DrmConnector]:
    """Enumerate all DRM display connectors under /sys/class/drm."""
    if not sys_drm.exists():
        return []

    connectors: list[DrmConnector] = []
    for entry in sorted(sys_drm.iterdir()):
        m = _CONNECTOR_RE.match(entry.name)
        if not m:
            continue
        card_num = int(m.group(1))
        name = m.group(2)
        card = f"card{card_num}"
        status = _read_text(entry / "status", "unknown")
        enabled = _read_text(entry / "enabled", "unknown")
        is_internal = name.startswith(_INTERNAL_PREFIXES)
        is_vkms = _is_vkms_card(sys_drm / card)
        connectors.append(
            DrmConnector(
                card=card,
                card_num=card_num,
                name=name,
                status=status,
                enabled=enabled,
                status_path=entry / "status",
                edid_override_path=debugfs_dri / str(card_num) / name / "edid_override",
                is_internal=is_internal,
                is_vkms=is_vkms,
            )
        )
    return connectors


def pick_primary_connector(
    connectors: list[DrmConnector],
    preferred: str = "auto",
) -> DrmConnector | None:
    """Choose the primary display connector (prefers connected internal panel)."""
    if preferred and preferred != "auto":
        for c in connectors:
            if c.name == preferred:
                return c

    for c in connectors:
        if c.is_internal and c.status == "connected":
            return c
    for c in connectors:
        if c.is_internal:
            return c
    for c in connectors:
        if c.status == "connected" and not c.is_vkms:
            return c
    return connectors[0] if connectors else None


def pick_virtual_connector(
    connectors: list[DrmConnector],
    preferred: str = "auto",
    primary_name: str | None = None,
) -> DrmConnector | None:
    """Choose the best DRM connector for EDID override virtual display injection."""
    if preferred and preferred != "auto":
        for c in connectors:
            if c.name == preferred:
                return c
        return None

    candidates = [c for c in connectors if not c.is_internal and c.name != primary_name]
    if not candidates:
        return None

    # 1. Dedicated VKMS virtual connector if loaded
    vkms = [c for c in candidates if c.is_vkms]
    if vkms:
        return vkms[0]

    # 2. Disconnected HDMI connector (most reliable for edid_override)
    for c in candidates:
        if c.name.startswith("HDMI-") and c.status == "disconnected":
            return c

    # 3. Disconnected DisplayPort connector
    for c in candidates:
        if c.name.startswith("DP-") and c.status == "disconnected":
            return c

    # 4. Any disconnected external connector
    for c in candidates:
        if c.status == "disconnected":
            return c

    # 5. Fallback: already-forced HDMI connector (e.g. re-applying preset)
    for c in candidates:
        if c.name.startswith("HDMI-"):
            return c

    return candidates[0]


def _probe_vainfo_encode(render_node: str, driver: str | None = None) -> bool:
    if not shutil.which("vainfo"):
        return False
    env = os.environ.copy()
    if driver:
        env["LIBVA_DRIVER_NAME"] = driver
    try:
        proc = subprocess.run(
            ["vainfo", "--display", "drm", "--device", render_node],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    output = proc.stdout + "\n" + proc.stderr
    return "VAEntrypointEncSlice" in output


def detect_gpu_encoder(sys_drm: Path = Path("/sys/class/drm")) -> GpuEncoderInfo:
    """Auto-detect the best Sunshine hardware video encoder on this machine."""
    # Check NVIDIA first if nvidia-smi + device node exist
    if Path("/dev/nvidia0").exists() and shutil.which("nvidia-smi"):
        return GpuEncoderInfo(
            vendor="nvidia",
            encoder="nvenc",
            render_node=None,
            libva_driver=None,
            notes="NVIDIA GPU detected; use Sunshine nvenc hardware encoder.",
        )

    render_nodes = sorted(sys_drm.glob("renderD*")) if sys_drm.exists() else []
    for node in render_nodes:
        vendor_id = _read_text(node / "device" / "vendor").lower()
        dev_path = f"/dev/dri/{node.name}"

        if vendor_id == "0x8086":  # Intel
            # Try modern iHD first, then legacy i965 (Haswell/Broadwell/Skylake)
            for drv in ("iHD", "i965"):
                if _probe_vainfo_encode(dev_path, drv):
                    return GpuEncoderInfo(
                        vendor="intel",
                        encoder="vaapi",
                        render_node=dev_path,
                        libva_driver=drv,
                        notes=f"Intel VAAPI H.264/HEVC encode verified with LIBVA_DRIVER_NAME={drv} on {dev_path}.",
                    )
            return GpuEncoderInfo(
                vendor="intel",
                encoder="software",
                render_node=dev_path,
                libva_driver=None,
                notes=(
                    f"Intel GPU found at {dev_path}, but VAAPI encode was not detected. "
                    "Install intel-media-va-driver (modern) or i965-va-driver-shaders (older Gen 7-9) + vainfo."
                ),
            )

        if vendor_id == "0x1002":  # AMD
            if _probe_vainfo_encode(dev_path, None):
                return GpuEncoderInfo(
                    vendor="amd",
                    encoder="vaapi",
                    render_node=dev_path,
                    libva_driver=None,
                    notes=f"AMD VAAPI hardware encode verified on {dev_path}.",
                )
            return GpuEncoderInfo(
                vendor="amd",
                encoder="software",
                render_node=dev_path,
                libva_driver=None,
                notes=f"AMD GPU found at {dev_path}, but VAAPI encode was not detected (check mesa-va-drivers).",
            )

    return GpuEncoderInfo(
        vendor="software",
        encoder="software",
        render_node=None,
        libva_driver=None,
        notes="No hardware VAAPI/NVENC encoder verified; falling back to software x264.",
    )


@dataclass(frozen=True)
class VkmsStatus:
    loaded: bool
    configfs_available: bool
    module_available: bool


def check_vkms_status(
    sys_module: Path = Path("/sys/module/vkms"),
    configfs_vkms: Path = Path("/sys/kernel/config/vkms"),
) -> VkmsStatus:
    """Check whether the Linux VKMS virtual KMS driver and its ConfigFS interface are available."""
    loaded = sys_module.exists()
    configfs_available = configfs_vkms.exists()
    module_available = loaded
    if not module_available and shutil.which("modinfo"):
        try:
            proc = subprocess.run(
                ["modinfo", "-n", "vkms"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            module_available = proc.returncode == 0 and bool(proc.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            module_available = False
    return VkmsStatus(
        loaded=loaded,
        configfs_available=configfs_available,
        module_available=module_available,
    )


def detect_desktop_environment(env: dict[str, str] | None = None) -> str:
    """Identify the active desktop environment / compositor."""
    e = env if env is not None else dict(os.environ)
    if e.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "hyprland"
    if e.get("SWAYSOCK"):
        return "sway"
    if e.get("NIRI_SOCKET"):
        return "niri"

    desktop = (e.get("XDG_CURRENT_DESKTOP", "") + ":" + e.get("DESKTOP_SESSION", "")).lower()
    if "hyprland" in desktop:
        return "hyprland"
    if "sway" in desktop:
        return "sway"
    if "niri" in desktop:
        return "niri"
    if "cosmic" in desktop:
        return "cosmic"
    if "gnome" in desktop or "ubuntu" in desktop:
        return "gnome"
    if "kde" in desktop or "plasma" in desktop:
        return "kde"

    session_type = e.get("XDG_SESSION_TYPE", "").lower()
    if session_type == "wayland" or e.get("WAYLAND_DISPLAY"):
        if shutil.which("niri"):
            return "niri"
        if shutil.which("cosmic-randr"):
            return "cosmic"
        if shutil.which("gdctl"):
            return "gnome"
        if shutil.which("kscreen-doctor"):
            return "kde"
        if shutil.which("wlr-randr"):
            return "wlroots"
    if session_type == "x11" or e.get("DISPLAY"):
        return "x11"
    return "unknown"
