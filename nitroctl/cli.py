# SPDX-License-Identifier: MIT
"""nitroctl command line interface."""
from __future__ import annotations

import argparse
import os
import sys
import time

from . import core
from .core import NitroError

USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else str(text)


def ok(t):
    return c(t, "32")


def warn(t):
    return c(t, "33")


def bad(t):
    return c(t, "31")


def dim(t):
    return c(t, "2")


def bold(t):
    return c(t, "1")


def swatch(hexcol: str) -> str:
    if not USE_COLOR:
        return ""
    r, g, b = (int(hexcol[i:i + 2], 16) for i in (0, 2, 4))
    return f"\033[48;2;{r};{g};{b}m    \033[0m "


def fmt_temp(v):
    if v is None:
        return dim("n/a")
    s = f"{v:.0f} °C"
    return bad(s) if v >= 90 else warn(s) if v >= 75 else ok(s)


def fmt(v, unit="", nd=0):
    return dim("n/a") if v is None else f"{v:.{nd}f}{unit}" if isinstance(v, float) else f"{v}{unit}"


def saved(**kw):
    if core.remember(**kw):
        return
    # only mention it once per invocation, and only when not running the restore
    if not getattr(saved, "_warned", False):
        saved._warned = True
        print(dim("(not persisted: /var/lib/nitroctl is not writable - setting resets at reboot)"))


def onoff(v):
    return v == "on"


# --------------------------------------------------------------------------- #
# battery
# --------------------------------------------------------------------------- #
def cmd_battery(a) -> int:
    bt = core.Battery()
    if a.action in ("status", "info"):
        b = bt.info()
        if not bt.can_limit:
            print(warn("acer-wmi-battery not loaded: charge limit unavailable (nitroctl doctor)"))
        if b.limit is not None:
            print(f"charge limit      : {ok('ON  (stops at ~80%)') if b.limit else 'off (charges to 100%)'}")
        if b.calibration is not None:
            print(f"calibration       : {warn('RUNNING') if b.calibration else 'inactive'}")
        print(f"battery temp      : {fmt_temp(b.temp_c)}")
        print(f"charge            : {fmt(b.capacity, '%')}  ({b.status}"
              f"{', AC' if b.ac_online else ''})")
        if b.time_left_h:
            hh, mm = int(b.time_left_h), int(b.time_left_h * 60) % 60
            print(f"time {'to full' if b.status == 'Charging' else 'left'}      : {hh}h {mm:02d}m")
        if a.action == "info":
            print(f"power             : {fmt(b.power_w, ' W', 1)}")
            print(f"voltage           : {fmt(b.voltage, ' V', 2)}")
            if b.health_pct is not None:
                print(f"health            : {b.health_pct:.1f}%  "
                      f"({b.full_mwh / 1000:.1f} / {b.design_mwh / 1000:.1f} Wh design)")
            print(f"cycle count       : {fmt(b.cycles)}")
            print(f"model             : {b.manufacturer.strip()} {b.model} ({b.technology})")
        return 0
    if a.action == "limit":
        if a.state is None:
            raise NitroError("usage: nitroctl battery limit on|off")
        got = bt.set_limit(onoff(a.state))
        print(f"charge limit -> {'ON (~80%)' if got else 'off (100%)'}")
        saved(battery_limit=got)
        return 0
    if a.action == "calibrate":
        if a.state is None:
            raise NitroError("usage: nitroctl battery calibrate on|off")
        got = bt.set_calibration(onoff(a.state))
        print(f"calibration -> {'RUNNING' if got else 'inactive'}")
        if got:
            print("keep AC connected; the firmware charges to 100%, drains, then recharges.")
            print("turn it off afterwards: nitroctl battery calibrate off")
        return 0
    if a.action == "temp":
        b = bt.info()
        print(f"{b.temp_c:.1f}" if b.temp_c is not None else "n/a")
        return 0
    return 2


# --------------------------------------------------------------------------- #
# lighting
# --------------------------------------------------------------------------- #
def parse_zones(spec: str | None) -> list[int]:
    if not spec:
        return list(core.ZONES)
    out = []
    for t in spec.split(","):
        t = t.strip()
        if t not in ("1", "2", "3", "4"):
            raise NitroError(f"invalid zone {t!r}; use 1,2,3,4 (comma separated)")
        out.append(int(t))
    return out


