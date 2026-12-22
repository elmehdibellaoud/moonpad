<div align="center">
  <img src="assets/logo.png" alt="MoonPad logo" width="112" />
  <h1>MoonPad</h1>
  <p><strong>Sidecar for Linux.</strong> Turn any iPad or tablet into a 60–120Hz wireless secondary display for your Linux desktop using <strong>Sunshine</strong> and <strong>Moonlight</strong>, with no HDMI dummy plugs required.</p>
</div>

- **Dynamic EDID 1.4 (+ CEA-861) generator**: Builds spec-compliant CVT-RB timings on the fly for iPad/tablet aspect ratios (4:3, 16:10, custom `WxH@Hz`).
- **Zero-hardware virtual displays**: Rootless headless outputs on Hyprland and Sway; kernel DRM `edid_override` (via atomic `write()`) or `vkms` on GNOME, KDE, wlroots, and X11.
- **Multi-DE layout engine**: Positions and scales the virtual screen across GNOME (`gdctl`), KDE (`kscreen-doctor`), Hyprland, Sway, wlroots (`wlr-randr`), and X11 (`xrandr`).
- **One-tap Sidecar hooks**: Adds `MoonPad Extended` and `MoonPad Tablet Only` to Sunshine's `apps.json` so the virtual monitor spawns on connect and tears down on disconnect.
- **Zero runtime dependencies**: Pure Python 3.10+ standard library.

---

## How It Works

```mermaid
flowchart LR
    subgraph Linux["Linux Host"]
        CLI["MoonPad CLI<br/>presets + EDID 1.4"]
        VD["Virtual Display<br/>Hyprland/Sway headless<br/>or DRM edid_override / VKMS"]
        DE["Layout Engine<br/>GNOME / KDE / Hyprland<br/>Sway / wlroots / X11"]
        SS["Sunshine<br/>KMS capture<br/>VAAPI / NVENC / x264"]

        CLI -->|"1. Inject EDID / create output"| VD
        CLI -->|"2. Position & scale"| DE
        VD --> DE
        VD -->|"3. Capture virtual output"| SS
    end

    ML["Moonlight<br/>iPad / Tablet<br/>60-120Hz"]

    SS -->|"LAN / Tailscale"| ML
    ML -.->|"prep-cmd hooks"| CLI
```

### Display Modes

<p>
  <img src="assets/display-modes.svg" alt="MoonPad display modes: moonpad on (extended), moonpad only (tablet only), and moonpad mirror (mirror primary)" width="100%" />
</p>

### Sidecar Auto-Attach Lifecycle

When configured with `moonpad install-app`, you never need to touch the Linux terminal:

```mermaid
sequenceDiagram
    participant Tablet as Moonlight (iPad/Tablet)
    participant Sunshine as Sunshine Server
    participant MoonPad as MoonPad Hook
    participant Desktop as DRM / Compositor

    Tablet->>Sunshine: Launch "MoonPad Extended"
    Sunshine->>MoonPad: do: moonpad hook start
    MoonPad->>Desktop: Create virtual monitor & extend layout
    Sunshine-->>Tablet: Stream virtual monitor (60-120Hz)
    Tablet->>Sunshine: Disconnect / Quit session
    Sunshine->>MoonPad: undo: moonpad hook stop
    MoonPad->>Desktop: Remove virtual monitor & restore windows
```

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

1. **Audit your system** (GPU encoder, DRM connectors, Sunshine capabilities, desktop environment):
   ```bash
   moonpad doctor
   ```

2. **Run one-time setup** (configures Sunshine KMS capture, hardware encoder, GNOME cursor fix, and default preset):
   ```bash
   moonpad setup --preset ipad-pro-13 --position right
   ```

3. **Control your wireless display:**
   ```bash
   # Extended display (uses saved defaults)
   moonpad on

   # Override preset, position, or scale on the fly
   moonpad on --preset ipad-pro-11-120 --position left --scale 1.5
   moonpad on --preset 2048x1536@60

   # Tablet-only mode (turns off laptop screen)
   moonpad only

   # Mirror primary display
   moonpad mirror

   # Turn off virtual display and restore primary screen
   moonpad off
   ```

