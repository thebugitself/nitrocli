# SPDX-License-Identifier: MIT
"""
Hardware backend shared by the CLI and the GUI.

Everything here is plain sysfs I/O against:

  acer-wmi-gaming   (this repo)  /sys/bus/wmi/drivers/acer-wmi-gaming/<GUID>/
                                  zone1..4, kb_effect, operation_mode,
                                  fan_mode, cpu/gpu_fan_speed + hwmon "acer_nitro"
  acer-wmi-battery  (this repo)  /sys/bus/wmi/drivers/acer-wmi-battery/
                                  health_mode, calibration_mode, temperature
  power_supply                    /sys/class/power_supply/BAT*
  platform_profile  (fallback)    /sys/firmware/acpi/platform_profile
  acer-wmi          (fallback)    mainline hwmon "acer"

No third-party packages. All errors surface as NitroError with a message that
says what to do about it.
"""
from __future__ import annotations

import errno
import glob
import json
import os
from dataclasses import dataclass, field

VERSION = "2.0.0"

WMI_DRIVERS = "/sys/bus/wmi/drivers"
GAMING_DRV = f"{WMI_DRIVERS}/acer-wmi-gaming"
LEGACY_RGB_DRV = f"{WMI_DRIVERS}/acer-wmi-rgb"
BATTERY_DRV = f"{WMI_DRIVERS}/acer-wmi-battery"
GAMING_GUID = "7A4DDFE7-5B5D-40B4-8595-4408E0CC7F56"
PLATFORM_PROFILE = "/sys/firmware/acpi/platform_profile"
STATE_FILE = os.environ.get("NITROCTL_STATE", "/var/lib/nitroctl/state.json")

ZONES = (1, 2, 3, 4)
KB_MODES = ("static", "breathing", "neon", "wave", "shifting", "zoom")
KB_MODES_WITH_COLOR = ("breathing", "shifting", "zoom")
KB_MODES_WITH_DIRECTION = ("wave", "shifting")
DIRECTIONS = {"right": 1, "left": 2}
FAN_MODES = ("auto", "max", "custom")
FAN_MIN_SAFE = 20

# names the user may type -> canonical operation_mode names
PROFILE_ALIASES = {
    "quiet": "quiet", "silent": "quiet",
    "balanced": "balanced", "default": "balanced", "normal": "balanced",
    "performance": "performance", "perf": "performance",
    "turbo": "turbo", "eco": "eco", "low-power": "eco",
}


class NitroError(Exception):
    """User-facing error."""


# --------------------------------------------------------------------------- #
# sysfs helpers
# --------------------------------------------------------------------------- #
_ERRNO_HINT = {
    errno.EOPNOTSUPP: "not supported by this firmware",
    errno.ERANGE: "value out of range",
    errno.EINVAL: "invalid value",
    errno.EIO: "firmware/EC returned an error",
    errno.ENODEV: "device not present",
}