def cmd_rgb(a) -> int:
    lt = core.Lighting()
    if not lt.available:
        raise NitroError("keyboard lighting driver not loaded (acer-wmi-gaming). run: nitroctl doctor")

    if a.action in ("get", "status"):
        zones = lt.get_zones()
        e = lt.get_effect()
        if e:
            extra = ""
            if e.mode != "static":
                extra = f"  speed {e.speed}"
                if e.mode in core.KB_MODES_WITH_DIRECTION:
                    extra += f"  dir {'left' if e.direction == 2 else 'right'}"
                if e.mode in core.KB_MODES_WITH_COLOR:
                    extra += f"  colour {swatch(e.color)}#{e.color}"
            print(f"effect     : {bold(e.mode)}  brightness {e.brightness}%{extra}")
        for z, col in zones.items():
            print(f"zone{z}      : {swatch(col)}#{col}")
        return 0

    if a.action == "set":
        if not a.color:
            raise NitroError("usage: nitroctl rgb set RRGGBB [-z 1,2,3,4] [-b brightness]")
        color = core.parse_color(a.color)
        zones = parse_zones(a.zone)
        lt.set_static({z: color for z in zones}, a.brightness)
        print(f"zone{','.join(map(str, zones))} -> {swatch(color)}#{color}")
        saved(zones={z: color for z in zones},
              effect=(lt.get_effect().__dict__ if lt.has_effects else None))
        return 0

    if a.action == "zones":
        cols = [core.parse_color(x) for x in (a.colors or [])]
        if len(cols) != 4:
            raise NitroError("usage: nitroctl rgb zones C1 C2 C3 C4   (4 colours, left to right)")
        zones = dict(zip(core.ZONES, cols))
        lt.set_static(zones, a.brightness)
        print("  ".join(f"{swatch(v)}#{v}" for v in cols))
        saved(zones=zones, effect=(lt.get_effect().__dict__ if lt.has_effects else None))
        return 0

    if a.action == "effect":
        if not a.color and a.mode is None:
            raise NitroError("usage: nitroctl rgb effect MODE [-s 1-9] [-b 0-100] [-d left|right] [-c RRGGBB]")
        mode = a.mode or a.color
        cur = lt.get_effect() or core.Effect()
        e = core.Effect(
            mode=mode,
            speed=a.speed if a.speed is not None else (cur.speed if cur.speed else 5),
            brightness=a.brightness if a.brightness is not None else (cur.brightness or 100),
            direction=core.DIRECTIONS.get(a.direction or "", cur.direction or 1),
            color=a.effect_color or (cur.color if cur.color != "000000" else "ffffff"),
        )
        lt.set_effect(e)
        print(f"effect -> {e.mode} (speed {e.speed}, brightness {e.brightness}%)")
        saved(effect=lt.get_effect().__dict__)
        return 0

    if a.action == "brightness":
        val = a.mode if a.mode is not None else a.color
        if val is None or not str(val).isdigit():
            raise NitroError("usage: nitroctl rgb brightness 0-100")
        cur = lt.get_effect()
        if not cur:
            raise NitroError("brightness needs the acer-wmi-gaming driver")
        cur.brightness = int(val)
        if cur.mode == "unknown":
            cur.mode = "static"
        lt.set_effect(cur)
        print(f"keyboard brightness -> {cur.brightness}%")
        saved(effect=lt.get_effect().__dict__)
        return 0

    if a.action == "off":
        lt.off()
        print("keyboard lighting -> off")
        saved(effect=(lt.get_effect().__dict__ if lt.has_effects else None),
              zones={} if lt.has_effects else {z: "000000" for z in core.ZONES})
        return 0
    return 2


# --------------------------------------------------------------------------- #
# profile
# --------------------------------------------------------------------------- #
def cmd_perf(a) -> int:
    pf = core.Profile()
    if a.action in ("get", "list"):
        cur = pf.get()
        print(f"current: {bold(cur)}   {dim('(' + pf.backend + ')')}")
        for ch in pf.choices():
            print(f"  {ok('●') if ch == cur else '○'} {ch}")
        return 0
    if a.action == "set":
        if not a.profile:
            raise NitroError("usage: nitroctl perf set quiet|balanced|performance")
        got = pf.set(a.profile)
        print(f"performance profile -> {bold(got)}")
        saved(profile=got)
        return 0
    if a.action in pf.choices() or a.action in core.PROFILE_ALIASES:
        a.profile, a.action = a.action, "set"
        return cmd_perf(a)
    return 2


