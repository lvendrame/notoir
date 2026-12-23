#!/usr/bin/env bash
# Run a command on a complete isolated X11 desktop, including accessibility.
set -euo pipefail
if [[ ${1:-} != --inside ]]; then
    exec dbus-run-session -- xvfb-run -a -s '-screen 0 1280x1024x24 -dpi 96' bash "$0" --inside "$@"
fi
shift
shopt -s nullglob
software_icds=("${NOTOIR_VULKAN_ICD_DIR:-/usr/share/vulkan/icd.d}"/lvp_icd*.json)
if [[ ${#software_icds[@]} != 1 || ! -f ${software_icds[0]} ]]; then
    echo 'Expected exactly one Mesa lavapipe Vulkan driver manifest' >&2
    exit 1
fi
export VK_DRIVER_FILES="${software_icds[0]}"
for required in xsettingsd xwininfo grep; do
    command -v "$required" >/dev/null || { echo "Missing display prerequisite: $required" >&2; exit 1; }
done
export WINIT_X11_SCALE_FACTOR=1
settings=$(mktemp)
printf 'Xft/DPI 98304\n' > "$settings"
xsettingsd -c "$settings" &
settings_pid=$!
trap 'kill "$settings_pid" 2>/dev/null || true; wait "$settings_pid" 2>/dev/null || true; rm -f "$settings"' EXIT
# Wait for the XSETTINGS owner instead of racing the first window creation.
for attempt in {1..100}; do
    if xwininfo -root -tree | grep -q xsettingsd; then
        "$@"
        exit $?
    fi
    kill -0 "$settings_pid" || { echo 'XSETTINGS server exited before startup' >&2; exit 1; }
    sleep 0.05
done
echo 'XSETTINGS server did not become ready' >&2
exit 1
