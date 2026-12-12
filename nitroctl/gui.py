# SPDX-License-Identifier: MIT
"""
nitroctl GUI - a small GTK4 / libadwaita front end for NitroSense + Care Center
features. Talks to the same sysfs backend as the CLI (nitroctl.core).

Writes that fail with EACCES fall back to `pkexec nitroctl ...`, so the app
works before the udev permission rule is installed (with a password prompt).
"""
from __future__ import annotations

import math
import os
import shutil
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import core  # noqa: E402
from .core import NitroError  # noqa: E402

APP_ID = "io.github.nitroctl"
POLL_MS = 2000

CSS = """
:root {
  --accent-bg-color: #d7263d;
  --accent-fg-color: #ffffff;
  --accent-color: #ff5468;
}
.nc-card {
  background-color: alpha(currentColor, 0.055);
  border: 1px solid alpha(currentColor, 0.08);
  border-radius: 18px;
}
.nc-hero {
  background-image: linear-gradient(120deg, alpha(#d7263d, 0.30), alpha(#d7263d, 0.04) 65%);
}
.gauge-card { padding: 14px 10px 10px 10px; }
switch:checked { background-color: #d7263d; }
switch:checked slider { background-color: #ffffff; }
scale highlight { background-color: #d7263d; }
toggle-group { background-color: alpha(currentColor, 0.06); border-radius: 99px; padding: 4px; }
toggle-group > toggle { border-radius: 99px; padding: 8px 18px; }
toggle-group > toggle:checked { background-color: #d7263d; color: #ffffff; }
levelbar block.filled, levelbar block.full, levelbar block.high { background-color: #2ec27e; }
levelbar block.low { background-color: #e5a50a; }
.pill.destructive { background-color: alpha(#d7263d, .15); color: #ff5468; }
.hero { padding: 18px 22px; }
.hero-title { font-size: 22px; font-weight: 800; }
.hero-sub { opacity: .65; }
.big-pct { font-size: 40px; font-weight: 800; font-feature-settings: "tnum"; }
.stat-value { font-size: 15px; font-weight: 700; font-feature-settings: "tnum"; }
.stat-label { font-size: 11px; opacity: .6; text-transform: uppercase; letter-spacing: 1px; }
.section-title { font-size: 12px; font-weight: 700; opacity: .7; letter-spacing: 1px; }
.swatch { min-width: 28px; min-height: 28px; padding: 0; border-radius: 99px; }
.zone-label { font-size: 11px; opacity: .65; }
.profile-toggles { padding: 4px; }
"""

PRESETS = [
    "ff0000", "ff5a00", "ffb000", "ffff00", "7cff00", "00ff6a",
    "00e5ff", "0080ff", "3c00ff", "8a2be2", "ff00c8", "ffffff",
]

PROFILE_META = {
    "eco": ("Eco", "power-profile-power-saver-symbolic"),
    "quiet": ("Quiet", "power-profile-power-saver-symbolic"),
    "balanced": ("Balanced", "power-profile-balanced-symbolic"),
    "performance": ("Performance", "power-profile-performance-symbolic"),
    "turbo": ("Turbo", "power-profile-performance-symbolic"),
    # platform_profile names (fallback backend)
    "low-power": ("Low power", "power-profile-power-saver-symbolic"),
    "balanced-performance": ("Bal.+Perf", "power-profile-balanced-symbolic"),
}


def rgba_from_hex(h: str) -> Gdk.RGBA:
    c = Gdk.RGBA()
    c.parse("#" + h)
    return c


def hex_from_rgba(c: Gdk.RGBA) -> str:
    return "%02x%02x%02x" % (round(c.red * 255), round(c.green * 255), round(c.blue * 255))


def heat_color(frac: float):
    """green -> amber -> red"""
    stops = [(0.0, (0.18, 0.76, 0.49)), (0.6, (0.96, 0.71, 0.13)), (1.0, (0.88, 0.15, 0.24))]
    frac = max(0.0, min(1.0, frac))
    for (a, ca), (b, cb) in zip(stops, stops[1:]):
        if frac <= b:
            t = (frac - a) / (b - a)
            return tuple(x + (y - x) * t for x, y in zip(ca, cb))
    return stops[-1][1]