# --------------------------------------------------------------------------- #
# fans / sensors
# --------------------------------------------------------------------------- #
def print_sensors(cl: core.Cooling):
    s = cl.sensors()
    print(f"CPU   {fmt_temp(s.cpu_temp):>18}   fan {fmt(s.cpu_fan, ' RPM'):>10}")
    print(f"GPU   {fmt_temp(s.gpu_temp):>18}   fan {fmt(s.gpu_fan, ' RPM'):>10}")
    if s.sys_temp is not None:
        print(f"SYS   {fmt_temp(s.sys_temp):>18}")
    if cl.can_control:
        m = cl.get_mode()
        line = f"mode  cpu={m.get('cpu')} gpu={m.get('gpu')}"
        if "custom" in m.values():
            line += f"   duty cpu={cl.get_speed('cpu')}% gpu={cl.get_speed('gpu')}%"
        print(line)
    print(dim(f"source: {s.source}"))


def cmd_fan(a) -> int:
    cl = core.Cooling()
    if a.action == "status":
        print_sensors(cl)
        return 0
    if a.action == "custom" and a.fan is not None and str(a.fan).isdigit():
        # nitroctl fan custom <cpu%> [gpu%]
        cpu = int(a.fan)
        gpu = a.percent if a.percent is not None else cpu
        got = {f: cl.set_speed(f, p, a.force) for f, p in (("cpu", cpu), ("gpu", gpu))}
        print(f"fans -> custom  cpu {got['cpu']}%  gpu {got['gpu']}%")
        saved(fan_mode="custom", fan_speed=got)
        return 0
    if a.action in core.FAN_MODES and a.fan is None:
        cl.set_mode(a.action)
        print(f"fans -> {a.action}")
        saved(fan_mode=a.action, fan_speed={})
        return 0
    if a.action == "set":
        if a.fan is None or a.percent is None:
            raise NitroError("usage: nitroctl fan set cpu|gpu <percent> [--force]")
        got = cl.set_speed(a.fan, a.percent, a.force)
        if got != a.percent:
            print(warn(f"clamped {a.percent}% -> {got}% (min {core.FAN_MIN_SAFE}% without --force)"))
        name = cl.FAN_GROUP[a.fan]
        print(f"{name} fan -> custom {got}%   (restore firmware control: nitroctl fan auto)")
        saved(fan_mode="custom", fan_speed={name: got})
        return 0
    if a.action in core.FAN_MODES and a.fan:
        cl.set_mode(a.action, a.fan)
        print(f"{cl.FAN_GROUP[a.fan]} fan -> {a.action}")
        return 0
    return 2


def cmd_sensors(a) -> int:
    print_sensors(core.Cooling())
    return 0


def cmd_watch(a) -> int:
    try:
        while True:
            out = []
            cl = core.Cooling()
            s = cl.sensors()
            b = core.Battery().info()
            pf = core.Profile()
            prof = pf.get() if pf.available else "n/a"
            out.append(bold(f"nitroctl watch  ·  {time.strftime('%H:%M:%S')}  ·  profile {prof}"))
            out.append(f"CPU {fmt_temp(s.cpu_temp)}  {fmt(s.cpu_fan, ' RPM')}    "
                       f"GPU {fmt_temp(s.gpu_temp)}  {fmt(s.gpu_fan, ' RPM')}")
            out.append(f"Battery {fmt(b.capacity, '%')} {b.status}  {fmt(b.power_w, ' W', 1)}"
                       f"  limit {'on' if b.limit else 'off'}")
            sys.stdout.write("\033[H\033[J" + "\n".join(out) + "\n")
            sys.stdout.flush()
            time.sleep(a.interval)
    except KeyboardInterrupt:
        return 0


# --------------------------------------------------------------------------- #
# status / save / restore / doctor / gui
# --------------------------------------------------------------------------- #
def cmd_status(a) -> int:
    print(bold(f"{core.dmi('sys_vendor')} {core.dmi('product_name')}") +
          dim(f"  BIOS {core.dmi('bios_version')}  ·  kernel {os.uname().release}"))
    pf = core.Profile()
    if pf.available:
        print(f"\n{bold('Profile')}   {pf.get()}  {dim('of ' + ' / '.join(pf.choices()))}")
    print(f"\n{bold('Cooling')}")
    print_sensors(core.Cooling())
    lt = core.Lighting()
    if lt.available:
        print(f"\n{bold('Keyboard')}")
        a.action = "get"
        cmd_rgb(a)
    print(f"\n{bold('Battery')}")
    a.action = "status"
    cmd_battery(a)
    return 0


