#!/usr/bin/env bash
###############################################################################
# APT Maintenance - mandatory read-only assessment, then authorised maintenance
# Author: V4L1K4HN | https://www.insentrica.com
# Version: 1.2.0 | December 2026
# Requires Bash 4+, APT and Bubblewrap with working user/network namespaces.
###############################################################################

# Clear the terminal on launch, including help/version. Never emit escape
# sequences into redirected output; no external clear command is required.
if [[ -t 1 ]]; then printf '\033[2J\033[H'; fi

set -u
set -o pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C
unset APT_CONFIG BASH_ENV ENV
readonly VERSION=1.2.0
readonly LOG_DIR=/var/log/apt-maintenance
readonly ROTATE_FILE=/etc/logrotate.d/apt-maintenance
readonly APT=/usr/bin/apt-get
readonly BWRAP=/usr/bin/bwrap
readonly SUDO=/usr/bin/sudo
readonly MIN_FREE_KB=1048576
PHASE=ASSESSMENT
LOG_FILE=
BLOCKED=0
NEED_INSTALL=0

if [[ -t 1 && ${TERM:-dumb} != dumb && -z ${NO_COLOR+x} ]]; then
    C_BLUE=$'\033[1;36m'; C_GREEN=$'\033[0;32m'
    C_YELLOW=$'\033[0;33m'; C_RED=$'\033[0;31m'; C_RESET=$'\033[0m'
else
    C_BLUE=; C_GREEN=; C_YELLOW=; C_RED=; C_RESET=
fi

heading() { printf '\n%s%s%s\n%s\n' "$C_BLUE" "$1" "$C_RESET" '----------------------------------------------------------------'; }
status() {
    local label=$1 colour=$C_BLUE; shift
    case "$label" in
        OK|UNCHANGED) colour=$C_GREEN ;;
        BLOCKED|ERROR|REMOVE) colour=$C_RED ;;
        WARNING|SKIP|UNKNOWN|MODIFY|CREATE) colour=$C_YELLOW ;;
    esac
    printf '%s[%-9s]%s %s\n' "$colour" "$label" "$C_RESET" "$*"
}
block() { BLOCKED=1; status BLOCKED "$*"; }
on_signal() {
    if [[ $PHASE == ASSESSMENT ]]; then
        printf '\nAssessment interrupted. No maintenance actions were authorised.\n' >&2
    else
        printf '\nMaintenance interrupted. Changes may already have occurred. Review the system and log.\n' >&2
    fi
    exit 130
}
trap on_signal INT
trap on_signal TERM HUP

usage() {
    printf '%s\n' "APT Maintenance v$VERSION" \
        'Usage: ./system_maintenance.sh [--help|--version]' \
        'The read-only, offline assessment always runs before maintenance.' \
        'Live maintenance is available only after an explicit interactive confirmation.' \
        'Run as your ordinary user; sudo is requested only after approval.' \
        'An existing Bubblewrap installation with working isolation is required.' \
        'No dependencies are installed to make the assessment work.'
}

case $# in
    0) ;;
    1)
        case $1 in
            --help|-h) usage; exit 0 ;;
            --version|-v) printf 'apt-maintenance %s\n' "$VERSION"; exit 0 ;;
            *) status ERROR "Unsupported argument: $1"; usage; exit 2 ;;
        esac ;;
    *) status ERROR 'Unexpected arguments.'; usage; exit 2 ;;
esac

banner() {
    printf '%s%s%s\n' "$C_BLUE" '============================================================' "$C_RESET"
    printf '              APT MAINTENANCE v%s\n' "$VERSION"
    printf '                       V4L1K4HN\n'
    printf '                    December 2026\n'
    printf '%s%s%s\n' "$C_BLUE" '============================================================' "$C_RESET"
    status OK 'Read-only, offline assessment - no maintenance writes or privilege elevation.'
}

