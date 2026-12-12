# nitroctl

**Acer NitroSense + Care Center for Linux — CLI and a small GTK app.**

`nitroctl` re-implements the hardware features of Acer's Windows utilities for
Acer Nitro / Predator laptops: keyboard lighting and effects, performance
profile, fan control, temperatures and fan speeds, the battery charge limiter,
and calibration. It talks to the firmware through two small kernel drivers that
were reverse engineered from the OEM ACPI tables and the NitroSense / Care
Center binaries.

Developed and verified on an **Acer Nitro 5 AN515-58** (`Jimny_ADH`, BIOS
V2.19), Arch Linux, `linux-zen` 7.2, Wayland/Hyprland.

---

## Features

| Feature | From | Backend | CLI | GUI |
|---|---|---|---|---|
| 4-zone keyboard colours | NitroSense | `acer-wmi-gaming` | `rgb set / zones` | Lighting |
| Lighting effects: breathing, neon, wave, shifting, zoom (speed, direction, colour) | NitroSense | `acer-wmi-gaming` | `rgb effect` | Lighting |
| Keyboard brightness / off (follows Fn keys) | NitroSense | `acer-wmi-gaming` | `rgb brightness / off` | Lighting, Dashboard |
| Performance profile: Quiet / Balanced / Performance | NitroSense | `acer-wmi-gaming` (+ `platform_profile`) | `perf` | Dashboard |
| Fan mode Auto / Max / Custom, per-fan duty | NitroSense | `acer-wmi-gaming` | `fan` | Cooling |
| CPU / GPU / system temperature, CPU / GPU fan RPM | NitroSense | `acer-wmi-gaming` → hwmon `acer_nitro` | `sensors`, `watch` | Dashboard, Cooling |
| Battery charge limit (~80%) | Care Center | `acer-wmi-battery` | `battery limit` | Battery, Dashboard |
| Battery calibration | Care Center | `acer-wmi-battery` | `battery calibrate` | Battery |
| Battery health, wear, power, time left, temperature | Care Center | `acer-wmi-battery` + `power_supply` | `battery info` | Battery |
| Settings restored at boot and after resume | — | `nitroctl-restore/resume.service` | `save`, `restore` | ☰ → Save |
| Self-diagnosis | — | — | `doctor` | ☰ → Driver status |

The performance profile is also registered as a kernel `platform_profile`, so
GNOME / KDE power-profile switchers and `powerprofilesctl` work too.

**The mainline `acer-wmi` driver is not needed.** v1 relied on it for the
profile, fans and temperatures; on machines where it is blacklisted (it often
is, because of rfkill/Wi-Fi problems) those features silently disappeared. v2
drives them directly.

> All firmware details — the WMI GUID map, every `WMBH` method id, buffer
> layouts and the NitroSense bit packing — are documented in
> [`docs/REVERSE_ENGINEERING.md`](docs/REVERSE_ENGINEERING.md), with the raw
> evidence in [`re/`](re/).

---

## Install

Requirements:

* An Acer laptop whose firmware exposes WMI GUID `7A4DDFE7-…` (gaming) and/or
  `79772EC5-…` (battery). Check: `ls /sys/bus/wmi/devices | grep -iE '7A4DDFE7|79772EC5'`
* Kernel headers matching `uname -r` **exactly** (`linux-zen-headers` etc.).
* Python ≥ 3.9. For the GUI: GTK 4 + libadwaita ≥ 1.7 + PyGObject
  (Arch: `pacman -S python-gobject gtk4 libadwaita`).

```bash
git clone … nitroctl && cd nitroctl
sudo ./scripts/install.sh
```

`install.sh` builds both drivers in a temporary directory (your checkout never
gets root-owned files), installs them for the running kernel, unloads the old
`acer-wmi-rgb` driver, installs `nitroctl` to `/usr/local`, adds a desktop
entry, a udev rule that lets your admin group (`wheel`/`sudo`; override with
`NITRO_GROUP=…`) change settings **without sudo**, and enables the restore
services. It finishes with `nitroctl doctor`.

> After a kernel update, run `sudo ./scripts/install.sh` again (the modules are
> built per kernel). Remove everything with `sudo ./scripts/uninstall.sh`
> (`--purge` also deletes saved settings).

### Try without installing

```bash
make -C kernel
sudo rmmod acer_wmi_rgb 2>/dev/null; sudo insmod kernel/acer-wmi-gaming.ko
sudo insmod kernel/acer-wmi-battery.ko     # if not already loaded
./cli/nitroctl doctor
./cli/nitroctl gui                          # changes ask for your password (pkexec) until installed
./scripts/verify.sh                         # read-only driver self-test (-w as root: write test)
```

---

## GUI

```bash
nitroctl gui           # or "NitroSense for Linux" in your app launcher
```

Four pages: **Dashboard** (live temperature / fan gauges, profile switch,
battery, quick toggles), **Lighting** (effect, brightness, speed, direction,
zone colour pickers, presets, live keyboard preview), **Cooling** (gauges,
Auto/Max/Custom, per-fan sliders) and **Battery** (charge, health, power,
charge limit, calibration, details). If your user cannot write the driver
files yet, changes go through `pkexec` (password prompt) instead of failing.

---

## CLI

```
nitroctl                      overview (profile, sensors, lighting, battery)
nitroctl doctor               what works, what doesn't, and how to fix it
nitroctl gui                  open the app
```

### Keyboard lighting