def cmd_save(a) -> int:
    st = core.snapshot()
    if not core.save_state(st):
        raise NitroError(f"cannot write {core.STATE_FILE} (run with sudo)")
    print(f"saved current settings to {core.STATE_FILE}")
    return 0


def cmd_restore(a) -> int:
    st = core.load_state()
    if st == core.SavedState():
        print(f"nothing saved in {core.STATE_FILE}")
        return 0
    # the drivers may still be binding right after boot
    for _ in range(20):
        if core.gaming_dir() or core.battery_dir():
            break
        time.sleep(0.5)
    print("restoring saved settings:")
    return 1 if core.apply_state(st) else 0


def cmd_doctor(a) -> int:
    def row(name, good, detail="", hint=""):
        tag = ok("OK  ") if good is True else (warn("WARN") if good is None else bad("FAIL"))
        print(f"[{tag}] {name:<24} {detail}")
        if hint:
            print(f"       {dim('→')} {hint}")

    print(bold(f"nitroctl {core.VERSION}  ·  host check"))
    print("─" * 64)
    row("machine", True, f"{core.dmi('product_name')} ({core.dmi('board_name')}), BIOS {core.dmi('bios_version')}")
    row("kernel", True, os.uname().release)

    wmi = os.listdir("/sys/bus/wmi/devices") if os.path.isdir("/sys/bus/wmi/devices") else []
    has_gaming_guid = any(d.startswith(core.GAMING_GUID) for d in wmi)
    has_bat_guid = any(d.upper().startswith("79772EC5") for d in wmi)
    row("firmware: gaming GUID", has_gaming_guid, "7A4DDFE7 (RGB / fans / sensors / profile)")
    row("firmware: battery GUID", has_bat_guid, "79772EC5 (charge limit)")

    def mod_row(mod, present, what):
        if present:
            row(mod, True, what)
            return
        inst = core.module_installed(mod)
        bl = core.module_blacklisted(mod)
        if bl:
            row(mod, False, "blacklisted", f"remove the blacklist line in {bl}")
        elif inst:
            row(mod, False, "installed but not loaded", f"sudo modprobe {mod}   (then: sudo dmesg | tail)")
        else:
            row(mod, False, f"not installed for {os.uname().release}", "sudo ./scripts/install.sh")

    g = core.gaming_dir()
    mod_row("acer-wmi-gaming", g, "lighting, effects, fans, sensors, profile")
    mod_row("acer-wmi-battery", core.battery_dir(), "charge limit, calibration, battery temp")
    if core.module_loaded("acer-wmi-rgb"):
        row("acer-wmi-rgb (old)", None, "obsolete module still loaded",
            "sudo modprobe -r acer-wmi-rgb && sudo modprobe acer-wmi-gaming")

    bl = core.module_blacklisted("acer-wmi")
    if core.module_loaded("acer-wmi"):
        row("acer-wmi (mainline)", True, "loaded (optional; extra hotkeys/rfkill)")
    else:
        row("acer-wmi (mainline)", None,
            "blacklisted (" + bl + ") - not needed by nitroctl" if bl else "not loaded - optional")

    if g:
        caps = core.read_soft(f"{g}/sensor_caps", "?")
        row("sensors (hwmon)", bool(core.hwmon_dirs().get("acer_nitro")), f"acer_nitro, caps {caps}")
        pf = core.Profile()
        row("operation modes", pf.available, " ".join(pf.choices()) if pf.available else "none")

    # permissions
    probe = [p for p in (f"{g}/zone1" if g else None,
                         f"{core.BATTERY_DRV}/health_mode" if core.battery_dir() else None) if p]
    if probe:
        writable = all(os.access(p, os.W_OK) for p in probe)
        row("write access (this user)", writable or None,
            "yes" if writable else "root only",
            "" if writable else "sudo ./scripts/install.sh  (udev rule grants your admin group)")
    st_ok = os.access(os.path.dirname(core.STATE_FILE), os.W_OK)
    row("settings persistence", st_ok or None, core.STATE_FILE,
        "" if st_ok else "created by scripts/install.sh")
    return 0


