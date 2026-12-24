"""Zero-dependency Local Web UI dashboard (`moonpad web`) using Python stdlib http.server."""

from __future__ import annotations

import hmac
import json
import secrets
import socket
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from moonpad import __version__
from moonpad.audio_input import VALID_AUDIO_MODES
from moonpad.config import MoonpadConfig, RuntimeState
from moonpad.doctor import run_doctor
from moonpad.hardware import detect_desktop_environment, discover_drm_connectors
from moonpad.layout import VALID_POSITIONS, VALID_ROTATIONS, select_layout_backend
from moonpad.presets import list_presets, parse_scale_arg
from moonpad.profiles import custom_presets_from_config, list_profiles
from moonpad.sunshine import (
    detect_sunshine_service,
    list_tune_profiles,
    sunshine_service_active,
    tailscale_ipv4,
)
from moonpad.usb import discover_usb_interfaces
from moonpad.virtual_display import select_virtual_backend

DEFAULT_WEB_PORT = 47995


@dataclass
class WebActions:
    """Callback hooks connecting the Local Web UI REST API to MoonPad operations."""

    enable_extend: Callable[[dict[str, Any]], str]
    enable_only: Callable[[dict[str, Any]], str]
    enable_mirror: Callable[[], str]
    disable: Callable[[dict[str, Any]], str]
    apply_profile: Callable[[str], str]
    apply_tune: Callable[[str], str]
    save_config: Callable[[dict[str, Any]], str]


