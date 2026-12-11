#!/usr/bin/env bash
set -euo pipefail

root_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
source_path="$root_dir/macos/Composer/main.swift"
source_files=("$source_path" "$root_dir/macos/Composer/ProjectToolbar.swift" "$root_dir/macos/Composer/ProjectPanel.swift"
              "$root_dir/macos/Composer/BeeperReplyActions.swift" "$root_dir/macos/Composer/BotCreatorView.swift")
install_dir="$HOME/Library/Application Support/CRMbot"
app_name="CRMbot Composer"
bundle_id="com.crm.bot.composer"
bundle="$install_dir/$app_name.app"
executable="$bundle/Contents/MacOS/$app_name"
restart_pending="$install_dir/.composer-restart-pending"
terminal_marker="$install_dir/.composer-terminal-instance"
build_dir=""
check_dir=""

case ${1:-} in
    --help|-h)
        echo "Usage: ./macos/composer.sh [--build-only | --check | --request-access] [--api-url URL]"
        echo "--check reports permissions for the installed Composer and terminal launch."
        exit 0
        ;;
esac

mode=""
skip_url=false
for argument in "$@"; do
    if [[ "$skip_url" == true ]]; then
        skip_url=false
        continue
    fi
    case $argument in
        --api-url) skip_url=true ;;
        --build-only|--check|--request-access)
            if [[ -n "$mode" && "$mode" != "$argument" ]]; then
                echo "Choose one of --build-only, --check, or --request-access." >&2
                exit 2
            fi
            mode="$argument"
            ;;
    esac
done

cleanup() {
    if [[ -n "$build_dir" ]]; then
        if [[ ! -e "$bundle" && -e "$build_dir/previous.app" ]]; then
            mv "$build_dir/previous.app" "$bundle"
        fi
        rm -rf "$build_dir"
    fi
    if [[ -n "$check_dir" ]]; then rm -rf "$check_dir"; fi
}
trap cleanup EXIT

verify_bundle() {
    /usr/bin/codesign --verify --strict -R="identifier \"$bundle_id\"" "$1"
}

check_launchservices() {
    check_dir=$(mktemp -d "${TMPDIR:-/tmp}/crmbot-composer-check.XXXXXX")
    : > "$check_dir/stdout"
    : > "$check_dir/stderr"
    /usr/bin/open -g -n -W -a "$bundle" --stdout "$check_dir/stdout" --stderr "$check_dir/stderr" --args "$@"
}

terminal_has_access() {
    local result
    result=$("$executable" --check 2>/dev/null) || return 1
    /usr/bin/grep -qx 'accessibility=true' <<< "$result"
}

if [[ "$mode" == --check ]]; then
    if [[ ! -x "$executable" ]]; then
        echo "CRMbot Composer is not installed. Run ./macos/composer.sh to install it." >&2
        exit 1
    fi
    verify_bundle "$bundle"
    check_status=0
    check_launchservices "$@" || check_status=$?
    cat "$check_dir/stdout"
    cat "$check_dir/stderr" >&2
    if terminal_status=$("$executable" "$@" 2>/dev/null); then
        /usr/bin/sed 's/^/terminal_/' <<< "$terminal_status"
    fi
    exit "$check_status"
fi

# Serialize the build and launch so concurrent starts cannot spawn two terminal instances.
if [[ ${CRMBOT_COMPOSER_LOCK_HELD:-} != 1 ]]; then
    mkdir -p "$install_dir"
    export CRMBOT_COMPOSER_LOCK_HELD=1
    exec /usr/bin/lockf -kt 25 "$install_dir/.composer.lock" /bin/bash "$root_dir/macos/composer.sh" "$@"
fi

if ! swiftc=$(/usr/bin/xcrun --find swiftc) || ! sdk=$(/usr/bin/xcrun --sdk macosx --show-sdk-path); then
    echo "CRMbot Composer requires the macOS Command Line Tools (xcode-select --install)." >&2
    exit 1
fi

bundle_info() {
    cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleExecutable</key>
    <string>$app_name</string>
    <key>CFBundleIdentifier</key>
    <string>$bundle_id</string>
    <key>CFBundleDisplayName</key>
    <string>$app_name</string>
    <key>CFBundleName</key>
    <string>$app_name</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSUIElement</key>
    <true/>
</dict>
</plist>
EOF
}

swift_flags=(-swift-version 5 -O)
fingerprint=$({
    /usr/bin/shasum -a 256 "${source_files[@]}"
    "$swiftc" --version 2>&1
    printf '%s\n' "$sdk" "${swift_flags[@]}"
    bundle_info
} | /usr/bin/shasum -a 256)
fingerprint=${fingerprint%% *}
stamp="$bundle/Contents/Resources/build-fingerprint"

