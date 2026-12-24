"""Optional system tray indicator (`moonpad tray`) using system GTK3 + AppIndicator3."""

from __future__ import annotations

import sys
import threading
from typing import Callable

from moonpad.config import MoonpadConfig, RuntimeState
from moonpad.layout import VALID_POSITIONS, VALID_ROTATIONS
from moonpad.presets import PRESETS
from moonpad.profiles import custom_presets_from_config, list_profiles


def tray_available() -> tuple[bool, str]:
    """Check whether system PyGObject + AyatanaAppIndicator3/AppIndicator3 bindings exist."""
    try:
        import gi  # type: ignore[import-not-found]
    except ImportError:
        return (
            False,
            "PyGObject (`gi`) is not installed. Install `python3-gi` and "
            "`gir1.2-ayatanaappindicator3-0.1` (Debian/Ubuntu) or use `moonpad ui`.",
        )

    for ns in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            gi.require_version("Gtk", "3.0")
            gi.require_version(ns, "0.1")
            from gi.repository import Gtk  # type: ignore[import-not-found]  # noqa: F401

            return True, ns
        except (ImportError, ValueError):
            continue

    return (
        False,
        "AppIndicator3 GObject Introspection bindings not found. Install "
        "`gir1.2-ayatanaappindicator3-0.1` (or `libayatana-appindicator`) or use `moonpad ui`.",
    )


def run_tray(
    cfg: MoonpadConfig,
    *,
    on_extend: Callable[[MoonpadConfig], None],
    on_only: Callable[[MoonpadConfig], None],
    on_mirror: Callable[[MoonpadConfig], None],
    on_off: Callable[[MoonpadConfig], None],
    on_profile: Callable[[str], None] | None = None,
) -> int:
    """Start the MoonPad desktop system tray indicator."""
    ok, detail = tray_available()
    if not ok:
        print(f"ERROR: {detail}", file=sys.stderr)
        return 1

    import gi  # type: ignore[import-not-found]

    gi.require_version("Gtk", "3.0")
    gi.require_version(detail, "0.1")
    from gi.repository import GLib, Gtk  # type: ignore[import-not-found]

    if detail == "AyatanaAppIndicator3":
        from gi.repository import AyatanaAppIndicator3 as AppIndicator  # type: ignore[import-not-found]
    else:
        from gi.repository import AppIndicator3 as AppIndicator  # type: ignore[import-not-found]

    indicator = AppIndicator.Indicator.new(
        "moonpad-tray",
        "video-display",
        AppIndicator.IndicatorCategory.HARDWARE,
    )
    indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)

    status_item = Gtk.MenuItem(label="MoonPad: inactive")
    status_item.set_sensitive(False)

    def _refresh_status() -> bool:
        st = RuntimeState.load()
        label = (
            f"MoonPad: ACTIVE ({st.mode}, {st.preset})"
            if st.active
            else f"MoonPad: inactive ({cfg.preset})"
        )
        status_item.set_label(label)
        return False

    def _run_bg(fn: Callable[[], None]) -> None:
        def _worker() -> None:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                print(f"MoonPad tray error: {exc}", file=sys.stderr)
            finally:
                GLib.idle_add(_refresh_status)

        threading.Thread(target=_worker, daemon=True).start()

    menu = Gtk.Menu()
    menu.append(status_item)
    menu.append(Gtk.SeparatorMenuItem())

    for label, action in (
        ("Extended Display", lambda: on_extend(cfg)),
        ("Tablet Only", lambda: on_only(cfg)),
        ("Mirror Primary", lambda: on_mirror(cfg)),
        ("Turn Off", lambda: on_off(cfg)),
    ):
        item = Gtk.MenuItem(label=label)
        item.connect("activate", lambda _w, fn=action: _run_bg(fn))
        menu.append(item)

    menu.append(Gtk.SeparatorMenuItem())

    # Workflow Profiles submenu
    if on_profile is not None:
        prof_menu = Gtk.Menu()
        for prof in list_profiles(cfg):
            pr_item = Gtk.MenuItem(label=f"{prof.id} ({prof.mode}, {prof.rotate}°)")
            pr_item.connect("activate", lambda _w, pid=prof.id: _run_bg(lambda: on_profile(pid)))
            prof_menu.append(pr_item)
        prof_root = Gtk.MenuItem(label="Workflow Profiles")
        prof_root.set_submenu(prof_menu)
        menu.append(prof_root)

    # Preset submenu
    preset_menu = Gtk.Menu()
    custom_ids = list(custom_presets_from_config(cfg).keys())
    for pid in ["auto", *PRESETS.keys(), *custom_ids]:
        pitem = Gtk.MenuItem(label=pid)

        def _pick_preset(_w, chosen=pid) -> None:
            cfg.preset = chosen
            cfg.save()
            _refresh_status()

        pitem.connect("activate", _pick_preset)
        preset_menu.append(pitem)
    preset_root = Gtk.MenuItem(label="Preset")
    preset_root.set_submenu(preset_menu)
    menu.append(preset_root)

    # Position submenu
    pos_menu = Gtk.Menu()
    for pos in VALID_POSITIONS:
        pos_item = Gtk.MenuItem(label=pos)

        def _pick_pos(_w, chosen=pos) -> None:
            cfg.position = chosen
            cfg.save()

        pos_item.connect("activate", _pick_pos)
        pos_menu.append(pos_item)
    pos_root = Gtk.MenuItem(label="Position")
    pos_root.set_submenu(pos_menu)
    menu.append(pos_root)

    # Rotation submenu
    rot_menu = Gtk.Menu()
    for rot in VALID_ROTATIONS:
        rot_item = Gtk.MenuItem(label=rot)

        def _pick_rot(_w, chosen=rot) -> None:
            cfg.rotate = chosen
            cfg.save()

        rot_item.connect("activate", _pick_rot)
        rot_menu.append(rot_item)
    rot_root = Gtk.MenuItem(label="Rotation")
    rot_root.set_submenu(rot_menu)
    menu.append(rot_root)

    # HDR toggle
    hdr_item = Gtk.CheckMenuItem(label="HDR10 Metadata")
    hdr_item.set_active(cfg.hdr)

    def _toggle_hdr(widget) -> None:
        cfg.hdr = bool(widget.get_active())
        cfg.save()

    hdr_item.connect("toggled", _toggle_hdr)
    menu.append(hdr_item)

    menu.append(Gtk.SeparatorMenuItem())
    quit_item = Gtk.MenuItem(label="Quit")
    quit_item.connect("activate", lambda _w: Gtk.main_quit())
    menu.append(quit_item)

    menu.show_all()
    indicator.set_menu(menu)
    _refresh_status()
    Gtk.main()
    return 0
