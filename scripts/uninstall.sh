#!/usr/bin/env bash
# Remove nitroctl: drivers, CLI/GUI, boot config, services.
# Saved settings in /var/lib/nitroctl are kept unless you pass --purge.
set -euo pipefail

KVER="$(uname -r)"
EXTRA_DIR="/lib/modules/${KVER}/extra"

if [[ $EUID -ne 0 ]]; then
    echo "run as root:  sudo $0" >&2
    exit 1
fi

systemctl disable --now nitroctl-restore.service nitroctl-resume.service 2>/dev/null || true
rm -f /etc/systemd/system/nitroctl-restore.service /etc/systemd/system/nitroctl-resume.service \
      /etc/systemd/system/nitro-rgb.service
systemctl daemon-reload 2>/dev/null || true

modprobe -r acer-wmi-gaming 2>/dev/null || true
modprobe -r acer-wmi-rgb 2>/dev/null || true
modprobe -r acer-wmi-battery 2>/dev/null || true

rm -f "${EXTRA_DIR}"/acer-wmi-gaming.ko* "${EXTRA_DIR}"/acer-wmi-battery.ko* "${EXTRA_DIR}"/acer-wmi-rgb.ko*
rm -f /usr/local/bin/nitroctl
rm -rf /usr/local/lib/nitroctl /usr/local/share/doc/nitroctl
rm -f /usr/local/share/applications/nitroctl.desktop
rm -f /usr/share/polkit-1/actions/io.github.nitroctl.policy
rm -f /etc/modules-load.d/acer-nitro.conf /etc/modprobe.d/nitroctl.conf
if grep -qs "Acer Nitro extras" /etc/modprobe.d/acer-wmi.conf; then rm -f /etc/modprobe.d/acer-wmi.conf; fi
rm -f /etc/udev/rules.d/60-nitroctl.rules /etc/udev/rules.d/60-acer-nitro-rgb.rules
udevadm control --reload-rules 2>/dev/null || true

if [[ "${1:-}" == "--purge" ]]; then
    rm -rf /var/lib/nitroctl
fi

depmod -a "${KVER}"
echo "removed.${1:+ (settings purged)}"