if [[ ! -x "$executable" || ! -f "$stamp" || $(cat "$stamp") != "$fingerprint" ]]; then
    build_dir=$(mktemp -d "$install_dir/.composer-build.XXXXXX")
    staged_bundle="$build_dir/$app_name.app"
    mkdir -p "$staged_bundle/Contents/MacOS" "$staged_bundle/Contents/Resources"
    bundle_info > "$staged_bundle/Contents/Info.plist"

    "$swiftc" -sdk "$sdk" "${swift_flags[@]}" "${source_files[@]}" -o "$staged_bundle/Contents/MacOS/$app_name"
    printf '%s\n' "$fingerprint" > "$staged_bundle/Contents/Resources/build-fingerprint"
    /usr/bin/codesign --force --sign - "$staged_bundle" >&2
    verify_bundle "$staged_bundle"

    old_bundle="$build_dir/previous.app"
    if [[ -e "$bundle" ]]; then mv "$bundle" "$old_bundle"; fi
    mv "$staged_bundle" "$bundle"
    touch "$restart_pending"
fi

if [[ "$mode" == --build-only ]]; then
    printf '%s\n' "$bundle"
    exit 0
fi

composer_pids() {
    /bin/ps -axo uid=,pid=,comm= | CRM_COMPOSER_EXE="$executable" /usr/bin/awk -v owner="$(/usr/bin/id -u)" '
        $1 == owner {
            pid = $2
            sub(/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+[[:space:]]+/, "")
            if ($0 == ENVIRON["CRM_COMPOSER_EXE"]) print pid
        }'
}

stop_composer() {
    local pids pid attempt
    pids=$(composer_pids)
    if [[ -z "$pids" ]]; then return 0; fi
    for pid in $pids; do
        if ! /bin/kill -TERM "$pid" 2>/dev/null; then
            echo "Could not stop CRMbot Composer (PID $pid)." >&2
        fi
    done
    for ((attempt = 0; attempt < 25; attempt++)); do
        pids=$(composer_pids)
        if [[ -z "$pids" ]]; then return 0; fi
        /bin/sleep 0.1
    done
    echo "CRMbot Composer is still running. Quit it and run ./macos/composer.sh again." >&2
    return 1
}

terminal_instance_is_running() {
    local pid saved_start running_start
    [[ -f "$terminal_marker" ]] || return 1
    IFS= read -r pid < "$terminal_marker" || return 1
    saved_start=$(/usr/bin/sed -n '2p' "$terminal_marker")
    [[ "$pid" =~ ^[0-9]+$ && -n "$saved_start" ]] || return 1
    /usr/bin/grep -Fxq "$pid" <<< "$(composer_pids)" || return 1
    running_start=$(/bin/ps -p "$pid" -o lstart=)
    [[ "$saved_start" == "$running_start" ]]
}

start_in_terminal_context() {
    local python pid attempt running_start
    if [[ ! -f "$restart_pending" ]] && terminal_instance_is_running; then return 0; fi
    python="$root_dir/backend/.venv/bin/python"
    if [[ ! -x "$python" ]]; then python=$(command -v python3); fi
    stop_composer
    pid=$("$python" - "$executable" "$@" <<'PY'
import subprocess
import sys

process = subprocess.Popen(
    sys.argv[1:],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
print(process.pid)
PY
)
    for ((attempt = 0; attempt < 25; attempt++)); do
        if ! /bin/kill -0 "$pid" 2>/dev/null; then break; fi
        if /usr/bin/grep -Fxq "$pid" <<< "$(composer_pids)"; then
            if running_start=$(/bin/ps -p "$pid" -o lstart=) && [[ -n "$running_start" ]]; then
                printf '%s\n%s\n' "$pid" "$running_start" > "$terminal_marker"
                return 0
            fi
        fi
        /bin/sleep 0.1
    done
    echo "Could not start CRMbot Composer in the authorized terminal context." >&2
    return 1
}

verify_bundle "$bundle"
if [[ "$mode" != --request-access ]]; then
    check_launchservices --check 2>/dev/null || true
    if /usr/bin/grep -qx 'accessibility=false' "$check_dir/stdout" && terminal_has_access; then
        start_in_terminal_context "$@"
        if [[ -f "$restart_pending" ]]; then /bin/unlink "$restart_pending"; fi
        exit 0
    fi
fi

launch_options=(-g)
if [[ -f "$restart_pending" || "$mode" == --request-access ]] || terminal_instance_is_running; then
    stop_composer
    launch_options+=(-n)
fi
/usr/bin/open "${launch_options[@]}" -a "$bundle" --args "$@"
if [[ -f "$restart_pending" ]]; then /bin/unlink "$restart_pending"; fi
if [[ -f "$terminal_marker" ]]; then /bin/unlink "$terminal_marker"; fi
