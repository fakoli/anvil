#!/usr/bin/env bash
# Reproducible macOS `.app` bundle packager for Anvil Workbench (`anvil-desktop`).
# Stages `Anvil Workbench.app/Contents/{Info.plist,PkgInfo,MacOS/anvil-desktop,Resources/AnvilWorkbench.icns}`,
# applies ad-hoc `codesign`, validates `plutil` + `codesign`, and optionally installs to an Applications folder.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${DESKTOP_DIR}/../.." && pwd)"
PLIST_SRC="${DESKTOP_DIR}/crates/anvil-desktop/Info.plist"
ICON_SRC="${REPO_ROOT}/packaging/antigravity/assets/logo-256.png"

APP_NAME="Anvil Workbench.app"
BINARY_NAME="anvil-desktop"
OUTPUT_DIR="${DESKTOP_DIR}/target/release/bundle"
INSTALL_DIR=""
BINARY_PATH=""
SKIP_BUILD=0
SKIP_SIGN=0

usage() {
    cat <<'EOF'
Usage: package_macos_app.sh [OPTIONS]

Build and package `Anvil Workbench.app` for macOS.

Options:
  --output-dir <dir>   Directory where `Anvil Workbench.app` is staged
                       (default: apps/desktop/target/release/bundle)
  --install-dir <dir>  Optional destination folder (e.g. ~/Applications or /Applications)
  --binary <path>      Pre-built `anvil-desktop` Mach-O binary (implies --skip-build)
  --skip-build         Reuse existing target/release/anvil-desktop without running cargo
  --skip-sign          Skip ad-hoc `codesign` (staging check only)
  -h, --help           Show this help message and exit
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --output-dir)
            [[ $# -ge 2 ]] || { echo "error: --output-dir requires an argument" >&2; exit 2; }
            OUTPUT_DIR="$2"
            shift 2
            ;;
        --install-dir)
            [[ $# -ge 2 ]] || { echo "error: --install-dir requires an argument" >&2; exit 2; }
            INSTALL_DIR="$2"
            shift 2
            ;;
        --binary)
            [[ $# -ge 2 ]] || { echo "error: --binary requires an argument" >&2; exit 2; }
            BINARY_PATH="$2"
            SKIP_BUILD=1
            shift 2
            ;;
        --skip-build)
            SKIP_BUILD=1
            shift
            ;;
        --skip-sign)
            SKIP_SIGN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "error: unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "error: macOS (Darwin) is required to build and codesign ${APP_NAME}" >&2
    exit 1
fi

for tool in plutil sips iconutil; do
    if ! command -v "${tool}" >/dev/null 2>&1; then
        echo "error: required macOS tool not found on PATH: ${tool}" >&2
        exit 1
    fi
done

if [[ ${SKIP_SIGN} -eq 0 ]] && ! command -v codesign >/dev/null 2>&1; then
    echo "error: codesign not found on PATH (install Xcode Command Line Tools)" >&2
    exit 1
fi

if [[ ! -f "${PLIST_SRC}" ]]; then
    echo "error: Info.plist not found at ${PLIST_SRC}" >&2
    exit 1
fi

plutil -lint "${PLIST_SRC}" >/dev/null

if [[ ${SKIP_BUILD} -eq 0 ]]; then
    if ! command -v cargo >/dev/null 2>&1; then
        echo "error: cargo not found on PATH" >&2
        exit 1
    fi
    echo "Building ${BINARY_NAME} (release, macOS GPUI)..."
    (cd "${DESKTOP_DIR}" && cargo build --release -p anvil-desktop)
fi

if [[ -z "${BINARY_PATH}" ]]; then
    BINARY_PATH="${DESKTOP_DIR}/target/release/${BINARY_NAME}"
fi

if [[ ! -x "${BINARY_PATH}" ]]; then
    echo "error: release binary not found or not executable: ${BINARY_PATH}" >&2
    exit 1
fi

TMP_WORK="$(mktemp -d)"
cleanup() {
    rm -rf "${TMP_WORK}"
}
trap cleanup EXIT

mkdir -p "${OUTPUT_DIR}"
OUTPUT_DIR="$(cd "${OUTPUT_DIR}" && pwd)"
APP_BUNDLE="${OUTPUT_DIR}/${APP_NAME}"
CONTENTS_DIR="${APP_BUNDLE}/Contents"
MACOS_DIR="${CONTENTS_DIR}/MacOS"
RESOURCES_DIR="${CONTENTS_DIR}/Resources"

rm -rf "${APP_BUNDLE}"
mkdir -p "${MACOS_DIR}" "${RESOURCES_DIR}"

cp "${PLIST_SRC}" "${CONTENTS_DIR}/Info.plist"
printf 'APPL????' > "${CONTENTS_DIR}/PkgInfo"
cp "${BINARY_PATH}" "${MACOS_DIR}/${BINARY_NAME}"
chmod 0755 "${MACOS_DIR}/${BINARY_NAME}"

if [[ -f "${ICON_SRC}" ]]; then
    ICONSET_DIR="${TMP_WORK}/AnvilWorkbench.iconset"
    mkdir -p "${ICONSET_DIR}"
    sips -z 16 16     "${ICON_SRC}" --out "${ICONSET_DIR}/icon_16x16.png" >/dev/null
    sips -z 32 32     "${ICON_SRC}" --out "${ICONSET_DIR}/icon_16x16@2x.png" >/dev/null
    sips -z 32 32     "${ICON_SRC}" --out "${ICONSET_DIR}/icon_32x32.png" >/dev/null
    sips -z 64 64     "${ICON_SRC}" --out "${ICONSET_DIR}/icon_32x32@2x.png" >/dev/null
    sips -z 128 128   "${ICON_SRC}" --out "${ICONSET_DIR}/icon_128x128.png" >/dev/null
    sips -z 256 256   "${ICON_SRC}" --out "${ICONSET_DIR}/icon_128x128@2x.png" >/dev/null
    sips -z 256 256   "${ICON_SRC}" --out "${ICONSET_DIR}/icon_256x256.png" >/dev/null
    iconutil -c icns "${ICONSET_DIR}" -o "${RESOURCES_DIR}/AnvilWorkbench.icns"
else
    echo "warning: icon source not found at ${ICON_SRC}; bundle will use default app icon" >&2
fi

plutil -lint "${CONTENTS_DIR}/Info.plist"

if [[ ${SKIP_SIGN} -eq 0 ]]; then
    codesign --force --deep --sign - "${APP_BUNDLE}"
    codesign --verify --deep --strict --verbose=2 "${APP_BUNDLE}"
fi

echo "Packaged: ${APP_BUNDLE}"

if [[ -n "${INSTALL_DIR}" ]]; then
    mkdir -p "${INSTALL_DIR}"
    INSTALL_DIR="$(cd "${INSTALL_DIR}" && pwd)"
    DEST_APP="${INSTALL_DIR}/${APP_NAME}"
    rm -rf "${DEST_APP}"
    ditto "${APP_BUNDLE}" "${DEST_APP}"
    plutil -lint "${DEST_APP}/Contents/Info.plist"
    if [[ ${SKIP_SIGN} -eq 0 ]]; then
        codesign --verify --deep --strict --verbose=2 "${DEST_APP}"
    fi
    LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
    if [[ -x "${LSREGISTER}" ]]; then
        "${LSREGISTER}" -f "${DEST_APP}" || true
    fi
    echo "Installed: ${DEST_APP}"
fi