# Only read-only information gathering is reachable during ASSESSMENT.
# The APT sandbox exposes an allowlisted filesystem, not the host root, home,
# /run, host /tmp, host devices, or host network. Its root and host mounts are
# read-only. No fallback invokes APT outside this sandbox.
sandbox_apt() {
    local path target
    local -a args=(
        --unshare-user --unshare-net --unshare-pid --unshare-ipc --unshare-uts
        --disable-userns --cap-drop ALL --die-with-parent --new-session
        --clearenv --setenv PATH /usr/sbin:/usr/bin:/sbin:/bin
        --setenv LC_ALL C --setenv HOME /nonexistent
        --ro-bind /usr /usr
        --proc /proc --dev /dev --dir /tmp --dir /var/tmp
    )
    [[ -x $BWRAP && -x $APT ]] || return 125
    for path in /bin /sbin /lib /lib64; do
        if [[ -L $path ]]; then
            target=$(readlink -- "$path") || return 125
            args+=(--symlink "$target" "$path")
        elif [[ -d $path ]]; then
            args+=(--ro-bind "$path" "$path")
        fi
    done
    for path in /etc/apt /var/lib/dpkg /var/lib/apt; do
        [[ -d $path && -r $path && -x $path ]] || return 125
        args+=(--ro-bind "$path" "$path")
    done
    for path in /etc/dpkg /etc/passwd /etc/group /etc/nsswitch.conf /etc/ld.so.cache /etc/os-release /etc/debian_version /var/cache/apt; do
        if [[ -e $path ]]; then args+=(--ro-bind "$path" "$path"); fi
    done
    # All bind mounts are read-only; the private root is remounted read-only.
    # --dev creates only private minimal devices (e.g. /dev/null).
    "$BWRAP" "${args[@]}" --chdir / --remount-ro / -- "$APT" \
        --simulate \
        -o Debug::NoLocking=true \
        -o Dir::Cache::pkgcache= \
        -o Dir::Cache::srcpkgcache= \
        -o APT::Get::Show-User-Simulation-Note=true \
        -o APT::Get::AllowUnauthenticated=false \
        -o APT::Get::Allow-Downgrades=false \
        -o APT::Get::Allow-Change-Held-Packages=false \
        -o APT::Get::Allow-Remove-Essential=false \
        -o APT::Get::force-yes=false \
        -o APT::Get::Assume-Yes=false \
        -o APT::Get::Assume-No=false \
        "$@" </dev/null
}

# No temporary output file: capture only in process memory.
capture_plan() {
    local result_name=$1 output rc; shift
    output=$(sandbox_apt "$@" 2>&1)
    rc=$?
    if (( rc != 0 )); then
        status BLOCKED "Protected APT simulation failed (exit $rc): $*"
        [[ -z $output ]] || printf '%s\n' "$output"
        status SKIP 'No unsandboxed APT simulation or live fallback will be attempted.'
        return 1
    fi
    if printf '%s\n' "$output" | awk '/^(W:|E:|Warning:|Error:)/ {seen=1} END {exit !seen}'; then
        status BLOCKED "APT reported a warning or error; the plan cannot be trusted: $*"
        printf '%s\n' "$output"
        return 1
    fi
    # APT must report a readable package plan, including the no-change case.
    if ! printf '%s\n' "$output" | awk '/^[0-9]+ upgraded, [0-9]+ newly installed, [0-9]+ to remove and [0-9]+ not upgraded\./ || /^[[:space:]]*Upgrading: [0-9]+, Installing: [0-9]+, Removing: [0-9]+, Not Upgrading: [0-9]+/ {seen=1} END {exit !seen}'; then
        status BLOCKED "APT did not return the expected package summary: $*"
        printf '%s\n' "$output"
        return 1
    fi
    # A positive count without corresponding action records is not an
    # actionable preview. Compare distinct package names (architecture
    # suffixes preserved) to the summary; allow extra purge records because
    # residual configurations need not count as installed-package removals.
    # Reject contradictory/multiple summaries rather than guessing.
    if ! printf '%s\n' "$output" | awk '
        /^Inst / {if (!inst_seen[$2]++) inst++}
        /^(Remv|Purg) / {if (!rem_seen[$2]++) removed++}
        /^[0-9]+ upgraded, [0-9]+ newly installed, [0-9]+ to remove and [0-9]+ not upgraded\./ {
            summaries++; expected_inst=$1+$3; expected_removed=$6+0
        }
        /^[[:space:]]*Upgrading: [0-9]+, Installing: [0-9]+, Removing: [0-9]+, Not Upgrading: [0-9]+/ {
            summaries++; expected_inst=$2+$4; expected_removed=$6+0
        }
        END {exit !(summaries==1 && inst>=expected_inst && removed>=expected_removed)}
    '; then
        status BLOCKED "APT did not return a complete package action list: $*"
        printf '%s\n' "$output"
        return 1
    fi
    printf -v "$result_name" '%s' "$output"
}