def read(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError as exc:
        raise NitroError(f"cannot read {path}: {_ERRNO_HINT.get(exc.errno, exc.strerror)}") from exc


def read_soft(path: str, default=None):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return default


def write(path: str, value: str) -> None:
    try:
        with open(path, "w") as fh:
            fh.write(value)
    except PermissionError as exc:
        raise PermissionError(
            errno.EACCES,
            f"permission denied writing {os.path.basename(path)} "
            "(use sudo, or run scripts/install.sh to grant your group access)",
        ) from exc
    except OSError as exc:
        hint = _ERRNO_HINT.get(exc.errno, exc.strerror)
        raise NitroError(f"writing {value.strip()!r} to {os.path.basename(path)}: {hint}") from exc


def read_int(path: str, default=None):
    v = read_soft(path)
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def parse_color(s: str) -> str:
    s = s.strip().lstrip("#").lower()
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6 or any(c not in "0123456789abcdef" for c in s):
        raise NitroError(f"invalid colour {s!r}: expected RRGGBB, e.g. ff0000")
    return s


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #
def gaming_dir() -> str | None:
    devs = sorted(glob.glob(f"{GAMING_DRV}/{GAMING_GUID}-*"))
    return os.path.realpath(devs[0]) if devs else None


def legacy_rgb_dir() -> str | None:
    return LEGACY_RGB_DRV if os.path.exists(f"{LEGACY_RGB_DRV}/zone1") else None


def battery_dir() -> str | None:
    return BATTERY_DRV if os.path.exists(f"{BATTERY_DRV}/health_mode") else None


def hwmon_dirs() -> dict[str, str]:
    out = {}
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        name = read_soft(f"{d}/name")
        if name and name not in out:
            out[name] = d
    return out


def power_supply_battery() -> str | None:
    for d in sorted(glob.glob("/sys/class/power_supply/*")):
        if read_soft(f"{d}/type") == "Battery" and read_soft(f"{d}/scope") != "Device":
            return d
    return None


def ac_online() -> bool | None:
    for d in glob.glob("/sys/class/power_supply/*"):
        if read_soft(f"{d}/type") == "Mains":
            return read_soft(f"{d}/online") == "1"
    return None


def module_installed(mod: str) -> str | None:
    name = mod.replace("-", "_")
    kver = os.uname().release
    hits = glob.glob(f"/lib/modules/{kver}/**/{name}.ko*", recursive=True)
    hits += glob.glob(f"/lib/modules/{kver}/**/{mod}.ko*", recursive=True)
    return hits[0] if hits else None


def module_loaded(mod: str) -> bool:
    return os.path.isdir(f"/sys/module/{mod.replace('-', '_')}")


def module_blacklisted(mod: str) -> str | None:
    """Return the modprobe.d file that blacklists `mod`, if any."""
    name = mod.replace("-", "_")
    for d in ("/etc/modprobe.d", "/run/modprobe.d", "/usr/lib/modprobe.d", "/lib/modprobe.d"):
        for f in sorted(glob.glob(f"{d}/*.conf")):
            try:
                with open(f) as fh:
                    for line in fh:
                        tok = line.split("#", 1)[0].split()
                        if len(tok) >= 2 and tok[0] == "blacklist" and \
                                tok[1].replace("-", "_") == name:
                            return f
                        if len(tok) >= 3 and tok[0] == "install" and \
                                tok[1].replace("-", "_") == name and tok[2] in ("/bin/false", "/bin/true"):
                            return f
            except OSError:
                continue
    return None


def dmi(field_name: str) -> str:
    return read_soft(f"/sys/class/dmi/id/{field_name}", "?") or "?"


# --------------------------------------------------------------------------- #
# keyboard lighting
# --------------------------------------------------------------------------- #
@dataclass
class Effect:
    mode: str = "static"
    speed: int = 5
    brightness: int = 100
    direction: int = 1
    color: str = "ffffff"

    def to_sysfs(self) -> str:
        return f"{self.mode} {self.speed} {self.brightness} {self.direction} {self.color}\n"

    @classmethod
    def parse(cls, s: str) -> "Effect":
        p = s.split()
        e = cls()
        if p:
            e.mode = p[0]
        try:
            e.speed, e.brightness, e.direction = int(p[1]), int(p[2]), int(p[3])
            e.color = p[4]
        except (IndexError, ValueError):
            pass
        return e


class Lighting:
    def __init__(self):
        self.dir = gaming_dir()
        self.legacy = None if self.dir else legacy_rgb_dir()

    @property
    def available(self) -> bool:
        return bool(self.dir or self.legacy)

    @property
    def has_effects(self) -> bool:
        return bool(self.dir and os.path.exists(f"{self.dir}/kb_effect"))

    def _zone_path(self, z: int) -> str:
        base = self.dir or self.legacy
        if not base:
            raise NitroError("keyboard lighting driver not loaded (acer-wmi-gaming); run: nitroctl doctor")
        return f"{base}/zone{z}"

    def get_zone(self, z: int) -> str:
        return read(self._zone_path(z))

    def get_zones(self) -> dict[int, str]:
        return {z: self.get_zone(z) for z in ZONES}

    def set_zone(self, z: int, color: str) -> None:
        if z not in ZONES:
            raise NitroError(f"invalid zone {z}; use 1..4")
        write(self._zone_path(z), parse_color(color) + "\n")

    def get_effect(self) -> Effect | None:
        if not self.has_effects:
            return None
        return Effect.parse(read(f"{self.dir}/kb_effect"))

    def set_effect(self, e: Effect) -> None:
        if not self.has_effects:
            raise NitroError("lighting effects need the acer-wmi-gaming driver (run: nitroctl doctor)")
        if e.mode not in KB_MODES:
            raise NitroError(f"unknown effect {e.mode!r}; choose from: {', '.join(KB_MODES)}")
        if not 1 <= e.speed <= 9:
            raise NitroError("speed must be 1..9")
        if not 0 <= e.brightness <= 100:
            raise NitroError("brightness must be 0..100")
        e.color = parse_color(e.color)
        write(f"{self.dir}/kb_effect", e.to_sysfs())

    def set_static(self, zones: dict[int, str] | None = None, brightness: int | None = None) -> None:
        """Static mode: optional per-zone colours + optional global brightness."""
        if zones:
            for z, c in zones.items():
                self.set_zone(z, c)
        if self.has_effects:
            cur = self.get_effect() or Effect()
            bri = cur.brightness if brightness is None else brightness
            if cur.mode != "static" or brightness is not None:
                self.set_effect(Effect("static", 1, bri, 0, "000000"))

    def off(self) -> None:
        if self.has_effects:
            self.set_effect(Effect("static", 1, 0, 0, "000000"))
        else:
            for z in ZONES:
                self.set_zone(z, "000000")


# --------------------------------------------------------------------------- #
# performance profile
# --------------------------------------------------------------------------- #
class Profile:
    def __init__(self):
        g = gaming_dir()
        self.opmode = f"{g}/operation_mode" if g and os.path.exists(f"{g}/operation_mode") else None
        self.pp = PLATFORM_PROFILE if os.path.exists(PLATFORM_PROFILE) else None

    @property
    def available(self) -> bool:
        return bool(self.opmode or self.pp)

    @property
    def backend(self) -> str:
        return "acer-wmi-gaming" if self.opmode else ("platform_profile" if self.pp else "none")

    def choices(self) -> list[str]:
        if self.opmode:
            return read(self.opmode + "_choices").split()
        if self.pp:
            return read(PLATFORM_PROFILE + "_choices").split()
        return []

    def get(self) -> str:
        if self.opmode:
            return read(self.opmode)
        if self.pp:
            return read(self.pp)
        raise NitroError("no performance-profile backend; load acer-wmi-gaming (nitroctl doctor)")

    def set(self, name: str) -> str:
        if not self.available:
            raise NitroError("no performance-profile backend; load acer-wmi-gaming (nitroctl doctor)")
        choices = self.choices()
        canon = PROFILE_ALIASES.get(name, name) if self.opmode else name
        if canon not in choices:
            raise NitroError(f"{name!r} not supported here. choices: {' '.join(choices)}")
        write(self.opmode or self.pp, canon + "\n")
        return self.get()


# --------------------------------------------------------------------------- #
# fans + sensors
# --------------------------------------------------------------------------- #
@dataclass
class Sensors:
    cpu_temp: float | None = None
    gpu_temp: float | None = None
    sys_temp: float | None = None
    cpu_fan: int | None = None
    gpu_fan: int | None = None
    source: str = "none"


class Cooling:
    FAN_GROUP = {"cpu": "cpu", "1": "cpu", "gpu": "gpu", "2": "gpu"}

    def __init__(self):
        self.dir = gaming_dir()
        hw = hwmon_dirs()
        self.hwmon = hw.get("acer_nitro")
        self.mainline_hwmon = hw.get("acer")
        self.cputemp = hw.get("coretemp") or hw.get("k10temp")

    @property
    def can_control(self) -> bool:
        return bool(self.dir and os.path.exists(f"{self.dir}/fan_mode"))

    def sensors(self) -> Sensors:
        s = Sensors()
        h = self.hwmon
        if h:
            s.source = "acer-wmi-gaming"
            for n in (1, 2, 3):
                label = read_soft(f"{h}/temp{n}_label", "")
                val = read_int(f"{h}/temp{n}_input")
                if val is None:
                    continue
                c = val / 1000.0
                if label == "CPU":
                    s.cpu_temp = c
                elif label == "GPU":
                    s.gpu_temp = c
                elif label == "System":
                    s.sys_temp = c
            for n in (1, 2):
                label = read_soft(f"{h}/fan{n}_label", "")
                val = read_int(f"{h}/fan{n}_input")
                if label.startswith("CPU"):
                    s.cpu_fan = val
                elif label.startswith("GPU"):
                    s.gpu_fan = val
        elif self.mainline_hwmon:
            h = self.mainline_hwmon
            s.source = "acer-wmi (mainline)"
            t = [read_int(f"{h}/temp{n}_input") for n in (1, 2, 3)]
            s.cpu_temp = t[0] / 1000 if t[0] is not None else None
            s.gpu_temp = t[1] / 1000 if t[1] is not None else None
            s.sys_temp = t[2] / 1000 if t[2] is not None else None
            s.cpu_fan = read_int(f"{h}/fan1_input")
            s.gpu_fan = read_int(f"{h}/fan2_input")
        if s.cpu_temp is None and self.cputemp:
            v = read_int(f"{self.cputemp}/temp1_input")
            if v is not None:
                s.cpu_temp = v / 1000.0
                if s.source == "none":
                    s.source = "coretemp"
        return s

    def _need(self):
        if not self.can_control:
            raise NitroError("fan control needs the acer-wmi-gaming driver (run: nitroctl doctor)")

    def get_mode(self) -> dict[str, str]:
        self._need()
        out = {}
        for tok in read(f"{self.dir}/fan_mode").split():
            k, _, v = tok.partition("=")
            out[k] = v
        return out

    def set_mode(self, mode: str, fan: str | None = None) -> None:
        self._need()
        if mode not in FAN_MODES:
            raise NitroError(f"fan mode must be one of {', '.join(FAN_MODES)}")
        if fan:
            write(f"{self.dir}/fan_mode", f"{self.FAN_GROUP[fan]}={mode}\n")
        else:
            write(f"{self.dir}/fan_mode", mode + "\n")

    def get_speed(self, fan: str) -> int | None:
        self._need()
        return read_int(f"{self.dir}/{self.FAN_GROUP[fan]}_fan_speed")

    def set_speed(self, fan: str, pct: int, force: bool = False) -> int:
        self._need()
        if fan not in self.FAN_GROUP:
            raise NitroError(f"invalid fan {fan!r}; use cpu or gpu")
        pct = int(pct)
        lo = 0 if force else FAN_MIN_SAFE
        clamped = max(lo, min(100, pct))
        write(f"{self.dir}/{self.FAN_GROUP[fan]}_fan_speed", f"{clamped}\n")
        return clamped


# --------------------------------------------------------------------------- #
# battery (Care Center)
# --------------------------------------------------------------------------- #
@dataclass
class BatteryInfo:
    present: bool = False
    status: str = "?"
    capacity: int | None = None
    health_pct: float | None = None
    full_mwh: float | None = None
    design_mwh: float | None = None
    cycles: int | None = None
    voltage: float | None = None
    power_w: float | None = None
    temp_c: float | None = None
    model: str = ""
    manufacturer: str = ""
    technology: str = ""
    ac_online: bool | None = None
    limit: bool | None = None
    calibration: bool | None = None
    time_left_h: float | None = None


class Battery:
    def __init__(self):
        self.dir = battery_dir()
        self.ps = power_supply_battery()

    @property
    def can_limit(self) -> bool:
        return bool(self.dir)

    def info(self) -> BatteryInfo:
        b = BatteryInfo()
        ps = self.ps
        if ps:
            b.present = read_soft(f"{ps}/present", "1") == "1"
            b.status = read_soft(f"{ps}/status", "?")
            b.capacity = read_int(f"{ps}/capacity")
            b.cycles = read_int(f"{ps}/cycle_count")
            b.model = read_soft(f"{ps}/model_name", "") or ""
            b.manufacturer = read_soft(f"{ps}/manufacturer", "") or ""
            b.technology = read_soft(f"{ps}/technology", "") or ""
            uv = read_int(f"{ps}/voltage_now")
            b.voltage = uv / 1e6 if uv else None
            vmin = read_int(f"{ps}/voltage_min_design") or uv
            # energy_* (uWh) or charge_* (uAh) depending on firmware
            full = read_int(f"{ps}/energy_full")
            design = read_int(f"{ps}/energy_full_design")
            now = read_int(f"{ps}/energy_now")
            if full is None:
                cf, cd, cn = (read_int(f"{ps}/charge_{k}") for k in ("full", "full_design", "now"))
                if cf and cd and vmin:
                    full, design = cf * vmin / 1e6, cd * vmin / 1e6
                    now = cn * vmin / 1e6 if cn is not None else None
            if full and design:
                b.full_mwh, b.design_mwh = full / 1000, design / 1000
                b.health_pct = 100.0 * full / design
            pw = read_int(f"{ps}/power_now")
            if pw is None:
                cur = read_int(f"{ps}/current_now")
                pw = cur * uv / 1e6 if cur is not None and uv else None
            b.power_w = abs(pw) / 1e6 if pw else 0.0 if pw == 0 else None
            if b.power_w and now is not None and full:
                if b.status == "Discharging":
                    b.time_left_h = now / (b.power_w * 1e6)
                elif b.status == "Charging":
                    b.time_left_h = (full - now) / (b.power_w * 1e6)
        b.ac_online = ac_online()
        if self.dir:
            hm = read_int(f"{self.dir}/health_mode", -1)
            cm = read_int(f"{self.dir}/calibration_mode", -1)
            b.limit = None if hm < 0 else bool(hm)
            b.calibration = None if cm < 0 else bool(cm)
            t = read_int(f"{self.dir}/temperature")
            b.temp_c = t / 1000.0 if t is not None else None
        return b

    def _need(self):
        if not self.dir:
            raise NitroError("acer-wmi-battery driver not loaded (run: nitroctl doctor)")

    def set_limit(self, on: bool) -> bool:
        self._need()
        write(f"{self.dir}/health_mode", "1\n" if on else "0\n")
        return read(f"{self.dir}/health_mode") == "1"

    def set_calibration(self, on: bool) -> bool:
        self._need()
        write(f"{self.dir}/calibration_mode", "1\n" if on else "0\n")
        return read(f"{self.dir}/calibration_mode") == "1"


# --------------------------------------------------------------------------- #
# persisted state (restored at boot by nitroctl-restore.service)
# --------------------------------------------------------------------------- #
@dataclass
class SavedState:
    zones: dict = field(default_factory=dict)
    effect: dict | None = None
    profile: str | None = None
    battery_limit: bool | None = None
    fan_mode: str | None = None
    fan_speed: dict = field(default_factory=dict)


def load_state(path: str | None = None) -> SavedState:
    path = path or STATE_FILE
    try:
        with open(path) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return SavedState()
    st = SavedState()
    for k in st.__dataclass_fields__:
        if k in raw:
            setattr(st, k, raw[k])
    return st


def save_state(st: SavedState, path: str | None = None) -> bool:
    """Best effort; returns False when the state dir is not writable."""
    path = path or STATE_FILE
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(st.__dict__, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o664)
        except OSError:
            pass
        return True
    except OSError:
        return False


def remember(**changes) -> bool:
    """Merge `changes` into the saved state (used after every successful set)."""
    st = load_state()
    for k, v in changes.items():
        if k in ("zones", "fan_speed") and isinstance(v, dict):
            cur = dict(getattr(st, k) or {})
            cur.update({str(kk): vv for kk, vv in v.items()})
            setattr(st, k, cur)
        else:
            setattr(st, k, v)
    return save_state(st)


def snapshot() -> SavedState:
    """Read the current hardware state into a SavedState."""
    st = SavedState()
    lt = Lighting()
    if lt.available:
        try:
            st.zones = {str(z): c for z, c in lt.get_zones().items()}
            e = lt.get_effect()
            st.effect = e.__dict__ if e else None
        except NitroError:
            pass
    pf = Profile()
    if pf.available:
        try:
            st.profile = pf.get()
        except NitroError:
            pass
    bt = Battery()
    if bt.can_limit:
        st.battery_limit = bt.info().limit
    cl = Cooling()
    if cl.can_control:
        try:
            modes = cl.get_mode()
            m = modes.get("cpu")
            st.fan_mode = m if m in FAN_MODES else None
            if st.fan_mode == "custom":
                st.fan_speed = {f: cl.get_speed(f) for f in ("cpu", "gpu")}
        except NitroError:
            pass
    return st


def apply_state(st: SavedState, log=print) -> int:
    """Apply a SavedState. Returns number of failures."""
    fails = 0

    def step(name, fn):
        nonlocal fails
        try:
            fn()
            log(f"  ok   {name}")
        except (NitroError, OSError) as exc:
            fails += 1
            log(f"  FAIL {name}: {exc}")

    lt = Lighting()
    if lt.available and st.zones:
        for z, c in sorted(st.zones.items()):
            step(f"zone{z} #{c}", lambda z=z, c=c: lt.set_zone(int(z), c))
    if lt.has_effects and st.effect:
        e = Effect(**{k: v for k, v in st.effect.items() if k in Effect.__dataclass_fields__})
        step(f"effect {e.mode}", lambda: lt.set_effect(e))
    if st.profile:
        step(f"profile {st.profile}", lambda: Profile().set(st.profile))
    if st.battery_limit is not None:
        step(f"battery limit {'on' if st.battery_limit else 'off'}",
             lambda: Battery().set_limit(bool(st.battery_limit)))
    cl = Cooling()
    if st.fan_mode and cl.can_control:
        if st.fan_mode == "custom" and st.fan_speed:
            for f, p in st.fan_speed.items():
                if p is not None:
                    step(f"{f} fan {p}%", lambda f=f, p=p: cl.set_speed(f, int(p)))
        else:
            step(f"fans {st.fan_mode}", lambda: cl.set_mode(st.fan_mode))
    return fails