def detect_lan_ipv4() -> str | None:
    """Best-effort detection of the host's primary LAN IPv4 address (no packets sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        ip = sock.getsockname()[0]
        return ip if ip and not ip.startswith("127.") else None
    except OSError:
        return None
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# Compact pure-Python QR Code SVG generator (Versions 1..6, Error Correction L)
# ---------------------------------------------------------------------------

_QR_EC_CODEWORDS_L = {1: 7, 2: 10, 3: 15, 4: 20, 5: 26, 6: 36}
_QR_TOTAL_CODEWORDS = {1: 26, 2: 44, 3: 70, 4: 100, 5: 134, 6: 172}
_QR_ALIGN_POS = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34]}


def _gf_mul(x: int, y: int) -> int:
    r = 0
    while y:
        if y & 1:
            r ^= x
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
        y >>= 1
    return r


def _rs_encode(data: list[int], ec_count: int) -> list[int]:
    gen = [1]
    for i in range(ec_count):
        nxt = [0] * (len(gen) + 1)
        alpha = 1
        for _ in range(i):
            alpha = _gf_mul(alpha, 2)
        for j, coeff in enumerate(gen):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, alpha)
        gen = nxt

    rem = [0] * ec_count
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        for j in range(ec_count):
            rem[j] ^= _gf_mul(gen[j + 1], factor)
    return rem


def _qr_encode_matrix(text: str) -> list[list[bool]]:
    """Generate a scannable QR code boolean matrix (Version 1-6, ECC Level L, Byte mode)."""
    payload = text.encode("utf-8")
    ver = 0
    for v in range(1, 7):
        data_cap = _QR_TOTAL_CODEWORDS[v] - _QR_EC_CODEWORDS_L[v]
        # 4-bit mode + 8-bit length + payload bytes + 4-bit terminator
        if len(payload) + 2 <= data_cap:
            ver = v
            break
    if ver == 0:
        raise ValueError("Text too long for compact QR code (max ~134 bytes)")

    size = 17 + 4 * ver
    data_cw = _QR_TOTAL_CODEWORDS[ver] - _QR_EC_CODEWORDS_L[ver]
    ec_cw = _QR_EC_CODEWORDS_L[ver]

    bits: list[int] = []

    def _push(val: int, length: int) -> None:
        for i in range(length - 1, -1, -1):
            bits.append((val >> i) & 1)

    _push(0b0100, 4)  # Byte mode
    _push(len(payload), 8)
    for b in payload:
        _push(b, 8)
    _push(0, min(4, data_cw * 8 - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = [
        sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    pidx = 0
    while len(codewords) < data_cw:
        codewords.append(pad_bytes[pidx % 2])
        pidx += 1

    # Versions 1-4 use 1 block; Version 5 uses 1 block (108 data, 26 ec); Version 6 uses 2 blocks (68 data, 18 ec each)
    if ver == 6:
        b1, b2 = codewords[:68], codewords[68:]
        e1, e2 = _rs_encode(b1, 18), _rs_encode(b2, 18)
        final_cw = [x for pair in zip(b1, b2) for x in pair] + [
            x for pair in zip(e1, e2) for x in pair
        ]
    else:
        final_cw = codewords + _rs_encode(codewords, ec_cw)

    stream: list[int] = []
    for cw in final_cw:
        for k in range(7, -1, -1):
            stream.append((cw >> k) & 1)

    mat: list[list[bool]] = [[False] * size for _ in range(size)]
    func: list[list[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    def _finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set_func(r, c, in_outer and (on_border or in_center))

    _finder(0, 0)
    _finder(0, size - 7)
    _finder(size - 7, 0)

    for i in range(8, size - 8):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    aligns = _QR_ALIGN_POS[ver]
    for ar in aligns:
        for ac in aligns:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    _set_func(ar + dr, ac + dc, max(abs(dr), abs(dc)) in (0, 2))

    # Reserve format info strips + dark module
    for i in range(9):
        if i != 6:
            _set_func(8, i, False)
            _set_func(i, 8, False)
    for i in range(size - 8, size):
        _set_func(8, i, False)
        _set_func(i, 8, False)
    _set_func(size - 8, 8, True)

    # Zig-zag place data bits with Mask 0: (r + c) % 2 == 0
    bit_i = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    bit = stream[bit_i] if bit_i < len(stream) else 0
                    bit_i += 1
                    masked = bit ^ (1 if (r + c) % 2 == 0 else 0)
                    mat[r][c] = bool(masked)
        col -= 2
        upward = not upward

    # Format info for ECC Level L (01) + Mask 0 (000) => 15-bit BCH + XOR 0x5412 = 0x77C4
    fmt_bits = 0x77C4
    for i in range(6):
        mat[8][i] = bool((fmt_bits >> (14 - i)) & 1)
    mat[8][7] = bool((fmt_bits >> 8) & 1)
    mat[8][8] = bool((fmt_bits >> 7) & 1)
    mat[7][8] = bool((fmt_bits >> 6) & 1)
    for i in range(6):
        mat[5 - i][8] = bool((fmt_bits >> (5 - i)) & 1)

    for i in range(8):
        mat[8][size - 1 - i] = bool((fmt_bits >> i) & 1)
    for i in range(7):
        mat[size - 7 + i][8] = bool((fmt_bits >> (14 - i)) & 1)

    return mat


def qr_svg(text: str, *, scale: int = 5, border: int = 2) -> str:
    """Render a scannable QR code as a compact inline SVG string."""
    mat = _qr_encode_matrix(text)
    n = len(mat)
    total = (n + 2 * border) * scale
    rects: list[str] = []
    for r, row in enumerate(mat):
        for c, dark in enumerate(row):
            if dark:
                x = (c + border) * scale
                y = (r + border) * scale
                rects.append(f'<rect x="{x}" y="{y}" width="{scale}" height="{scale}"/>')
    body = "".join(rects)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{total}" height="{total}" role="img" aria-label="QR Code">'
        f'<rect width="100%" height="100%" fill="#ffffff" rx="8"/>'
        f'<g fill="#0f172a">{body}</g></svg>'
    )


def build_status_payload(
    cfg: MoonpadConfig,
    *,
    bind_host: str,
    bind_port: int,
    token: str = "",
) -> dict[str, Any]:
    """Assemble full live status JSON for the Local Web UI."""
    state = RuntimeState.load()
    de = detect_desktop_environment()
    vbackend = select_virtual_backend(cfg.virtual_backend)
    lbackend = select_layout_backend(cfg.layout_backend)
    svc = detect_sunshine_service(cfg.sunshine_service)
    sun_active = sunshine_service_active(svc)
    connectors = discover_drm_connectors()
    usb_ifaces = discover_usb_interfaces()
    ts_ip = tailscale_ipv4()
    lan_ip = detect_lan_ipv4()
    extra_presets = custom_presets_from_config(cfg)
    presets_list = [
        {
            "id": "auto",
            "display_name": "Auto-match Moonlight Client",
            "mode": "Client WxH@FPS",
            "hdr_default": False,
        }
    ] + [
        {
            "id": p.id,
            "display_name": p.display_name,
            "mode": p.primary_mode.label,
            "hdr_default": p.hdr_default,
        }
        for p in list_presets(extra_presets=extra_presets)
    ]

    # Best shareable URL for iPad Safari pairing
    pair_host = (
        usb_ifaces[0].ipv4
        if (usb_ifaces and usb_ifaces[0].ipv4 and bind_host == "0.0.0.0")
        else (lan_ip if (lan_ip and bind_host == "0.0.0.0") else "127.0.0.1")
    )
    pair_url = f"http://{pair_host}:{bind_port}/"
    if token:
        pair_url += f"?token={token}"

    qr_markup = ""
    try:
        qr_markup = qr_svg(pair_url, scale=4, border=2)
    except ValueError:
        qr_markup = ""

    return {
        "version": __version__,
        "active": state.active,
        "sessions": state.all_sessions(),
        "de": de,
        "virtual_backend": vbackend.name,
        "layout_backend": lbackend.name,
        "sunshine": {"service": svc, "active": sun_active},
        "config": {
            "preset": cfg.preset,
            "position": cfg.position,
            "rotate": cfg.rotate,
            "scale": cfg.scale,
            "hdr": cfg.hdr,
            "audio": cfg.audio,
        },
        "options": {
            "presets": presets_list,
            "positions": list(VALID_POSITIONS),
            "rotations": list(VALID_ROTATIONS),
            "scales": ["auto", 1.0, 1.25, 1.5, 1.75, 2.0],
            "audio_modes": list(VALID_AUDIO_MODES),
            "tune_profiles": [
                {"id": t.id, "title": t.title, "hint": t.moonlight_bitrate_hint}
                for t in list_tune_profiles()
            ],
            "profiles": [asdict(p) for p in list_profiles(cfg)],
        },
        "network": {
            "bind_host": bind_host,
            "bind_port": bind_port,
            "lan_ip": lan_ip,
            "tailscale_ip": ts_ip,
            "usb_interfaces": [asdict(i) for i in usb_ifaces],
            "pair_url": pair_url,
            "qr_svg": qr_markup,
            "auth_required": bool(token),
        },
        "connectors": [
            {
                "name": c.name,
                "status": c.status,
                "card": c.card,
                "is_internal": c.is_internal,
                "is_vkms": c.is_vkms,
            }
            for c in connectors
        ],
    }


_INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>MoonPad — Local Sidecar Control</title>
  <style>
    :root {
      --bg: #0f1322; --card: #171c32; --card2: #1f2642; --border: #2c355c;
      --text: #e8edf9; --muted: #9aa6c7; --accent: #6366f1; --accent2: #818cf8;
      --green: #22c55e; --amber: #f59e0b; --red: #ef4444; --cyan: #38bdf8;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
           background: var(--bg); color: var(--text); line-height: 1.45; }
    header { background: linear-gradient(135deg, #171c32, #232a4d); border-bottom: 1px solid var(--border);
             padding: 16px 22px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
    header h1 { margin: 0; font-size: 1.25rem; display: flex; align-items: center; gap: 10px; }
    .badge { font-size: 0.75rem; font-weight: 700; padding: 3px 10px; border-radius: 999px; background: var(--card2); color: var(--accent2); }
    .badge.active { background: rgba(34,197,94,0.18); color: var(--green); }
    .badge.warn { background: rgba(245,158,11,0.18); color: var(--amber); }
    .badge.fail { background: rgba(239,68,68,0.18); color: var(--red); }
    main { max-width: 1120px; margin: 20px auto; padding: 0 16px 40px; display: grid;
           grid-template-columns: repeat(auto-fit, minmax(330px, 1fr)); gap: 18px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 18px; }
    .card.wide { grid-column: 1 / -1; }
    .card h2 { margin: 0 0 14px; font-size: 1rem; color: var(--accent2); display: flex; justify-content: space-between; align-items: center; }
    .btn-row { display: flex; flex-wrap: wrap; gap: 8px; }
    button { cursor: pointer; border: 1px solid var(--border); background: var(--card2); color: var(--text);
             padding: 9px 14px; border-radius: 9px; font-weight: 600; font-size: 0.88rem; transition: .15s; }
    button:hover { border-color: var(--accent2); background: #293259; }
    button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
    button.primary:hover { background: #4f46e5; }
    button.danger { background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.45); color: #fca5a5; }
    button.pill { border-radius: 999px; padding: 6px 13px; font-size: 0.82rem; }
    button.pill.selected { background: var(--accent); border-color: var(--accent); color: #fff; }
    .grid-form { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    label { display: flex; flex-direction: column; gap: 5px; font-size: 0.8rem; color: var(--muted); }
    select, input[type="text"], input[type="password"] {
      background: var(--bg); color: var(--text); border: 1px solid var(--border);
      border-radius: 8px; padding: 8px 10px; font-size: 0.88rem;
    }
    .arrange { display: grid; grid-template-columns: 1fr 1.2fr 1fr; grid-template-rows: 64px 96px 64px;
               gap: 8px; align-items: center; justify-items: center; padding: 10px; background: var(--bg);
               border-radius: 12px; border: 1px solid var(--border); }
    .slot { width: 100%; height: 100%; border: 1.5px dashed var(--border); border-radius: 10px;
            display: flex; align-items: center; justify-content: center; font-size: 0.78rem; color: var(--muted); cursor: pointer; }
    .slot.over { border-color: var(--cyan); background: rgba(56,189,248,0.1); }
    .laptop { width: 100%; height: 100%; background: #232b4f; border: 2px solid var(--accent2);
              border-radius: 10px; display: flex; flex-direction: column; align-items: center; justify-content: center; font-weight: 700; font-size: 0.86rem; }
    .tablet { background: var(--accent); color: #fff; border-radius: 8px; padding: 6px 10px; font-weight: 700;
              font-size: 0.78rem; cursor: grab; text-align: center; box-shadow: 0 4px 12px rgba(0,0,0,0.35); }
    .tablet.portrait { padding: 10px 6px; }
    .toast { position: fixed; bottom: 18px; right: 18px; background: #1e293b; border: 1px solid var(--accent2);
             color: #fff; padding: 11px 16px; border-radius: 10px; font-size: 0.86rem; max-width: 420px; display: none; z-index: 50; }
    .doc-item { display: flex; gap: 10px; padding: 8px 0; border-bottom: 1px solid rgba(44,53,92,0.5); font-size: 0.84rem; }
    .doc-item:last-child { border-bottom: none; }
    .doc-hint { color: var(--muted); font-size: 0.78rem; margin-top: 2px; }
    .pair-box { display: flex; gap: 16px; align-items: center; flex-wrap: wrap; }
    .qr-wrap svg { width: 132px; height: 132px; display: block; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.82rem; color: var(--cyan); word-break: break-all; }
    #authModal { position: fixed; inset: 0; background: rgba(8,10,18,0.85); display: none;
                 align-items: center; justify-content: center; z-index: 100; }
    #authModal .card { max-width: 340px; width: 92%; }
  </style>
</head>
<body>
  <header>
    <h1>MoonPad <span class="badge" id="verBadge">v0.4.0</span> <span class="badge" id="stateBadge">loading...</span></h1>
    <div class="btn-row">
      <button class="primary" onclick="callAction('/api/on')">Extended</button>
      <button onclick="callAction('/api/only')">Tablet Only</button>
      <button onclick="callAction('/api/mirror')">Mirror</button>
      <button class="danger" onclick="callAction('/api/off')">Turn Off</button>
    </div>
  </header>

  <main>
    <section class="card wide">
      <h2>Workflow Profiles <span style="font-size:0.78rem;color:var(--muted);font-weight:400;">One-click workspaces</span></h2>
      <div class="btn-row" id="profileBar"></div>
    </section>

    <section class="card">
      <h2>Visual Display Arrangement</h2>
      <div class="arrange" id="arrangeGrid">
        <div></div>
        <div class="slot" data-pos="above" onclick="setPos('above')" ondragover="allowDrop(event)" ondrop="dropPos(event,'above')">Above</div>
        <div></div>
        <div class="slot" data-pos="left" onclick="setPos('left')" ondragover="allowDrop(event)" ondrop="dropPos(event,'left')">Left</div>
        <div class="laptop">Primary Display<span style="font-size:0.72rem;color:var(--muted);font-weight:400;" id="deLabel">Linux</span></div>
        <div class="slot" data-pos="right" onclick="setPos('right')" ondragover="allowDrop(event)" ondrop="dropPos(event,'right')">Right</div>
        <div></div>
        <div class="slot" data-pos="below" onclick="setPos('below')" ondragover="allowDrop(event)" ondrop="dropPos(event,'below')">Below</div>
        <div></div>
      </div>
      <div style="margin-top:12px;" class="btn-row">
        <span style="font-size:0.8rem;color:var(--muted);align-self:center;">Rotate:</span>
        <button class="pill" data-rot="normal" onclick="setRot('normal')">0°</button>
        <button class="pill" data-rot="90" onclick="setRot('90')">90°</button>
        <button class="pill" data-rot="180" onclick="setRot('180')">180°</button>
        <button class="pill" data-rot="270" onclick="setRot('270')">270°</button>
      </div>
    </section>

    <section class="card">
      <h2>Display &amp; Streaming Controls</h2>
      <div class="grid-form">
        <label>Preset
          <select id="presetSel"></select>
        </label>
        <label>Scale (Auto-DPI)
          <select id="scaleSel"></select>
        </label>
        <label>Audio Routing
          <select id="audioSel"></select>
        </label>
        <label>Slot Name (Multi-Tablet)
          <input type="text" id="slotInput" value="default" />
        </label>
      </div>
      <div style="margin-top:12px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
        <label style="flex-direction:row;align-items:center;gap:8px;color:var(--text);cursor:pointer;">
          <input type="checkbox" id="hdrCheck" /> 10-bit HDR10 / BT.2020 EDID
        </label>
        <button onclick="saveConfig()">Save as Defaults</button>
      </div>
      <div style="margin-top:14px;">
        <div style="font-size:0.8rem;color:var(--muted);margin-bottom:6px;">Sunshine Quality &amp; Latency Tuning:</div>
        <div class="btn-row" id="tuneBar"></div>
      </div>
    </section>

    <section class="card">
      <h2>Pairing &amp; Network</h2>
      <div class="pair-box">
        <div class="qr-wrap" id="qrWrap"></div>
        <div style="flex:1;min-width:170px;font-size:0.85rem;">
          <div><strong>Open on iPad / LAN:</strong></div>
          <div class="mono" id="pairUrl"></div>
          <div style="margin-top:8px;color:var(--muted);" id="netDetails"></div>
          <div style="margin-top:8px;" id="slotSummary"></div>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>System Doctor <button class="pill" onclick="loadDoctor()">Refresh</button></h2>
      <div id="doctorList" style="max-height:260px;overflow-y:auto;">Loading diagnostics...</div>
    </section>
  </main>

  <div class="toast" id="toast"></div>

  <div id="authModal">
    <div class="card">
      <h2>Unlock MoonPad Web UI</h2>
      <label>Access PIN / Token
        <input type="password" id="pinInput" placeholder="Enter PIN printed in terminal" />
      </label>
      <div style="margin-top:12px;" class="btn-row">
        <button class="primary" onclick="submitPin()">Unlock</button>
      </div>
    </div>
  </div>

  <script>
    let STATE = { position: 'right', rotate: 'normal' };
    const urlTok = new URLSearchParams(location.search).get('token');
    if (urlTok) localStorage.setItem('moonpad_token', urlTok);

    function token() { return localStorage.getItem('moonpad_token') || ''; }
    function headers() {
      const h = { 'Content-Type': 'application/json' };
      if (token()) h['X-MoonPad-Token'] = token();
      return h;
    }
    function toast(msg, isErr) {
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.style.borderColor = isErr ? '#ef4444' : '#818cf8';
      el.style.display = 'block';
      clearTimeout(window._tt);
      window._tt = setTimeout(() => el.style.display = 'none', 4000);
    }
    async function api(path, body) {
      const opts = { method: body ? 'POST' : 'GET', headers: headers() };
      if (body) opts.body = JSON.stringify(body);
      const res = await fetch(path, opts);
      if (res.status === 401) {
        document.getElementById('authModal').style.display = 'flex';
        throw new Error('Authentication required');
      }
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || res.statusText);
      return data;
    }
    function submitPin() {
      localStorage.setItem('moonpad_token', document.getElementById('pinInput').value.trim());
      document.getElementById('authModal').style.display = 'none';
      loadAll();
    }
    function renderArrangement() {
      document.querySelectorAll('.slot').forEach(s => {
        const pos = s.dataset.pos;
        s.innerHTML = pos.charAt(0).toUpperCase() + pos.slice(1);
        s.classList.remove('over');
        if (pos === STATE.position) {
          const isPort = STATE.rotate === '90' || STATE.rotate === '270';
          const pill = document.createElement('div');
          pill.className = 'tablet' + (isPort ? ' portrait' : '');
          pill.draggable = true;
          pill.ondragstart = e => e.dataTransfer.setData('text/plain', 'tablet');
          pill.textContent = 'Tablet (' + STATE.rotate + '°)';
          s.innerHTML = '';
          s.appendChild(pill);
        }
      });
      document.querySelectorAll('[data-rot]').forEach(b => {
        b.classList.toggle('selected', b.dataset.rot === STATE.rotate);
      });
    }
    function allowDrop(e) { e.preventDefault(); e.currentTarget.classList.add('over'); }
    function dropPos(e, pos) { e.preventDefault(); setPos(pos); }
    function setPos(pos) { STATE.position = pos; renderArrangement(); }
    function setRot(rot) { STATE.rotate = rot; renderArrangement(); }

    function currentForm() {
      return {
        preset: document.getElementById('presetSel').value,
        position: STATE.position,
        rotate: STATE.rotate,
        scale: document.getElementById('scaleSel').value,
        hdr: document.getElementById('hdrCheck').checked,
        audio: document.getElementById('audioSel').value,
        name: document.getElementById('slotInput').value.trim() || 'default',
      };
    }
    async function callAction(path) {
      try {
        const res = await api(path, currentForm());
        toast(res.message || 'Done');
        await loadStatus();
      } catch (e) { toast(e.message, true); }
    }
    async function applyProfile(id) {
      try {
        const res = await api('/api/profile/apply', { name: id });
        toast(res.message || ('Applied profile ' + id));
        await loadStatus();
      } catch (e) { toast(e.message, true); }
    }
    async function applyTune(id) {
      try {
        const res = await api('/api/tune', { profile: id });
        toast(res.message || ('Applied tune ' + id));
      } catch (e) { toast(e.message, true); }
    }
    async function saveConfig() {
      try {
        const res = await api('/api/config/save', currentForm());
        toast(res.message || 'Defaults saved');
      } catch (e) { toast(e.message, true); }
    }
    async function loadStatus() {
      const d = await api('/api/status');
      document.getElementById('verBadge').textContent = 'v' + d.version;
      const sb = document.getElementById('stateBadge');
      const slots = Object.keys(d.sessions || {});
      sb.textContent = d.active ? ('ACTIVE (' + slots.join(', ') + ')') : 'inactive';
      sb.className = 'badge' + (d.active ? ' active' : '');
      document.getElementById('deLabel').textContent = d.de + ' • ' + d.virtual_backend;

      const fillSel = (id, items, cur) => {
        const el = document.getElementById(id);
        el.innerHTML = '';
        items.forEach(it => {
          const opt = document.createElement('option');
          opt.value = it.v; opt.textContent = it.t;
          if (String(it.v) === String(cur)) opt.selected = true;
          el.appendChild(opt);
        });
      };
      fillSel('presetSel', d.options.presets.map(p => ({ v: p.id, t: p.id + ' (' + p.mode + ')' })), d.config.preset);
      fillSel('scaleSel', d.options.scales.map(s => ({ v: s, t: s === 'auto' ? 'auto (Auto-DPI)' : (s + 'x') })), d.config.scale);
      fillSel('audioSel', d.options.audio_modes.map(a => ({ v: a, t: a })), d.config.audio);
      document.getElementById('hdrCheck').checked = !!d.config.hdr;

      STATE.position = d.config.position || 'right';
      STATE.rotate = d.config.rotate || 'normal';
      renderArrangement();

      const pb = document.getElementById('profileBar');
      pb.innerHTML = '';
      d.options.profiles.forEach(p => {
        const b = document.createElement('button');
        b.className = 'pill';
        b.title = p.description;
        b.textContent = p.id + ' (' + p.mode + ', ' + p.rotate + '°)';
        b.onclick = () => applyProfile(p.id);
        pb.appendChild(b);
      });

      const tb = document.getElementById('tuneBar');
      tb.innerHTML = '';
      d.options.tune_profiles.forEach(t => {
        const b = document.createElement('button');
        b.className = 'pill';
        b.title = t.hint;
        b.textContent = t.id;
        b.onclick = () => applyTune(t.id);
        tb.appendChild(b);
      });

      document.getElementById('qrWrap').innerHTML = d.network.qr_svg || '';
      document.getElementById('pairUrl').textContent = d.network.pair_url;
      const lines = [];
      if (d.network.lan_ip) lines.push('Wi-Fi LAN: ' + d.network.lan_ip);
      if (d.network.tailscale_ip) lines.push('Tailscale: ' + d.network.tailscale_ip);
      (d.network.usb_interfaces || []).forEach(u => lines.push('USB (' + u.name + '): ' + (u.ipv4 || 'no IP')));
      document.getElementById('netDetails').innerHTML = lines.join('<br/>') || 'Localhost only (use --lan for iPad access)';
      document.getElementById('slotSummary').textContent = slots.length ? ('Active slots: ' + slots.join(', ')) : '';
    }
    async function loadDoctor() {
      try {
        const d = await api('/api/doctor');
        const wrap = document.getElementById('doctorList');
        wrap.innerHTML = '';
        d.checks.forEach(c => {
          const row = document.createElement('div');
          row.className = 'doc-item';
          const cls = c.status === 'PASS' ? 'active' : (c.status === 'WARN' ? 'warn' : (c.status === 'FAIL' ? 'fail' : ''));
          row.innerHTML = '<div><span class="badge ' + cls + '">' + c.status + '</span></div>' +
            '<div><strong>' + c.name + '</strong> — ' + c.summary +
            (c.hint ? '<div class="doc-hint">→ ' + c.hint + '</div>' : '') + '</div>';
          wrap.appendChild(row);
        });
      } catch (e) { toast(e.message, true); }
    }
    async function loadAll() {
      try { await loadStatus(); await loadDoctor(); } catch (e) {}
    }
    loadAll();
  </script>
</body>
</html>
"""