# --------------------------------------------------------------------------- #
# custom widgets
# --------------------------------------------------------------------------- #
class Gauge(Gtk.DrawingArea):
    """Ring gauge with a value in the middle."""

    def __init__(self, label: str, unit: str, vmax: float, warn_from: float = 0.6,
                 colorize: bool = True):
        super().__init__()
        self.label, self.unit, self.vmax = label, unit, vmax
        self.colorize = colorize
        self.value: float | None = None
        self.shown = 0.0
        self.set_content_width(150)
        self.set_content_height(150)
        self.set_draw_func(self._draw)
        self._anim = None

    def set_value(self, v: float | None):
        self.value = v
        if self._anim is None:
            self._anim = GLib.timeout_add(16, self._tick)

    def _tick(self):
        target = 0.0 if self.value is None else min(1.0, self.value / self.vmax)
        self.shown += (target - self.shown) * 0.18
        self.queue_draw()
        if abs(target - self.shown) < 0.002:
            self.shown = target
            self._anim = None
            self.queue_draw()
            return False
        return True

    def _draw(self, area, cr, w, h):
        fg = self.get_color()
        size = min(w, h)
        cx, cy, r = w / 2, h / 2 + 6, size / 2 - 12
        start, end = math.radians(135), math.radians(405)
        cr.set_line_cap(1)  # round
        cr.set_line_width(11)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.10)
        cr.arc(cx, cy, r, start, end)
        cr.stroke()
        if self.value is not None and self.shown > 0.003:
            if self.colorize:
                cr.set_source_rgb(*heat_color(self.shown))
            else:
                cr.set_source_rgb(0.30, 0.62, 1.0)
            cr.arc(cx, cy, r, start, start + (end - start) * self.shown)
            cr.stroke()
        # text
        txt = "—" if self.value is None else f"{self.value:.0f}"
        cr.select_font_face("Sans", 0, 1)
        cr.set_font_size(size * 0.22)
        ext = cr.text_extents(txt)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.95)
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy + ext.height / 2 - 6)
        cr.show_text(txt)
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(size * 0.085)
        ext = cr.text_extents(self.unit)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.55)
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy + size * 0.17)
        cr.show_text(self.unit)
        cr.set_font_size(size * 0.085)
        cr.select_font_face("Sans", 0, 1)
        lab = self.label.upper()
        ext = cr.text_extents(lab)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.7)
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy + r + 4)
        cr.show_text(lab)


class KeyboardPreview(Gtk.DrawingArea):
    """Stylised 4-zone keyboard showing the current colours."""

    def __init__(self):
        super().__init__()
        self.zones = ["333333"] * 4
        self.brightness = 1.0
        self.effect = "static"
        self.set_content_height(120)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def update(self, zones, brightness, effect):
        self.zones = zones
        self.brightness = max(0.0, min(1.0, brightness / 100.0))
        self.effect = effect
        self.queue_draw()

    @staticmethod
    def _rrect(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def _draw(self, area, cr, w, h):
        fg = self.get_color()
        pad = 6
        kw = min(w - 2 * pad, 640)
        x0 = (w - kw) / 2
        y0, kh = pad, h - 2 * pad
        self._rrect(cr, x0, y0, kw, kh, 14)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.07)
        cr.fill()
        # keys: 5 rows, coloured by zone (zone = horizontal quarter)
        rows, cols = 5, 16
        gx, gy = x0 + 12, y0 + 12
        cw, ch = (kw - 24) / cols, (kh - 24) / rows
        animated = self.effect not in ("static",)
        for r in range(rows):
            for col in range(cols):
                zi = min(3, int(col / (cols / 4)))
                hx = self.zones[zi] if not animated else self.zones[zi]
                rr, gg, bb = (int(hx[i:i + 2], 16) / 255 for i in (0, 2, 4))
                a = 0.25 + 0.75 * self.brightness
                if self.brightness <= 0.001:
                    rr = gg = bb = 0.25
                    a = 0.35
                self._rrect(cr, gx + col * cw + 2, gy + r * ch + 2, cw - 4, ch - 4, 4)
                cr.set_source_rgba(rr, gg, bb, a)
                cr.fill()
        if animated:
            cr.select_font_face("Sans", 0, 1)
            cr.set_font_size(13)
            txt = f"{self.effect.upper()} EFFECT"
            ext = cr.text_extents(txt)
            self._rrect(cr, w / 2 - ext.width / 2 - 12, h / 2 - 14, ext.width + 24, 28, 14)
            cr.set_source_rgba(0, 0, 0, 0.55)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.move_to(w / 2 - ext.width / 2 - ext.x_bearing, h / 2 + ext.height / 2 - 1)
            cr.show_text(txt)


def stat(label: str) -> tuple[Gtk.Box, Gtk.Label]:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    v = Gtk.Label(label="—", xalign=0)
    v.add_css_class("stat-value")
    t = Gtk.Label(label=label, xalign=0)
    t.add_css_class("stat-label")
    box.append(v)
    box.append(t)
    return box, v


def card(child: Gtk.Widget, css: str = "") -> Gtk.Widget:
    f = Gtk.Box()
    f.add_css_class("nc-card")
    if css:
        f.add_css_class(css)
    f.append(child)
    return f


def page_scroller(child: Gtk.Widget) -> Gtk.Widget:
    clamp = Adw.Clamp(maximum_size=860, tightening_threshold=600)
    clamp.set_child(child)
    sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
    sc.set_child(clamp)
    sc.set_vexpand(True)
    return sc


