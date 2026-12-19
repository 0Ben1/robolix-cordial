# robolix-cordial

Fork of [luohoa97/cordial](https://github.com/luohoa97/cordial) (based on `v0.34.0`) with Roblox `2.745.1142` compatibility fixes, optional Wayland canvas scaling, and a GTK4/Libadwaita launch configuration UI.

<p align="center">
  <img src="docs/screenshots/launch_config_menu.png" alt="Roblox Cordial Launch Configuration menu" width="480">
</p>

## Features

- **Roblox `2.745.1142` compatibility (`crates/cordial-runtime/src/android/image_reader.rs`)** — Registers `AImageReader` / `AImage` / `AHardwareBuffer` failure-path symbols so newer Android Roblox builds pass bionic dynamic loading cleanly.
- **Native Maximum Framerate option** — Enables `FFlagGameBasicSettingsFramerateCap5=True` in the startup settings path (overridable per profile).
- **Optional Wayland canvas scaling (`crates/cordial-runtime/src/android/render_scale.rs`)** — Internal `0.25x`–`1.00x` render scaling via Wayland `wp_viewporter`.
- **Frame pacing, looper & deep-link tweaks** — Runtime adjustments across `frame_pacing.rs`, `looper.rs`, `deeplink.rs`, `diagnostics.rs`, and `settings.rs`.
- **GTK4/Libadwaita launch config UI & sandboxed launcher (`launcher/`)**:
  - `cordial_launcher_ui.py` — Pre-launch dialog for render-scale presets, resolution, fullscreen, UI DPI scale, Vulkan/OpenGL ES, thread mode, FPS cap, and VSync.
  - `roblox-cordial` — Parameterized `bwrap` launcher tying together config UI, profile lock handling (`prepare_profile_launch.py`), and netlink stale-socket recovery (`network_recovery.py`).

## Build Prerequisites

- Rust `1.92+`, CMake, C/C++ toolchain, and GTK4 / Libadwaita development libraries
- `bwrap` and Python 3 with PyGObject (`gtk4`, `libadwaita`) for `launcher/`
- Your own unmodified Roblox Android APK + extracted `x86_64` libraries

```bash
git clone --recursive https://github.com/0Ben1/robolix-cordial.git
cd robolix-cordial
cargo build --release
```

Run the launcher UI with environment overrides as needed:

```bash
export CORDIAL_BIN="$PWD/target/release/cordial-run"
export ROBOLIX_INPUT_DIR="$HOME/.local/share/robolix-cordial/input"
./launcher/roblox-cordial
```

## License & Status

Licensed under **GPL-3.0-or-later** (see `LICENSE`, `NOTICE`, and `THIRD-PARTY-NOTICES.md`).

Shared **as-is / not maintained**. No Roblox binaries or copyrighted assets are included.