```bash
nitroctl rgb                                  # current effect + zone colours
nitroctl rgb set 8a2be2                       # all zones, static
nitroctl rgb set ff0000 -z 1,2                # zones 1 and 2
nitroctl rgb zones ff0000 ffa000 00ff6a 0080ff   # 4 zones left -> right
nitroctl rgb effect wave -s 7 -d left         # wave, speed 7, right-to-left
nitroctl rgb effect breathing -c 00e5ff       # breathing in cyan
nitroctl rgb effect neon                      # neon / spectrum cycle
nitroctl rgb effect shifting -c ff00c8 -d right
nitroctl rgb effect zoom -c ffffff -s 9
nitroctl rgb brightness 50                    # 0-100
nitroctl rgb off
```

Effects: `static breathing neon wave shifting zoom`; speed `1-9`; brightness
`0-100`; direction `left|right` (wave, shifting); colour for breathing,
shifting, zoom.

### Performance profile

```bash
nitroctl perf                     # current + choices
nitroctl perf quiet               # = nitroctl perf set quiet
nitroctl perf balanced
nitroctl perf performance
```

Choices come from the firmware (`quiet balanced performance` on AN515-58).

### Fans and sensors

```bash
nitroctl sensors                  # CPU/GPU/system °C, fan RPM, fan mode
nitroctl watch                    # live view (Ctrl-C to quit)
nitroctl fan max                  # both fans full speed
nitroctl fan custom 60 70         # CPU 60%, GPU 70%
nitroctl fan set gpu 80           # one fan (switches it to custom)
nitroctl fan auto                 # back to firmware control
```

Custom duty is clamped to ≥ 20 % unless you pass `--force`.

### Battery (Care Center)

```bash
nitroctl battery                  # limit, calibration, temperature, charge
nitroctl battery info             # + health/wear, power, voltage, cycles, model
nitroctl battery limit on         # stop charging at ~80 %
nitroctl battery limit off        # charge to 100 %
nitroctl battery calibrate on     # charge -> discharge -> charge (keep AC in)
nitroctl battery calibrate off
```

### Persistence

The EC forgets lighting on power loss and some firmware resets the profile on
resume. Every successful change is recorded in `/var/lib/nitroctl/state.json`;
`nitroctl-restore.service` (boot) and `nitroctl-resume.service` (after sleep)
run `nitroctl restore`. `nitroctl save` snapshots the current hardware state
explicitly. Calibration is never restored.

---

## Compatibility

Each feature depends on a WMI GUID, not on the model name:

| Layer | Needs | Breadth |
|---|---|---|
| Lighting, effects, fans, sensors, profile | GUID `7A4DDFE7-…` (`WMBH`) | NitroSense ships 28 Nitro/Predator model configs, all 4-zone (`PerKey=0`) with CPU+GPU fans. The driver reads the sensor and profile capability bitmaps from the firmware and only exposes what it reports. |
| Charge limit / calibration / battery temp | GUID `79772EC5-…` (`WMBE`) | Broad — many Nitro, Predator, Aspire, Swift, TravelMate models (see [frederik-h/acer-wmi-battery](https://github.com/frederik-h/acer-wmi-battery)) |

Only the AN515-58 was physically tested. On another model run `nitroctl
doctor` and `./scripts/verify.sh` first.

---

## Troubleshooting

`nitroctl doctor` diagnoses all of the following and prints the fix.

* **Profile / fans / temperatures missing** — `acer-wmi-gaming` not loaded or
  not installed for the running kernel: `sudo ./scripts/install.sh`.
* **`modprobe: FATAL: Module … not found`** — the module was built in the
  source tree but not installed for `uname -r`: run `install.sh`.
* **`Invalid module format`** — built against different headers than the
  running kernel (`modinfo -F vermagic kernel/*.ko` vs `uname -r`; the `-zenN`
  suffix must match too).
* **`Permission denied`** — install the udev rule (`install.sh`), make sure
  your user is in the chosen group, then log out/in. Or use `sudo`.
* **Fans stuck at a fixed speed** — custom/max mode overrides firmware
  control: `nitroctl fan auto`.
* **Old setup**: the previous `acer-wmi-rgb` driver binds the same GUID and
  must be unloaded (`install.sh` does it; the new modprobe config blacklists it).

---

## Layout

```
nitroctl/
├── kernel/
│   ├── acer-wmi-gaming.c     # WMBH driver: zones, effects, profile, fans, hwmon, platform_profile
│   ├── acer-wmi-battery.c    # WMBE driver: charge limit, calibration, battery temp
│   └── Makefile
├── nitroctl/                 # Python package
│   ├── core.py               # sysfs backend (shared)
│   ├── cli.py                # command line
│   └── gui.py                # GTK4 / libadwaita app
├── cli/nitroctl              # launcher
├── scripts/
│   ├── install.sh  uninstall.sh  verify.sh  nitroctl-perms
│   └── udev/  systemd/  modprobe.d/  modules-load.d/  desktop/
├── docs/REVERSE_ENGINEERING.md
└── re/                       # ACPI tables, decompiled OEM sources, tools
```

## Safety notes

* Fan *custom* / *max* bypass the firmware curve; the EC still has its own
  thermal shutdown, but prefer profiles for everyday use.
* The charge limiter is a firmware 2-state toggle (~80 % / 100 %), not an
  arbitrary percentage.
* The GPU MUX switch that NitroSense offers is deliberately not implemented.

## Credits / License

Battery WMI protocol cross-checked against
[`frederik-h/acer-wmi-battery`](https://github.com/frederik-h/acer-wmi-battery)
(on whose model list the AN515-58 appears). Kernel modules: GPL-2.0-or-later.
CLI, GUI and scripts: MIT.