def create_web_server(
    cfg: MoonpadConfig,
    actions: WebActions,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_WEB_PORT,
    token: str = "",
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer for MoonPad's Local Web UI."""

    class MoonpadWebHandler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            # Keep terminal output quiet unless explicit errors occur
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html_body: str) -> None:
            raw = html_body.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self, query: dict[str, list[str]]) -> bool:
            if not token:
                return True
            hdr = self.headers.get("X-MoonPad-Token", "")
            qtok = (query.get("token") or [""])[0]
            supplied = hdr or qtok
            return bool(supplied) and hmac.compare_digest(supplied, token)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 65536))
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)

            if parsed.path in ("/", "/index.html"):
                self._send_html(_INDEX_HTML)
                return

            if parsed.path.startswith("/api/"):
                if not self._check_auth(query):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid or missing token"})
                    return

                actual_port = self.server.server_address[1]
                if parsed.path == "/api/status":
                    payload = build_status_payload(
                        cfg, bind_host=host, bind_port=actual_port, token=token
                    )
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if parsed.path == "/api/doctor":
                    checks = [asdict(c) for c in run_doctor(cfg)]
                    self._send_json(HTTPStatus.OK, {"checks": checks})
                    return

                if parsed.path == "/api/profiles":
                    self._send_json(
                        HTTPStatus.OK,
                        {"profiles": [asdict(p) for p in list_profiles(cfg)]},
                    )
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if not self._check_auth(query):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid or missing token"})
                return

            try:
                body = self._read_json_body()
                if "scale" in body and body["scale"] is not None:
                    body["scale"] = parse_scale_arg(body["scale"])

                if parsed.path == "/api/on":
                    msg = actions.enable_extend(body)
                elif parsed.path == "/api/only":
                    msg = actions.enable_only(body)
                elif parsed.path == "/api/mirror":
                    msg = actions.enable_mirror()
                elif parsed.path == "/api/off":
                    msg = actions.disable(body)
                elif parsed.path == "/api/profile/apply":
                    name = str(body.get("name", "")).strip()
                    if not name:
                        raise ValueError("Missing profile name")
                    msg = actions.apply_profile(name)
                elif parsed.path == "/api/tune":
                    prof = str(body.get("profile", "")).strip()
                    if not prof:
                        raise ValueError("Missing tune profile")
                    msg = actions.apply_tune(prof)
                elif parsed.path == "/api/config/save":
                    msg = actions.save_config(body)
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
                    return

                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    return ThreadingHTTPServer((host, port), MoonpadWebHandler)