def cmd_gui(a) -> int:
    try:
        from . import gui
    except ImportError as exc:
        raise NitroError(f"GUI needs GTK4 + libadwaita (python-gobject, gtk4, libadwaita): {exc}")
    return gui.main([sys.argv[0]])


# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nitroctl",
        description="Acer NitroSense + Care Center for Linux (Nitro / Predator laptops).",
        epilog="Run without arguments for a status overview. `nitroctl gui` opens the app.",
    )
    p.add_argument("-V", "--version", action="version", version=f"nitroctl {core.VERSION}")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("status", help="overview of everything")
    s.set_defaults(func=cmd_status, zone=None)

    b = sub.add_parser("battery", help="charge limit / calibration / battery info")
    b.add_argument("action", nargs="?", default="status",
                   choices=["status", "info", "limit", "calibrate", "temp"])
    b.add_argument("state", nargs="?", choices=["on", "off"])
    b.set_defaults(func=cmd_battery)

    r = sub.add_parser("rgb", help="keyboard lighting (zones, effects, brightness)",
                       description="effects: " + ", ".join(core.KB_MODES))
    r.add_argument("action", nargs="?", default="get",
                   choices=["get", "status", "set", "zones", "effect", "brightness", "off"])
    r.add_argument("color", nargs="?", help="RRGGBB for set; effect name for effect; value for brightness")
    r.add_argument("colors", nargs="*", help=argparse.SUPPRESS)
    r.add_argument("-z", "--zone", help="zones for `set`: 1..4 comma separated (default all)")
    r.add_argument("-b", "--brightness", type=int, help="0-100")
    r.add_argument("-s", "--speed", type=int, help="effect speed 1-9")
    r.add_argument("-d", "--direction", choices=["left", "right"])
    r.add_argument("-c", "--effect-color", help="effect colour RRGGBB (breathing/shifting/zoom)")
    r.set_defaults(func=cmd_rgb, mode=None)

    pf = sub.add_parser("perf", aliases=["profile"], help="performance profile (quiet/balanced/performance)")
    pf.add_argument("action", nargs="?", default="get")
    pf.add_argument("profile", nargs="?")
    pf.set_defaults(func=cmd_perf)

    f = sub.add_parser("fan", help="fan mode / custom speed / status")
    f.add_argument("action", nargs="?", default="status", choices=["status", "auto", "max", "custom", "set"])
    f.add_argument("fan", nargs="?", help="cpu|gpu (or 1|2); for `custom`: CPU percent")
    f.add_argument("percent", nargs="?", type=int, help="0-100 (for `custom`: GPU percent)")
    f.add_argument("--force", action="store_true", help=f"allow < {core.FAN_MIN_SAFE}%%")
    f.set_defaults(func=cmd_fan)

    sn = sub.add_parser("sensors", help="temperatures + fan RPM")
    sn.set_defaults(func=cmd_sensors)

    w = sub.add_parser("watch", help="live sensor view")
    w.add_argument("-n", "--interval", type=float, default=1.5)
    w.set_defaults(func=cmd_watch)

    sv = sub.add_parser("save", help="snapshot current settings for restore at boot")
    sv.set_defaults(func=cmd_save)
    rs = sub.add_parser("restore", help="apply saved settings (run at boot by systemd)")
    rs.set_defaults(func=cmd_restore)

    d = sub.add_parser("doctor", help="check drivers, firmware and permissions")
    d.set_defaults(func=cmd_doctor)

    g = sub.add_parser("gui", help="open the graphical app")
    g.set_defaults(func=cmd_gui)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    a = parser.parse_args(argv)
    if a.cmd == "rgb":
        # `rgb zones C1 C2 C3 C4` and `rgb effect MODE` share the positional slot
        if a.action == "zones":
            a.colors = ([a.color] if a.color else []) + (a.colors or [])
        elif a.action == "effect":
            a.mode = a.color
    if not getattr(a, "func", None):
        a.func, a.zone = cmd_status, None
    try:
        return a.func(a) or 0
    except PermissionError as exc:
        print(f"{bad('ERR')}: {exc.strerror or exc}", file=sys.stderr)
        return 13
    except NitroError as exc:
        print(f"{bad('ERR')}: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