# Compare complete action lines and package-count summary, not just counts.
# Treat an ordering difference conservatively as a changed plan.
plan_key() {
    printf '%s\n' "$1" | awk '/^(Inst|Conf|Remv|Purg) / || /^[0-9]+ upgraded,/ || /^[[:space:]]*Upgrading: [0-9]+, Installing:/ {print}'
}
show_plan() {
    local label=$1 output=$2 line
    heading "$label"
    # A here-string can use a temporary file for a large plan. Use a pipe.
    printf '%s\n' "$output" | while IFS= read -r line; do
        case $line in
            Inst\ *)
                if [[ $line =~ ^Inst[[:space:]][^[:space:]]+[[:space:]]\[ ]]; then status UPDATE "$line"; else status INSTALL "$line"; fi ;;
            Remv\ *|Purg\ *) status REMOVE "$line" ;;
            Conf\ *) status MODIFY "$line" ;;
            *) printf '%s\n' "$line" ;;
        esac
    done
}

check_reboot() {
    local running path found=0 matched=0
    running=$(uname -r)
    if [[ -f /run/reboot-required || -f /var/run/reboot-required ]]; then
        status WARNING 'An existing reboot-required marker is present.'
    else
        status OK 'No reboot-required marker is present (not proof that no reboot is needed).'
    fi
    # Do not infer the latest installed kernel from file modification times.
    # Report visible kernel images that differ; avoid a sort that could spill
    # temporary files and avoid declaring a reboot based on custom names.
    for path in /boot/vmlinuz-*; do
        [[ -f $path ]] || continue
        found=1
        if [[ ${path##*/} == "vmlinuz-$running" ]]; then
            matched=1
        else
            status UNKNOWN "Other visible kernel image: ${path##*/}."
        fi
    done
    if (( found && ! matched )); then
        status WARNING "No visible boot image matches running kernel $running; review reboot needs."
    fi
}

assess_system() {
    local available cache source_count=0 file held pending list_count=0 meta mode stamp newest_stamp=0
    heading '[1/4] System and package-database assessment'
    printf 'Hostname: %s\nKernel:   %s\n' "$(hostname)" "$(uname -r)"
    if [[ -r /etc/os-release ]]; then
        # Do not source os-release: treat configuration as data, not code.
        awk -F= '$1=="PRETTY_NAME" {sub(/^"/,"",$2); sub(/"$/,"",$2); print "OS:       " $2; exit}' /etc/os-release
    fi
    uptime -p 2>/dev/null || true
    available=$(df -Pk / | awk 'NR==2 {print $4}')
    if [[ $available =~ ^[0-9]+$ ]] && (( available >= MIN_FREE_KB )); then
        status OK "Root filesystem free space: ${available} KiB."
    else
        block 'At least 1 GiB of free space on / must be verifiable.'
    fi
    if [[ -d /var/cache/apt/archives ]]; then
        cache=$(du -sk /var/cache/apt/archives 2>/dev/null) && status OK "APT archive cache: ${cache%%[[:space:]]*} KiB." || status UNKNOWN 'APT archive cache size is not fully readable.'
    else
        status UNKNOWN 'APT archive cache is absent or inaccessible.'
    fi
    if [[ ! -r /var/lib/dpkg/status ]]; then
        block 'DPKG status database is unavailable.'
    else
        held=$(awk '/^Package: / {p=$2} /^Status: hold / {print p}' /var/lib/dpkg/status)
        if [[ -n $held ]]; then status SKIP 'Held packages (will not be intentionally changed):'; printf '%s\n' "$held"; else status OK 'No held packages found in DPKG status.'; fi
        pending=$(awk '/^Package: / {p=$2} /^Status: / && ($3=="reinstreq" || $4 ~ /^(half-installed|unpacked|half-configured|triggers-awaited|triggers-pending)$/) {print p ": " $0}' /var/lib/dpkg/status)
        if [[ -n $pending ]]; then block 'Incomplete or broken DPKG states detected; resolve separately.'; printf '%s\n' "$pending"; fi
    fi
    for file in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
        [[ -f $file ]] || continue
        ((source_count+=1))
        if [[ -r $file ]]; then status UNCHANGED "Repository configuration: $file"; else block "Repository configuration unreadable: $file"; fi
    done
    (( source_count > 0 )) || block 'No conventional APT source configuration was found.'
    for file in /var/lib/apt/lists/*_Packages*; do
        [[ -f $file && -r $file ]] || continue
        ((list_count+=1))
        stamp=$(stat -c '%Y' -- "$file" 2>/dev/null) || stamp=0
        if [[ $stamp =~ ^[0-9]+$ ]] && (( stamp > newest_stamp )); then newest_stamp=$stamp; fi
    done
    if (( list_count > 0 )); then
        status OK "$list_count readable local package-index file(s); freshness is not guaranteed."
        if (( newest_stamp > 0 )); then
            status OK "Most recent visible package-index modification: $(date -d "@$newest_stamp" -Is)."
        fi
        status UNKNOWN 'New upstream versions, availability and signatures are not verified offline.'
    else
        block 'No readable local package indices. Refresh separately before running this utility.'
    fi
    [[ -x $APT ]] || block 'APT is not available.'
    [[ -x $BWRAP ]] || block 'Bubblewrap is not installed. Install it separately if desired.'
    if (( EUID != 0 )) && [[ ! -x $SUDO ]]; then block 'sudo is unavailable; live maintenance cannot be authorised from this account.'; fi
    if [[ -L $LOG_DIR || ( -e $LOG_DIR && ! -d $LOG_DIR ) ]]; then
        block "Unsafe log directory path: $LOG_DIR"
    elif [[ -d $LOG_DIR ]]; then
        meta=$(stat -c '%u %a' -- "$LOG_DIR" 2>/dev/null) || meta=
        mode=${meta#* }
        if [[ ${meta%% *} != 0 || ! $mode =~ ^[0-7]{3,4}$ ]] || (( (8#$mode & 022) != 0 )); then
            block 'Existing log directory is not verifiably root-owned and protected from group/other writes.'
        fi
    fi
    if [[ -L $ROTATE_FILE || ( -e $ROTATE_FILE && ! -f $ROTATE_FILE ) ]]; then
        block "Unsafe logrotate policy path: $ROTATE_FILE"
    fi
    check_reboot
}

UPGRADE_PLAN=
AUTOREMOVE_PLAN=
NEED_PLAN=
assess_packages() {
    heading '[2/4] Protected package simulations'
    if (( BLOCKED != 0 )); then
        status SKIP 'Package simulations skipped because assessment prerequisites failed.'
        return
    fi
    if capture_plan UPGRADE_PLAN dist-upgrade; then
        show_plan 'Distribution upgrade (current local indices)' "$UPGRADE_PLAN"
    else
        block 'Distribution upgrade could not be simulated safely.'
        return
    fi
    if capture_plan AUTOREMOVE_PLAN autoremove --purge; then
        show_plan 'Autoremove with purge (independent estimate)' "$AUTOREMOVE_PLAN"
    else
        block 'Autoremove could not be simulated safely.'
        return
    fi
    if command -v needrestart >/dev/null 2>&1; then
        status OK 'needrestart is installed; persistent configuration will not be altered.'
    elif capture_plan NEED_PLAN install needrestart; then
        NEED_INSTALL=1
        show_plan 'Optional maintenance dependency: needrestart' "$NEED_PLAN"
    else
        status SKIP 'needrestart is missing and its installation could not be safely simulated; it will not be installed.'
        NEED_PLAN=
    fi
    status WARNING 'The separate simulations are not a single atomic transaction. Later plans are checked again.'
}

describe_changes() {
    heading '[3/4] Proposed live maintenance actions'
    [[ -d $LOG_DIR ]] && status UNCHANGED "Existing log directory: $LOG_DIR" || status CREATE "$LOG_DIR"
    status CREATE "Root-owned maintenance log in $LOG_DIR (after approval only)."
    if [[ -e $ROTATE_FILE || -L $ROTATE_FILE ]]; then
        status UNCHANGED "Existing logrotate policy: $ROTATE_FILE"
    elif [[ -d /etc/logrotate.d ]]; then
        status CREATE "$ROTATE_FILE"
    else
        status SKIP 'Logrotate configuration directory absent; no logrotate installation or policy creation.'
    fi
    status UPDATE 'APT package indices (network access after approval).'
    status UPDATE 'Distribution upgrade, subject to refreshed simulation and APT confirmation.'
    if (( NEED_INSTALL )); then status INSTALL 'needrestart, subject to revalidation and APT confirmation.'; else status SKIP 'No needrestart installation planned.'; fi
    status REMOVE 'Autoremove with purge, subject to revalidation and APT confirmation.'
    status REMOVE 'Downloaded APT archive files (apt-get clean), after package operations succeed.'
    status UNCHANGED 'Existing APT sources, locks and needrestart configuration will not be forcibly altered.'
    status SKIP 'No automatic repository disabling, manual lock deletion, dpkg repair, forced service restarts or reboot.'
    status WARNING 'APT/dpkg and package maintainer scripts may update configuration and restart services during authorised maintenance.'
    status UNKNOWN 'Future package hooks, repository availability, maintainer-script effects and reboot need cannot be predicted exactly.'
    status WARNING 'Revalidation after index refresh may require another approval. Cancelling then cannot undo the index refresh or initial logging.'
}

confirm() {
    local prompt=$1 answer
    # Explicit terminal input only: piped yes, EOF, empty response or an
    # invalid response never grants authorisation.
    [[ -t 0 && -t 1 ]] || { status SKIP 'Interactive terminal required to authorise changes.'; return 1; }
    printf '\n%s [y/N]: ' "$prompt"
    if ! IFS= read -r answer; then return 1; fi
    case $answer in [yY]|[yY][eE][sS]) return 0 ;; *) return 1 ;; esac
}

# Mutation helpers exist only behind the explicit phase guard. There is no
# --apply switch, hidden privileged mode, eval, or automatic fallback.
priv() {
    [[ $PHASE == APPLY ]] || { status ERROR 'Privilege request refused outside apply phase.' >&2; return 125; }
    if (( EUID == 0 )); then "$@"; else "$SUDO" -n -- "$@"; fi
}

begin_logging() {
    local meta mode
    [[ $PHASE == APPLY ]] || return 125
    if [[ -L $LOG_DIR ]]; then status ERROR 'Log directory is a symbolic link; refusing.'; return 1; fi
    if [[ ! -d $LOG_DIR ]]; then
        priv /usr/bin/install -d -o root -g root -m 0750 -- "$LOG_DIR" || return 1
    fi
    meta=$(priv /usr/bin/stat -c '%u %a' -- "$LOG_DIR") || return 1
    mode=${meta#* }
    if [[ ${meta%% *} != 0 || ! $mode =~ ^[0-7]{3,4}$ ]] || (( (8#$mode & 022) != 0 )); then
        status ERROR 'Log directory is not root-owned or is group/other writable; refusing.'
        return 1
    fi
    LOG_FILE=$(priv /usr/bin/mktemp -- "$LOG_DIR/apt_maintenance_$(date +%Y%m%d_%H%M%S)_XXXXXXXX.log") || return 1
    printf '%s\n' "APT Maintenance v$VERSION - authorised $(date -Is)" | priv /usr/bin/tee -a -- "$LOG_FILE" >/dev/null || return 1
    status OK "Maintenance log: $LOG_FILE"
    if [[ -L $ROTATE_FILE ]]; then status ERROR 'Logrotate policy is a symbolic link; refusing.'; return 1; fi
    if [[ ! -e $ROTATE_FILE && -d /etc/logrotate.d ]]; then
        # Fixed script and path; noclobber prevents replacing a policy
        # created between the assessment and this operation.
        printf '%s\n' '/var/log/apt-maintenance/*.log {' '    weekly' '    rotate 4' '    compress' '    delaycompress' '    missingok' '    notifempty' '    create 0600 root root' '}' \
            | priv /bin/bash -c 'set -o noclobber; umask 022; cat > "$1"' bash "$ROTATE_FILE" || return 1
        status CREATE "$ROTATE_FILE"
    fi
}

run_logged() {
    local -a rc
    [[ $PHASE == APPLY && -n $LOG_FILE ]] || return 125
    { printf '\nExecuting:'; printf ' %q' "$@"; printf '\n'; } |
        priv /usr/bin/tee -a -- "$LOG_FILE" || return 1
    priv "$@" 2>&1 | priv /usr/bin/tee -a -- "$LOG_FILE"
    rc=("${PIPESTATUS[@]}")
    if (( rc[0] != 0 || rc[1] != 0 )); then
        status ERROR "Command status ${rc[0]}, logging status ${rc[1]}; stopping without automatic repair."
        return 1
    fi
}

# Log only once authorised. Live APT prompts remain enabled as a final safety
# layer, since concurrent package-manager activity can invalidate a preview.
apt_live() {
    run_logged /usr/bin/env -u APT_CONFIG LC_ALL=C NEEDRESTART_MODE=l "$APT" \
        -o quiet=0 -o APT::Get::Assume-Yes=false -o APT::Get::Assume-No=false \
        -o APT::Get::AllowUnauthenticated=false -o APT::Get::force-yes=false \
        -o APT::Get::Allow-Downgrades=false -o APT::Get::Allow-Change-Held-Packages=false \
        -o APT::Get::Allow-Remove-Essential=false "$@"
}

revalidate() {
    local var=$1 label=$2 old fresh; shift 2
    old=${!var}
    capture_plan fresh "$@" || return 1
    if [[ $(plan_key "$old") != "$(plan_key "$fresh")" ]]; then
        status WARNING "$label has changed since its approved assessment."
        show_plan "Previous plan: $label" "$old"
        show_plan "Revised plan: $label" "$fresh"
        confirm 'Authorise this revised package plan?' || return 2
    else
        status OK "$label matches the previously assessed actions."
    fi
    printf -v "$var" '%s' "$fresh"
}

# A native APT decline can return success when nothing was done. Re-simulate
# immediately: pending package actions mean the operation is incomplete and
# subsequent maintenance must not silently continue.
verify_completed() {
    local fresh
    capture_plan fresh "$@" || return 1
    if printf '%s\n' "$fresh" | awk '/^(Inst|Conf|Remv|Purg) / {seen=1} END {exit !seen}'; then
        status WARNING 'Package actions remain after APT returned; stopping for review.'
        show_plan 'Remaining actions' "$fresh"
        return 1
    fi
}

apply_maintenance() {
    local rc
    PHASE=APPLY
    heading 'Authorised maintenance'
    if (( EUID != 0 )); then
        "$SUDO" -v || { status ERROR 'Administrative authorisation failed; no maintenance command has run.'; return 1; }
    fi
    begin_logging || return 1
    apt_live -o APT::Update::Error-Mode=any update || return 1

    # Revalidate each plan immediately before applying it. A later independent
    # plan may change as a consequence of an earlier package transaction.
    revalidate UPGRADE_PLAN 'Distribution upgrade' dist-upgrade; rc=$?
    (( rc == 0 )) || return "$rc"
    apt_live dist-upgrade || return 1
    verify_completed dist-upgrade || return 1

    if (( NEED_INSTALL )) && ! command -v needrestart >/dev/null 2>&1; then
        revalidate NEED_PLAN 'needrestart installation' install needrestart; rc=$?
        (( rc == 0 )) || return "$rc"
        apt_live install needrestart || return 1
        verify_completed install needrestart || return 1
    fi

    revalidate AUTOREMOVE_PLAN 'Autoremove with purge' autoremove --purge; rc=$?
    (( rc == 0 )) || return "$rc"
    apt_live autoremove --purge || return 1
    verify_completed autoremove --purge || return 1
    apt_live clean || return 1
    heading 'Service and reboot assessment'
    if [[ -x /usr/sbin/needrestart ]]; then
        # List only; no persistent configuration edits or blanket restarts.
        run_logged /usr/bin/env NEEDRESTART_MODE=l /usr/sbin/needrestart -b -r l || return 1
    else
        status SKIP 'needrestart unavailable; review services manually.'
    fi
    check_reboot
    status OK 'Authorised maintenance commands completed. No automatic reboot.'
    printf 'Log: %s\n' "$LOG_FILE"
}

main() {
    banner
    assess_system
    assess_packages
    describe_changes
    heading '[4/4] Review and authorisation'
    if (( BLOCKED != 0 )); then
        status BLOCKED 'Assessment incomplete. Live maintenance is disabled; resolve the reported prerequisites separately.'
        status OK 'Exiting without maintenance changes.'
        return 3
    fi
    status OK 'Assessment complete. No maintenance actions have been performed.'
    if ! confirm 'Proceed with the proposed maintenance?'; then
        status OK 'Exited without applying maintenance or creating maintenance logs.'
        return 0
    fi
    if apply_maintenance; then return 0; else
        local rc=$?
        if (( rc == 2 )); then
            status WARNING 'Revised plan declined. Earlier authorised changes may remain.'
        else
            status ERROR 'Maintenance stopped. Earlier authorised changes may remain.'
        fi
        [[ -z $LOG_FILE ]] || printf 'Review log: %s\n' "$LOG_FILE"
        return "$rc"
    fi
}

main
exit $?
