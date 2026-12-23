"""Interactive first-time setup wizard (`moonpad wizard`)."""

from __future__ import annotations

import getpass
import shutil
from dataclasses import dataclass
from typing import Callable

from moonpad import __version__
from moonpad.audio_input import VALID_AUDIO_MODES, check_uinput_access
from moonpad.config import MoonpadConfig
from moonpad.doctor import run_doctor
from moonpad.hardware import (
    check_gnome_fractional_scaling,
    check_native_wayland_virtual_support,
    check_vkms_status,
    detect_desktop_environment,
    detect_gpu_encoder,
    discover_drm_connectors,
    enable_gnome_fractional_scaling,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.layout import VALID_POSITIONS, VALID_ROTATIONS, select_layout_backend
from moonpad.presets import PRESETS, parse_scale_arg, resolve_preset
from moonpad.safeguard import install_sleep_recovery
from moonpad.sunshine import (
    SUNSHINE_TUNE_PROFILES,
    apply_tune_profile,
    check_sunshine_kms_caps,
    configure_gnome_cursor_fix,
    configure_vaapi_dropin,
    detect_sunshine_service,
    set_sunshine_keys,
    upsert_moonpad_apps,
)
from moonpad.virtual_display import HELPER_BIN_PATH, install_drm_helper, select_virtual_backend


@dataclass
class WizardPlan:
    preset: str
    position: str
    rotate: str
    scale: float | str
    hdr: bool
    audio: str
    virtual_backend: str
    tune_profile: str
    install_helper: bool
    install_app: bool
    install_recovery: bool
    enable_gnome_frac: bool


def _ask(
    prompt: str,
    default: str,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> str:
    try:
        raw = input_fn(f"{prompt} [{default}]: ").strip()
    except EOFError:
        return default
    return raw if raw else default


def _ask_yes_no(
    prompt: str,
    default: bool,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> bool:
    hint = "Y/n" if default else "y/N"
    try:
        raw = input_fn(f"{prompt} [{hint}]: ").strip().lower()
    except EOFError:
        return default
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true")


def run_wizard(
    cfg: MoonpadConfig,
    *,
    dry_run: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> WizardPlan:
    """Run the guided interactive setup wizard and apply chosen configuration."""
    output_fn(f"\nMoonPad v{__version__} Interactive Setup Wizard")
    output_fn("=" * 46)

    # Step 1: Hardware & Desktop audit
    de = detect_desktop_environment()
    gpu = detect_gpu_encoder()
    connectors = discover_drm_connectors()
    primary = pick_primary_connector(connectors, cfg.primary_display)
    virtual = pick_virtual_connector(
        connectors, cfg.connector, primary_name=primary.name if primary else None
    )
    vkms = check_vkms_status()
    native_info = check_native_wayland_virtual_support(de)
    uinput = check_uinput_access()
    lbackend = select_layout_backend(cfg.layout_backend)

    output_fn("\n1. Detected Environment:")
    output_fn(f"   Desktop:     {de} (layout backend: {lbackend.name})")
    output_fn(f"   GPU Encoder: {gpu.vendor} -> {gpu.encoder}")
    output_fn(
        f"   Connectors:  primary={primary.name if primary else 'none'}, "
        f"virtual={virtual.name if virtual else 'none'} (VKMS module={'yes' if vkms.module_available else 'no'})"
    )
    if native_info.supported:
        output_fn(f"   Rootless:    {native_info.backend_name} available ({native_info.detail})")
    if not uinput.ok:
        output_fn(f"   Touch/Pen:   WARN — {uinput.hint}")

    # Suggest best virtual backend
    suggested_vb = cfg.virtual_backend
    if suggested_vb == "auto":
        if de in ("hyprland", "sway"):
            suggested_vb = de
        elif virtual is not None:
            suggested_vb = "drm-edid"
        elif native_info.supported:
            suggested_vb = native_info.backend_name
        elif vkms.module_available:
            suggested_vb = "vkms"
        else:
            suggested_vb = "auto"

    # Step 2: Tablet & Display Preferences
    output_fn("\n2. Display & Tablet Preferences:")
    preset_choices = ["auto", *PRESETS.keys()]
    output_fn("   Presets: " + ", ".join(preset_choices))
    while True:
        chosen_preset = _ask("   Default preset (or custom WxH@Hz)", cfg.preset or "auto", input_fn, output_fn)
        try:
            if chosen_preset.lower() != "auto":
                chosen_preset = resolve_preset(chosen_preset).id
            else:
                chosen_preset = "auto"
            break
        except ValueError as exc:
            output_fn(f"   Invalid preset: {exc}")

    while True:
        chosen_pos = _ask(
            f"   Extended position ({'/'.join(VALID_POSITIONS)})",
            cfg.position,
            input_fn,
            output_fn,
        ).lower()
        if chosen_pos in VALID_POSITIONS:
            break
        output_fn(f"   Choose one of: {', '.join(VALID_POSITIONS)}")

    while True:
        chosen_rot = _ask(
            f"   Rotation ({'/'.join(VALID_ROTATIONS)})",
            cfg.rotate,
            input_fn,
            output_fn,
        ).lower()
        if chosen_rot in VALID_ROTATIONS:
            break
        output_fn(f"   Choose one of: {', '.join(VALID_ROTATIONS)}")

    default_scale_str = "auto" if str(cfg.scale).lower() == "auto" else f"{float(cfg.scale):g}"
    while True:
        raw_scale = _ask("   Display scale ('auto' for Auto-DPI or 1.0/1.25/1.5/2.0)", default_scale_str, input_fn, output_fn)
        try:
            chosen_scale = parse_scale_arg(raw_scale)
            assert chosen_scale is not None
            break
        except ValueError as exc:
            output_fn(f"   {exc}")

    chosen_hdr = _ask_yes_no("   Enable 10-bit HDR10/BT.2020 EDID metadata?", cfg.hdr, input_fn, output_fn)

    while True:
        chosen_audio = _ask(
            f"   Audio routing ({'/'.join(VALID_AUDIO_MODES)})",
            cfg.audio,
            input_fn,
            output_fn,
        ).lower()
        if chosen_audio in VALID_AUDIO_MODES:
            break
        output_fn(f"   Choose one of: {', '.join(VALID_AUDIO_MODES)}")

    vb_options = ("auto", "drm-edid", "vkms", "gnome-native", "kde-native", "hyprland", "sway")
    while True:
        chosen_vb = _ask(
            f"   Virtual display backend ({'/'.join(vb_options)})",
            suggested_vb,
            input_fn,
            output_fn,
        ).lower()
        if chosen_vb in vb_options:
            break
        output_fn(f"   Choose one of: {', '.join(vb_options)}")

    # Step 3: Sunshine & Safeguards
    output_fn("\n3. Sunshine Tuning & Sidecar Integration:")
    tune_opts = ["none", *SUNSHINE_TUNE_PROFILES.keys()]
    while True:
        chosen_tune = _ask(
            f"   Sunshine quality profile ({'/'.join(tune_opts)})",
            "reading",
            input_fn,
            output_fn,
        ).lower()
        if chosen_tune in tune_opts:
            break
        output_fn(f"   Choose one of: {', '.join(tune_opts)}")

    vbackend = select_virtual_backend(chosen_vb)
    needs_helper = vbackend.name in ("drm-edid", "vkms") and not HELPER_BIN_PATH.exists()
    do_helper = (
        _ask_yes_no("   Install passwordless DRM helper for Sidecar hooks?", True, input_fn, output_fn)
        if needs_helper
        else False
    )
    do_app = _ask_yes_no("   Install Sidecar apps into Sunshine apps.json?", True, input_fn, output_fn)
    do_recovery = _ask_yes_no("   Install sleep/resume lockout safeguard?", True, input_fn, output_fn)

    do_gnome_frac = False
    if de == "gnome":
        frac_on, _ = check_gnome_fractional_scaling()
        if not frac_on:
            do_gnome_frac = _ask_yes_no(
                "   Enable GNOME fractional scaling (`scale-monitor-framebuffer`)?",
                True,
                input_fn,
                output_fn,
            )

    plan = WizardPlan(
        preset=chosen_preset,
        position=chosen_pos,
        rotate=chosen_rot,
        scale=chosen_scale,
        hdr=chosen_hdr,
        audio=chosen_audio,
        virtual_backend=chosen_vb,
        tune_profile="" if chosen_tune == "none" else chosen_tune,
        install_helper=do_helper,
        install_app=do_app,
        install_recovery=do_recovery,
        enable_gnome_frac=do_gnome_frac,
    )

    output_fn("\n4. Summary:")
    output_fn(
        f"   preset={plan.preset}, position={plan.position}, rotate={plan.rotate}, "
        f"scale={plan.scale}, hdr={'on' if plan.hdr else 'off'}, audio={plan.audio}, "
        f"virtual_backend={plan.virtual_backend}"
    )
    if plan.tune_profile:
        output_fn(f"   Sunshine tune profile: {plan.tune_profile}")

    apply_now = _ask_yes_no(
        "   Apply this configuration now?" if not dry_run else "   Run dry-run preview?",
        True,
        input_fn,
        output_fn,
    )
    if not apply_now:
        output_fn("Wizard cancelled — no changes made.")
        return plan

    # Apply configuration
    cfg.preset = plan.preset
    cfg.position = plan.position
    cfg.rotate = plan.rotate
    cfg.scale = plan.scale
    cfg.hdr = plan.hdr
    cfg.audio = plan.audio
    cfg.virtual_backend = plan.virtual_backend
    svc = detect_sunshine_service(cfg.sunshine_service)
    cfg.sunshine_service = svc

    updates: dict[str, str] = {"capture": "kms", "encoder": gpu.encoder}
    if gpu.render_node and gpu.encoder == "vaapi":
        updates["adapter_name"] = gpu.render_node
    for act in set_sunshine_keys(cfg.resolved_sunshine_conf(), updates, dry_run=dry_run):
        output_fn(f"  - {act}")

    if plan.tune_profile:
        prof, t_acts = apply_tune_profile(
            cfg.resolved_sunshine_conf(), plan.tune_profile, gpu, dry_run=dry_run
        )
        output_fn(f"  - Applied Sunshine tune profile '{prof.id}' ({len(t_acts)} keys)")

    dropin = configure_vaapi_dropin(svc, gpu, dry_run=dry_run)
    if dropin:
        output_fn(f"  - VAAPI drop-in: {dropin}")

    if de == "gnome":
        paths = configure_gnome_cursor_fix(dry_run=dry_run)
        output_fn(f"  - GNOME cursor fix: {', '.join(str(p) for p in paths)}")
        if plan.enable_gnome_frac:
            fcmds = enable_gnome_fractional_scaling(dry_run=dry_run)
            for fc in fcmds:
                output_fn(f"  - GNOME fractional scaling: {fc}")

    if plan.install_helper:
        hcmds = install_drm_helper(getpass.getuser(), dry_run=dry_run)
        for hc in hcmds:
            output_fn(f"  - DRM helper: {hc}")

    if plan.install_recovery:
        moonpad_bin = shutil.which("moonpad") or "moonpad"
        rcmds = install_sleep_recovery(moonpad_bin, dry_run=dry_run)
        for rc in rcmds:
            output_fn(f"  - Sleep safeguard: {rc}")

    if plan.install_app:
        moonpad_bin = shutil.which("moonpad") or "moonpad"
        upsert_moonpad_apps(
            cfg.resolved_sunshine_apps(),
            moonpad_bin=moonpad_bin,
            preset=cfg.preset,
            position=cfg.position,
            scale=cfg.scale,
            rotate=cfg.rotate,
            hdr=cfg.hdr,
            audio=cfg.audio,
            dry_run=dry_run,
        )
        output_fn(f"  - Installed Sidecar apps in {cfg.resolved_sunshine_apps()}")

    if not dry_run:
        saved = cfg.save()
        output_fn(f"  - Saved config: {saved}")
    else:
        output_fn("  [dry-run] Would save ~/.config/moonpad/config.json")

    bin_path, has_caps = check_sunshine_kms_caps()
    if bin_path and not has_caps:
        output_fn(
            f"\nNote: Grant KMS capability to Sunshine once:\n"
            f"  sudo setcap cap_sys_admin,cap_sys_nice+p {bin_path}"
        )

    # Final doctor summary
    checks = run_doctor(cfg)
    fails = sum(1 for c in checks if c.status == "FAIL")
    warns = sum(1 for c in checks if c.status == "WARN")
    output_fn(f"\nDoctor summary: {len(checks)} checks ({fails} fail, {warns} warn). Run `moonpad doctor` for details.")
    return plan
