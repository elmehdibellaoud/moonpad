"""System diagnostics (`moonpad doctor`) for verifying readiness."""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass

from moonpad.audio_input import check_uinput_access, detect_audio_backend, list_audio_sinks
from moonpad.config import MoonpadConfig, RuntimeState, xdg_config_home
from moonpad.hardware import (
    check_gnome_fractional_scaling,
    check_native_wayland_virtual_support,
    check_vkms_status,
    detect_desktop_environment,
    detect_gpu_encoder,
    discover_drm_connectors,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.layout import select_layout_backend
from moonpad.safeguard import check_stale_session, sleep_recovery_installed
from moonpad.sunshine import (
    check_sunshine_kms_caps,
    detect_sunshine_service,
    has_moonpad_apps,
    probe_sunshine_output_name,
    read_sunshine_conf,
    sunshine_service_active,
    tailscale_ipv4,
)
from moonpad.usb import discover_usb_interfaces
from moonpad.virtual_display import (
    HELPER_BIN_PATH,
    check_drm_helper_status,
    select_virtual_backend,
)
from moonpad.watch import watch_service_installed


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # PASS | WARN | FAIL | INFO
    summary: str
    hint: str = ""


def run_doctor(cfg: MoonpadConfig) -> list[CheckResult]:
    """Run all readiness checks and return structured CheckResult entries."""
    checks: list[CheckResult] = []

    # 1. OS & Kernel
    checks.append(
        CheckResult(
            name="System",
            status="INFO",
            summary=f"Linux {platform.release()} ({platform.machine()})",
        )
    )

    # 2. Desktop Environment & Layout Backend
    de = detect_desktop_environment()
    layout = select_layout_backend(cfg.layout_backend)
    vbackend = select_virtual_backend(cfg.virtual_backend)
    checks.append(
        CheckResult(
            name="Desktop & Backends",
            status="PASS" if de != "unknown" else "WARN",
            summary=f"DE={de}, layout={layout.name}, virtual={vbackend.name}",
            hint="" if de != "unknown" else "Set layout_backend in config if running headless/SSH.",
        )
    )

    # 3. DRM Connectors & VKMS
    connectors = discover_drm_connectors()
    primary = pick_primary_connector(connectors, cfg.primary_display)
    virtual = pick_virtual_connector(
        connectors, cfg.connector, primary_name=primary.name if primary else None
    )
    vkms = check_vkms_status()
    if vbackend.name in ("hyprland", "sway"):
        checks.append(
            CheckResult(
                name="Virtual Output",
                status="PASS",
                summary=f"Rootless compositor headless output via {vbackend.name}",
            )
        )
    elif vbackend.name in ("gnome-native", "kde-native"):
        nat = check_native_wayland_virtual_support(de)
        checks.append(
            CheckResult(
                name="Native Virtual Monitor",
                status="PASS" if nat.supported else "WARN",
                summary=nat.detail,
                hint="" if nat.supported else "Fall back to `--virtual-backend drm-edid` or `vkms`.",
            )
        )
    elif vbackend.name == "vkms":
        checks.append(
            CheckResult(
                name="VKMS Virtual KMS",
                status="PASS" if (vkms.loaded or vkms.module_available) else "FAIL",
                summary=(
                    f"loaded={'yes' if vkms.loaded else 'no'}, "
                    f"configfs={'yes' if vkms.configfs_available else 'no'}, "
                    f"module={'yes' if vkms.module_available else 'no'}"
                ),
                hint="" if (vkms.loaded or vkms.module_available) else "Kernel VKMS module not found.",
            )
        )
    elif virtual:
        vkms_tag = " (VKMS)" if virtual.is_vkms else ""
        checks.append(
            CheckResult(
                name="DRM Virtual Connector",
                status="PASS",
                summary=(
                    f"primary={primary.name if primary else 'none'}, "
                    f"virtual={virtual.name}{vkms_tag} [{virtual.status}]"
                ),
            )
        )
    else:
        vkms_hint = (
            "VKMS kernel module is available — use `moonpad setup --virtual-backend vkms` or `sudo modprobe vkms`."
            if vkms.module_available
            else "Load VKMS (`sudo modprobe vkms`) or use Hyprland/Sway native headless outputs."
        )
        checks.append(
            CheckResult(
                name="DRM Virtual Connector",
                status="FAIL",
                summary=f"No unused external DRM connector found ({len(connectors)} total)",
                hint=vkms_hint,
            )
        )

    # 4. DRM Privileged Helper (only relevant for drm-edid / vkms)
    if vbackend.name in ("drm-edid", "vkms"):
        hst = check_drm_helper_status()
        if hst.ready and not hst.outdated:
            checks.append(
                CheckResult(
                    name="DRM Helper",
                    status="PASS",
                    summary=(
                        f"Installed v{hst.installed_version} ({HELPER_BIN_PATH}, verified via {hst.method}) "
                        "— passwordless DRM + VKMS hooks ready"
                    ),
                )
            )
        elif hst.ready and hst.outdated:
            checks.append(
                CheckResult(
                    name="DRM Helper",
                    status="WARN",
                    summary=(
                        f"Installed legacy v{hst.installed_version} (v{hst.latest_version} adds passwordless VKMS ConfigFS)"
                    ),
                    hint="Re-run `moonpad setup --install-helper` to upgrade the privileged helper.",
                )
            )
        elif hst.installed and not hst.sudoers_ok:
            checks.append(
                CheckResult(
                    name="DRM Helper",
                    status="WARN",
                    summary=f"Helper binary exists ({HELPER_BIN_PATH}), but NOPASSWD sudoers rule not verified",
                    hint="Run `moonpad setup --install-helper` to install/repair the sudoers rule.",
                )
            )
        else:
            checks.append(
                CheckResult(
                    name="DRM Helper",
                    status="WARN",
                    summary="Not installed (manual `moonpad on` will prompt for sudo; Sunshine hooks need it)",
                    hint="Run `moonpad setup --install-helper` to enable passwordless auto-attach/detach.",
                )
            )

    # 5. GPU Encoder
    gpu = detect_gpu_encoder()
    checks.append(
        CheckResult(
            name="GPU Encoder",
            status="PASS" if gpu.encoder != "software" else "WARN",
            summary=f"{gpu.vendor} -> {gpu.encoder}" + (f" ({gpu.libva_driver})" if gpu.libva_driver else ""),
            hint="" if gpu.encoder != "software" else gpu.notes,
        )
    )

    # 6. Sunshine Binary & KMS Caps
    bin_path, has_caps = check_sunshine_kms_caps()
    if not bin_path:
        checks.append(
            CheckResult(
                name="Sunshine",
                status="FAIL",
                summary="sunshine binary not found in PATH",
                hint="Install Sunshine from https://github.com/LizardByte/Sunshine/releases",
            )
        )
    else:
        checks.append(
            CheckResult(
                name="Sunshine Binary",
                status="PASS" if has_caps else "WARN",
                summary=f"{bin_path} (cap_sys_admin={'yes' if has_caps else 'no'})",
                hint=""
                if has_caps
                else f"Run `sudo setcap cap_sys_admin,cap_sys_nice+p {bin_path}` for silent KMS capture.",
            )
        )

    # 7. Sunshine Service & Config
    svc = detect_sunshine_service(cfg.sunshine_service)
    active = sunshine_service_active(svc)
    conf_path = cfg.resolved_sunshine_conf()
    conf = read_sunshine_conf(conf_path)
    checks.append(
        CheckResult(
            name="Sunshine Service",
            status="PASS" if active else "WARN",
            summary=(
                f"{svc} ({'active' if active else 'inactive'}), "
                f"capture={conf.get('capture', 'default')}, "
                f"output_name={conf.get('output_name', 'default')}"
            ),
            hint="" if active else f"Start with `systemctl --user enable --now {svc}`.",
        )
    )

    # 8. Sunshine Sidecar Apps Hook
    apps_path = cfg.resolved_sunshine_apps()
    apps_ok = has_moonpad_apps(apps_path)
    checks.append(
        CheckResult(
            name="Sidecar App Hooks",
            status="PASS" if apps_ok else "INFO",
            summary=f"{'Configured' if apps_ok else 'Not installed'} in {apps_path}",
            hint="" if apps_ok else "Run `moonpad install-app --preset auto` to add one-tap Moonlight Sidecar apps.",
        )
    )

    # 9. Touch & Apple Pencil Input (/dev/uinput)
    uinput = check_uinput_access()
    checks.append(
        CheckResult(
            name="Touch / Stylus Input",
            status="PASS" if uinput.ok else "WARN",
            summary=(
                "/dev/uinput readable & writable"
                if uinput.ok
                else f"/dev/uinput exists={uinput.exists}, r={uinput.readable}, w={uinput.writable}"
            ),
            hint=uinput.hint,
        )
    )

    # 10. Audio Routing Backend
    audio_be = detect_audio_backend()
    if audio_be != "none":
        sinks = list_audio_sinks(backend=audio_be)
        has_sun_sink = any(s.is_sunshine for s in sinks)
        checks.append(
            CheckResult(
                name="Audio Routing",
                status="PASS" if sinks else "INFO",
                summary=f"{audio_be} ({len(sinks)} sink(s), sunshine_sink={'yes' if has_sun_sink else 'no'})",
                hint="" if sinks else "No active audio sinks visible in this shell session (normal over headless SSH).",
            )
        )
    else:
        checks.append(
            CheckResult(
                name="Audio Routing",
                status="INFO",
                summary="Neither pactl nor wpctl found (audio routing disabled)",
            )
        )

    # 11. Sleep / Lockout Safeguard
    rec_ok = sleep_recovery_installed()
    checks.append(
        CheckResult(
            name="Sleep Safeguard",
            status="PASS" if rec_ok else "INFO",
            summary="Installed (auto-restores primary display on sleep/wake)" if rec_ok else "Not installed",
            hint="" if rec_ok else "Run `moonpad safeguard install` to guard against `moonpad only` lockouts on sleep.",
        )
    )

    # 12. Stale Runtime State Check
    state = RuntimeState.load()
    stale = check_stale_session(state, connectors)
    if stale.stale:
        checks.append(
            CheckResult(
                name="Session State",
                status="WARN",
                summary=f"Stale active session detected: {stale.reason}",
                hint="Run `moonpad off` to clean up state and restore defaults.",
            )
        )

    # 13. GNOME Software Cursor & Fractional Scaling Checks
    if de == "gnome":
        cursor_env = os.environ.get("MUTTER_DEBUG_DISABLE_HW_CURSORS") == "1"
        cursor_file = (xdg_config_home() / "environment.d" / "90-mutter-cursor.conf").exists()
        checks.append(
            CheckResult(
                name="GNOME KMS Cursor",
                status="PASS" if (cursor_env or cursor_file) else "WARN",
                summary=(
                    f"env={'set' if cursor_env else 'unset'}, "
                    f"config_file={'present' if cursor_file else 'missing'}"
                ),
                hint=""
                if (cursor_env or cursor_file)
                else "Run `moonpad setup` to set MUTTER_DEBUG_DISABLE_HW_CURSORS=1 so the cursor is visible.",
            )
        )
        frac_on, frac_detail = check_gnome_fractional_scaling()
        checks.append(
            CheckResult(
                name="GNOME Frac. Scaling",
                status="PASS" if frac_on else "INFO",
                summary="scale-monitor-framebuffer enabled" if frac_on else f"disabled ({frac_detail})",
                hint=""
                if frac_on
                else "Run `moonpad setup --enable-fractional-scaling` for `--scale auto` / `1.25` / `1.5` on GNOME.",
            )
        )

    # 13b. Native Rootless Virtual Support Hint (GNOME / KDE)
    if de in ("gnome", "kde") and vbackend.name not in ("gnome-native", "kde-native"):
        nat = check_native_wayland_virtual_support(de)
        if nat.supported:
            checks.append(
                CheckResult(
                    name="Rootless Virtual Opt.",
                    status="INFO",
                    summary=f"{nat.backend_name} available ({nat.detail})",
                    hint=f"Optional: try `moonpad setup --virtual-backend {nat.backend_name}` for rootless monitors.",
                )
            )

    # 13c. USB Watch Daemon
    if watch_service_installed():
        checks.append(
            CheckResult(
                name="USB Watch Service",
                status="PASS",
                summary="moonpad-watch.service installed (plug-and-play USB attach/detach)",
            )
        )

    # 13d. Sunshine output_name probe
    if virtual:
        probe = probe_sunshine_output_name(
            virtual.name,
            conf_path=conf_path,
            connectors=connectors,
            output_mode=cfg.sunshine_output_mode,
            service=svc,
        )
        checks.append(
            CheckResult(
                name="Sunshine Output Probe",
                status="INFO",
                summary=probe.notes,
            )
        )

    # 14. Wired USB Networking (Optional)
    usb_ifaces = discover_usb_interfaces()
    if usb_ifaces:
        summary_ifaces = ", ".join(
            f"{i.name}={i.ipv4 or 'no-ip'} ({i.kind})" for i in usb_ifaces
        )
        checks.append(
            CheckResult(
                name="USB Wired Link",
                status="PASS",
                summary=summary_ifaces,
            )
        )

    # 15. Tailscale (Optional Remote Access)
    ts_ip = tailscale_ipv4()
    if shutil.which("tailscale"):
        checks.append(
            CheckResult(
                name="Tailscale (Optional)",
                status="PASS" if ts_ip else "INFO",
                summary=f"Connected ({ts_ip})" if ts_ip else "Installed but not connected",
            )
        )

    return checks
