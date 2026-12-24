"""MoonPad CLI entry point."""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import shlex
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from moonpad import __version__
from moonpad.audio_input import (
    VALID_AUDIO_MODES,
    AudioError,
    apply_audio_routing,
    detect_audio_backend,
    list_audio_sinks,
    restore_audio_routing,
    set_default_sink,
)
from moonpad.completion import generate_completion
from moonpad.config import MoonpadConfig, RuntimeState
from moonpad.doctor import run_doctor
from moonpad.edid import edid_to_base64, parse_edid
from moonpad.hardware import (
    check_gnome_fractional_scaling,
    detect_desktop_environment,
    detect_gpu_encoder,
    discover_drm_connectors,
    enable_gnome_fractional_scaling,
    estimate_primary_logical_dpi,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.layout import (
    VALID_POSITIONS,
    VALID_ROTATIONS,
    LayoutError,
    select_layout_backend,
)
from moonpad.presets import (
    compute_auto_scale,
    list_presets,
    parse_scale_arg,
    resolve_client_preset,
    resolve_preset,
)
from moonpad.profiles import (
    custom_presets_from_config,
    delete_custom_preset,
    delete_profile,
    list_profiles,
    resolve_profile,
    save_custom_preset,
    save_profile,
)
from moonpad.safeguard import (
    check_stale_session,
    confirm_or_rollback,
    install_sleep_recovery,
    remove_sleep_recovery,
    sleep_recovery_installed,
)
from moonpad.sunshine import (
    apply_tune_profile,
    check_sunshine_kms_caps,
    configure_gnome_cursor_fix,
    configure_vaapi_dropin,
    detect_sunshine_service,
    list_tune_profiles,
    probe_sunshine_output_name,
    read_sunshine_conf,
    remove_moonpad_apps,
    resolve_sunshine_output_value,
    restart_sunshine,
    set_sunshine_keys,
    sunshine_service_active,
    tailscale_ipv4,
    upsert_moonpad_apps,
)
from moonpad.tray import run_tray
from moonpad.tui import TuiActions, TuiController, run_tui
from moonpad.usb import (
    UsbError,
    build_iproxy_commands,
    discover_usb_interfaces,
    inspect_usb_status,
    start_android_adb_reverse,
    stop_android_adb_reverse,
)
from moonpad.virtual_display import (
    VirtualDisplayError,
    install_drm_helper,
    select_virtual_backend,
)
from moonpad.watch import (
    WatchCallbacks,
    install_watch_service,
    remove_watch_service,
    run_watch_loop,
    watch_service_installed,
)
from moonpad.web import DEFAULT_WEB_PORT, WebActions, run_web_server
from moonpad.wizard import run_wizard


def _supports_color() -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


def _badge(status: str, color: bool = True) -> str:
    if not color:
        return f"[{status:4s}]"
    codes = {
        "PASS": "\033[32m[PASS]\033[0m",
        "WARN": "\033[33m[WARN]\033[0m",
        "FAIL": "\033[31m[FAIL]\033[0m",
        "INFO": "\033[36m[INFO]\033[0m",
    }
    return codes.get(status, f"[{status}]")


def _cmd_presets(_args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    print("Available tablet & iPad display presets:\n")
    print(f"  {'PRESET ID':<24} {'PRIMARY MODE':<16} {'ASPECT':<9} DESCRIPTION")
    print(f"  {'-' * 24} {'-' * 16} {'-' * 9} {'-' * 45}")
    custom = custom_presets_from_config(cfg)
    for p in list_presets(extra_presets=custom):
        hdr_tag = " [HDR]" if p.hdr_default else ""
        user_tag = " [user]" if p.id in custom else ""
        print(
            f"  {p.id:<24} {p.primary_mode.label:<16} {p.aspect_label:<9} "
            f"{p.display_name}{hdr_tag}{user_tag}"
        )
        extra = ", ".join(m.label for m in p.modes[1:])
        if extra:
            print(f"  {'':<24} {'':<16} {'':<9} Additional modes: {extra}")
    print("\nDynamic & custom options:")
    print("  --preset auto           Auto-match SUNSHINE_CLIENT_WIDTH/HEIGHT/FPS/HDR")
    print("  --preset 2048x1536@60   Custom resolution & refresh rate (supports 4K@120 via DisplayID)")
    print("  --scale auto            Auto-DPI fractional scaling matching your laptop panel")
    return 0


def _cmd_edid(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    if args.inspect_b64:
        raw = base64.b64decode(args.inspect_b64)
        parsed = parse_edid(raw)
        _print_parsed_edid(parsed, len(raw))
        return 0

    if args.inspect_file:
        raw = Path(args.inspect_file).read_bytes()
        parsed = parse_edid(raw)
        _print_parsed_edid(parsed, len(raw))
        return 0

    if not args.spec:
        print("ERROR: Provide a preset/WxH@Hz spec or --inspect-file / --inspect-b64", file=sys.stderr)
        return 2

    preset = resolve_preset(args.spec, extra_presets=custom_presets_from_config(cfg))
    hdr = True if args.hdr else None
    raw = preset.build_edid(hdr=hdr)

    if args.output:
        out_path = Path(args.output)
        out_path.write_bytes(raw)
        print(f"Wrote {len(raw)}-byte EDID for {preset.display_name} -> {out_path}")
        return 0

    if args.base64:
        print(edid_to_base64(raw))
        return 0

    parsed = parse_edid(raw)
    print(f"Generated EDID for {preset.display_name} ({preset.id})")
    _print_parsed_edid(parsed, len(raw))
    print(f"\nBase64 ({len(raw)} bytes):")
    print(edid_to_base64(raw))
    return 0


def _print_parsed_edid(parsed, byte_len: int) -> None:
    print(f"  Size:         {byte_len} bytes ({1 + parsed.extension_count} block(s))")
    print(f"  Header OK:    {parsed.valid_header}")
    print(f"  Checksums OK: {parsed.checksums_ok}")
    print(f"  Manufacturer: {parsed.manufacturer} (EDID {parsed.edid_version})")
    print(f"  Monitor Name: {parsed.monitor_name or '(none)'}")
    print(f"  Color Depth:  {parsed.color_depth_bits}-bit | HDR10: {'yes' if parsed.hdr_capable else 'no'}")
    print(f"  Physical:     {parsed.width_cm} cm x {parsed.height_cm} cm")
    print("  Modes:")
    for idx, m in enumerate(parsed.modes):
        pref = " (preferred)" if idx == 0 else ""
        print(
            f"    - {m.width}x{m.height} @ {m.refresh_hz:.2f} Hz "
            f"[{m.pixel_clock_mhz:.2f} MHz, {m.source}]{pref}"
        )


def _cmd_doctor(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    checks = run_doctor(cfg)
    if args.json:
        print(json.dumps([asdict(c) for c in checks], indent=2))
        return 0 if all(c.status != "FAIL" for c in checks) else 1

    use_color = _supports_color() and not args.no_color
    print(f"MoonPad v{__version__} System Doctor\n")
    for c in checks:
        print(f"  {_badge(c.status, use_color)} {c.name:<22} {c.summary}")
        if c.hint:
            print(f"         -> {c.hint}")

    fails = [c for c in checks if c.status == "FAIL"]
    warns = [c for c in checks if c.status == "WARN"]
    print("")
    if fails:
        print(f"Result: {len(fails)} issue(s) need attention, {len(warns)} warning(s).")
        return 1
    if warns:
        print(f"Result: Ready with {len(warns)} warning(s).")
        return 0
    print("Result: All checks passed!")
    return 0


def _resolve_primary_name(cfg: MoonpadConfig) -> str:
    if cfg.primary_display and cfg.primary_display != "auto":
        return cfg.primary_display
    connectors = discover_drm_connectors()
    prim = pick_primary_connector(connectors)
    return prim.name if prim else "eDP-1"


def _resolve_preset_and_hdr(
    spec: str,
    cfg: MoonpadConfig,
    explicit_hdr: bool | None,
):
    custom = custom_presets_from_config(cfg)
    if spec.strip().lower() == "auto":
        fallback = cfg.preset if cfg.preset.lower() != "auto" else "ipad-pro-13"
        preset, client_hdr = resolve_client_preset(fallback=fallback)
        hdr = explicit_hdr if explicit_hdr is not None else (client_hdr or cfg.hdr)
        return preset, hdr

    preset = resolve_preset(spec, extra_presets=custom)
    if explicit_hdr is not None:
        hdr = explicit_hdr
    else:
        hdr = cfg.hdr or preset.hdr_default
    return preset, hdr


def _resolve_effective_scale(
    scale_spec: float | str,
    preset,
    primary_name: str,
    lbackend,
    *,
    dry_run: bool = False,
) -> tuple[float, bool]:
    """Resolve float or 'auto' scale spec into a concrete scale factor. Returns `(scale, was_auto)`."""
    if isinstance(scale_spec, str) and scale_spec.strip().lower() == "auto":
        prim_scale = 1.0
        if not dry_run:
            geom = lbackend.get_output_geometry(primary_name)
            if geom and geom.scale > 0:
                prim_scale = geom.scale
        dpi = estimate_primary_logical_dpi(primary_name, primary_scale=prim_scale)
        return compute_auto_scale(preset, primary_logical_dpi=dpi), True
    return float(scale_spec), False


def _activate_virtual(
    cfg: MoonpadConfig,
    *,
    mode: str,
    preset_spec: str,
    position: str,
    scale: float | str,
    connector: str,
    restart_service: bool,
    non_interactive: bool,
    dry_run: bool,
    rotate: str = "normal",
    hdr: bool | None = None,
    audio: str = "auto",
    slot_name: str = "default",
) -> int:
    slot = (slot_name or "default").strip() or "default"
    preset, use_hdr = _resolve_preset_and_hdr(preset_spec, cfg, hdr)
    primary = _resolve_primary_name(cfg)
    vbackend = select_virtual_backend(cfg.virtual_backend)
    lbackend = select_layout_backend(cfg.layout_backend)
    eff_scale, scale_auto = _resolve_effective_scale(
        scale, preset, primary, lbackend, dry_run=dry_run
    )

    # Preserve original pre-session state when re-applying or adding a second named tablet slot
    existing = RuntimeState.load()
    conf_path = cfg.resolved_sunshine_conf()
    prev_conf = read_sunshine_conf(conf_path)
    existing_sessions = existing.all_sessions()

    if existing.active or existing_sessions:
        prev_output = existing.previous_sunshine_output or primary
        prev_audio = existing.previous_audio_sink
        layout_snapshot = existing.layout_snapshot
    else:
        prev_output = prev_conf.get("output_name", primary)
        prev_audio = ""
        layout_snapshot = {} if dry_run else lbackend.capture_snapshot()

    # Avoid stealing a connector already owned by a *different* named slot
    other_connectors = {
        str(s.get("virtual_connector", ""))
        for sname, s in existing_sessions.items()
        if sname != slot and s.get("virtual_connector")
    }

    extras = []
    if slot != "default":
        extras.append(f"slot={slot}")
    if rotate != "normal":
        extras.append(f"rotate={rotate}")
    if scale_auto:
        extras.append(f"auto-scale={eff_scale:g}x")
    elif abs(eff_scale - 1.0) > 1e-3:
        extras.append(f"scale={eff_scale:g}x")
    if use_hdr:
        extras.append("HDR10")
    extra_str = f" [{', '.join(extras)}]" if extras else ""

    print(
        f">>> Enabling {mode} virtual display: {preset.display_name} "
        f"({preset.primary_mode.label}){extra_str} via {vbackend.name} + {lbackend.name}"
    )

    vres = vbackend.enable(
        preset,
        connector=connector,
        primary_connector=primary,
        dry_run=dry_run,
        non_interactive=non_interactive,
        hdr=use_hdr,
        exclude_connectors=other_connectors,
        slot_name=slot,
    )
    if dry_run:
        for cmd in vres.commands:
            print(f"  [dry-run] {cmd}")
    else:
        lbackend.wait_for_output(vres.connector_name, timeout=3.0)

    if mode == "only":
        lres = lbackend.apply_only(
            primary,
            vres.connector_name,
            preset.primary_mode,
            scale=eff_scale,
            rotate=rotate,
            dry_run=dry_run,
        )
    else:
        lres = lbackend.apply_extend(
            primary,
            vres.connector_name,
            position,
            preset.primary_mode,
            scale=eff_scale,
            rotate=rotate,
            dry_run=dry_run,
            snapshot=layout_snapshot,
        )
    if dry_run:
        for cmd in lres.commands:
            print(f"  [dry-run] {cmd}")

    audio_prev, audio_cmds = apply_audio_routing(audio, dry_run=dry_run)
    if not prev_audio and audio_prev and audio_cmds:
        prev_audio = audio_prev
    if dry_run:
        for cmd in audio_cmds:
            print(f"  [dry-run] {cmd}")

    # Save/update multi-slot RuntimeState so `off [slot]` / `off --all` restores cleanly
    state = RuntimeState(
        primary_output=primary,
        previous_sunshine_output=prev_output,
        previous_audio_sink=prev_audio,
        layout_snapshot=layout_snapshot,
        sessions=dict(existing_sessions),
        extra=dict(vres.extra),
    )
    state.upsert_session(
        slot,
        {
            "mode": mode,
            "preset": preset.id,
            "position": position,
            "rotate": rotate,
            "scale": eff_scale,
            "virtual_backend": vbackend.name,
            "layout_backend": lbackend.name,
            "virtual_connector": vres.connector_name,
            "logical_virtual_output": lres.virtual_output,
            "extra": dict(vres.extra),
        },
    )
    if not dry_run:
        state.save()

    sunshine_out_val = resolve_sunshine_output_value(
        vres.connector_name,
        conf_path=conf_path,
        connectors=None if dry_run else discover_drm_connectors(),
        output_mode=cfg.sunshine_output_mode,
        service=cfg.sunshine_service,
    )
    conf_actions = set_sunshine_keys(
        conf_path,
        {"output_name": sunshine_out_val},
        dry_run=dry_run,
    )
    if dry_run:
        for act in conf_actions:
            print(f"  [dry-run] {act}")

    if restart_service:
        svc = detect_sunshine_service(cfg.sunshine_service)
        svc_cmds = restart_sunshine(svc, enable=True, dry_run=dry_run)
        if dry_run:
            for cmd in svc_cmds:
                print(f"  [dry-run] {cmd}")

    print(
        f">>> Ready! Virtual output '{vres.connector_name}' ({lres.virtual_output}) "
        f"is active in '{mode}' mode (slot='{slot}')."
    )
    return 0


def _deactivate_virtual(
    cfg: MoonpadConfig,
    *,
    restart_service: bool,
    non_interactive: bool,
    dry_run: bool,
    slot_name: str | None = None,
    disable_all: bool = False,
) -> int:
    state = RuntimeState.load()
    primary = state.primary_output or _resolve_primary_name(cfg)
    sessions = state.all_sessions()

    # Determine which slot(s) to tear down
    if disable_all or not slot_name:
        target_slots = list(sessions.keys()) if sessions else []
    else:
        if slot_name not in sessions:
            avail = ", ".join(sessions.keys()) or "(none)"
            raise ValueError(f"No active MoonPad slot named {slot_name!r} (active: {avail}).")
        target_slots = [slot_name]

    closing_all = not sessions or (set(target_slots) >= set(sessions.keys()))

    if closing_all:
        print(f">>> Restoring primary display ({primary}) and tearing down virtual display(s)...")
    else:
        print(f">>> Tearing down virtual display slot(s): {', '.join(target_slots)}...")

    if target_slots:
        for sname in target_slots:
            sinfo = sessions[sname]
            vb = select_virtual_backend(sinfo.get("virtual_backend") or cfg.virtual_backend)
            lb = select_layout_backend(sinfo.get("layout_backend") or cfg.layout_backend)
            vconn = str(sinfo.get("virtual_connector", ""))
            lout = str(sinfo.get("logical_virtual_output", "") or vconn)
            sextra = sinfo.get("extra") if isinstance(sinfo.get("extra"), dict) else {}

            if closing_all:
                lcmds = lb.apply_restore(
                    primary,
                    lout or None,
                    dry_run=dry_run,
                    snapshot=state.layout_snapshot or None,
                )
            else:
                lcmds = lb.apply_restore(primary, lout or None, dry_run=dry_run, snapshot=None)
            if dry_run:
                for cmd in lcmds:
                    print(f"  [dry-run] {cmd}")

            if vconn:
                vcmds = vb.disable(
                    vconn,
                    dry_run=dry_run,
                    non_interactive=non_interactive,
                    extra=sextra,
                )
                if dry_run:
                    for cmd in vcmds:
                        print(f"  [dry-run] {cmd}")
            state.remove_session(sname)
    else:
        # Fallback teardown when state.json wasn't present (e.g. --dry-run or manual cleanup)
        vb = select_virtual_backend(state.virtual_backend or cfg.virtual_backend)
        lb = select_layout_backend(state.layout_backend or cfg.layout_backend)
        virtual_conn = state.virtual_connector
        if not virtual_conn and vb.name in ("drm-edid", "vkms"):
            connectors = discover_drm_connectors()
            guess = pick_virtual_connector(connectors, cfg.connector, primary_name=primary)
            virtual_conn = guess.name if guess else ""

        lcmds = lb.apply_restore(
            primary,
            state.logical_virtual_output or virtual_conn or None,
            dry_run=dry_run,
            snapshot=state.layout_snapshot or None,
        )
        if dry_run:
            for cmd in lcmds:
                print(f"  [dry-run] {cmd}")
        if virtual_conn:
            vcmds = vb.disable(
                virtual_conn,
                dry_run=dry_run,
                non_interactive=non_interactive,
                extra=state.extra,
            )
            if dry_run:
                for cmd in vcmds:
                    print(f"  [dry-run] {cmd}")

    if closing_all:
        if state.previous_audio_sink:
            acmds = restore_audio_routing(state.previous_audio_sink, dry_run=dry_run)
            if dry_run:
                for cmd in acmds:
                    print(f"  [dry-run] {cmd}")

        revert_output = state.previous_sunshine_output or primary
        if revert_output in state.active_connectors():
            revert_output = primary
        conf_actions = set_sunshine_keys(
            cfg.resolved_sunshine_conf(),
            {"output_name": revert_output},
            dry_run=dry_run,
        )
        if dry_run:
            for act in conf_actions:
                print(f"  [dry-run] {act}")

        if restart_service:
            svc = detect_sunshine_service(cfg.sunshine_service)
            if dry_run or sunshine_service_active(svc):
                svc_cmds = restart_sunshine(svc, enable=False, dry_run=dry_run)
                if dry_run:
                    for cmd in svc_cmds:
                        print(f"  [dry-run] {cmd}")

        if not dry_run:
            state.clear()
        print(">>> Virtual display disabled and primary display restored.")
    else:
        if not dry_run:
            state.save()
        remaining = ", ".join(state.all_sessions().keys())
        print(f">>> Slot(s) disabled. Remaining active slots: {remaining}")
    return 0


def _apply_workflow_profile(
    cfg: MoonpadConfig,
    profile_name: str,
    *,
    restart_service: bool = True,
    non_interactive: bool = False,
    dry_run: bool = False,
    slot_name: str = "default",
) -> int:
    prof = resolve_profile(profile_name, cfg)
    print(f">>> Applying workflow profile '{prof.id}': {prof.description}")
    if prof.tune_profile:
        gpu = detect_gpu_encoder()
        _tp, t_actions = apply_tune_profile(
            cfg.resolved_sunshine_conf(),
            prof.tune_profile,
            gpu,
            dry_run=dry_run,
        )
        if dry_run:
            for act in t_actions:
                print(f"  [dry-run] {act}")
    return _activate_virtual(
        cfg,
        mode=prof.mode,
        preset_spec=prof.preset,
        position=prof.position,
        scale=prof.scale,
        rotate=prof.rotate,
        hdr=prof.hdr,
        audio=prof.audio,
        connector=cfg.connector,
        restart_service=restart_service,
        non_interactive=non_interactive,
        dry_run=dry_run,
        slot_name=slot_name,
    )


def _cmd_on(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    if getattr(args, "profile", None):
        return _apply_workflow_profile(
            cfg,
            args.profile,
            restart_service=not args.no_restart,
            non_interactive=False,
            dry_run=args.dry_run,
            slot_name=args.name or "default",
        )
    scale_val = parse_scale_arg(args.scale) if args.scale is not None else cfg.scale
    return _activate_virtual(
        cfg,
        mode="extend",
        preset_spec=args.preset or cfg.preset,
        position=args.position or cfg.position,
        scale=scale_val if scale_val is not None else 1.0,
        rotate=args.rotate or cfg.rotate,
        hdr=args.hdr,
        audio=args.audio or cfg.audio,
        connector=args.connector or cfg.connector,
        restart_service=not args.no_restart,
        non_interactive=False,
        dry_run=args.dry_run,
        slot_name=args.name or "default",
    )


def _cmd_only(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    slot = args.name or "default"
    if getattr(args, "profile", None):
        prof = resolve_profile(args.profile, cfg)
        rc = _activate_virtual(
            cfg,
            mode="only",
            preset_spec=args.preset or prof.preset,
            position=prof.position,
            scale=parse_scale_arg(args.scale) if args.scale is not None else prof.scale,
            rotate=args.rotate or prof.rotate,
            hdr=prof.hdr if args.hdr is None else args.hdr,
            audio=args.audio or prof.audio,
            connector=args.connector or cfg.connector,
            restart_service=not args.no_restart,
            non_interactive=False,
            dry_run=args.dry_run,
            slot_name=slot,
        )
    else:
        scale_val = parse_scale_arg(args.scale) if args.scale is not None else cfg.scale
        rc = _activate_virtual(
            cfg,
            mode="only",
            preset_spec=args.preset or cfg.preset,
            position=cfg.position,
            scale=scale_val if scale_val is not None else 1.0,
            rotate=args.rotate or cfg.rotate,
            hdr=args.hdr,
            audio=args.audio or cfg.audio,
            connector=args.connector or cfg.connector,
            restart_service=not args.no_restart,
            non_interactive=False,
            dry_run=args.dry_run,
            slot_name=slot,
        )
    if rc != 0 or args.dry_run or args.no_confirm:
        return rc

    timeout = (
        args.confirm_timeout
        if args.confirm_timeout is not None
        else cfg.confirm_timeout
    )
    if timeout > 0 and sys.stdin.isatty():
        confirm_or_rollback(
            timeout,
            lambda: _deactivate_virtual(
                cfg,
                restart_service=not args.no_restart,
                non_interactive=False,
                dry_run=False,
                slot_name=slot,
                disable_all=True,
            ),
        )
    return rc


def _cmd_off(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    return _deactivate_virtual(
        cfg,
        restart_service=not args.no_restart,
        non_interactive=False,
        dry_run=args.dry_run,
        slot_name=args.name,
        disable_all=bool(args.all or not args.name),
    )


def _cmd_mirror(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    state = RuntimeState.load()
    if state.active:
        _deactivate_virtual(
            cfg,
            restart_service=False,
            non_interactive=False,
            dry_run=args.dry_run,
            disable_all=True,
        )
    primary = _resolve_primary_name(cfg)
    conf_path = cfg.resolved_sunshine_conf()
    actions = set_sunshine_keys(conf_path, {"output_name": primary}, dry_run=args.dry_run)
    svc = detect_sunshine_service(cfg.sunshine_service)
    svc_cmds = restart_sunshine(svc, enable=True, dry_run=args.dry_run)
    if args.dry_run:
        for line in actions + svc_cmds:
            print(f"  [dry-run] {line}")
    print(f">>> Sunshine configured to mirror primary display ({primary}).")
    return 0


def _cmd_setup(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    spec = args.preset or cfg.preset
    if spec.strip().lower() == "auto":
        cfg.preset = "auto"
    else:
        preset = resolve_preset(spec)
        cfg.preset = preset.id

    if args.position:
        cfg.position = args.position
    if args.rotate:
        cfg.rotate = args.rotate
    if args.scale is not None:
        parsed_scale = parse_scale_arg(args.scale)
        if parsed_scale is not None:
            cfg.scale = parsed_scale
    if args.hdr is not None:
        cfg.hdr = args.hdr
    if args.audio:
        cfg.audio = args.audio
    if args.connector:
        cfg.connector = args.connector
    if args.virtual_backend:
        cfg.virtual_backend = args.virtual_backend
    if args.layout_backend:
        cfg.layout_backend = args.layout_backend
    if args.sunshine_output_mode:
        cfg.sunshine_output_mode = args.sunshine_output_mode

    de = detect_desktop_environment()
    gpu = detect_gpu_encoder()
    svc = detect_sunshine_service(cfg.sunshine_service)
    cfg.sunshine_service = svc

    print(f">>> Configuring MoonPad (DE={de}, GPU={gpu.vendor}/{gpu.encoder}, preset={cfg.preset})")

    updates: dict[str, str] = {
        "capture": "kms",
        "encoder": gpu.encoder,
    }
    if gpu.render_node and gpu.encoder == "vaapi":
        updates["adapter_name"] = gpu.render_node

    conf_actions = set_sunshine_keys(cfg.resolved_sunshine_conf(), updates, dry_run=args.dry_run)
    for act in conf_actions:
        print(f"  - {act}")

    dropin = configure_vaapi_dropin(svc, gpu, dry_run=args.dry_run)
    if dropin:
        print(f"  - VAAPI systemd drop-in: {dropin}")

    if de == "gnome":
        paths = configure_gnome_cursor_fix(dry_run=args.dry_run)
        print(f"  - GNOME KMS software cursor fix: {', '.join(str(p) for p in paths)}")
        want_frac = args.enable_fractional_scaling or (
            cfg.scale == "auto"
            or (isinstance(cfg.scale, (int, float)) and abs(float(cfg.scale) - round(float(cfg.scale))) > 1e-3)
        )
        if want_frac:
            frac_on, _ = check_gnome_fractional_scaling()
            if not frac_on:
                fcmds = enable_gnome_fractional_scaling(dry_run=args.dry_run)
                for fc in fcmds:
                    print(f"  - GNOME fractional scaling: {fc}")

    if args.install_helper:
        user = getpass.getuser()
        hcmds = install_drm_helper(user, dry_run=args.dry_run)
        for cmd in hcmds:
            print(f"  - helper: {cmd}")

    if args.install_recovery:
        moonpad_bin = shutil.which("moonpad") or "moonpad"
        rcmds = install_sleep_recovery(moonpad_bin, dry_run=args.dry_run)
        for cmd in rcmds:
            print(f"  - recovery: {cmd}")

    if args.install_app:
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
            dry_run=args.dry_run,
        )
        print(f"  - Installed Sidecar apps in {cfg.resolved_sunshine_apps()}")

    if not args.dry_run:
        saved = cfg.save()
        print(f"  - Saved MoonPad config: {saved}")
    else:
        print("  [dry-run] Would save ~/.config/moonpad/config.json")

    bin_path, has_caps = check_sunshine_kms_caps()
    if bin_path and not has_caps:
        print(
            f"\nNote: Sunshine does not yet have cap_sys_admin. Run once:\n"
            f"  sudo setcap cap_sys_admin,cap_sys_nice+p {bin_path}"
        )

    print("\nSetup complete! Run `moonpad doctor` to verify everything.")
    return 0


def _cmd_wizard(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    run_wizard(cfg, dry_run=args.dry_run)
    return 0


def _cmd_install_app(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    apps_path = cfg.resolved_sunshine_apps()
    if args.remove:
        removed = remove_moonpad_apps(apps_path, dry_run=args.dry_run)
        if removed:
            print(f">>> Removed MoonPad entries from {apps_path}")
        else:
            print(f">>> No MoonPad entries found in {apps_path}")
        return 0

    spec = args.preset or cfg.preset
    if spec.strip().lower() == "auto":
        preset_id = "auto"
        preset_desc = "Auto-match Moonlight client (SUNSHINE_CLIENT_*)"
    else:
        preset = resolve_preset(spec)
        preset_id = preset.id
        preset_desc = f"{preset.display_name} ({preset.primary_mode.label})"

    position = args.position or cfg.position
    rotate = args.rotate or cfg.rotate
    scale = parse_scale_arg(args.scale) if args.scale is not None else cfg.scale
    hdr = cfg.hdr if args.hdr is None else args.hdr
    audio = args.audio or cfg.audio
    moonpad_bin = shutil.which("moonpad") or str(Path.home() / ".local" / "bin" / "moonpad")

    upsert_moonpad_apps(
        apps_path,
        moonpad_bin=moonpad_bin,
        preset=preset_id,
        position=position,
        scale=scale if scale is not None else 1.0,
        rotate=rotate,
        hdr=hdr,
        audio=audio,
        dry_run=args.dry_run,
    )
    print(f">>> Installed 'MoonPad Extended' and 'MoonPad Tablet Only' in {apps_path}")
    print(
        f"    Preset: {preset_desc}, position: {position}, rotate: {rotate}, "
        f"scale: {scale}, hdr: {'on' if hdr else 'off'}, audio: {audio}"
    )

    vbackend = select_virtual_backend(cfg.virtual_backend)
    if vbackend.name in ("drm-edid", "vkms"):
        connectors = discover_drm_connectors()
        prim = pick_primary_connector(connectors, cfg.primary_display)
        virt = pick_virtual_connector(
            connectors,
            cfg.connector,
            primary_name=prim.name if prim else None,
        )
        if virt:
            set_sunshine_keys(
                cfg.resolved_sunshine_conf(),
                {"output_name": virt.name},
                dry_run=args.dry_run,
            )
            print(f"    Set Sunshine output_name = {virt.name}")
            print(
                "    Tip: Run `moonpad setup --install-helper` so Sunshine can toggle the "
                "virtual connector without prompting for a sudo password."
            )
    elif vbackend.name == "hyprland":
        hypr_out = "MOONPAD-1" if cfg.connector in ("", "auto") else cfg.connector
        set_sunshine_keys(
            cfg.resolved_sunshine_conf(),
            {"output_name": hypr_out},
            dry_run=args.dry_run,
        )
        print(f"    Set Sunshine output_name = {hypr_out}")
    return 0


def _cmd_hook(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    if args.hook_action == "start":
        scale_val = parse_scale_arg(args.scale) if args.scale is not None else cfg.scale
        return _activate_virtual(
            cfg,
            mode=args.mode,
            preset_spec=args.preset or cfg.preset,
            position=args.position or cfg.position,
            scale=scale_val if scale_val is not None else 1.0,
            rotate=args.rotate or cfg.rotate,
            hdr=True if args.hdr else None,
            audio=args.audio or cfg.audio,
            connector=args.connector or cfg.connector,
            restart_service=False,  # Never restart Sunshine from inside Sunshine prep-cmd!
            non_interactive=True,
            dry_run=args.dry_run,
        )
    if args.hook_action == "stop":
        return _deactivate_virtual(
            cfg,
            restart_service=False,
            non_interactive=True,
            dry_run=args.dry_run,
            disable_all=True,
        )
    return 2


def _cmd_tune(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    if args.probe_output:
        connectors = discover_drm_connectors()
        prim = pick_primary_connector(connectors, cfg.primary_display)
        virt = pick_virtual_connector(
            connectors, cfg.connector, primary_name=prim.name if prim else None
        )
        target = virt.name if virt else (cfg.connector if cfg.connector != "auto" else "HDMI-A-1")
        svc = detect_sunshine_service(cfg.sunshine_service)
        probe = probe_sunshine_output_name(
            target,
            conf_path=cfg.resolved_sunshine_conf(),
            connectors=connectors,
            output_mode=cfg.sunshine_output_mode,
            service=svc,
        )
        print("Sunshine Output Name Probe\n")
        print(f"  Connector:   {probe.connector_name}")
        print(f"  Configured:  {probe.configured_value}")
        print(f"  Recommended: {probe.recommended_value} (source={probe.source})")
        if probe.kms_index is not None:
            print(f"  KMS Index:   {probe.kms_index}")
        print(f"  Notes:       {probe.notes}")
        if args.apply:
            acts = set_sunshine_keys(
                cfg.resolved_sunshine_conf(),
                {"output_name": probe.recommended_value},
                dry_run=args.dry_run,
            )
            for act in acts:
                print(f"  {'[dry-run] ' if args.dry_run else ''}{act}")
        return 0

    action = args.tune_action or "list"
    if action == "list":
        print("Available Sunshine quality & latency tuning profiles:\n")
        print(f"  {'PROFILE':<12} {'TITLE':<30} RECOMMENDED MOONLIGHT BITRATE")
        print(f"  {'-' * 12} {'-' * 30} {'-' * 42}")
        for p in list_tune_profiles():
            print(f"  {p.id:<12} {p.title:<30} {p.moonlight_bitrate_hint}")
            print(f"  {'':<12} {p.description}")
        print("\nApply with: moonpad tune apply <profile>")
        return 0

    if action == "apply":
        gpu = detect_gpu_encoder()
        prof, actions = apply_tune_profile(
            cfg.resolved_sunshine_conf(),
            args.profile,
            gpu,
            dry_run=args.dry_run,
        )
        print(f">>> Applying Sunshine tune profile '{prof.id}' ({prof.title}) for {gpu.vendor}/{gpu.encoder}:")
        for act in actions:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{act}")
        print(f"    Moonlight tip: {prof.moonlight_bitrate_hint}")
        if not args.no_restart:
            svc = detect_sunshine_service(cfg.sunshine_service)
            svc_cmds = restart_sunshine(svc, enable=False, dry_run=args.dry_run)
            if args.dry_run:
                for sc in svc_cmds:
                    print(f"  [dry-run] {sc}")
        return 0

    return 2


def _cmd_status(_args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    state = RuntimeState.load()
    sessions = state.all_sessions()
    svc = detect_sunshine_service(cfg.sunshine_service)
    active = sunshine_service_active(svc)
    conf = read_sunshine_conf(cfg.resolved_sunshine_conf())
    connectors = discover_drm_connectors()
    ts_ip = tailscale_ipv4()
    usb_ifaces = discover_usb_interfaces()
    stale = check_stale_session(state, connectors)

    print(f"MoonPad v{__version__} Status\n")
    if sessions:
        print(f"  Session:    ACTIVE ({len(sessions)} slot(s))")
        for sname, sinfo in sessions.items():
            print(
                f"    - [{sname}] mode={sinfo.get('mode')} | preset={sinfo.get('preset')} | "
                f"virtual={sinfo.get('virtual_connector')} [{sinfo.get('virtual_backend')}]"
            )
        if stale.stale:
            print(f"  WARNING:    Stale session detected — {stale.reason} Run `moonpad off`.")
    else:
        print("  Session:    inactive")

    scale_str = "auto" if cfg.scale == "auto" else f"{float(cfg.scale):g}"
    print(
        f"  Defaults:   preset={cfg.preset}, position={cfg.position}, rotate={cfg.rotate}, "
        f"scale={scale_str}, hdr={'on' if cfg.hdr else 'off'}, audio={cfg.audio}"
    )
    print(
        f"  Sunshine:   {svc} ({'active' if active else 'inactive'}) | "
        f"capture={conf.get('capture', 'default')} | "
        f"encoder={conf.get('encoder', 'default')} | "
        f"output={conf.get('output_name', 'default')}"
    )
    print(
        f"  Services:   safeguard={'installed' if sleep_recovery_installed() else 'not installed'} | "
        f"usb-watch={'installed' if watch_service_installed() else 'not installed'}"
    )
    if usb_ifaces:
        usb_str = ", ".join(f"{i.name}={i.ipv4 or 'no-ip'} ({i.kind})" for i in usb_ifaces)
        print(f"  USB Wired:  {usb_str}")
    if ts_ip:
        print(f"  Tailscale:  {ts_ip} (Web UI: https://{ts_ip}:47990)")

    print("  Connectors:")
    for c in connectors:
        tags = []
        if c.is_internal:
            tags.append("internal")
        if c.is_vkms:
            tags.append("vkms")
        tag_str = f" ({', '.join(tags)})" if tags else ""
        print(f"    - {c.name:<12} {c.status:<12} [{c.card}]{tag_str}")
    return 0


def _cmd_usb(args: argparse.Namespace, _cfg: MoonpadConfig) -> int:
    action = args.usb_action or "status"
    if action == "status":
        st = inspect_usb_status()
        print("MoonPad Wired USB-C Status\n")
        if st.interfaces:
            print("  USB Network Interfaces (recommended — carries full TCP+UDP Moonlight streams):")
            for iface in st.interfaces:
                ip_txt = iface.ipv4 or "(no IPv4 yet)"
                print(f"    - {iface.name:<14} {ip_txt:<16} [{iface.kind} / {iface.driver}]")
                if iface.ipv4:
                    print(f"      -> In Moonlight, add PC manually using IP: {iface.ipv4}")
        else:
            print("  USB Network Interfaces: none detected")
            print("    - iPad/iOS: Enable USB Personal Hotspot or use a USB-C Ethernet adapter")
            print("    - Android:  Enable Settings -> USB Tethering (RNDIS/NCM)")

        print(
            f"\n  ADB (Android):   {'available' if st.has_adb else 'not installed'}"
            + (f" | devices: {', '.join(st.adb_devices)}" if st.adb_devices else " | no devices")
        )
        print(
            f"  iOS Tools:       iproxy={'yes' if st.has_iproxy else 'no'}, "
            f"idevice_id={'yes' if st.has_idevice_id else 'no'}"
            + (f" | devices: {', '.join(st.ios_devices)}" if st.ios_devices else "")
        )
        return 0

    if action == "start":
        if args.ios:
            cmds = build_iproxy_commands(udid=args.serial)
            print(">>> iPadOS USB TCP tunnel commands (note: USB Tethering / USB-C Ethernet is recommended for UDP video):")
            for cmd in cmds:
                print(f"  {'[dry-run] ' if args.dry_run else ''}{shlex.join(cmd)}")
            if not args.dry_run and not shutil.which("iproxy"):
                raise UsbError("`iproxy` not found. Install `libusbmuxd-tools` (`usbmuxd`).")
            return 0

        cmds = start_android_adb_reverse(serial=args.serial, dry_run=args.dry_run)
        for cmd in cmds:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        print(">>> Android USB TCP port forwarding configured (connect Moonlight to 127.0.0.1 or use USB Tethering for UDP).")
        return 0

    if action == "stop":
        cmds = stop_android_adb_reverse(serial=args.serial, dry_run=args.dry_run)
        for cmd in cmds:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        print(">>> Cleared Android USB port forwards.")
        return 0

    return 2


def _cmd_audio(args: argparse.Namespace, _cfg: MoonpadConfig) -> int:
    action = args.audio_action or "list"
    be = detect_audio_backend()
    if action == "list":
        print(f"Audio backend: {be}")
        sinks = list_audio_sinks(backend=be)
        if not sinks:
            print("  No audio sinks detected.")
            return 0
        for s in sinks:
            mark = "*" if s.is_default else " "
            sun = " [sunshine]" if s.is_sunshine else ""
            print(f"  {mark} {s.id:<6} {s.description}{sun}")
        return 0

    if action == "set":
        cmds = set_default_sink(args.target, backend=be, dry_run=args.dry_run)
        for cmd in cmds:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        return 0

    if action == "route":
        _prev, cmds = apply_audio_routing(args.mode, dry_run=args.dry_run, backend=be)
        if not cmds:
            print(f">>> Audio routing '{args.mode}': no sink change required.")
        else:
            for cmd in cmds:
                print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        return 0

    return 2


def _cmd_safeguard(args: argparse.Namespace, _cfg: MoonpadConfig) -> int:
    action = args.safeguard_action or "status"
    if action == "status":
        installed = sleep_recovery_installed()
        print(f"Sleep/Resume Lockout Safeguard: {'INSTALLED' if installed else 'not installed'}")
        if not installed:
            print("  Run `moonpad safeguard install` to automatically restore primary display on sleep/wake.")
        return 0
    if action == "install":
        moonpad_bin = shutil.which("moonpad") or "moonpad"
        cmds = install_sleep_recovery(moonpad_bin, dry_run=args.dry_run)
        for cmd in cmds:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        print(">>> Sleep/resume lockout safeguard installed.")
        return 0
    if action == "remove":
        cmds = remove_sleep_recovery(dry_run=args.dry_run)
        for cmd in cmds:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        print(">>> Sleep/resume lockout safeguard removed.")
        return 0
    return 2


def _cmd_watch(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    action = args.watch_action or "status"
    if action == "status":
        installed = watch_service_installed()
        print(f"USB Plug-and-Play Watch Service: {'INSTALLED' if installed else 'not installed'}")
        if not installed:
            print("  Run `moonpad watch install` to auto-attach/detach when a USB-C tablet connects.")
        return 0
    if action == "install":
        moonpad_bin = shutil.which("moonpad") or "moonpad"
        cmds = install_watch_service(moonpad_bin, dry_run=args.dry_run)
        for cmd in cmds:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        print(">>> USB plug-and-play watch service installed.")
        return 0
    if action == "remove":
        cmds = remove_watch_service(dry_run=args.dry_run)
        for cmd in cmds:
            print(f"  {'[dry-run] ' if args.dry_run else ''}{cmd}")
        print(">>> USB plug-and-play watch service removed.")
        return 0
    if action == "run":
        callbacks = WatchCallbacks(
            on_attach=lambda _kind: _activate_virtual(
                cfg,
                mode="extend",
                preset_spec=cfg.preset,
                position=cfg.position,
                scale=cfg.scale,
                rotate=cfg.rotate,
                hdr=cfg.hdr,
                audio=cfg.audio,
                connector=cfg.connector,
                restart_service=True,
                non_interactive=True,
                dry_run=args.dry_run,
            ),
            on_detach=lambda: _deactivate_virtual(
                cfg,
                restart_service=True,
                non_interactive=True,
                dry_run=args.dry_run,
                disable_all=True,
            ),
            on_recover=lambda _reason: _deactivate_virtual(
                cfg,
                restart_service=False,
                non_interactive=True,
                dry_run=args.dry_run,
                disable_all=True,
            ),
        )
        return run_watch_loop(
            cfg,
            callbacks,
            interval=args.interval,
            once=args.once,
            dry_run=args.dry_run,
        )
    return 2


def _cmd_profile(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    action = args.profile_action or "list"
    if action == "list":
        print("Available workflow profiles:\n")
        print(f"  {'PROFILE':<14} {'MODE':<8} {'PRESET':<24} {'LAYOUT':<22} TUNE")
        print(f"  {'-' * 14} {'-' * 8} {'-' * 24} {'-' * 22} {'-' * 10}")
        for p in list_profiles(cfg):
            tag = "" if p.builtin else " [user]"
            layout = f"{p.position}, rot={p.rotate}, s={p.scale}"
            print(f"  {p.id:<14} {p.mode:<8} {p.preset:<24} {layout:<22} {p.tune_profile or '-'}{tag}")
            print(f"  {'':<14} {p.description}")
        print("\nApply with: moonpad profile apply <name>  (or: moonpad on --profile <name>)")
        return 0

    if action == "apply":
        return _apply_workflow_profile(
            cfg,
            args.name,
            restart_service=not args.no_restart,
            non_interactive=False,
            dry_run=args.dry_run,
            slot_name=args.slot or "default",
        )

    if action == "save":
        prof = save_profile(
            cfg,
            args.name,
            mode=args.mode,
            preset=args.preset or cfg.preset,
            position=args.position or cfg.position,
            rotate=args.rotate or cfg.rotate,
            scale=args.scale if args.scale is not None else cfg.scale,
            hdr=cfg.hdr if args.hdr is None else args.hdr,
            audio=args.audio or cfg.audio,
            tune_profile=args.tune or "",
            description=args.description or "",
            dry_run=args.dry_run,
        )
        prefix = "[dry-run] Would save" if args.dry_run else ">>> Saved"
        print(
            f"{prefix} workflow profile '{prof.id}' "
            f"(mode={prof.mode}, preset={prof.preset}, pos={prof.position}, rot={prof.rotate}, scale={prof.scale})"
        )
        return 0

    if action == "delete":
        removed = delete_profile(cfg, args.name, dry_run=args.dry_run)
        if removed:
            print(f">>> Deleted user profile '{args.name}'.")
        else:
            print(f">>> No user-defined profile named '{args.name}' found (built-ins cannot be deleted).")
        return 0

    if action == "save-preset":
        spec = args.resolution.strip().lower()
        parts = spec.split("@")
        dims = parts[0].split("x")
        if len(dims) != 2:
            raise ValueError(f"Expected WxH[@Hz] resolution, got {args.resolution!r}")
        w, h = int(dims[0]), int(dims[1])
        hz = int(parts[1]) if len(parts) == 2 else 60
        preset = save_custom_preset(
            cfg,
            args.id,
            w,
            h,
            hz,
            diagonal_inches=args.diagonal,
            hdr_default=bool(args.hdr),
            display_name=args.label or "",
            dry_run=args.dry_run,
        )
        prefix = "[dry-run] Would save" if args.dry_run else ">>> Saved"
        print(f"{prefix} custom preset '{preset.id}' ({preset.primary_mode.label}, {preset.diagonal_inches:g}\")")
        return 0

    if action == "delete-preset":
        removed = delete_custom_preset(cfg, args.id, dry_run=args.dry_run)
        if removed:
            print(f">>> Deleted custom preset '{args.id}'.")
        else:
            print(f">>> No user custom preset named '{args.id}' found.")
        return 0

    return 2


def _cmd_web(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    actions = WebActions(
        enable_extend=lambda b: (
            _activate_virtual(
                cfg,
                mode="extend",
                preset_spec=str(b.get("preset") or cfg.preset),
                position=str(b.get("position") or cfg.position),
                scale=b["scale"] if b.get("scale") is not None else cfg.scale,
                rotate=str(b.get("rotate") or cfg.rotate),
                hdr=bool(b["hdr"]) if "hdr" in b else cfg.hdr,
                audio=str(b.get("audio") or cfg.audio),
                connector=cfg.connector,
                restart_service=True,
                non_interactive=True,
                dry_run=False,
                slot_name=str(b.get("name") or "default"),
            ),
            f"Extended display active ({b.get('preset', cfg.preset)}).",
        )[1],
        enable_only=lambda b: (
            _activate_virtual(
                cfg,
                mode="only",
                preset_spec=str(b.get("preset") or cfg.preset),
                position=str(b.get("position") or cfg.position),
                scale=b["scale"] if b.get("scale") is not None else cfg.scale,
                rotate=str(b.get("rotate") or cfg.rotate),
                hdr=bool(b["hdr"]) if "hdr" in b else cfg.hdr,
                audio=str(b.get("audio") or cfg.audio),
                connector=cfg.connector,
                restart_service=True,
                non_interactive=True,
                dry_run=False,
                slot_name=str(b.get("name") or "default"),
            ),
            f"Tablet-only display active ({b.get('preset', cfg.preset)}).",
        )[1],
        enable_mirror=lambda: (
            _cmd_mirror(argparse.Namespace(dry_run=False), cfg),
            "Mirroring primary display.",
        )[1],
        disable=lambda b: (
            _deactivate_virtual(
                cfg,
                restart_service=True,
                non_interactive=True,
                dry_run=False,
                slot_name=str(b["name"]) if b.get("name") and b.get("name") != "default" else None,
                disable_all=not (b.get("name") and b.get("name") != "default"),
            ),
            "Virtual display disabled; primary restored.",
        )[1],
        apply_profile=lambda name: (
            _apply_workflow_profile(cfg, name, restart_service=True, non_interactive=True, dry_run=False),
            f"Applied workflow profile '{name}'.",
        )[1],
        apply_tune=lambda prof: (
            apply_tune_profile(cfg.resolved_sunshine_conf(), prof, detect_gpu_encoder(), dry_run=False),
            f"Applied Sunshine tune profile '{prof}'.",
        )[1],
        save_config=lambda b: _web_save_config(cfg, b),
    )
    return run_web_server(
        cfg,
        actions,
        host=args.host,
        port=args.port,
        lan=args.lan,
        pin=args.pin or "",
    )


def _web_save_config(cfg: MoonpadConfig, body: dict) -> str:
    if body.get("preset"):
        cfg.preset = str(body["preset"])
    if body.get("position") in VALID_POSITIONS:
        cfg.position = str(body["position"])
    if body.get("rotate") in VALID_ROTATIONS:
        cfg.rotate = str(body["rotate"])
    if body.get("scale") is not None:
        parsed = parse_scale_arg(body["scale"])
        if parsed is not None:
            cfg.scale = parsed
    if "hdr" in body:
        cfg.hdr = bool(body["hdr"])
    if body.get("audio") in VALID_AUDIO_MODES:
        cfg.audio = str(body["audio"])
    path = cfg.save()
    return f"Saved defaults to {path}"


def _cmd_completion(args: argparse.Namespace, _cfg: MoonpadConfig) -> int:
    print(generate_completion(args.shell), end="")
    return 0


def _cmd_ui(_args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    def _do_extend(ctrl: TuiController) -> str:
        _activate_virtual(
            cfg,
            mode="extend",
            preset_spec=ctrl.preset,
            position=ctrl.position,
            scale=ctrl.scale,
            rotate=ctrl.rotate,
            hdr=ctrl.hdr,
            audio=ctrl.audio,
            connector=cfg.connector,
            restart_service=True,
            non_interactive=False,
            dry_run=False,
        )
        return f"Extended display active ({ctrl.preset}, {ctrl.position}, rot={ctrl.rotate})."

    def _do_only(ctrl: TuiController) -> str:
        _activate_virtual(
            cfg,
            mode="only",
            preset_spec=ctrl.preset,
            position=ctrl.position,
            scale=ctrl.scale,
            rotate=ctrl.rotate,
            hdr=ctrl.hdr,
            audio=ctrl.audio,
            connector=cfg.connector,
            restart_service=True,
            non_interactive=False,
            dry_run=False,
        )
        return f"Tablet-only display active ({ctrl.preset}, rot={ctrl.rotate})."

    def _do_mirror(_ctrl: TuiController) -> str:
        ns = argparse.Namespace(dry_run=False)
        _cmd_mirror(ns, cfg)
        return "Mirroring primary display."

    def _do_off(_ctrl: TuiController) -> str:
        _deactivate_virtual(
            cfg, restart_service=True, non_interactive=False, dry_run=False, disable_all=True
        )
        return "Virtual display disabled; primary restored."

    def _do_save(ctrl: TuiController) -> str:
        cfg.preset = ctrl.preset
        cfg.position = ctrl.position
        cfg.rotate = ctrl.rotate
        cfg.scale = ctrl.scale
        cfg.hdr = ctrl.hdr
        cfg.audio = ctrl.audio
        path = cfg.save()
        return f"Saved defaults to {path}"

    return run_tui(
        cfg,
        TuiActions(
            enable_extend=_do_extend,
            enable_only=_do_only,
            enable_mirror=_do_mirror,
            disable=_do_off,
            save_config=_do_save,
        ),
    )


def _cmd_tray(_args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    return run_tray(
        cfg,
        on_extend=lambda c: _activate_virtual(
            c,
            mode="extend",
            preset_spec=c.preset,
            position=c.position,
            scale=c.scale,
            rotate=c.rotate,
            hdr=c.hdr,
            audio=c.audio,
            connector=c.connector,
            restart_service=True,
            non_interactive=True,
            dry_run=False,
        ),
        on_only=lambda c: _activate_virtual(
            c,
            mode="only",
            preset_spec=c.preset,
            position=c.position,
            scale=c.scale,
            rotate=c.rotate,
            hdr=c.hdr,
            audio=c.audio,
            connector=c.connector,
            restart_service=True,
            non_interactive=True,
            dry_run=False,
        ),
        on_mirror=lambda c: _cmd_mirror(argparse.Namespace(dry_run=False), c),
        on_off=lambda c: _deactivate_virtual(
            c, restart_service=True, non_interactive=True, dry_run=False, disable_all=True
        ),
        on_profile=lambda name: _apply_workflow_profile(
            cfg, name, restart_service=True, non_interactive=True, dry_run=False
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="moonpad",
        description="Sidecar for Linux: use your iPad or tablet as a wireless or wired secondary display via Sunshine & Moonlight.",
    )
    parser.add_argument("--version", action="version", version=f"moonpad {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Check system readiness, GPU encoder, DRM connectors, input, and Sunshine")
    p_doc.add_argument("--json", action="store_true", help="Output diagnostics as JSON")
    p_doc.add_argument("--no-color", action="store_true", help="Disable ANSI color output")
    p_doc.set_defaults(func=_cmd_doctor)

    # presets
    p_pre = sub.add_parser("presets", help="List built-in iPad/tablet display presets")
    p_pre.set_defaults(func=_cmd_presets)

    # edid
    p_edid = sub.add_parser("edid", help="Generate, export, or inspect dynamic EDID/DisplayID binaries")
    p_edid.add_argument("spec", nargs="?", help="Preset ID (e.g. ipad-pro-13, 4k-120) or custom WxH@Hz")
    p_edid.add_argument("-o", "--output", help="Write raw EDID binary to a file")
    p_edid.add_argument("--base64", action="store_true", help="Print raw Base64 EDID only")
    p_edid.add_argument("--hdr", action="store_true", help="Include 10-bit BT.2020 + HDR10 static metadata")
    p_edid.add_argument("--inspect-file", help="Inspect an existing EDID .bin file")
    p_edid.add_argument("--inspect-b64", help="Inspect a Base64-encoded EDID string")
    p_edid.set_defaults(func=_cmd_edid)

    # setup
    p_setup = sub.add_parser("setup", help="Configure Sunshine encoder, KMS capture, cursor fix, and defaults")
    p_setup.add_argument("--preset", help="Default preset ID, 'auto', or WxH@Hz")
    p_setup.add_argument("--position", choices=VALID_POSITIONS, help="Default extended display placement")
    p_setup.add_argument("--rotate", choices=VALID_ROTATIONS, help="Default virtual display rotation")
    p_setup.add_argument("--scale", help="Default scale ('auto' for Auto-DPI, or float like 1.5)")
    p_setup.add_argument("--hdr", action=argparse.BooleanOptionalAction, default=None, help="Enable/disable 10-bit HDR10 EDID by default")
    p_setup.add_argument("--audio", choices=VALID_AUDIO_MODES, help="Default audio routing (auto|laptop|tablet)")
    p_setup.add_argument("--connector", help="Force a specific DRM connector (e.g. HDMI-A-1)")
    p_setup.add_argument(
        "--virtual-backend",
        choices=("auto", "drm-edid", "vkms", "native", "gnome-native", "kde-native", "hyprland", "sway"),
        help="Default virtual display backend",
    )
    p_setup.add_argument(
        "--layout-backend",
        choices=("auto", "gnome", "kde", "hyprland", "sway", "niri", "cosmic", "wlr-randr", "x11"),
        help="Default desktop layout backend",
    )
    p_setup.add_argument(
        "--sunshine-output-mode",
        choices=("auto", "name", "index"),
        help="How to write Sunshine output_name (auto, DRM connector name, or numeric KMS index)",
    )
    p_setup.add_argument(
        "--enable-fractional-scaling",
        action="store_true",
        help="Enable GNOME `scale-monitor-framebuffer` experimental feature",
    )
    p_setup.add_argument(
        "--install-helper",
        action="store_true",
        help="Install /usr/local/sbin/moonpad-drm-helper + sudoers rule for passwordless Sidecar hooks",
    )
    p_setup.add_argument(
        "--install-app",
        action="store_true",
        help="Install MoonPad Sidecar app entries into Sunshine apps.json",
    )
    p_setup.add_argument(
        "--install-recovery",
        action="store_true",
        help="Install sleep/resume lockout safeguard service",
    )
    p_setup.add_argument("--dry-run", action="store_true", help="Preview changes without modifying system")
    p_setup.set_defaults(func=_cmd_setup)

    # wizard
    p_wiz = sub.add_parser("wizard", help="Interactive 60-second setup wizard")
    p_wiz.add_argument("--dry-run", action="store_true", help="Preview wizard actions without modifying system")
    p_wiz.set_defaults(func=_cmd_wizard)

    # on
    p_on = sub.add_parser("on", help="Enable extended virtual tablet display and stream it via Sunshine")
    p_on.add_argument("--profile", help="Apply a named workflow profile (e.g. coding, drawing, reading)")
    p_on.add_argument("-p", "--preset", help="Preset ID, 'auto', or custom WxH@Hz")
    p_on.add_argument("--position", choices=VALID_POSITIONS, help="Placement relative to primary display")
    p_on.add_argument("--rotate", choices=VALID_ROTATIONS, help="Virtual display rotation (normal|90|180|270)")
    p_on.add_argument("--scale", help="Display scale ('auto' for Auto-DPI, or 1.0, 1.5, 2.0)")
    p_on.add_argument("--hdr", action=argparse.BooleanOptionalAction, default=None, help="Enable/disable 10-bit HDR10 EDID")
    p_on.add_argument("--audio", choices=VALID_AUDIO_MODES, help="Audio sink routing (auto|laptop|tablet)")
    p_on.add_argument("--name", help="Named virtual display slot for multi-tablet setups (default: 'default')")
    p_on.add_argument("--connector", help="DRM connector or headless output name")
    p_on.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine systemd service")
    p_on.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_on.set_defaults(func=_cmd_on)

    # only
    p_only = sub.add_parser("only", help="Switch to virtual tablet display only (disable laptop screen)")
    p_only.add_argument("--profile", help="Apply a named workflow profile in tablet-only mode")
    p_only.add_argument("-p", "--preset", help="Preset ID, 'auto', or custom WxH@Hz")
    p_only.add_argument("--rotate", choices=VALID_ROTATIONS, help="Virtual display rotation (normal|90|180|270)")
    p_only.add_argument("--scale", help="Display scale ('auto' for Auto-DPI, or float)")
    p_only.add_argument("--hdr", action=argparse.BooleanOptionalAction, default=None, help="Enable/disable 10-bit HDR10 EDID")
    p_only.add_argument("--audio", choices=VALID_AUDIO_MODES, help="Audio sink routing (auto|laptop|tablet)")
    p_only.add_argument("--name", help="Named virtual display slot (default: 'default')")
    p_only.add_argument("--connector", help="DRM connector or headless output name")
    p_only.add_argument(
        "--confirm-timeout",
        type=int,
        help="Seconds to confirm before auto-restoring primary display (0 disables)",
    )
    p_only.add_argument("--no-confirm", action="store_true", help="Skip interactive lockout rollback prompt")
    p_only.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine systemd service")
    p_only.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_only.set_defaults(func=_cmd_only)

    # mirror
    p_mir = sub.add_parser("mirror", help="Stream primary display directly (turn off virtual display if active)")
    p_mir.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_mir.set_defaults(func=_cmd_mirror)

    # off
    p_off = sub.add_parser("off", help="Disable virtual display(s) and restore primary screen")
    p_off.add_argument("name", nargs="?", help="Optional named slot to disable (omit to disable all)")
    p_off.add_argument("--all", action="store_true", help="Disable all active virtual display slots")
    p_off.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine systemd service")
    p_off.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_off.set_defaults(func=_cmd_off)

    # status
    p_st = sub.add_parser("status", help="Show active slots, Sunshine config, USB link, and DRM connectors")
    p_st.set_defaults(func=_cmd_status)

    # install-app
    p_app = sub.add_parser(
        "install-app",
        help="Install one-tap Sidecar apps with auto-attach/detach prep-cmd hooks into Sunshine apps.json",
    )
    p_app.add_argument("-p", "--preset", help="Preset ID, 'auto' (match Moonlight client), or custom WxH@Hz")
    p_app.add_argument("--position", choices=VALID_POSITIONS, help="Placement relative to primary display")
    p_app.add_argument("--rotate", choices=VALID_ROTATIONS, help="Virtual display rotation")
    p_app.add_argument("--scale", help="Display scale ('auto' or float)")
    p_app.add_argument("--hdr", action=argparse.BooleanOptionalAction, default=None, help="Include --hdr in Sunshine hook")
    p_app.add_argument("--audio", choices=VALID_AUDIO_MODES, help="Audio routing mode in Sunshine hook")
    p_app.add_argument("--remove", action="store_true", help="Remove MoonPad entries from apps.json")
    p_app.add_argument("--dry-run", action="store_true", help="Preview without modifying files")
    p_app.set_defaults(func=_cmd_install_app)

    # hook (internal Sunshine prep-cmd entrypoint)
    p_hook = sub.add_parser("hook", help="Non-interactive lifecycle hook called by Sunshine prep-cmd")
    hsub = p_hook.add_subparsers(dest="hook_action", required=True)
    p_hs = hsub.add_parser("start", help="Attach virtual display before stream starts")
    p_hs.add_argument("--mode", choices=("extend", "only"), default="extend")
    p_hs.add_argument("--preset", help="Preset ID, 'auto', or custom WxH@Hz")
    p_hs.add_argument("--position", choices=VALID_POSITIONS)
    p_hs.add_argument("--rotate", choices=VALID_ROTATIONS)
    p_hs.add_argument("--scale", help="Scale ('auto' or float)")
    p_hs.add_argument("--hdr", action="store_true")
    p_hs.add_argument("--audio", choices=VALID_AUDIO_MODES)
    p_hs.add_argument("--connector")
    p_hs.add_argument("--dry-run", action="store_true")
    p_hs.set_defaults(func=_cmd_hook)

    p_he = hsub.add_parser("stop", help="Detach virtual display after stream ends")
    p_he.add_argument("--dry-run", action="store_true")
    p_he.set_defaults(func=_cmd_hook)

    # tune
    p_tune = sub.add_parser("tune", help="Apply Sunshine quality/latency profiles or probe output_name")
    p_tune.add_argument("--probe-output", action="store_true", help="Probe Sunshine output_name connector vs KMS index")
    p_tune.add_argument("--apply", action="store_true", help="Write probed output_name to sunshine.conf")
    p_tune.add_argument("--dry-run", action="store_true", help="Preview without modifying files")
    tsub = p_tune.add_subparsers(dest="tune_action")
    tsub.add_parser("list", help="List available Sunshine tuning profiles")
    p_ta = tsub.add_parser("apply", help="Apply a tuning profile to sunshine.conf")
    p_ta.add_argument("profile", help="Profile ID (reading|promotion|battery|usb)")
    p_ta.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine after tuning")
    p_ta.add_argument("--dry-run", action="store_true")
    p_tune.set_defaults(func=_cmd_tune)

    # usb
    p_usb = sub.add_parser("usb", help="Wired USB-C streaming helpers (USB tethering/Ethernet, adb reverse, iproxy)")
    usub = p_usb.add_subparsers(dest="usb_action")
    usub.add_parser("status", help="Show detected USB tethering IPs, ADB devices, and iOS tools")
    p_us = usub.add_parser("start", help="Configure USB TCP port forwarding (Android adb reverse or iOS iproxy)")
    p_us.add_argument("--android", action="store_true", help="Forward Sunshine ports via adb reverse (default)")
    p_us.add_argument("--ios", action="store_true", help="Show/prepare iPadOS iproxy TCP commands")
    p_us.add_argument("--serial", help="Specific Android serial or iOS UDID")
    p_us.add_argument("--dry-run", action="store_true")
    p_ust = usub.add_parser("stop", help="Remove Android adb reverse port forwards")
    p_ust.add_argument("--serial", help="Specific Android serial")
    p_ust.add_argument("--dry-run", action="store_true")
    p_usb.set_defaults(func=_cmd_usb)

    # audio
    p_aud = sub.add_parser("audio", help="Inspect or switch PipeWire/PulseAudio sinks for MoonPad")
    asub = p_aud.add_subparsers(dest="audio_action")
    asub.add_parser("list", help="List available audio sinks")
    p_aset = asub.add_parser("set", help="Set default audio sink by name or PipeWire node ID")
    p_aset.add_argument("target", help="Sink name (pactl) or node ID (wpctl)")
    p_aset.add_argument("--dry-run", action="store_true")
    p_aroute = asub.add_parser("route", help="Apply MoonPad audio routing policy")
    p_aroute.add_argument("mode", choices=VALID_AUDIO_MODES)
    p_aroute.add_argument("--dry-run", action="store_true")
    p_aud.set_defaults(func=_cmd_audio)

    # safeguard
    p_sg = sub.add_parser("safeguard", help="Manage sleep/resume lockout recovery service for `moonpad only`")
    ssub = p_sg.add_subparsers(dest="safeguard_action")
    ssub.add_parser("status", help="Show sleep/resume safeguard installation status")
    p_sgi = ssub.add_parser("install", help="Install & enable user systemd sleep/resume recovery watcher")
    p_sgi.add_argument("--dry-run", action="store_true")
    p_sgr = ssub.add_parser("remove", help="Disable & remove sleep/resume recovery watcher")
    p_sgr.add_argument("--dry-run", action="store_true")
    p_sg.set_defaults(func=_cmd_safeguard)

    # watch
    p_wt = sub.add_parser("watch", help="Plug-and-play USB-C watch daemon & Sunshine crash recovery")
    wsub = p_wt.add_subparsers(dest="watch_action")
    wsub.add_parser("status", help="Show USB watch service status")
    p_wr = wsub.add_parser("run", help="Run USB-C plug/unplug & crash-recovery loop in foreground")
    p_wr.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds")
    p_wr.add_argument("--once", action="store_true", help="Run a single poll tick and exit")
    p_wr.add_argument("--dry-run", action="store_true")
    p_wi = wsub.add_parser("install", help="Install & enable user systemd moonpad-watch.service")
    p_wi.add_argument("--dry-run", action="store_true")
    p_wrm = wsub.add_parser("remove", help="Disable & remove moonpad-watch.service")
    p_wrm.add_argument("--dry-run", action="store_true")
    p_wt.set_defaults(func=_cmd_watch)

    # profile
    p_prof = sub.add_parser("profile", help="Manage and launch named workflow profiles & custom tablet presets")
    prsub = p_prof.add_subparsers(dest="profile_action")
    prsub.add_parser("list", help="List built-in and user workflow profiles")
    p_pa = prsub.add_parser("apply", help="Apply a workflow profile (display + audio + Sunshine tune)")
    p_pa.add_argument("name", help="Profile name (e.g. coding, drawing, reading, movie, travel)")
    p_pa.add_argument("--slot", help="Optional multi-tablet slot name")
    p_pa.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine")
    p_pa.add_argument("--dry-run", action="store_true")
    p_ps = prsub.add_parser("save", help="Save a custom named workflow profile")
    p_ps.add_argument("name", help="Profile name (lowercase letters, digits, '-' or '_')")
    p_ps.add_argument("--mode", choices=("extend", "only"), default="extend")
    p_ps.add_argument("-p", "--preset", help="Preset ID, 'auto', or WxH@Hz")
    p_ps.add_argument("--position", choices=VALID_POSITIONS)
    p_ps.add_argument("--rotate", choices=VALID_ROTATIONS)
    p_ps.add_argument("--scale", help="'auto' or float")
    p_ps.add_argument("--hdr", action=argparse.BooleanOptionalAction, default=None)
    p_ps.add_argument("--audio", choices=VALID_AUDIO_MODES)
    p_ps.add_argument("--tune", help="Sunshine tune profile (reading|promotion|battery|usb)")
    p_ps.add_argument("--description", help="Short description")
    p_ps.add_argument("--dry-run", action="store_true")
    p_pd = prsub.add_parser("delete", help="Delete a user-defined workflow profile")
    p_pd.add_argument("name")
    p_pd.add_argument("--dry-run", action="store_true")
    p_psp = prsub.add_parser("save-preset", help="Save a named custom tablet display preset")
    p_psp.add_argument("id", help="Custom preset ID (e.g. galaxy-tab-s9)")
    p_psp.add_argument("resolution", help="Resolution spec WxH or WxH@Hz (e.g. 2960x1848@120)")
    p_psp.add_argument("--diagonal", type=float, default=12.0, help="Physical diagonal size in inches (for Auto-DPI)")
    p_psp.add_argument("--hdr", action="store_true", help="Enable HDR10 by default for this preset")
    p_psp.add_argument("--label", help="Human-readable display name")
    p_psp.add_argument("--dry-run", action="store_true")
    p_pdp = prsub.add_parser("delete-preset", help="Delete a user custom preset")
    p_pdp.add_argument("id")
    p_pdp.add_argument("--dry-run", action="store_true")
    p_prof.set_defaults(func=_cmd_profile)

    # web
    p_web = sub.add_parser("web", help="Launch zero-dependency Local Web UI dashboard (accessible from laptop or iPad)")
    p_web.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_web.add_argument("--port", type=int, default=DEFAULT_WEB_PORT, help=f"TCP port (default: {DEFAULT_WEB_PORT})")
    p_web.add_argument("--lan", action="store_true", help="Bind to 0.0.0.0 with auto-PIN + QR code for iPad browser access")
    p_web.add_argument("--pin", help="Custom access PIN/token required for /api/* requests")
    p_web.set_defaults(func=_cmd_web)

    # completion
    p_cmp = sub.add_parser("completion", help="Print shell completion script (bash, zsh, or fish)")
    p_cmp.add_argument("shell", choices=("bash", "zsh", "fish"))
    p_cmp.set_defaults(func=_cmd_completion)

    # ui
    p_ui = sub.add_parser("ui", help="Launch interactive terminal dashboard (TUI)")
    p_ui.set_defaults(func=_cmd_ui)

    # tray
    p_tray = sub.add_parser("tray", help="Launch desktop system tray indicator (requires GTK3 + AppIndicator3)")
    p_tray.set_defaults(func=_cmd_tray)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = MoonpadConfig.load()
    try:
        return int(args.func(args, cfg))
    except (ValueError, VirtualDisplayError, LayoutError, UsbError, AudioError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
