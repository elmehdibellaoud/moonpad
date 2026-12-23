# Changelog

All notable changes to MoonPad are documented in this file.

## [0.1.1] - 2026-12-23

### Fixed
- **Dynamic positioning on KDE Plasma & Sway**: Replaced hardcoded `1920x1080` offsets with real logical geometry queried from `kscreen-doctor -o` (with ANSI escape stripping) and `swaymsg -t get_outputs --raw`, accounting for virtual display scaling so non-1080p and HiDPI displays no longer overlap or leave gaps.
- **Full multi-monitor snapshot & restore**: Captures the active physical display layout (monitors, positions, scales, transforms, primary flag, and active modes) before activating MoonPad and restores it faithfully on `moonpad off` / `hook stop` across GNOME, KDE, Hyprland, Sway, and X11.
- **GNOME `gdctl` precision**: Matches and passes exact compositor `--mode` IDs (e.g. `2048x1536@119.998`) when enabling the virtual display and preserves the primary monitor's scale and transform.
- **Safer re-activation**: Re-running `moonpad on` / `only` while a session is already active preserves the original pre-session Sunshine `output_name` and layout snapshot.
- **Strict DRM connector mapping**: Fixed `drm_to_compositor_name()` so requesting e.g. `HDMI-A-2` never silently aliases onto an already-connected `HDMI-1` monitor, and added reverse `HDMI-N` → `HDMI-A-N` matching.
- **Hyprland Sidecar app setup**: `moonpad install-app` now sets Sunshine `output_name` to the deterministic Hyprland headless output (`MOONPAD-1` or configured connector).
- **Cross-distro GNOME cursor fix**: `configure_gnome_cursor_fix()` now detects installed GNOME Shell systemd user units (`org.gnome.Shell@wayland.service`, `org.gnome.Shell@ubuntu.service`, `org.gnome.Shell@x11.service`) instead of hardcoding Ubuntu's unit name.
- **Sunshine service error visibility**: `restart_sunshine()` now prints a warning to `stderr` when `systemctl` returns a non-zero exit code instead of failing silently.
- **CLI color handling**: Fixed `_supports_color()` to properly check TTY status and respect `NO_COLOR` and `TERM=dumb`.
- **EDID & config cleanup**: Clamped EDID range limit min/max bounds against inverted values and removed the unused `manage_tailscale` config field (legacy config files continue to load cleanly).

### Improved
- **Readiness polling**: Replaced fixed `time.sleep()` waits with active polling of DRM sysfs status, compositor output lists (`wait_for_output`), Hyprland monitors, and Sway headless outputs.
- **Hardened `moonpad-drm-helper` & installer**:
  - Rejects internal panel connectors (`eDP-*`, `LVDS-*`, `DSI-*`) inside the privileged helper itself.
  - Validates full EDID block checksums before writing to `edid_override`.
  - Strictly validates usernames before generating sudoers rules, writes files atomically via temp files, and validates sudoers syntax with `visudo -cf` before installing to `/etc/sudoers.d/moonpad-drm-helper`.
- **Automated CI & tag-triggered GitHub Releases**: Added GitHub Actions workflows to run tests across Python 3.10–3.13 and automatically publish releases + Python packages when pushing `v*` tags over SSH.
- **Expanded test coverage**: Increased unit tests from 19 to 36 covering layout parsers, multi-monitor snapshot restoration, readiness polling, helper hardening, DRM connector discovery, and re-activation state preservation.

## [0.1.0] - 2026-12-22

### Added
- Initial release of MoonPad: dynamic EDID 1.4 + CEA-861 CVT-RB generator, 9 built-in iPad/tablet presets + custom `WxH@Hz` specs, Hyprland/Sway rootless headless & DRM `edid_override` virtual display backends, multi-DE layout engine, Sunshine `apps.json` Sidecar hooks, and `moonpad doctor` diagnostics.
