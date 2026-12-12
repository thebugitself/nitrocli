#!/usr/bin/env bash
# Install nitroctl:
#   * build acer-wmi-gaming + acer-wmi-battery for the running kernel
#     (in a temporary copy: the source tree never gets root-owned files)
#   * install them to /lib/modules/$(uname -r)/extra, load them
#   * install the CLI/GUI to /usr/local, a desktop entry, udev permissions,
#     and a boot/resume service that restores your last settings
#
# Usage:  sudo ./scripts/install.sh
# Env:    NITRO_GROUP=<group>   group allowed to change settings without sudo
#                               (default: the invoking user's admin group, wheel/sudo)
#         KDIR=<path>           kernel build tree (default /lib/modules/$(uname -r)/build)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KVER="$(uname -r)"
KDIR="${KDIR:-/lib/modules/${KVER}/build}"
EXTRA_DIR="/lib/modules/${KVER}/extra"
PREFIX=/usr/local
LIBDIR="${PREFIX}/lib/nitroctl"

if [[ $EUID -ne 0 ]]; then
    echo "run as root:  sudo $0" >&2
    exit 1
fi

if [[ -z "${NITRO_GROUP:-}" ]]; then
    for g in wheel sudo admin; do
        if getent group "$g" >/dev/null; then NITRO_GROUP="$g"; break; fi
    done
fi
NITRO_GROUP="${NITRO_GROUP:-root}"

step() { printf '\033[1;31m==>\033[0m \033[1m%s\033[0m\n' "$*"; }

# --------------------------------------------------------------------- build
if [[ ! -d "$KDIR" ]]; then
    cat >&2 <<EOF
error: kernel build tree for ${KVER} not found at ${KDIR}
The headers must match the RUNNING kernel exactly (uname -r = ${KVER}).
   Arch:   install the matching linux*-headers, or fetch the exact version from
           https://archive.archlinux.org/packages/l/ and pass KDIR=<.../build>
           (or reboot into the kernel your installed headers belong to)
   Debian: sudo apt install linux-headers-${KVER}
EOF
    exit 1
fi

BUILD="$(mktemp -d /tmp/nitroctl-build.XXXXXX)"
trap 'rm -rf "$BUILD"' EXIT
cp "${ROOT}"/kernel/{Makefile,acer-wmi-gaming.c,acer-wmi-battery.c} "$BUILD/"
step "building modules against ${KDIR}"
make -s -C "$BUILD" KDIR="$KDIR"

for ko in "$BUILD"/*.ko; do
    vm="$(modinfo -F vermagic "$ko" | awk '{print $1}')"
    if [[ "$vm" != "$KVER" ]]; then
        echo "error: $(basename "$ko") built for '${vm}', running kernel is '${KVER}'" >&2
        exit 1
    fi
done

# ------------------------------------------------------------ swap drivers
step "replacing old drivers"
modprobe -r acer-wmi-rgb 2>/dev/null || true
modprobe -r acer-wmi-gaming 2>/dev/null || true
modprobe -r acer-wmi-battery 2>/dev/null || true
rm -f "${EXTRA_DIR}"/acer-wmi-rgb.ko* "${EXTRA_DIR}"/acer_wmi_rgb.ko*

step "installing modules to ${EXTRA_DIR}"
install -d "${EXTRA_DIR}"
install -m 0644 "$BUILD"/acer-wmi-gaming.ko "$BUILD"/acer-wmi-battery.ko "${EXTRA_DIR}/"
depmod -a "${KVER}"

# ---------------------------------------------------------------- userspace
step "installing nitroctl to ${PREFIX} (CLI + GUI)"
rm -rf "${LIBDIR}/nitroctl"
install -d "${LIBDIR}/nitroctl"
install -m 0644 "${ROOT}"/nitroctl/*.py "${LIBDIR}/nitroctl/"
install -m 0755 "${ROOT}/cli/nitroctl" "${PREFIX}/bin/nitroctl"
sed "s/@GROUP@/${NITRO_GROUP}/" "${ROOT}/scripts/nitroctl-perms" > "${LIBDIR}/nitroctl-perms"
chmod 0755 "${LIBDIR}/nitroctl-perms"
install -Dm 0644 "${ROOT}/scripts/desktop/nitroctl.desktop" \
    "${PREFIX}/share/applications/nitroctl.desktop"
install -Dm 0644 "${ROOT}/README.md" "${PREFIX}/share/doc/nitroctl/README.md"
install -Dm 0644 "${ROOT}/scripts/polkit/io.github.nitroctl.policy" \
    /usr/share/polkit-1/actions/io.github.nitroctl.policy

step "boot config: modules-load.d, modprobe.d, udev (group '${NITRO_GROUP}')"
install -m 0644 "${ROOT}/scripts/modules-load.d/acer-nitro.conf" /etc/modules-load.d/acer-nitro.conf
install -m 0644 "${ROOT}/scripts/modprobe.d/nitroctl.conf" /etc/modprobe.d/nitroctl.conf
# older nitroctl releases shipped these
if grep -qs "Acer Nitro extras" /etc/modprobe.d/acer-wmi.conf; then rm -f /etc/modprobe.d/acer-wmi.conf; fi
rm -f /etc/udev/rules.d/60-acer-nitro-rgb.rules
install -m 0644 "${ROOT}/scripts/udev/60-nitroctl.rules" /etc/udev/rules.d/60-nitroctl.rules
udevadm control --reload-rules 2>/dev/null || true

step "settings store /var/lib/nitroctl + restore services"
install -d -m 2775 -g "${NITRO_GROUP}" /var/lib/nitroctl
[[ -f /var/lib/nitroctl/state.json ]] && chgrp "${NITRO_GROUP}" /var/lib/nitroctl/state.json \
    && chmod 0664 /var/lib/nitroctl/state.json
rm -f /etc/systemd/system/nitro-rgb.service
install -m 0644 "${ROOT}"/scripts/systemd/nitroctl-restore.service /etc/systemd/system/
install -m 0644 "${ROOT}"/scripts/systemd/nitroctl-resume.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable nitroctl-restore.service nitroctl-resume.service >/dev/null 2>&1 || true

# --------------------------------------------------------------------- load
step "loading drivers"
modprobe acer-wmi-gaming || echo "warning: modprobe acer-wmi-gaming failed - see: dmesg | tail" >&2
modprobe acer-wmi-battery || echo "warning: modprobe acer-wmi-battery failed - see: dmesg | tail" >&2
udevadm settle 2>/dev/null || true
"${LIBDIR}/nitroctl-perms" all

echo
"${PREFIX}/bin/nitroctl" doctor || true
cat <<EOF

done.  Members of '${NITRO_GROUP}' can now change settings without sudo.
  nitroctl            status overview          nitroctl gui     open the app
  nitroctl perf set performance                nitroctl rgb effect wave
  nitroctl battery limit on                    nitroctl fan max
Settings you change are restored at boot and after resume.
EOF
