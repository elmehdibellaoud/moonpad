<div align="center">
  <img src="assets/logo.png" alt="MoonPad logo" width="112" />
  <h1>MoonPad</h1>
  <p><strong>Sidecar for Linux.</strong> Turn any iPad or tablet into a 60–120Hz wireless or wired USB-C secondary display for your Linux desktop using <strong>Sunshine</strong> and <strong>Moonlight</strong>, with no HDMI dummy plugs required.</p>
</div>

- **Dynamic EDID 1.4 + CEA-861 (HDR10/BT.2020) + DisplayID 1.3 generator**: Builds spec-compliant CVT-RB timings on the fly for iPad/tablet aspect ratios, high-bandwidth modes >655.35 MHz (native iPad Pro 13" `2752x2064@120Hz`, `4K@120Hz`), and 10-bit HDR10 metadata.
- **Zero-hardware & rootless virtual displays**: Rootless headless outputs on Hyprland and Sway; rootless native Wayland virtual monitors (`gnome-native` via Mutter ScreenCast / `kde-native` on Plasma 6); kernel DRM `edid_override` (via atomic `write()`) or managed **VKMS / VKMS ConfigFS** across GNOME, KDE, Niri, COSMIC, wlroots, and X11.
- **Multi-DE layout engine with Auto-DPI, snapshots & multi-tablet slots**: Positions, Auto-DPI scales (`--scale auto` + GNOME fractional scaling fix), and rotates (`normal`, `90`, `180`, `270`) one or more named virtual displays (`--name ipad`) across GNOME (`gdctl`), KDE (`kscreen-doctor`), Hyprland, Sway, Niri, COSMIC (`cosmic-randr`), wlroots (`wlr-randr`), and X11 (`xrandr`), restoring full multi-monitor layouts on detach.
- **One-tap Sidecar hooks, workflow profiles, tuning & wizard**: Adds `MoonPad Extended` and `MoonPad Tablet Only` to Sunshine's `apps.json` (`--preset auto`), one-command workspaces (`moonpad profile coding|drawing|reading|movie|travel` + custom presets), Sunshine quality/latency profiles (`moonpad tune`), and a 60-second setup wizard (`moonpad wizard`).
- **Local Web UI, TUI, Tray, USB watch & completions**: Zero-dependency Local Web UI (`moonpad web`, controllable from laptop or iPad Safari with drag-and-drop arrangement & QR pairing), `moonpad usb`, `moonpad watch` (auto-attach on USB plug + Sunshine crash recovery), PipeWire/PulseAudio sink switching (`moonpad audio`), `/dev/uinput` touch/Apple Pencil checks, `moonpad only` rollback + sleep recovery (`moonpad safeguard`), `moonpad ui` TUI, optional GTK3 tray (`moonpad tray`), and shell completions (`moonpad completion`).
- **Zero PyPI dependencies**: Pure Python 3.10+ standard library.

---

## How It Works

<p>
  <img src="assets/architecture.svg" alt="MoonPad architecture: MoonPad CLI injects EDID or headless output, arranges desktop layout, and streams via Sunshine to Moonlight on iPad or tablet" width="100%" />
</p>

### Display Modes

<p>
  <img src="assets/display-modes.svg" alt="MoonPad display modes: moonpad on (extended), moonpad only (tablet only), and moonpad mirror (mirror primary)" width="100%" />
</p>

### Sidecar Auto-Attach Lifecycle

When configured with `moonpad install-app`, you never need to touch the Linux terminal:

<p>
  <img src="assets/sidecar-lifecycle.svg" alt="Sidecar auto-attach lifecycle: Moonlight triggers Sunshine prep-cmd hooks to create and remove the virtual monitor automatically" width="100%" />
</p>

---

## Requirements

- Linux with [Sunshine](https://github.com/LizardByte/Sunshine) installed and configured
- [Moonlight](https://moonlight-stream.org/) on your iPad or tablet
- Python 3.10+

---

## Installation

```bash
# With uv (recommended)
uv tool install git+https://github.com/elmehdibellaoud/moonpad.git

# Or with pip
pip install git+https://github.com/elmehdibellaoud/moonpad.git
```

For local development:

```bash
git clone https://github.com/elmehdibellaoud/moonpad.git
cd moonpad
uv tool install --editable .
```

---

## Quick Start

1. **Audit your system** (GPU encoder, DRM/VKMS connectors, `/dev/uinput` touch/stylus access, audio sinks, Sunshine caps, desktop environment):
   ```bash
   moonpad doctor
   ```

2. **Run one-time setup** (interactive wizard or non-interactive flags):
   ```bash
   # Guided 60-second interactive setup wizard
   moonpad wizard

   # Or configure via CLI flags
   moonpad setup --preset ipad-pro-13 --position right --scale auto
   ```

3. **Control your wireless or wired display:**
   ```bash
   # Extended display (uses saved defaults)
   moonpad on

   # Auto-DPI scaling, portrait mode, 120Hz OLED HDR, and audio routing
   moonpad on --preset ipad-pro-13-native-120 --position left --rotate 90 --scale auto --hdr --audio tablet

   # Multi-tablet named slots
   moonpad on --name ipad --position right --preset ipad-pro-13
   moonpad on --name phone --position left --preset fhd-16x9
   moonpad off ipad     # or: moonpad off --all

   # One-command workflow profiles (coding, drawing, reading, movie, travel, or custom)
   moonpad profile apply coding
   moonpad on --profile drawing
   moonpad profile save-preset galaxy-tab-s9 2960x1848@120 --diagonal 14.6 --hdr

   # Apply curated Sunshine quality/latency tuning profiles
   moonpad tune apply reading    # reading | promotion | battery | usb

   # Tablet-only mode (with interactive 15s lockout-rollback prompt)
   moonpad only

   # Mirror primary display
   moonpad mirror

   # Turn off virtual display and restore full physical monitor layout
   moonpad off

   # Local Web UI (laptop or iPad browser via --lan + QR code), TUI, or system tray
   moonpad web --lan
   moonpad ui
   moonpad tray
   ```

Every state-changing command supports `--dry-run` to preview exact system commands without making changes.

---

## Sidecar Mode (Auto-Attach / Auto-Detach)

Install `MoonPad Extended` and `MoonPad Tablet Only` into Sunshine's `apps.json`. Use `--preset auto` to dynamically match the connecting Moonlight client's resolution, FPS, and HDR setting:

```bash
# GNOME / KDE / Niri / COSMIC / X11 (also installs passwordless DRM helper + sleep recovery)
moonpad setup --install-helper --install-recovery --install-app --preset auto --position right

# Hyprland / Sway (rootless)
moonpad install-app --preset auto --position right
```

Open **Moonlight** on your tablet and launch **MoonPad Extended** or **MoonPad Tablet Only**.

To remove the entries later:

```bash
moonpad install-app --remove
```

---

## Wired USB-C Mode, Watch Daemon & Safeguards

```bash
# Detect USB tethering / USB-C Ethernet IPs (iPad ipheth, Android RNDIS/NCM) & ADB/iOS tools
moonpad usb status

# Forward Sunshine TCP ports to Android over USB via adb reverse
moonpad usb start --android
moonpad usb stop

# Plug-and-play USB watch daemon (auto-attach on USB plug + Sunshine crash recovery)
moonpad watch install

# Install rootless user systemd sleep/resume safeguard (restores laptop panel if sleeping in `only` mode)
moonpad safeguard install

# Enable shell tab completions (bash / zsh / fish)
source <(moonpad completion bash)
```

---

## Supported Backends

| Desktop / Compositor | Virtual Display | Layout Tool | Privileges |
| --- | --- | --- | --- |
| Hyprland | Native headless output | `hyprctl` | Rootless |
| Sway | Native headless output | `swaymsg` | Rootless |
| GNOME Wayland | `gnome-native` (ScreenCast) / DRM `edid_override` / VKMS | `gdctl` | Rootless (`gnome-native`) or Helper/`sudo` |
| KDE Plasma | `kde-native` (KWin) / DRM `edid_override` / VKMS | `kscreen-doctor` | Rootless (`kde-native`) or Helper/`sudo` |
| Niri | DRM `edid_override` / VKMS | `niri msg` | Helper or `sudo` |
| COSMIC | DRM `edid_override` / VKMS | `cosmic-randr` | Helper or `sudo` |
| wlroots | DRM `edid_override` / VKMS | `wlr-randr` | Helper or `sudo` |
| X11 | DRM `edid_override` / VKMS | `xrandr` | Helper or `sudo` |

---

## Presets & Custom Resolutions

Pass `auto`, any preset ID, or a custom `WxH@Hz` string to `--preset`:

| Preset ID | Target Device | Preferred Mode | Aspect |
| --- | --- | --- | --- |
| `auto` | Dynamic Moonlight client (`SUNSHINE_CLIENT_*`) | Client WxH@FPS | Auto |
| `ipad-pro-13` | iPad Pro 13" (M4 / 12.9") | `2048x1536@60` | 4:3 |
| `ipad-pro-13-120` | iPad Pro 13" ProMotion | `2048x1536@120` | 4:3 |
| `ipad-pro-13-native-120` | iPad Pro 13" OLED 120Hz (DisplayID + HDR) | `2752x2064@120` | 4:3 |
| `ipad-pro-11` | iPad Pro 11" (M4 / M2) | `2420x1668@60` | ~1.45:1 |
| `ipad-pro-11-120` | iPad Pro 11" ProMotion | `2420x1668@120` | ~1.45:1 |
| `ipad-air-11` | iPad Air 11" / 10.9" / iPad 10th | `2360x1640@60` | ~1.44:1 |
| `ipad-air-13` | iPad Air 13" (M2 / M3) | `2048x1536@60` | 4:3 |
| `ipad-mini` | iPad Mini (6th / 7th gen) | `2266x1488@60` | ~1.52:1 |
| `tablet-16x10` | Android 16:10 Tablets | `2560x1600@60` | 16:10 |
| `fhd-16x9` | Universal 1080p | `1920x1080@60` | 16:9 |
| `4k-120` | 4K UHD 120Hz HDR (DisplayID) | `3840x2160@120` | 16:9 |

Run `moonpad presets` to see additional secondary modes included in each EDID.

---

## CLI Reference

| Command | Description |
| --- | --- |
| `moonpad doctor [--json]` | Audit GPU encoder, DRM/VKMS, `/dev/uinput`, audio, safeguards, and Sunshine |
| `moonpad presets` | List built-in tablet display presets |
| `moonpad setup` | Configure Sunshine KMS capture, encoder, cursor fix, output mode, defaults, helper v2 (DRM + VKMS), and safeguard |
| `moonpad wizard [--dry-run]` | Interactive 60-second setup wizard |
| `moonpad on` | Enable extended virtual display (`--profile`, `--preset`, `--position`, `--rotate`, `--scale auto`, `--hdr`, `--audio`, `--name`) |
| `moonpad only` | Switch to virtual tablet display only (with `--confirm-timeout` lockout rollback) |
| `moonpad mirror` | Tear down virtual display and stream primary screen directly |
| `moonpad off [name\|--all]` | Disable named slot or all virtual displays, restoring layout & audio sink |
| `moonpad status` | Show active slots, USB wired link, services, Sunshine config, and DRM connectors |
| `moonpad profile [list\|apply\|save\|delete\|save-preset]` | Launch or save named workflow profiles & custom tablet presets |
| `moonpad install-app` | Install or `--remove` Sidecar apps in Sunshine `apps.json` (`--preset auto`, `--scale auto`) |
| `moonpad tune [list\|apply <profile>\|--probe-output [--apply]]` | Apply Sunshine quality/latency profiles (`reading\|promotion\|battery\|usb`) or probe/apply `output_name` |
| `moonpad usb [status\|start\|stop]` | Wired USB-C tethering/Ethernet discovery, Android `adb reverse`, and iOS `iproxy` |
| `moonpad watch [run\|status\|install\|remove]` | Plug-and-play USB-C attach/detach daemon & Sunshine crash recovery |
| `moonpad audio [list\|set\|route]` | Inspect or switch PipeWire / PulseAudio sinks (`auto\|laptop\|tablet`) |
| `moonpad safeguard [status\|install\|remove]` | Manage sleep/resume lockout recovery service |
| `moonpad web [--lan] [--port 47995] [--pin PIN]` | Launch zero-dependency Local Web UI with visual arrangement & QR pairing |
| `moonpad completion <bash\|zsh\|fish>` | Print zero-dependency shell tab-completion script |
| `moonpad ui` | Interactive terminal dashboard (curses TUI) |
| `moonpad tray` | Optional desktop system tray indicator (GTK3 + AppIndicator3) |
| `moonpad edid <spec> [--hdr]` | Generate, export (`-o file.bin`), or inspect (`--inspect-file`) EDID/DisplayID binaries |

---

## License

[MIT](LICENSE)