# --------------------------------------------------------------------------- #
# main window
# --------------------------------------------------------------------------- #
class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="NitroSense for Linux")
        self.set_default_size(920, 700)
        self.updating = False
        self.pending: dict[str, int] = {}
        self.nitroctl_bin = self._find_cli()
        self.state = {}

        self.lighting = core.Lighting()
        self.profile = core.Profile()
        self.cooling = core.Cooling()
        self.battery = core.Battery()

        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        sw = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(sw)

        menu = Gio.Menu()
        menu.append("Driver status", "win.doctor")
        menu.append("Save settings for boot", "win.save")
        menu.append("About", "win.about")
        mb = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        header.pack_end(mb)
        for name, cb in (("doctor", self.on_doctor), ("save", self.on_save), ("about", self.on_about)):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)

        tv.add_top_bar(header)
        self.banner = Adw.Banner()
        self.banner.set_button_label("Details")
        self.banner.connect("button-clicked", lambda *_: self.on_doctor())
        tv.add_top_bar(self.banner)

        self.stack.add_titled_with_icon(self.build_dashboard(), "dash", "Dashboard", "view-grid-symbolic")
        self.stack.add_titled_with_icon(self.build_lighting(), "light", "Lighting", "keyboard-brightness-symbolic")
        self.stack.add_titled_with_icon(self.build_cooling(), "cool", "Cooling", "weather-windy-symbolic")
        self.stack.add_titled_with_icon(self.build_battery(), "bat", "Battery", "battery-level-80-charging-symbolic")
        tv.set_content(self.stack)
        bar = Adw.ViewSwitcherBar(stack=self.stack)
        tv.add_bottom_bar(bar)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 620sp"))
        bp.add_setter(bar, "reveal", True)
        bp.add_setter(sw, "visible", False)
        self.add_breakpoint(bp)

        self.toasts.set_child(tv)
        self.set_content(self.toasts)
        if os.environ.get("NITROCTL_GUI_PAGE"):
            self.stack.set_visible_child_name(os.environ["NITROCTL_GUI_PAGE"])

        self.update_banner()
        self.load_lighting()
        self.poll()
        self.timer = GLib.timeout_add(POLL_MS, self.poll)
        self.connect("close-request", self.on_close)

    # ------------------------------------------------------------------ util
    @staticmethod
    def _find_cli():
        here = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        cand = [os.path.join(here, "cli", "nitroctl"), shutil.which("nitroctl"),
                "/usr/local/bin/nitroctl"]
        for c in cand:
            if c and os.path.isfile(c) and os.access(c, os.X_OK):
                return os.path.realpath(c)
        return None

    def toast(self, msg: str, timeout: int = 3):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(msg), timeout=timeout))

    def update_banner(self):
        missing = []
        if not core.gaming_dir():
            missing.append("acer-wmi-gaming")
        if not core.battery_dir():
            missing.append("acer-wmi-battery")
        if missing:
            self.banner.set_title(f"Driver not loaded: {', '.join(missing)} — some controls are unavailable")
            self.banner.set_revealed(True)
            return
        g = core.gaming_dir()
        if g and not os.access(f"{g}/zone1", os.W_OK):
            self.banner.set_title("Changes will ask for your password (run scripts/install.sh to allow your user)")
            self.banner.set_revealed(True)
            return
        self.banner.set_revealed(False)

    def debounce(self, key: str, ms: int, fn):
        if key in self.pending:
            GLib.source_remove(self.pending.pop(key))

        def fire():
            self.pending.pop(key, None)
            fn()
            return False

        self.pending[key] = GLib.timeout_add(ms, fire)

    def apply(self, fn, cli_args: list[str], ok_msg: str | None = None, remember: dict | None = None,
              after=None):
        """Run a write; fall back to pkexec on EACCES."""
        try:
            fn()
        except PermissionError:
            self.run_privileged(cli_args, ok_msg, after)
            return
        except (NitroError, OSError) as exc:
            self.toast(str(exc), 5)
            if after:
                after()
            return
        if remember:
            core.remember(**remember)
        if ok_msg:
            self.toast(ok_msg, 2)
        if after:
            after()

    def run_privileged(self, args, ok_msg, after):
        if not (self.nitroctl_bin and shutil.which("pkexec")):
            self.toast("Permission denied — run scripts/install.sh (or start with sudo)", 6)
            return
        argv = ["pkexec", self.nitroctl_bin] + [str(a) for a in args]
        try:
            proc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
        except GLib.Error as exc:
            self.toast(f"pkexec failed: {exc.message}", 6)
            return

        def done(p, res):
            try:
                _, out, _ = p.communicate_utf8_finish(res)
            except GLib.Error as exc:
                out = exc.message
            if p.get_exit_status() == 0:
                if ok_msg:
                    self.toast(ok_msg, 2)
            elif p.get_exit_status() in (126, 127):
                self.toast("Authentication cancelled", 3)
            else:
                self.toast((out or "failed").strip().splitlines()[-1], 6)
            if after:
                after()
            self.poll()

        proc.communicate_utf8_async(None, None, done)

    # ------------------------------------------------------------ dashboard
    def build_dashboard(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(18)
        box.set_margin_bottom(24)
        box.set_margin_start(12)
        box.set_margin_end(12)

        # hero
        hero = Gtk.Box(spacing=16)
        hero.add_css_class("hero")
        txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        t = Gtk.Label(label=f"{core.dmi('product_name')}", xalign=0)
        t.add_css_class("hero-title")
        s = Gtk.Label(label=f"BIOS {core.dmi('bios_version')}  ·  Linux {os.uname().release}", xalign=0)
        s.add_css_class("hero-sub")
        txt.append(t)
        txt.append(s)
        hero.append(txt)
        self.dash_bat = Gtk.Label(label="—", xalign=1)
        self.dash_bat.add_css_class("big-pct")
        self.dash_bat_sub = Gtk.Label(label="", xalign=1)
        self.dash_bat_sub.add_css_class("hero-sub")
        bb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bb.append(self.dash_bat)
        bb.append(self.dash_bat_sub)
        hero.append(bb)
        box.append(card(hero, "nc-hero"))

        # gauges
        self.g_cpu = Gauge("CPU", "°C", 100)
        self.g_gpu = Gauge("GPU", "°C", 100)
        self.g_cfan = Gauge("CPU fan", "RPM", 7000, colorize=False)
        self.g_gfan = Gauge("GPU fan", "RPM", 7000, colorize=False)
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                           max_children_per_line=4, min_children_per_line=2,
                           column_spacing=12, row_spacing=12)
        for g in (self.g_cpu, self.g_gpu, self.g_cfan, self.g_gfan):
            flow.append(card(g, "gauge-card"))
        box.append(flow)

        # profile
        lab = Gtk.Label(label="PERFORMANCE PROFILE", xalign=0)
        lab.add_css_class("section-title")
        box.append(lab)
        self.profile_group = Adw.ToggleGroup()
        self.profile_group.add_css_class("profile-toggles")
        self.profile_group.add_css_class("round")
        if self.profile.available:
            try:
                for ch in self.profile.choices():
                    title, icon = PROFILE_META.get(ch, (ch.title(), "power-profile-balanced-symbolic"))
                    self.profile_group.add(Adw.Toggle(name=ch, label=title, icon_name=icon))
            except NitroError:
                pass
            self.profile_group.connect("notify::active-name", self.on_profile)
            box.append(self.profile_group)
        else:
            na = Gtk.Label(label="Unavailable — the acer-wmi-gaming driver is not loaded", xalign=0)
            na.add_css_class("dim-label")
            box.append(na)

        # quick toggles
        grp = Adw.PreferencesGroup(title="Quick settings")
        self.dash_limit = Adw.SwitchRow(title="Battery charge limit",
                                        subtitle="Stop charging at ~80% to extend battery lifespan")
        self.dash_limit.set_sensitive(self.battery.can_limit)
        self.dash_limit.connect("notify::active", self.on_limit)
        grp.add(self.dash_limit)
        self.dash_kb = Adw.SwitchRow(title="Keyboard backlight")
        self.dash_kb.set_sensitive(self.lighting.has_effects)
        self.dash_kb.connect("notify::active", self.on_kb_power)
        grp.add(self.dash_kb)
        box.append(grp)
        return page_scroller(box)

    # ------------------------------------------------------------- lighting
    def build_lighting(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for m in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{m}")(18 if m in ("top", "bottom") else 12)

        self.kb_preview = KeyboardPreview()
        box.append(card(self.kb_preview))

        if not self.lighting.available:
            st = Adw.StatusPage(icon_name="keyboard-brightness-symbolic", title="Lighting unavailable",
                                description="Load the acer-wmi-gaming driver (see Driver status).")
            box.append(st)
            return page_scroller(box)

        # effect group
        eg = Adw.PreferencesGroup(title="Effect")
        self.mode_row = Adw.ComboRow(title="Mode", model=Gtk.StringList.new(
            [m.title() for m in core.KB_MODES]))
        self.mode_row.set_sensitive(self.lighting.has_effects)
        self.mode_row.connect("notify::selected", self.on_effect_changed)
        eg.add(self.mode_row)

        self.bri_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 25)
        self.bri_scale.set_hexpand(True)
        self.bri_scale.set_draw_value(True)
        self.bri_scale.set_value_pos(Gtk.PositionType.RIGHT)
        for v in (0, 25, 50, 75, 100):
            self.bri_scale.add_mark(v, Gtk.PositionType.BOTTOM, None)
        self.bri_scale.connect("value-changed", self.on_effect_changed)
        r = Adw.ActionRow(title="Brightness")
        r.add_suffix(self.bri_scale)
        r.set_visible(self.lighting.has_effects)
        eg.add(r)

        self.speed_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 1, 9, 1)
        self.speed_scale.set_hexpand(True)
        self.speed_scale.set_round_digits(0)
        self.speed_scale.set_draw_value(True)
        self.speed_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.speed_scale.connect("value-changed", self.on_effect_changed)
        self.speed_row = Adw.ActionRow(title="Speed")
        self.speed_row.add_suffix(self.speed_scale)
        eg.add(self.speed_row)

        self.dir_row = Adw.ComboRow(title="Direction", model=Gtk.StringList.new(["Right", "Left"]))
        self.dir_row.connect("notify::selected", self.on_effect_changed)
        eg.add(self.dir_row)

        self.ecolor_btn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(with_alpha=False))
        self.ecolor_btn.set_valign(Gtk.Align.CENTER)
        self.ecolor_btn.connect("notify::rgba", self.on_effect_changed)
        self.ecolor_row = Adw.ActionRow(title="Effect colour")
        self.ecolor_row.add_suffix(self.ecolor_btn)
        eg.add(self.ecolor_row)
        box.append(eg)

        # zones
        zg = Adw.PreferencesGroup(title="Zone colours",
                                  description="Used by the static mode. Zone 1 is the left of the keyboard.")
        self.zone_group = zg
        zbox = Gtk.Box(spacing=12, homogeneous=True)
        zbox.set_margin_top(6)
        self.zone_btns = []
        for z in core.ZONES:
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            b = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(with_alpha=False))
            b.connect("notify::rgba", self.on_zone_changed, z)
            lab = Gtk.Label(label=f"Zone {z}")
            lab.add_css_class("zone-label")
            col.append(b)
            col.append(lab)
            zbox.append(col)
            self.zone_btns.append(b)
        zg.add(zbox)

        pal = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=12,
                          min_children_per_line=6, column_spacing=8, row_spacing=8)
        pal.set_margin_top(12)
        for hx in PRESETS:
            btn = Gtk.Button()
            btn.add_css_class("swatch")
            btn.add_css_class(f"sw-{hx}")
            btn.set_tooltip_text(f"#{hx} → all zones")
            btn.connect("clicked", self.on_preset, hx)
            pal.append(btn)
        zg.add(pal)
        box.append(zg)

        off = Gtk.Button(label="Turn lighting off", halign=Gtk.Align.CENTER)
        off.add_css_class("pill")
        off.add_css_class("destructive")
        off.connect("clicked", self.on_kb_off)
        box.append(off)
        return page_scroller(box)

    def load_lighting(self):
        if not self.lighting.available:
            return
        try:
            zones = self.lighting.get_zones()
            eff = self.lighting.get_effect()
        except NitroError as exc:
            self.toast(str(exc), 5)
            return
        self.updating = True
        try:
            for z, b in zip(core.ZONES, self.zone_btns):
                b.set_rgba(rgba_from_hex(zones[z]))
            if eff:
                if eff.mode in core.KB_MODES:
                    self.mode_row.set_selected(core.KB_MODES.index(eff.mode))
                self.bri_scale.set_value(eff.brightness)
                self.speed_scale.set_value(max(1, eff.speed))
                self.dir_row.set_selected(1 if eff.direction == 2 else 0)
                if eff.color != "000000":
                    self.ecolor_btn.set_rgba(rgba_from_hex(eff.color))
                else:
                    self.ecolor_btn.set_rgba(rgba_from_hex("ffffff"))
                self.dash_kb.set_active(eff.brightness > 0)
            self.state["zones"] = zones
            self.state["effect"] = eff
        finally:
            self.updating = False
        self.sync_lighting_widgets()

    def sync_lighting_widgets(self):
        mode = core.KB_MODES[self.mode_row.get_selected()] if self.lighting.has_effects else "static"
        self.speed_row.set_visible(mode != "static")
        self.dir_row.set_visible(mode in core.KB_MODES_WITH_DIRECTION)
        self.ecolor_row.set_visible(mode in core.KB_MODES_WITH_COLOR)
        self.zone_group.set_sensitive(mode == "static" or not self.lighting.has_effects)
        zones = [hex_from_rgba(b.get_rgba()) for b in self.zone_btns]
        bri = self.bri_scale.get_value() if self.lighting.has_effects else 100
        if mode in core.KB_MODES_WITH_COLOR:
            zones = [hex_from_rgba(self.ecolor_btn.get_rgba())] * 4
        self.kb_preview.update(zones, bri, mode)

    def current_effect(self) -> core.Effect:
        mode = core.KB_MODES[self.mode_row.get_selected()]
        return core.Effect(mode=mode, speed=int(self.speed_scale.get_value()),
                           brightness=int(round(self.bri_scale.get_value())),
                           direction=2 if self.dir_row.get_selected() == 1 else 1,
                           color=hex_from_rgba(self.ecolor_btn.get_rgba()))

    def on_effect_changed(self, *_):
        if self.updating:
            return
        self.sync_lighting_widgets()
        self.debounce("effect", 250, self.push_effect)

    def push_effect(self):
        e = self.current_effect()
        args = ["rgb", "effect", e.mode, "-s", e.speed, "-b", e.brightness,
                "-d", "left" if e.direction == 2 else "right", "-c", e.color]
        self.apply(lambda: self.lighting.set_effect(e), args, remember={"effect": dict(e.__dict__)})
        self.updating = True
        self.dash_kb.set_active(e.brightness > 0)
        self.updating = False

    def on_zone_changed(self, btn, _pspec, z):
        if self.updating:
            return
        self.sync_lighting_widgets()
        self.debounce(f"zone{z}", 200, self.push_zones)

    def push_zones(self):
        cols = [hex_from_rgba(b.get_rgba()) for b in self.zone_btns]
        zones = dict(zip(core.ZONES, cols))

        def do():
            for z, c in zones.items():
                self.lighting.set_zone(z, c)
            if self.lighting.has_effects and self.mode_row.get_selected() != 0:
                self.lighting.set_static(None, int(self.bri_scale.get_value()))

        self.apply(do, ["rgb", "zones", *cols], remember={"zones": zones})

    def on_preset(self, _btn, hx):
        self.updating = True
        for b in self.zone_btns:
            b.set_rgba(rgba_from_hex(hx))
        if self.lighting.has_effects:
            self.mode_row.set_selected(0)
            if self.bri_scale.get_value() == 0:
                self.bri_scale.set_value(100)
        self.updating = False
        self.sync_lighting_widgets()
        self.push_zones()
        if self.lighting.has_effects:
            self.push_effect()

    def on_kb_off(self, *_):
        self.updating = True
        if self.lighting.has_effects:
            self.mode_row.set_selected(0)
            self.bri_scale.set_value(0)
        self.dash_kb.set_active(False)
        self.updating = False
        self.sync_lighting_widgets()
        self.apply(self.lighting.off, ["rgb", "off"], "Keyboard lighting off")

    def on_kb_power(self, row, _p):
        if self.updating:
            return
        if row.get_active():
            self.updating = True
            if self.bri_scale.get_value() == 0:
                self.bri_scale.set_value(100)
            self.updating = False
            self.sync_lighting_widgets()
            self.push_effect()
        else:
            self.on_kb_off()

    # -------------------------------------------------------------- cooling
    def build_cooling(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for m in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{m}")(18 if m in ("top", "bottom") else 12)

        self.c_cpu = Gauge("CPU", "°C", 100)
        self.c_gpu = Gauge("GPU", "°C", 100)
        self.c_cfan = Gauge("CPU fan", "RPM", 7000, colorize=False)
        self.c_gfan = Gauge("GPU fan", "RPM", 7000, colorize=False)
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                           max_children_per_line=4, min_children_per_line=2,
                           column_spacing=12, row_spacing=12)
        for g in (self.c_cpu, self.c_gpu, self.c_cfan, self.c_gfan):
            flow.append(card(g, "gauge-card"))
        box.append(flow)

        lab = Gtk.Label(label="FAN CONTROL", xalign=0)
        lab.add_css_class("section-title")
        box.append(lab)
        self.fan_group = Adw.ToggleGroup()
        self.fan_group.add_css_class("round")
        self.fan_group.add(Adw.Toggle(name="auto", label="Auto"))
        self.fan_group.add(Adw.Toggle(name="max", label="Max"))
        self.fan_group.add(Adw.Toggle(name="custom", label="Custom"))
        self.fan_group.set_sensitive(self.cooling.can_control)
        self.fan_group.connect("notify::active-name", self.on_fan_mode)
        box.append(self.fan_group)

        grp = Adw.PreferencesGroup(
            description=f"Custom duty is clamped to ≥ {core.FAN_MIN_SAFE}%. Switch back to Auto to "
                        "return control to the firmware.")
        self.fan_scales = {}
        for fan, title in (("cpu", "CPU fan"), ("gpu", "GPU fan")):
            sc = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, core.FAN_MIN_SAFE, 100, 5)
            sc.set_hexpand(True)
            sc.set_draw_value(True)
            sc.set_value_pos(Gtk.PositionType.RIGHT)
            sc.set_format_value_func(lambda _s, v: f"{v:.0f}%")
            sc.set_value(60)
            sc.connect("value-changed", self.on_fan_speed, fan)
            row = Adw.ActionRow(title=title)
            row.add_suffix(sc)
            grp.add(row)
            self.fan_scales[fan] = (sc, row)
        self.fan_custom_grp = grp
        grp.set_sensitive(False)
        box.append(grp)

        if not self.cooling.can_control:
            box.append(Gtk.Label(label="Fan control needs the acer-wmi-gaming driver.", css_classes=["dim-label"]))
        return page_scroller(box)

    def on_fan_mode(self, grp, _p):
        if self.updating:
            return
        mode = grp.get_active_name()
        self.fan_custom_grp.set_sensitive(mode == "custom")
        if mode == "custom":
            self.push_fan_speeds()
            return
        self.apply(lambda: self.cooling.set_mode(mode), ["fan", mode], f"Fans: {mode}",
                   remember={"fan_mode": mode, "fan_speed": {}})

    def on_fan_speed(self, _sc, fan):
        if self.updating:
            return
        self.debounce("fan", 350, self.push_fan_speeds)

    def push_fan_speeds(self):
        speeds = {f: int(sc.get_value()) for f, (sc, _r) in self.fan_scales.items()}

        def do():
            for f, p in speeds.items():
                self.cooling.set_speed(f, p)

        args = ["fan", "custom", speeds["cpu"], speeds["gpu"]]
        self.apply(do, args, remember={"fan_mode": "custom", "fan_speed": speeds})

    # -------------------------------------------------------------- battery
    def build_battery(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for m in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{m}")(18 if m in ("top", "bottom") else 12)

        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        hero.add_css_class("hero")
        top = Gtk.Box(spacing=12)
        self.b_pct = Gtk.Label(label="—", xalign=0)
        self.b_pct.add_css_class("big-pct")
        self.b_status = Gtk.Label(label="", xalign=0, valign=Gtk.Align.CENTER)
        self.b_status.add_css_class("hero-sub")
        top.append(self.b_pct)
        top.append(self.b_status)
        hero.append(top)
        self.b_level = Gtk.LevelBar(min_value=0, max_value=100, hexpand=True)
        self.b_level.add_offset_value("low", 15)
        self.b_level.add_offset_value("high", 50)
        self.b_level.add_offset_value("full", 100)
        hero.append(self.b_level)
        stats = Gtk.Box(spacing=24, homogeneous=True)
        stats.set_margin_top(6)
        s1, self.b_health = stat("Health")
        s2, self.b_power = stat("Power")
        s3, self.b_temp = stat("Temperature")
        s4, self.b_time = stat("Time")
        for s_ in (s1, s2, s3, s4):
            stats.append(s_)
        hero.append(stats)
        box.append(card(hero))

        cg = Adw.PreferencesGroup(title="Care Center")
        self.b_limit = Adw.SwitchRow(
            title="Battery charge limit",
            subtitle="Stops charging at ~80% while plugged in. Recommended if you mostly use AC.")
        self.b_limit.set_sensitive(self.battery.can_limit)
        self.b_limit.connect("notify::active", self.on_limit)
        cg.add(self.b_limit)
        self.b_cal = Adw.SwitchRow(
            title="Battery calibration",
            subtitle="Full charge → discharge → charge cycle to recalibrate the gauge. Keep AC connected.")
        self.b_cal.set_sensitive(self.battery.can_limit)
        self.b_cal.connect("notify::active", self.on_calibration)
        cg.add(self.b_cal)
        box.append(cg)

        ig = Adw.PreferencesGroup(title="Details")
        self.b_rows = {}
        for key, title in (("capacity", "Capacity"), ("cycles", "Cycle count"), ("voltage", "Voltage"),
                           ("model", "Model"), ("ac", "AC adapter")):
            row = Adw.ActionRow(title=title)
            lab = Gtk.Label(label="—", css_classes=["dim-label"])
            row.add_suffix(lab)
            ig.add(row)
            self.b_rows[key] = lab
        box.append(ig)
        return page_scroller(box)

    def on_limit(self, row, _p):
        if self.updating:
            return
        on = row.get_active()
        self.updating = True
        self.dash_limit.set_active(on)
        self.b_limit.set_active(on)
        self.updating = False
        self.apply(lambda: self.battery.set_limit(on), ["battery", "limit", "on" if on else "off"],
                   f"Charge limit {'on (~80%)' if on else 'off (100%)'}", remember={"battery_limit": on})

    def on_calibration(self, row, _p):
        if self.updating:
            return
        on = row.get_active()
        if not on:
            self.apply(lambda: self.battery.set_calibration(False), ["battery", "calibrate", "off"],
                       "Calibration stopped")
            return
        dlg = Adw.AlertDialog(
            heading="Start battery calibration?",
            body="The charge limit is suspended and the battery is charged to 100%, fully "
                 "discharged and recharged. This takes several hours; keep the AC adapter "
                 "connected and turn calibration off when finished.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("start", "Start")
        dlg.set_response_appearance("start", Adw.ResponseAppearance.SUGGESTED)

        def resp(_d, r):
            if r == "start":
                self.apply(lambda: self.battery.set_calibration(True), ["battery", "calibrate", "on"],
                           "Calibration started")
            else:
                self.updating = True
                self.b_cal.set_active(False)
                self.updating = False

        dlg.connect("response", resp)
        dlg.present(self)

    # ------------------------------------------------------------- profile
    def on_profile(self, grp, _p):
        if self.updating:
            return
        name = grp.get_active_name()
        if not name:
            return
        self.apply(lambda: self.profile.set(name), ["perf", "set", name],
                   f"Profile: {PROFILE_META.get(name, (name,))[0]}", remember={"profile": name})

    # ---------------------------------------------------------------- poll
    def poll(self):
        def work():
            data = {}
            try:
                data["sensors"] = self.cooling.sensors()
                data["battery"] = self.battery.info()
                if self.profile.available:
                    data["profile"] = self.profile.get()
                if self.cooling.can_control:
                    data["fan_mode"] = self.cooling.get_mode()
                    data["fan_speed"] = {f: self.cooling.get_speed(f) for f in ("cpu", "gpu")}
                if self.lighting.has_effects:
                    data["effect"] = self.lighting.get_effect()
            except (NitroError, OSError) as exc:
                data["error"] = str(exc)
            GLib.idle_add(self.render, data)

        threading.Thread(target=work, daemon=True).start()
        return True

    def render(self, d):
        s = d.get("sensors")
        if s:
            for g in (self.g_cpu, self.c_cpu):
                g.set_value(s.cpu_temp)
            for g in (self.g_gpu, self.c_gpu):
                g.set_value(s.gpu_temp)
            for g in (self.g_cfan, self.c_cfan):
                g.set_value(s.cpu_fan)
            for g in (self.g_gfan, self.c_gfan):
                g.set_value(s.gpu_fan)
        self.updating = True
        try:
            b = d.get("battery")
            if b:
                self.render_battery(b)
            p = d.get("profile")
            if p and self.profile_group.get_active_name() != p:
                self.profile_group.set_active_name(p)
            fm = d.get("fan_mode")
            if fm and "fan" not in self.pending:
                m = fm.get("cpu")
                if m in core.FAN_MODES and self.fan_group.get_active_name() != m:
                    self.fan_group.set_active_name(m)
                self.fan_custom_grp.set_sensitive(self.fan_group.get_active_name() == "custom")
                for f, v in (d.get("fan_speed") or {}).items():
                    if v is not None and m == "custom":
                        self.fan_scales[f][0].set_value(max(core.FAN_MIN_SAFE, v))
            e = d.get("effect")
            if e and "effect" not in self.pending and e.mode in core.KB_MODES:
                # follow Fn-key brightness changes and external CLI edits
                if int(self.bri_scale.get_value()) != e.brightness:
                    self.bri_scale.set_value(e.brightness)
                if self.mode_row.get_selected() != core.KB_MODES.index(e.mode):
                    self.mode_row.set_selected(core.KB_MODES.index(e.mode))
                self.dash_kb.set_active(e.brightness > 0)
                self.sync_lighting_widgets()
        finally:
            self.updating = False
        return False

    def render_battery(self, b: core.BatteryInfo):
        pct = b.capacity
        self.dash_bat.set_label(f"{pct}%" if pct is not None else "—")
        self.b_pct.set_label(f"{pct}%" if pct is not None else "—")
        st = b.status
        if b.limit and b.ac_online and st in ("Not charging", "Full"):
            st = "Held by charge limit"
        self.dash_bat_sub.set_label(f"Battery · {st}")
        self.b_status.set_label(st)
        self.b_level.set_value(pct or 0)
        self.b_health.set_label(f"{b.health_pct:.0f}%" if b.health_pct else "—")
        self.b_power.set_label(f"{b.power_w:.1f} W" if b.power_w is not None else "—")
        self.b_temp.set_label(f"{b.temp_c:.1f} °C" if b.temp_c is not None else "—")
        if b.time_left_h:
            self.b_time.set_label(f"{int(b.time_left_h)}h {int(b.time_left_h * 60) % 60:02d}m")
        else:
            self.b_time.set_label("—")
        if b.limit is not None:
            self.b_limit.set_active(b.limit)
            self.dash_limit.set_active(b.limit)
        if b.calibration is not None:
            self.b_cal.set_active(b.calibration)
        if b.full_mwh:
            self.b_rows["capacity"].set_label(f"{b.full_mwh / 1000:.1f} Wh of {b.design_mwh / 1000:.1f} Wh design")
        self.b_rows["cycles"].set_label(str(b.cycles) if b.cycles else "not reported")
        self.b_rows["voltage"].set_label(f"{b.voltage:.2f} V" if b.voltage else "—")
        self.b_rows["model"].set_label(f"{b.manufacturer.strip()} {b.model}".strip() or "—")
        self.b_rows["ac"].set_label("connected" if b.ac_online else "disconnected")

    # -------------------------------------------------------------- dialogs
    def on_doctor(self, *_):
        import contextlib
        import io

        from . import cli
        buf = io.StringIO()
        old = cli.USE_COLOR
        cli.USE_COLOR = False
        with contextlib.redirect_stdout(buf):
            cli.cmd_doctor(None)
        cli.USE_COLOR = old
        dlg = Adw.Dialog(title="Driver status", content_width=640, content_height=480)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        for m in ("top", "bottom", "start", "end"):
            getattr(view, f"set_{m}_margin")(12)
        view.get_buffer().set_text(buf.getvalue())
        sc = Gtk.ScrolledWindow()
        sc.set_child(view)
        tv.set_content(sc)
        dlg.set_child(tv)
        dlg.present(self)

    def on_save(self, *_):
        st = core.snapshot()
        if core.save_state(st):
            self.toast("Saved — these settings are restored at boot")
        else:
            self.run_privileged(["save"], "Saved — restored at boot", None)

    def on_about(self, *_):
        about = Adw.AboutDialog(
            application_name="nitroctl",
            application_icon="computer-symbolic",
            version=core.VERSION,
            comments="NitroSense + Acer Care Center features for Linux.\n"
                     "Reverse engineered from the OEM firmware and Windows apps.",
            license_type=Gtk.License.MIT_X11,
            issue_url="",
        )
        about.present(self)

    def on_close(self, *_):
        GLib.source_remove(self.timer)
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self):
        Adw.Application.do_startup(self)
        prov = Gtk.CssProvider()
        prov.load_from_string(CSS + "".join(
            f".sw-{hx} {{ background: #{hx}; box-shadow: inset 0 0 0 1px alpha(black, .15); }}\n"
            for hx in PRESETS))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        win = self.props.active_window or Window(self)
        win.present()


def main(argv=None) -> int:
    return App().run(argv if argv is not None else sys.argv)