Every state-changing command supports `--dry-run` to preview exact system commands without making changes.

---

## Sidecar Mode (Auto-Attach / Auto-Detach)

Install `MoonPad Extended` and `MoonPad Tablet Only` into Sunshine's `apps.json`:

```bash
# GNOME / KDE / X11 (also installs the passwordless DRM helper for Sunshine hooks)
moonpad setup --install-helper --install-app --preset ipad-pro-13 --position right

# Hyprland / Sway (rootless)
moonpad install-app --preset ipad-pro-13 --position right
```

Open **Moonlight** on your tablet and launch **MoonPad Extended** or **MoonPad Tablet Only**.

To remove the entries later:

```bash
moonpad install-app --remove
```

---

## Supported Backends

| Desktop / Compositor | Virtual Display | Layout Tool | Privileges |
| --- | --- | --- | --- |
| Hyprland | Native headless output | `hyprctl` | Rootless |
| Sway | Native headless output | `swaymsg` | Rootless |
| GNOME Wayland | DRM `edid_override` / VKMS | `gdctl` | Helper or `sudo` |
| KDE Plasma | DRM `edid_override` / VKMS | `kscreen-doctor` | Helper or `sudo` |
| wlroots | DRM `edid_override` / VKMS | `wlr-randr` | Helper or `sudo` |
| X11 | DRM `edid_override` / VKMS | `xrandr` | Helper or `sudo` |

---

## Presets & Custom Resolutions

Pass any preset ID or custom `WxH@Hz` string to `--preset`:

| Preset ID | Target Device | Preferred Mode | Aspect |
| --- | --- | --- | --- |
| `ipad-pro-13` | iPad Pro 13" (M4 / 12.9") | `2048x1536@60` | 4:3 |
| `ipad-pro-13-120` | iPad Pro 13" ProMotion | `2048x1536@120` | 4:3 |
| `ipad-pro-11` | iPad Pro 11" (M4 / M2) | `2420x1668@60` | ~1.45:1 |
| `ipad-pro-11-120` | iPad Pro 11" ProMotion | `2420x1668@120` | ~1.45:1 |
| `ipad-air-11` | iPad Air 11" / 10.9" / iPad 10th | `2360x1640@60` | ~1.44:1 |
| `ipad-air-13` | iPad Air 13" (M2 / M3) | `2048x1536@60` | 4:3 |
| `ipad-mini` | iPad Mini (6th / 7th gen) | `2266x1488@60` | ~1.52:1 |
| `tablet-16x10` | Android 16:10 Tablets | `2560x1600@60` | 16:10 |
| `fhd-16x9` | Universal 1080p | `1920x1080@60` | 16:9 |

Run `moonpad presets` to see additional secondary modes included in each EDID.

---

## CLI Reference

| Command | Description |
| --- | --- |
| `moonpad doctor [--json]` | Audit GPU encoder, DRM connectors, Sunshine caps, and DE support |
| `moonpad presets` | List built-in tablet display presets |
| `moonpad setup` | Configure Sunshine KMS capture, encoder, cursor fix, and defaults |
| `moonpad on` | Enable extended virtual display and stream via Sunshine |
| `moonpad only` | Switch to virtual tablet display only (disable built-in panel) |
| `moonpad mirror` | Tear down virtual display and stream primary screen directly |
| `moonpad off` | Disable virtual display and restore primary screen |
| `moonpad status` | Show active session state, Sunshine config, and DRM connectors |
| `moonpad install-app` | Install or `--remove` Sidecar apps in Sunshine `apps.json` |
| `moonpad edid <spec>` | Generate, export (`-o file.bin`), or inspect (`--inspect-file`) EDIDs |

---

## License

[MIT](LICENSE)
