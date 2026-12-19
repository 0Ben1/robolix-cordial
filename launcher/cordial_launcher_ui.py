#!/usr/bin/env python3
"""Pre-launch configuration dialog for Roblox Cordial."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

DEFAULT_CONFIG_PATH = Path(
    os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
) / "roblox-cordial-launcher.json"

RESOLUTIONS = [
    "1280x720",
    "1366x768",
    "1600x900",
    "1920x1080",
    "1920x1200",
    "2560x1440",
]

DPI_SCALES = [
    ("1.0", "1.0× (Default)"),
    ("1.25", "1.25× (Crisper UI)"),
    ("1.5", "1.5× (HiDPI)"),
    ("2.0", "2.0× (2x HiDPI)"),
]

GRAPHICS_BACKENDS = [
    ("vulkan", "Vulkan (Recommended)"),
    ("gles", "OpenGL ES (Fallback)"),
]

PERFORMANCE_MODES = [
    ("balanced", "Balanced (Engine Default)"),
    ("throughput", "Throughput (More Workers + Parallel Prerender)"),
    ("latency", "Latency (Smaller Physics Batch)"),
]

FRAME_RATE_CAPS = [
    ("display", "Display Refresh"),
    ("60", "60 FPS"),
    ("120", "120 FPS"),
    ("144", "144 FPS"),
    ("165", "165 FPS"),
    ("240", "240 FPS"),
]

PRESENT_MODES = [
    ("auto", "Auto (Mailbox when supported)"),
    ("uncapped", "Uncapped (Mailbox / Immediate)"),
    ("immediate", "Immediate (Min Latency, No VSync)"),
    ("mailbox", "Mailbox (Fast VSync)"),
    ("fifo", "FIFO (VSync, Power Saver)"),
    ("fifo-relaxed", "FIFO Relaxed"),
    ("off", "Engine Default"),
]

TITLE_BARS = [
    ("hidden", "Hidden (Recommended on Hyprland)"),
    ("compact", "Compact"),
    ("default", "System Default"),
]

PRESETS = {
    "performance": {
        "render_scale": 0.50,
        "performance": "throughput",
        "frame_rate_limit": "240",
        "present_mode": "uncapped",
        "dpi_scale": "1.0",
    },
    "balanced": {
        "render_scale": 0.75,
        "performance": "throughput",
        "frame_rate_limit": "240",
        "present_mode": "auto",
        "dpi_scale": "1.0",
    },
    "quality": {
        "render_scale": 1.00,
        "performance": "balanced",
        "frame_rate_limit": "display",
        "present_mode": "auto",
        "dpi_scale": "1.25",
    },
}

DEFAULT_SETTINGS = {
    "render_scale": 0.75,
    "resolution": "1280x720",
    "fullscreen": False,
    "dpi_scale": "1.0",
    "graphics": "vulkan",
    "performance": "throughput",
    "frame_rate_limit": "240",
    "present_mode": "auto",
    "title_bar": "hidden",
    "no_flag_redelivery": False,
}

RESOLUTION_RE = re.compile(r"^(\d+)x(\d+)$")
SAFE_ENV_VAL_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def clamp_render_scale(value: object) -> float:
    try:
        val = float(value)
    except (TypeError, ValueError):
        return float(DEFAULT_SETTINGS["render_scale"])
    if not (0.25 <= val <= 1.0):
        val = max(0.25, min(1.0, val))
    return round(round(val / 0.05) * 0.05, 2)


def normalize_resolution(value: object) -> str:
    if isinstance(value, str):
        m = RESOLUTION_RE.match(value.strip().lower())
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if 320 <= w <= 7680 and 240 <= h <= 4320:
                norm = f"{w}x{h}"
                if norm in RESOLUTIONS:
                    return norm
    return str(DEFAULT_SETTINGS["resolution"])


def normalize_choice(value: object, choices: list[tuple[str, str]], default: str) -> str:
    if isinstance(value, str):
        val = value.strip().lower()
        if any(k == val for k, _ in choices):
            return val
    return default


def normalize_settings(raw: dict[str, object] | None) -> dict[str, object]:
    src = raw or {}
    return {
        "render_scale": clamp_render_scale(src.get("render_scale", DEFAULT_SETTINGS["render_scale"])),
        "resolution": normalize_resolution(src.get("resolution", DEFAULT_SETTINGS["resolution"])),
        "fullscreen": bool(src.get("fullscreen", DEFAULT_SETTINGS["fullscreen"])),
        "dpi_scale": normalize_choice(src.get("dpi_scale"), DPI_SCALES, str(DEFAULT_SETTINGS["dpi_scale"])),
        "graphics": normalize_choice(src.get("graphics"), GRAPHICS_BACKENDS, str(DEFAULT_SETTINGS["graphics"])),
        "performance": normalize_choice(
            src.get("performance"), PERFORMANCE_MODES, str(DEFAULT_SETTINGS["performance"])
        ),
        "frame_rate_limit": normalize_choice(
            src.get("frame_rate_limit"), FRAME_RATE_CAPS, str(DEFAULT_SETTINGS["frame_rate_limit"])
        ),
        "present_mode": normalize_choice(
            src.get("present_mode"), PRESENT_MODES, str(DEFAULT_SETTINGS["present_mode"])
        ),
        "title_bar": normalize_choice(src.get("title_bar"), TITLE_BARS, str(DEFAULT_SETTINGS["title_bar"])),
        "no_flag_redelivery": bool(src.get("no_flag_redelivery", DEFAULT_SETTINGS["no_flag_redelivery"])),
    }


def apply_caller_env_overrides(settings: dict[str, object], env: dict[str, str]) -> dict[str, object]:
    merged = dict(settings)
    if "CORDIAL_RENDER_SCALE" in env:
        merged["render_scale"] = clamp_render_scale(env["CORDIAL_RENDER_SCALE"])
    if "CORDIAL_RESOLUTION" in env:
        merged["resolution"] = normalize_resolution(env["CORDIAL_RESOLUTION"])
    if "CORDIAL_FULLSCREEN" in env:
        merged["fullscreen"] = env["CORDIAL_FULLSCREEN"] not in ("", "0", "false", "False")
    if "CORDIAL_DPI_SCALE" in env:
        merged["dpi_scale"] = normalize_choice(env["CORDIAL_DPI_SCALE"], DPI_SCALES, str(merged["dpi_scale"]))
    if "CORDIAL_GRAPHICS" in env:
        merged["graphics"] = normalize_choice(env["CORDIAL_GRAPHICS"], GRAPHICS_BACKENDS, str(merged["graphics"]))
    if "CORDIAL_PERFORMANCE" in env:
        merged["performance"] = normalize_choice(
            env["CORDIAL_PERFORMANCE"], PERFORMANCE_MODES, str(merged["performance"])
        )
    if "CORDIAL_FRAME_RATE_LIMIT" in env:
        merged["frame_rate_limit"] = normalize_choice(
            env["CORDIAL_FRAME_RATE_LIMIT"], FRAME_RATE_CAPS, str(merged["frame_rate_limit"])
        )
    if "CORDIAL_PRESENT_MODE" in env:
        merged["present_mode"] = normalize_choice(
            env["CORDIAL_PRESENT_MODE"], PRESENT_MODES, str(merged["present_mode"])
        )
    if "CORDIAL_TITLE_BAR" in env:
        merged["title_bar"] = normalize_choice(env["CORDIAL_TITLE_BAR"], TITLE_BARS, str(merged["title_bar"]))
    if "CORDIAL_NO_FLAG_REDELIVERY" in env:
        merged["no_flag_redelivery"] = env["CORDIAL_NO_FLAG_REDELIVERY"] not in ("", "0", "false", "False")
    return merged


def matching_preset(settings: dict[str, object]) -> str | None:
    for name, preset in PRESETS.items():
        if all(settings.get(k) == v for k, v in preset.items()):
            return name
    return None


def settings_to_env(settings: dict[str, object]) -> dict[str, str]:
    s = normalize_settings(settings)
    env: dict[str, str] = {
        "CORDIAL_RENDER_SCALE": f"{s['render_scale']:.2f}",
        "CORDIAL_RESOLUTION": str(s["resolution"]),
        "CORDIAL_DPI_SCALE": str(s["dpi_scale"]),
        "CORDIAL_GRAPHICS": str(s["graphics"]),
        "CORDIAL_PERFORMANCE": str(s["performance"]),
        "CORDIAL_FRAME_RATE_LIMIT": str(s["frame_rate_limit"]),
        "CORDIAL_PRESENT_MODE": str(s["present_mode"]),
    }
    if s["fullscreen"]:
        env["CORDIAL_FULLSCREEN"] = "1"
    if s["title_bar"] != "default":
        env["CORDIAL_TITLE_BAR"] = str(s["title_bar"])
    if s["no_flag_redelivery"]:
        env["CORDIAL_NO_FLAG_REDELIVERY"] = "1"
    return env


def write_env_file(path: Path, env_map: dict[str, str]) -> None:
    lines: list[str] = []
    for key in sorted(env_map):
        val = env_map[key]
        if not key.startswith("CORDIAL_") or not SAFE_ENV_VAL_RE.match(val):
            raise ValueError(f"Unsafe environment entry: {key}={val!r}")
        lines.append(f"{key}={val}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def format_render_scale_summary(scale: float, resolution: str, fullscreen: bool) -> str:
    if abs(scale - 1.0) < 0.005:
        if fullscreen:
            return "Native resolution (1.00×) — sharpest UI and 3D"
        return f"Native buffer: {resolution.replace('x', '×')} — sharpest UI and 3D"
    m = RESOLUTION_RE.match(resolution)
    w, h = (int(m.group(1)), int(m.group(2))) if m else (1280, 720)
    rw = max(1, round(w * scale))
    rh = max(1, round(h * scale))
    pixel_reduction = round((1.0 - scale * scale) * 100)
    if fullscreen:
        return f"{scale:.2f}× of monitor size (−{pixel_reduction}% GPU pixels)"
    return f"Internal buffer: {rw}×{rh} (−{pixel_reduction}% GPU pixels)"


def load_config(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return normalize_settings(data)
    except (OSError, json.JSONDecodeError):
        pass
    return dict(DEFAULT_SETTINGS)


def save_config(path: Path, settings: dict[str, object]) -> None:
    clean = normalize_settings(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def run_gui(
    config_path: Path,
    web_join: bool,
    already_running: bool,
    env_file: Path | None,
) -> int:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, Gtk

    if already_running:
        class RunningApp(Adw.Application):
            def __init__(self) -> None:
                super().__init__(
                    application_id="org.cordial.LauncherNotice",
                    flags=Gio.ApplicationFlags.NON_UNIQUE,
                )

            def do_activate(self) -> None:
                win = Adw.ApplicationWindow(application=self, title="Roblox Cordial")
                win.set_default_size(400, 180)
                win.set_resizable(False)

                toolbar = Adw.ToolbarView()
                header = Adw.HeaderBar()
                header.set_title_widget(Adw.WindowTitle.new("Roblox Cordial", "Already Running"))
                toolbar.add_top_bar(header)

                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
                box.set_margin_top(16)
                box.set_margin_bottom(18)
                box.set_margin_start(20)
                box.set_margin_end(20)

                lbl = Gtk.Label(
                    label="An instance of Roblox Cordial is already active on this profile.\n\n"
                    "Close the running window first to launch with new settings, "
                    "or join a game from your browser to replace it."
                )
                lbl.set_wrap(True)
                lbl.set_xalign(0.0)
                box.append(lbl)

                btn = Gtk.Button(label="OK")
                btn.add_css_class("suggested-action")
                btn.set_halign(Gtk.Align.END)
                btn.connect("clicked", lambda *_: win.close())
                box.append(btn)

                toolbar.set_content(box)
                win.set_content(toolbar)
                win.set_default_widget(btn)
                win.present()
                btn.grab_focus()

        RunningApp().run(None)
        return 10

    initial = apply_caller_env_overrides(load_config(config_path), dict(os.environ))
    state = {"launched": False, "settings": initial}

    class LauncherApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(
                application_id="org.cordial.LauncherConfig",
                flags=Gio.ApplicationFlags.NON_UNIQUE,
            )

        def do_activate(self) -> None:
            style_mgr = Adw.StyleManager.get_default()
            style_mgr.set_color_scheme(Adw.ColorScheme.PREFER_DARK)

            win = Adw.ApplicationWindow(application=self, title="Roblox Cordial")
            win.set_default_size(500, 640)

            toolbar = Adw.ToolbarView()
            subtitle = "Web Join Ready" if web_join else "Launch Configuration"
            header = Adw.HeaderBar()
            header.set_title_widget(Adw.WindowTitle.new("Roblox Cordial", subtitle))
            toolbar.add_top_bar(header)

            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_vexpand(True)

            clamp = Adw.Clamp()
            clamp.set_maximum_size(520)
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
            content.set_margin_top(12)
            content.set_margin_bottom(14)
            content.set_margin_start(16)
            content.set_margin_end(16)
            clamp.set_child(content)
            scroll.set_child(clamp)
            toolbar.set_content(scroll)

            if web_join:
                banner = Adw.Banner(
                    title="Browser launch detected — adjust settings and click Join Game."
                )
                banner.set_revealed(True)
                toolbar.add_top_bar(banner)

            # Quick Preset Switcher
            preset_group = Adw.PreferencesGroup()
            preset_group.set_title("Quick Mode")
            preset_status = Gtk.Label()
            preset_status.add_css_class("dim-label")
            preset_status.add_css_class("caption")
            preset_group.set_header_suffix(preset_status)

            preset_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
            preset_box.add_css_class("linked")
            preset_box.set_homogeneous(True)

            btn_perf = Gtk.ToggleButton(label="Performance (0.50×)")
            btn_bal = Gtk.ToggleButton(label="Balanced (0.75×)")
            btn_qual = Gtk.ToggleButton(label="Native Quality (1.00×)")
            btn_bal.set_group(btn_perf)
            btn_qual.set_group(btn_perf)
            preset_box.append(btn_perf)
            preset_box.append(btn_bal)
            preset_box.append(btn_qual)
            preset_group.add(preset_box)
            content.append(preset_group)

            # Graphics & Display Group
            gfx_group = Adw.PreferencesGroup(title="Graphics &amp; Display")

            scale_row = Adw.ActionRow(title="Render Scale")
            scale_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            scale_box.set_valign(Gtk.Align.CENTER)
            scale_adj = Gtk.Adjustment(
                value=float(state["settings"]["render_scale"]),
                lower=0.25,
                upper=1.00,
                step_increment=0.05,
                page_increment=0.10,
            )
            scale_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=scale_adj)
            scale_slider.set_size_request(165, -1)
            scale_slider.set_digits(2)
            scale_slider.set_draw_value(False)
            for mark in (0.50, 0.75, 1.00):
                scale_slider.add_mark(mark, Gtk.PositionType.BOTTOM, None)
            scale_value_lbl = Gtk.Label()
            scale_value_lbl.set_width_chars(5)
            scale_value_lbl.set_xalign(1.0)
            scale_value_lbl.add_css_class("numeric")
            scale_box.append(scale_slider)
            scale_box.append(scale_value_lbl)
            scale_row.add_suffix(scale_box)
            gfx_group.add(scale_row)

            res_row = Adw.ComboRow(title="Window Size")
            res_row.set_model(Gtk.StringList.new([r.replace("x", " × ") for r in RESOLUTIONS]))
            gfx_group.add(res_row)

            fs_row = Adw.SwitchRow(
                title="Fullscreen",
                subtitle="Covers the monitor and overrides Window Size",
            )
            gfx_group.add(fs_row)

            dpi_row = Adw.ComboRow(
                title="UI Asset DPI Scale",
                subtitle="Controls Roblox UI layout and icon sharpness",
            )
            dpi_row.set_model(Gtk.StringList.new([label for _, label in DPI_SCALES]))
            gfx_group.add(dpi_row)

            backend_row = Adw.ComboRow(title="Graphics Backend")
            backend_row.set_model(Gtk.StringList.new([label for _, label in GRAPHICS_BACKENDS]))
            gfx_group.add(backend_row)

            content.append(gfx_group)

            # Performance & Pacing Group
            perf_group = Adw.PreferencesGroup(title="Performance &amp; Frame Pacing")

            perf_row = Adw.ComboRow(title="Engine Thread Mode")
            perf_row.set_model(Gtk.StringList.new([label for _, label in PERFORMANCE_MODES]))
            perf_group.add(perf_row)

            fps_row = Adw.ComboRow(title="Frame Rate Cap")
            fps_row.set_model(Gtk.StringList.new([label for _, label in FRAME_RATE_CAPS]))
            perf_group.add(fps_row)

            present_row = Adw.ComboRow(title="Present / VSync Mode")
            present_row.set_model(Gtk.StringList.new([label for _, label in PRESENT_MODES]))
            perf_group.add(present_row)

            content.append(perf_group)

            # Advanced / Stability Group
            adv_group = Adw.PreferencesGroup()
            adv_expander = Adw.ExpanderRow(
                title="Advanced &amp; Stability",
                subtitle="Title bar and flag-redelivery options",
            )

            redelivery_row = Adw.SwitchRow(
                title="Disable Flag Redelivery",
                subtitle="Workaround for IxpSettings SIGBUS; FPS cap won't re-apply after refresh",
            )
            adv_expander.add_row(redelivery_row)

            titlebar_row = Adw.ComboRow(title="Title Bar")
            titlebar_row.set_model(Gtk.StringList.new([label for _, label in TITLE_BARS]))
            adv_expander.add_row(titlebar_row)

            reset_row = Adw.ActionRow(title="Reset All Options to Default")
            reset_btn = Gtk.Button(label="Reset")
            reset_btn.set_valign(Gtk.Align.CENTER)
            reset_row.add_suffix(reset_btn)
            adv_expander.add_row(reset_row)

            adv_group.add(adv_expander)
            content.append(adv_group)

            # Bottom Action Bar
            action_bar = Gtk.ActionBar()
            cancel_btn = Gtk.Button(label="Cancel")
            launch_label = "Save & Join Game" if web_join else "Save & Launch"
            launch_btn = Gtk.Button(label=launch_label)
            launch_btn.add_css_class("suggested-action")
            action_bar.pack_start(cancel_btn)
            action_bar.pack_end(launch_btn)
            toolbar.add_bottom_bar(action_bar)

            syncing = {"active": False}

            def combo_index(choices: list[tuple[str, str]], value: str) -> int:
                for idx, (k, _) in enumerate(choices):
                    if k == value:
                        return idx
                return 0

            def refresh_dynamic_labels() -> None:
                s = state["settings"]
                scale_val = float(s["render_scale"])
                scale_value_lbl.set_text(f"{scale_val:.2f}×")
                scale_row.set_subtitle(
                    format_render_scale_summary(scale_val, str(s["resolution"]), bool(s["fullscreen"]))
                )
                res_row.set_sensitive(not bool(s["fullscreen"]))

                matched = matching_preset(s)
                syncing["active"] = True
                try:
                    btn_perf.set_active(matched == "performance")
                    btn_bal.set_active(matched == "balanced")
                    btn_qual.set_active(matched == "quality")
                    if matched is None:
                        preset_status.set_text("Custom")
                    else:
                        preset_status.set_text(f"Preset: {matched.capitalize()}")
                finally:
                    syncing["active"] = False

            def sync_widgets_from_state() -> None:
                s = state["settings"]
                syncing["active"] = True
                try:
                    scale_adj.set_value(float(s["render_scale"]))
                    res_idx = RESOLUTIONS.index(str(s["resolution"])) if s["resolution"] in RESOLUTIONS else 0
                    res_row.set_selected(res_idx)
                    fs_row.set_active(bool(s["fullscreen"]))
                    dpi_row.set_selected(combo_index(DPI_SCALES, str(s["dpi_scale"])))
                    backend_row.set_selected(combo_index(GRAPHICS_BACKENDS, str(s["graphics"])))
                    perf_row.set_selected(combo_index(PERFORMANCE_MODES, str(s["performance"])))
                    fps_row.set_selected(combo_index(FRAME_RATE_CAPS, str(s["frame_rate_limit"])))
                    present_row.set_selected(combo_index(PRESENT_MODES, str(s["present_mode"])))
                    titlebar_row.set_selected(combo_index(TITLE_BARS, str(s["title_bar"])))
                    redelivery_row.set_active(bool(s["no_flag_redelivery"]))
                finally:
                    syncing["active"] = False
                refresh_dynamic_labels()

            def on_preset_clicked(btn: Gtk.ToggleButton, name: str) -> None:
                if syncing["active"] or not btn.get_active():
                    return
                state["settings"].update(PRESETS[name])
                sync_widgets_from_state()

            btn_perf.connect("toggled", on_preset_clicked, "performance")
            btn_bal.connect("toggled", on_preset_clicked, "balanced")
            btn_qual.connect("toggled", on_preset_clicked, "quality")

            def on_scale_changed(_adj: Gtk.Adjustment) -> None:
                if syncing["active"]:
                    return
                val = clamp_render_scale(scale_adj.get_value())
                if abs(scale_adj.get_value() - val) > 0.001:
                    syncing["active"] = True
                    scale_adj.set_value(val)
                    syncing["active"] = False
                state["settings"]["render_scale"] = val
                refresh_dynamic_labels()

            scale_adj.connect("value-changed", on_scale_changed)

            def bind_combo(row: Adw.ComboRow, key: str, choices: list[str]) -> None:
                def on_sel(_r: Adw.ComboRow, _pspec: object) -> None:
                    if syncing["active"]:
                        return
                    idx = row.get_selected()
                    if 0 <= idx < len(choices):
                        state["settings"][key] = choices[idx]
                        refresh_dynamic_labels()

                row.connect("notify::selected", on_sel)

            bind_combo(res_row, "resolution", RESOLUTIONS)
            bind_combo(dpi_row, "dpi_scale", [k for k, _ in DPI_SCALES])
            bind_combo(backend_row, "graphics", [k for k, _ in GRAPHICS_BACKENDS])
            bind_combo(perf_row, "performance", [k for k, _ in PERFORMANCE_MODES])
            bind_combo(fps_row, "frame_rate_limit", [k for k, _ in FRAME_RATE_CAPS])
            bind_combo(present_row, "present_mode", [k for k, _ in PRESENT_MODES])
            bind_combo(titlebar_row, "title_bar", [k for k, _ in TITLE_BARS])

            def bind_switch(row: Adw.SwitchRow, key: str) -> None:
                def on_active(_r: Adw.SwitchRow, _pspec: object) -> None:
                    if syncing["active"]:
                        return
                    state["settings"][key] = bool(row.get_active())
                    refresh_dynamic_labels()

                row.connect("notify::active", on_active)

            bind_switch(fs_row, "fullscreen")
            bind_switch(redelivery_row, "no_flag_redelivery")

            def on_reset(_btn: Gtk.Button) -> None:
                state["settings"] = dict(DEFAULT_SETTINGS)
                sync_widgets_from_state()

            reset_btn.connect("clicked", on_reset)

            def do_launch(*_args: object) -> None:
                save_config(config_path, state["settings"])
                state["launched"] = True
                win.close()

            def do_cancel(*_args: object) -> None:
                state["launched"] = False
                win.close()

            cancel_btn.connect("clicked", do_cancel)
            launch_btn.connect("clicked", do_launch)

            key_ctrl = Gtk.EventControllerKey()

            def on_key(_ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, mods: Gdk.ModifierType) -> bool:
                if keyval == Gdk.KEY_Escape:
                    do_cancel()
                    return True
                if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and (mods & Gdk.ModifierType.CONTROL_MASK):
                    do_launch()
                    return True
                return False

            key_ctrl.connect("key-pressed", on_key)
            win.add_controller(key_ctrl)

            sync_widgets_from_state()
            win.set_content(toolbar)
            win.set_default_widget(launch_btn)
            win.present()
            launch_btn.grab_focus()

    LauncherApp().run(None)
    if not state["launched"]:
        return 10
    env_map = settings_to_env(state["settings"])
    if env_file is not None:
        write_env_file(env_file, env_map)
    else:
        print(json.dumps(env_map, sort_keys=True))
    return 0


def run_self_test() -> int:
    assert clamp_render_scale(0.1) == 0.25
    assert clamp_render_scale(1.5) == 1.00
    assert clamp_render_scale(0.73) == 0.75
    assert normalize_resolution("1920x1080") == "1920x1080"
    assert normalize_resolution("invalid") == "1280x720"

    bal = normalize_settings({**DEFAULT_SETTINGS, **PRESETS["balanced"]})
    assert matching_preset(bal) == "balanced"
    env_bal = settings_to_env(bal)
    assert env_bal["CORDIAL_RENDER_SCALE"] == "0.75"
    assert "CORDIAL_FULLSCREEN" not in env_bal

    perf = normalize_settings({**DEFAULT_SETTINGS, **PRESETS["performance"], "fullscreen": True})
    assert matching_preset(perf) == "performance"
    env_perf = settings_to_env(perf)
    assert env_perf["CORDIAL_RENDER_SCALE"] == "0.50"
    assert env_perf["CORDIAL_FULLSCREEN"] == "1"
    assert env_perf["CORDIAL_PRESENT_MODE"] == "uncapped"
    assert env_perf["CORDIAL_FRAME_RATE_LIMIT"] == "240"

    custom = dict(bal)
    custom["render_scale"] = 0.85
    assert matching_preset(custom) is None

    overridden = apply_caller_env_overrides(bal, {"CORDIAL_RENDER_SCALE": "0.6", "CORDIAL_FULLSCREEN": "1"})
    assert overridden["render_scale"] == 0.60
    assert overridden["fullscreen"] is True
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    ap.add_argument("--web-join", action="store_true")
    ap.add_argument("--already-running", action="store_true")
    ap.add_argument("--env-file", type=Path)
    ap.add_argument("--headless-env-only", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()

    if args.headless_env_only:
        settings = apply_caller_env_overrides(load_config(args.config), dict(os.environ))
        env_map = settings_to_env(settings)
        if args.env_file is not None:
            write_env_file(args.env_file, env_map)
        else:
            print(json.dumps(env_map, sort_keys=True))
        return 0

    return run_gui(args.config, args.web_join, args.already_running, args.env_file)


if __name__ == "__main__":
    raise SystemExit(main())
