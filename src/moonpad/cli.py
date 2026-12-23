"""MoonPad CLI entry point."""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from moonpad import __version__
from moonpad.config import MoonpadConfig, RuntimeState
from moonpad.doctor import run_doctor
from moonpad.edid import edid_to_base64, parse_edid
from moonpad.hardware import (
    detect_desktop_environment,
    detect_gpu_encoder,
    discover_drm_connectors,
    pick_primary_connector,
    pick_virtual_connector,
)
from moonpad.layout import VALID_POSITIONS, LayoutError, select_layout_backend
from moonpad.presets import list_presets, resolve_preset
from moonpad.sunshine import (
    check_sunshine_kms_caps,
    configure_gnome_cursor_fix,
    configure_vaapi_dropin,
    detect_sunshine_service,
    read_sunshine_conf,
    remove_moonpad_apps,
    restart_sunshine,
    set_sunshine_keys,
    sunshine_service_active,
    tailscale_ipv4,
    upsert_moonpad_apps,
)
from moonpad.virtual_display import (
    VirtualDisplayError,
    install_drm_helper,
    select_virtual_backend,
)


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


def _cmd_presets(_args: argparse.Namespace, _cfg: MoonpadConfig) -> int:
    print("Available tablet & iPad display presets:\n")
    print(f"  {'PRESET ID':<18} {'PRIMARY MODE':<16} {'ASPECT':<9} DESCRIPTION")
    print(f"  {'-' * 18} {'-' * 16} {'-' * 9} {'-' * 45}")
    for p in list_presets():
        print(f"  {p.id:<18} {p.primary_mode.label:<16} {p.aspect_label:<9} {p.display_name}")
        extra = ", ".join(m.label for m in p.modes[1:])
        if extra:
            print(f"  {'':<18} {'':<16} {'':<9} Additional modes: {extra}")
    print("\nCustom resolutions are also accepted anywhere a preset is expected:")
    print("  Example: --preset 2048x1536@60  or  --preset 2560x1600@120")
    return 0


def _cmd_edid(args: argparse.Namespace, _cfg: MoonpadConfig) -> int:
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

    preset = resolve_preset(args.spec)
    raw = preset.build_edid()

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


def _activate_virtual(
    cfg: MoonpadConfig,
    *,
    mode: str,
    preset_spec: str,
    position: str,
    scale: float,
    connector: str,
    restart_service: bool,
    non_interactive: bool,
    dry_run: bool,
) -> int:
    preset = resolve_preset(preset_spec)
    primary = _resolve_primary_name(cfg)
    vbackend = select_virtual_backend(cfg.virtual_backend)
    lbackend = select_layout_backend(cfg.layout_backend)

    # Preserve pre-session state when re-applying (e.g. changing preset/position while active)
    existing = RuntimeState.load()
    conf_path = cfg.resolved_sunshine_conf()
    prev_conf = read_sunshine_conf(conf_path)
    if existing.active:
        prev_output = existing.previous_sunshine_output or primary
        layout_snapshot = existing.layout_snapshot
    else:
        prev_output = prev_conf.get("output_name", primary)
        layout_snapshot = {} if dry_run else lbackend.capture_snapshot()

    print(
        f">>> Enabling {mode} virtual display: {preset.display_name} "
        f"({preset.primary_mode.label}) via {vbackend.name} + {lbackend.name}"
    )

    vres = vbackend.enable(
        preset,
        connector=connector,
        primary_connector=primary,
        dry_run=dry_run,
        non_interactive=non_interactive,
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
            scale=scale,
            dry_run=dry_run,
        )
    else:
        lres = lbackend.apply_extend(
            primary,
            vres.connector_name,
            position,
            preset.primary_mode,
            scale=scale,
            dry_run=dry_run,
            snapshot=layout_snapshot,
        )
    if dry_run:
        for cmd in lres.commands:
            print(f"  [dry-run] {cmd}")

    # Save runtime state so `off` / `hook stop` restores cleanly
    state = RuntimeState(
        active=True,
        mode=mode,
        preset=preset.id,
        virtual_backend=vbackend.name,
        layout_backend=lbackend.name,
        virtual_connector=vres.connector_name,
        logical_virtual_output=lres.virtual_output,
        primary_output=primary,
        previous_sunshine_output=prev_output,
        layout_snapshot=layout_snapshot,
    )
    if not dry_run:
        state.save()

    conf_actions = set_sunshine_keys(
        conf_path,
        {"output_name": vres.connector_name},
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
        f"is active in '{mode}' mode."
    )
    return 0