def run_web_server(
    cfg: MoonpadConfig,
    actions: WebActions,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_WEB_PORT,
    lan: bool = False,
    pin: str = "",
) -> int:
    """Start the MoonPad Local Web UI server until Ctrl-C."""
    bind_host = "0.0.0.0" if lan else host
    token = pin.strip()
    if bind_host != "127.0.0.1" and not token:
        token = f"{secrets.randbelow(1_000_000):06d}"

    server = create_web_server(cfg, actions, host=bind_host, port=port, token=token)
    actual_port = server.server_address[1]
    print(f"MoonPad v{__version__} Web UI running:")
    print(f"  Local:  http://127.0.0.1:{actual_port}/" + (f"?token={token}" if token else ""))
    if bind_host == "0.0.0.0":
        lan_ip = detect_lan_ipv4()
        if lan_ip:
            print(f"  LAN:    http://{lan_ip}:{actual_port}/?token={token}")
        for iface in discover_usb_interfaces():
            if iface.ipv4:
                print(f"  USB:    http://{iface.ipv4}:{actual_port}/?token={token} ({iface.name})")
        ts_ip = tailscale_ipv4()
        if ts_ip:
            print(f"  Tailscale: http://{ts_ip}:{actual_port}/?token={token}")
        print(f"  Access PIN: {token}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped MoonPad Web UI.")
    finally:
        server.server_close()
    return 0
