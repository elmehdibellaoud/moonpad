"""System diagnostics (`moonpad doctor`) for verifying readiness."""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass
from pathlib import Path

from moonpad.config import MoonpadConfig, xdg_config_home
from moonpad.hardware import (
    detect_desktop_environment,
    detect_gpu_encoder,
    discover_drm_connectors,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.layout import select_layout_backend
from moonpad.sunshine import (
    check_sunshine_kms_caps,
    detect_sunshine_service,
    has_moonpad_apps,
    read_sunshine_conf,
    sunshine_service_active,
    tailscale_ipv4,
)
from moonpad.virtual_display import HELPER_BIN_PATH, SUDOERS_PATH, select_virtual_backend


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

    # 3. DRM Connectors
    connectors = discover_drm_connectors()
    primary = pick_primary_connector(connectors, cfg.primary_display)
    virtual = pick_virtual_connector(
        connectors, cfg.connector, primary_name=primary.name if primary else None
    )
    if vbackend.name in ("hyprland", "sway"):
        checks.append(
            CheckResult(
                name="Virtual Output",
                status="PASS",
                summary=f"Rootless compositor headless output via {vbackend.name}",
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
        checks.append(
            CheckResult(
                name="DRM Virtual Connector",
                status="FAIL",
                summary=f"No unused external DRM connector found ({len(connectors)} total)",
                hint="Load VKMS (`sudo modprobe vkms`) or use Hyprland/Sway native headless outputs.",
            )
        )

    # 4. DRM Privileged Helper (only relevant for drm-edid)
    if vbackend.name == "drm-edid":
        helper_ok = HELPER_BIN_PATH.exists()
        sudoers_ok = SUDOERS_PATH.exists()
        if helper_ok and sudoers_ok:
            checks.append(
                CheckResult(
                    name="DRM Helper",
                    status="PASS",
                    summary=f"Installed ({HELPER_BIN_PATH}) — passwordless Sidecar hooks ready",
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
            hint="" if apps_ok else "Run `moonpad install-app` to add one-tap Moonlight Sidecar apps.",
        )
    )

    # 9. GNOME Software Cursor Fix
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

    # 10. Tailscale (Optional Remote Access)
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