def _deactivate_virtual(
    cfg: MoonpadConfig,
    *,
    restart_service: bool,
    non_interactive: bool,
    dry_run: bool,
) -> int:
    state = RuntimeState.load()
    primary = state.primary_output or _resolve_primary_name(cfg)
    vbackend = select_virtual_backend(state.virtual_backend or cfg.virtual_backend)
    lbackend = select_layout_backend(state.layout_backend or cfg.layout_backend)

    virtual_conn = state.virtual_connector
    if not virtual_conn and vbackend.name == "drm-edid":
        connectors = discover_drm_connectors()
        guess = pick_virtual_connector(connectors, cfg.connector, primary_name=primary)
        virtual_conn = guess.name if guess else ""

    print(f">>> Restoring primary display ({primary}) and tearing down virtual display...")

    lcmds = lbackend.apply_restore(
        primary,
        state.logical_virtual_output or virtual_conn or None,
        dry_run=dry_run,
        snapshot=state.layout_snapshot or None,
    )
    if dry_run:
        for cmd in lcmds:
            print(f"  [dry-run] {cmd}")

    if virtual_conn:
        vcmds = vbackend.disable(
            virtual_conn,
            dry_run=dry_run,
            non_interactive=non_interactive,
        )
        if dry_run:
            for cmd in vcmds:
                print(f"  [dry-run] {cmd}")

    revert_output = state.previous_sunshine_output or primary
    if revert_output == virtual_conn:
        revert_output = primary

    conf_path = cfg.resolved_sunshine_conf()
    conf_actions = set_sunshine_keys(
        conf_path,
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
    return 0


def _cmd_on(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    return _activate_virtual(
        cfg,
        mode="extend",
        preset_spec=args.preset or cfg.preset,
        position=args.position or cfg.position,
        scale=args.scale if args.scale is not None else cfg.scale,
        connector=args.connector or cfg.connector,
        restart_service=not args.no_restart,
        non_interactive=False,
        dry_run=args.dry_run,
    )


def _cmd_only(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    return _activate_virtual(
        cfg,
        mode="only",
        preset_spec=args.preset or cfg.preset,
        position=cfg.position,
        scale=args.scale if args.scale is not None else cfg.scale,
        connector=args.connector or cfg.connector,
        restart_service=not args.no_restart,
        non_interactive=False,
        dry_run=args.dry_run,
    )


def _cmd_off(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    return _deactivate_virtual(
        cfg,
        restart_service=not args.no_restart,
        non_interactive=False,
        dry_run=args.dry_run,
    )


def _cmd_mirror(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    state = RuntimeState.load()
    if state.active:
        _deactivate_virtual(
            cfg,
            restart_service=False,
            non_interactive=False,
            dry_run=args.dry_run,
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
    preset = resolve_preset(args.preset or cfg.preset)
    cfg.preset = preset.id
    if args.position:
        cfg.position = args.position
    if args.scale is not None:
        cfg.scale = args.scale
    if args.connector:
        cfg.connector = args.connector

    de = detect_desktop_environment()
    gpu = detect_gpu_encoder()
    svc = detect_sunshine_service(cfg.sunshine_service)
    cfg.sunshine_service = svc

    print(f">>> Configuring MoonPad (DE={de}, GPU={gpu.vendor}/{gpu.encoder}, preset={preset.id})")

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

    if args.install_helper:
        user = getpass.getuser()
        hcmds = install_drm_helper(user, dry_run=args.dry_run)
        for cmd in hcmds:
            print(f"  - helper: {cmd}")

    if args.install_app:
        moonpad_bin = shutil.which("moonpad") or "moonpad"
        upsert_moonpad_apps(
            cfg.resolved_sunshine_apps(),
            moonpad_bin=moonpad_bin,
            preset=cfg.preset,
            position=cfg.position,
            scale=cfg.scale,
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


def _cmd_install_app(args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    apps_path = cfg.resolved_sunshine_apps()
    if args.remove:
        removed = remove_moonpad_apps(apps_path, dry_run=args.dry_run)
        if removed:
            print(f">>> Removed MoonPad entries from {apps_path}")
        else:
            print(f">>> No MoonPad entries found in {apps_path}")
        return 0

    preset = resolve_preset(args.preset or cfg.preset)
    position = args.position or cfg.position
    scale = args.scale if args.scale is not None else cfg.scale
    moonpad_bin = shutil.which("moonpad") or str(Path.home() / ".local" / "bin" / "moonpad")

    upsert_moonpad_apps(
        apps_path,
        moonpad_bin=moonpad_bin,
        preset=preset.id,
        position=position,
        scale=scale,
        dry_run=args.dry_run,
    )
    print(f">>> Installed 'MoonPad Extended' and 'MoonPad Tablet Only' in {apps_path}")
    print(f"    Preset: {preset.display_name} ({preset.primary_mode.label}), position: {position}")

    # Also point Sunshine output_name to the virtual connector so Moonlight captures it directly
    vbackend = select_virtual_backend(cfg.virtual_backend)
    if vbackend.name == "drm-edid":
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
        return _activate_virtual(
            cfg,
            mode=args.mode,
            preset_spec=args.preset or cfg.preset,
            position=args.position or cfg.position,
            scale=args.scale if args.scale is not None else cfg.scale,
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
        )
    return 2


def _cmd_status(_args: argparse.Namespace, cfg: MoonpadConfig) -> int:
    state = RuntimeState.load()
    svc = detect_sunshine_service(cfg.sunshine_service)
    active = sunshine_service_active(svc)
    conf = read_sunshine_conf(cfg.resolved_sunshine_conf())
    connectors = discover_drm_connectors()
    ts_ip = tailscale_ipv4()

    print(f"MoonPad v{__version__} Status\n")
    if state.active:
        print(
            f"  Session:    ACTIVE ({state.mode}, preset={state.preset}, "
            f"virtual={state.virtual_connector} [{state.virtual_backend}])"
        )
    else:
        print("  Session:    inactive")

    print(f"  Defaults:   preset={cfg.preset}, position={cfg.position}, scale={cfg.scale:g}")
    print(
        f"  Sunshine:   {svc} ({'active' if active else 'inactive'}) | "
        f"capture={conf.get('capture', 'default')} | "
        f"encoder={conf.get('encoder', 'default')} | "
        f"output={conf.get('output_name', 'default')}"
    )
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="moonpad",
        description="Sidecar for Linux: use your iPad or tablet as a wireless secondary display via Sunshine & Moonlight.",
    )
    parser.add_argument("--version", action="version", version=f"moonpad {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Check system readiness, GPU encoder, DRM connectors, and Sunshine")
    p_doc.add_argument("--json", action="store_true", help="Output diagnostics as JSON")
    p_doc.add_argument("--no-color", action="store_true", help="Disable ANSI color output")
    p_doc.set_defaults(func=_cmd_doctor)

    # presets
    p_pre = sub.add_parser("presets", help="List built-in iPad/tablet display presets")
    p_pre.set_defaults(func=_cmd_presets)

    # edid
    p_edid = sub.add_parser("edid", help="Generate, export, or inspect dynamic EDID binaries")
    p_edid.add_argument("spec", nargs="?", help="Preset ID (e.g. ipad-pro-13) or custom WxH@Hz")
    p_edid.add_argument("-o", "--output", help="Write raw EDID binary to a file")
    p_edid.add_argument("--base64", action="store_true", help="Print raw Base64 EDID only")
    p_edid.add_argument("--inspect-file", help="Inspect an existing EDID .bin file")
    p_edid.add_argument("--inspect-b64", help="Inspect a Base64-encoded EDID string")
    p_edid.set_defaults(func=_cmd_edid)

    # setup
    p_setup = sub.add_parser("setup", help="Configure Sunshine encoder, KMS capture, cursor fix, and defaults")
    p_setup.add_argument("--preset", help="Default preset ID or WxH@Hz")
    p_setup.add_argument("--position", choices=VALID_POSITIONS, help="Default extended display placement")
    p_setup.add_argument("--scale", type=float, help="Default fractional/integer display scale")
    p_setup.add_argument("--connector", help="Force a specific DRM connector (e.g. HDMI-A-1)")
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
    p_setup.add_argument("--dry-run", action="store_true", help="Preview changes without modifying system")
    p_setup.set_defaults(func=_cmd_setup)

    # on
    p_on = sub.add_parser("on", help="Enable extended virtual tablet display and stream it via Sunshine")
    p_on.add_argument("-p", "--preset", help="Preset ID or custom WxH@Hz")
    p_on.add_argument("--position", choices=VALID_POSITIONS, help="Placement relative to primary display")
    p_on.add_argument("--scale", type=float, help="Display scale factor (e.g. 1.0, 1.5, 2.0)")
    p_on.add_argument("--connector", help="DRM connector or headless output name")
    p_on.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine systemd service")
    p_on.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_on.set_defaults(func=_cmd_on)

    # only
    p_only = sub.add_parser("only", help="Switch to virtual tablet display only (disable laptop screen)")
    p_only.add_argument("-p", "--preset", help="Preset ID or custom WxH@Hz")
    p_only.add_argument("--scale", type=float, help="Display scale factor")
    p_only.add_argument("--connector", help="DRM connector or headless output name")
    p_only.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine systemd service")
    p_only.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_only.set_defaults(func=_cmd_only)

    # mirror
    p_mir = sub.add_parser("mirror", help="Stream primary display directly (turn off virtual display if active)")
    p_mir.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_mir.set_defaults(func=_cmd_mirror)

    # off
    p_off = sub.add_parser("off", help="Disable virtual display and restore primary screen")
    p_off.add_argument("--no-restart", action="store_true", help="Do not restart Sunshine systemd service")
    p_off.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_off.set_defaults(func=_cmd_off)

    # status
    p_st = sub.add_parser("status", help="Show active session, Sunshine config, and DRM connectors")
    p_st.set_defaults(func=_cmd_status)

    # install-app
    p_app = sub.add_parser(
        "install-app",
        help="Install one-tap Sidecar apps with auto-attach/detach prep-cmd hooks into Sunshine apps.json",
    )
    p_app.add_argument("-p", "--preset", help="Preset ID or custom WxH@Hz")
    p_app.add_argument("--position", choices=VALID_POSITIONS, help="Placement relative to primary display")
    p_app.add_argument("--scale", type=float, help="Display scale factor")
    p_app.add_argument("--remove", action="store_true", help="Remove MoonPad entries from apps.json")
    p_app.add_argument("--dry-run", action="store_true", help="Preview without modifying files")
    p_app.set_defaults(func=_cmd_install_app)

    # hook (internal Sunshine prep-cmd entrypoint)
    p_hook = sub.add_parser("hook", help="Non-interactive lifecycle hook called by Sunshine prep-cmd")
    hsub = p_hook.add_subparsers(dest="hook_action", required=True)
    p_hs = hsub.add_parser("start", help="Attach virtual display before stream starts")
    p_hs.add_argument("--mode", choices=("extend", "only"), default="extend")
    p_hs.add_argument("--preset", help="Preset ID or custom WxH@Hz")
    p_hs.add_argument("--position", choices=VALID_POSITIONS)
    p_hs.add_argument("--scale", type=float)
    p_hs.add_argument("--connector")
    p_hs.add_argument("--dry-run", action="store_true")
    p_hs.set_defaults(func=_cmd_hook)

    p_he = hsub.add_parser("stop", help="Detach virtual display after stream ends")
    p_he.add_argument("--dry-run", action="store_true")
    p_he.set_defaults(func=_cmd_hook)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = MoonpadConfig.load()
    try:
        return int(args.func(args, cfg))
    except (ValueError, VirtualDisplayError, LayoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
