#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# ==============================================================================
# setup_samba.sh — Configure a Samba (SMB) file server on Ubuntu
#
# Tested target: Ubuntu 26.04 LTS (warns on other releases).
# Interactive only: the script prompts for passwords and refuses to run without
# a terminal (e.g. cloud-init, cron, CI, or piped stdin).
#
# What this script does:
#   1. Installs Samba via apt.
#   2. Creates (or updates) a Linux user with a home directory, bash shell,
#      and SSH login support.
#   3. Creates share directories under /var/samba/<user>/<share> and symlinks
#      them into /home/<user>/<share>.
#   4. Idempotently adds each share to /etc/samba/smb.conf.
#   5. Sets the user's Samba password (separate from their Linux/SSH password).
#   6. Validates the Samba config, restarts smbd, and opens UFW ports if active.
#
# Usage (run with no arguments to print the help text and exit):
#   sudo ./setup_samba.sh --smb-user=mina
#   sudo ./setup_samba.sh --smb-user=mina --shares="files backups media"
#   ./setup_samba.sh --help
#
# Command-line arguments (defaults shown in parentheses):
#   --smb-user=<user>       Linux & Samba username           (default: mina)
#   --user-shell=<shell>    Login shell for the user         (default: /bin/bash)
#   --share-base-dir=<dir>  Root storage directory           (default: /var/samba)
#   --shares="<s1> <s2>"    Space/comma-separated share list (default: "files backups")
#   -h, --help              Show this help message and exit
# ==============================================================================

set -euo pipefail

# --- Configuration defaults ---------------------------------------------------
SMB_USER="mina"
USER_SHELL="/bin/bash"
SHARE_BASE_DIR="/var/samba"
SHARES="files backups"
readonly SMB_CONF="/etc/samba/smb.conf"

# Populated at runtime by parse_shares() and setup_linux_user()
SHARE_LIST=()
USER_HOME=""

# --- Logging helpers ----------------------------------------------------------
log_step() { echo "==> $*"; }
log_info() { echo "    $*"; }
log_warn() { echo "    Warning: $*" >&2; }
die()      { echo "Error: $*" >&2; exit 1; }

# --- Usage & argument parsing -------------------------------------------------

print_usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Configure a Samba (SMB) file server on Ubuntu with a dedicated Linux/SSH user
and Apple/iPadOS-compatible shares under <share-base-dir>/<smb-user>/<share>.

Running with no arguments prints this help and exits. Omitted options use their
defaults. Must be run from an interactive terminal (password prompts).

Options:
  --smb-user=<user>       Linux & Samba username            (default: ${SMB_USER})
  --user-shell=<shell>    Login shell for the user          (default: ${USER_SHELL})
  --share-base-dir=<dir>  Root storage directory            (default: ${SHARE_BASE_DIR})
  --shares="<s1> <s2>"    Space- or comma-separated shares  (default: "${SHARES}")
  -h, --help              Show this help message and exit

Examples:
  $(basename "$0") --smb-user=mina
  $(basename "$0") --smb-user=mina --shares="files backups media"
  $(basename "$0") --smb-user=alex --share-base-dir=/var/samba --shares=files,photos
EOF
}

# Parse command-line arguments. Shows usage and exits cleanly when invoked with
# no arguments or with -h / --help.
parse_args() {
    if [[ $# -eq 0 ]]; then
        print_usage
        exit 0
    fi

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --smb-user=*)
                SMB_USER="${1#*=}"
                ;;
            --smb-user)
                [[ $# -ge 2 ]] || die "--smb-user requires a value."
                SMB_USER="$2"
                shift
                ;;
            --user-shell=*)
                USER_SHELL="${1#*=}"
                ;;
            --user-shell)
                [[ $# -ge 2 ]] || die "--user-shell requires a value."
                USER_SHELL="$2"
                shift
                ;;
            --share-base-dir=*)
                SHARE_BASE_DIR="${1#*=}"
                ;;
            --share-base-dir)
                [[ $# -ge 2 ]] || die "--share-base-dir requires a value."
                SHARE_BASE_DIR="$2"
                shift
                ;;
            --shares=*)
                SHARES="${1#*=}"
                ;;
            --shares)
                [[ $# -ge 2 ]] || die "--shares requires a value."
                SHARES="$2"
                shift
                ;;
            -h|--help)
                print_usage
                exit 0
                ;;
            *)
                die "Unknown argument: '$1'. Run '$(basename "$0") --help' for usage."
                ;;
        esac
        shift
    done

    [[ -n "${SMB_USER}" ]]       || die "--smb-user cannot be empty."
    [[ -n "${USER_SHELL}" ]]     || die "--user-shell cannot be empty."
    [[ -n "${SHARE_BASE_DIR}" ]] || die "--share-base-dir cannot be empty."
}

# --- Preflight checks ---------------------------------------------------------

# Refuse to run unless stdin and stdout are terminals: passwd and smbpasswd
# prompt for passwords and would fail or hang in non-interactive contexts.
require_interactive() {
    if [[ ! -t 0 || ! -t 1 ]]; then
        die "This script is interactive (it prompts for passwords) and must be run from a terminal."
    fi
}

# Warn (but continue) when not running on the Ubuntu release this was tested on.
check_os() {
    local id="" version_id=""
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        id="$(. /etc/os-release && echo "${ID:-}")"
        # shellcheck disable=SC1091
        version_id="$(. /etc/os-release && echo "${VERSION_ID:-}")"
    fi
    if [[ "${id}" != "ubuntu" ]]; then
        die "This script targets Ubuntu (apt, ufw); detected '${id:-unknown}'."
    fi
    if [[ "${version_id}" != "26.04" ]]; then
        log_warn "Tested on Ubuntu 26.04; detected ${version_id:-unknown}. Continuing anyway."
    fi
}

# Re-execute this script with sudo if it was not started as root, forwarding
# all command-line arguments. Uses the resolved script path and an explicit bash
# so it works however the script was invoked (relative path, 'bash script.sh').
require_root() {
    if [[ "${EUID}" -ne 0 ]]; then
        echo "Elevating privileges with sudo..."
        exec sudo bash "$(readlink -f "${BASH_SOURCE[0]}")" "$@"
    fi
}

# Parse SHARES (space- or comma-separated) into SHARE_LIST and ensure each share
# name is safe for paths, smb.conf section headers, and sed patterns.
parse_shares() {
    local normalized_shares="${SHARES//,/ }"
    read -r -a SHARE_LIST <<< "${normalized_shares}"
    if [[ "${#SHARE_LIST[@]}" -eq 0 ]]; then
        die "--shares cannot be empty."
    fi

    local share
    for share in "${SHARE_LIST[@]}"; do
        if [[ ! "${share}" =~ ^[a-zA-Z0-9_-]+$ ]]; then
            die "Invalid share name '${share}'. Use only letters, numbers, '-' or '_'."
        fi
    done
}

# --- Setup steps --------------------------------------------------------------

# Step 1: Install the Samba server package.
install_samba() {
    log_step "[1/6] Installing Samba..."
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y samba
}

# Step 2: Create or update the Linux account with home dir, shell, and SSH.
setup_linux_user() {
    log_step "[2/6] Configuring Linux user '${SMB_USER}' (home directory, shell & SSH)..."

    if id -u "${SMB_USER}" >/dev/null 2>&1; then
        log_info "User '${SMB_USER}' already exists; ensuring home directory and '${USER_SHELL}' shell..."
        usermod --shell "${USER_SHELL}" --home "/home/${SMB_USER}" "${SMB_USER}"
        # Create and populate /home/<user> from /etc/skel if it does not exist yet
        mkhomedir_helper "${SMB_USER}"
    else
        useradd --create-home --shell "${USER_SHELL}" "${SMB_USER}"
        log_info "Created user '${SMB_USER}' with home '/home/${SMB_USER}' and shell '${USER_SHELL}'."
    fi

    USER_HOME="$(getent passwd "${SMB_USER}" | cut -d: -f6)"

    # Pre-create ~/.ssh with strict 0700 permissions so SSH keys can be added easily
    install -d -m 0700 -o "${SMB_USER}" -g "${SMB_USER}" "${USER_HOME}/.ssh"

    # Prompt for a Linux/SSH password only if the account does not have one yet.
    # 'passwd -S' field 2 is "P" (usable password), "L" (locked), or "NP" (no password).
    local pass_status
    pass_status="$(passwd -S "${SMB_USER}" | awk '{print $2}')"
    if [[ "${pass_status}" != "P" ]]; then
        log_info "Set Linux login / SSH password for '${SMB_USER}':"
        passwd "${SMB_USER}"
    else
        log_info "Linux login password for '${SMB_USER}' is already set (run 'sudo passwd ${SMB_USER}' to change it)."
    fi
}

# Step 3: Create /var/samba/<user>/<share> folders and symlink them into ~/<share>.
setup_share_directories() {
    local user_share_root="${SHARE_BASE_DIR}/${SMB_USER}"
    log_step "[3/6] Creating share directories under '${user_share_root}' and symlinks in '${USER_HOME}'..."

    # Base /var/samba is 0755 so smbd and the user can traverse into their subfolder.
    # User folders use 2770 (rwxrws---): private to owner+group, and the setgid bit (2)
    # ensures newly created files/subfolders inherit the user's primary group.
    install -d -m 0755 "${SHARE_BASE_DIR}"
    install -d -m 2770 -o "${SMB_USER}" -g "${SMB_USER}" "${user_share_root}"

    local share share_path link_path probe_file
    for share in "${SHARE_LIST[@]}"; do
        share_path="${user_share_root}/${share}"
        install -d -m 2770 -o "${SMB_USER}" -g "${SMB_USER}" "${share_path}"

        # Confirm SMB_USER can actually create and remove a file in the share
        probe_file="${share_path}/.write_test_$$"
        if su -s /bin/sh "${SMB_USER}" -c "touch '${probe_file}' && rm -f '${probe_file}'"; then
            log_info "Prepared & verified writable directory: ${share_path}"
        else
            die "User '${SMB_USER}' cannot write to ${share_path}."
        fi

        # Link /home/<user>/<share> -> /var/samba/<user>/<share> for convenient SSH access
        link_path="${USER_HOME}/${share}"
        if [[ -L "${link_path}" ]]; then
            ln -sfn "${share_path}" "${link_path}"
            chown -h "${SMB_USER}:${SMB_USER}" "${link_path}"
        elif [[ ! -e "${link_path}" ]]; then
            ln -s "${share_path}" "${link_path}"
            chown -h "${SMB_USER}:${SMB_USER}" "${link_path}"
        else
            log_warn "'${link_path}' already exists and is not a symlink; skipping symlink."
        fi
    done
}

# Insert or replace a single managed share block in /etc/samba/smb.conf.
upsert_smb_share() {
    local share="$1"
    local share_path="${SHARE_BASE_DIR}/${SMB_USER}/${share}"
    local begin_marker="# BEGIN MANAGED SHARE: ${share}"
    local end_marker="# END MANAGED SHARE: ${share}"

    # Remove an existing managed block on re-runs; abort if an unmanaged section
    # with the same [share] name exists so we never overwrite manual edits.
    if grep -Fq "${begin_marker}" "${SMB_CONF}"; then
        sed -i "/^${begin_marker}$/,/^${end_marker}$/d" "${SMB_CONF}"
    elif grep -Eq "^\[${share}\][[:space:]]*$" "${SMB_CONF}"; then
        die "[${share}] already exists in ${SMB_CONF} outside a managed block. Inspect ${SMB_CONF} manually."
    fi

    # Append the share definition:
    #   valid users     - restrict SMB access strictly to SMB_USER
    #   force user/grp  - ensure all uploaded files are owned by SMB_USER:SMB_USER
    #   create/dir mask - keep uploaded files (0660) and folders (2770) private
    #   vfs_fruit       - Apple SMB2 extensions so iPadOS/iOS Files treats the share as writable
    cat >> "${SMB_CONF}" <<EOF

${begin_marker}
[${share}]
   comment = ${share^} share for ${SMB_USER}
   path = ${share_path}
   browseable = yes
   read only = no
   writable = yes
   valid users = ${SMB_USER}
   force user = ${SMB_USER}
   force group = ${SMB_USER}
   create mask = 0660
   directory mask = 2770
   # Apple / iPadOS / iOS Files app SMB2 compatibility
   vfs objects = fruit streams_xattr
   fruit:metadata = stream
   fruit:model = MacSamba
   fruit:posix_rename = yes
   fruit:veto_appledouble = no
   fruit:nfs_aces = no
   fruit:wipe_intentionally_left_blank_rfork = yes
   fruit:delete_empty_adfiles = yes
${end_marker}
EOF
}

# Step 4: Back up smb.conf once and write all configured share sections.
configure_smb_shares() {
    log_step "[4/6] Configuring shares (${SHARE_LIST[*]}) in ${SMB_CONF}..."

    if [[ ! -f "${SMB_CONF}.orig" ]]; then
        cp -a "${SMB_CONF}" "${SMB_CONF}.orig"
        log_info "Backed up original config to ${SMB_CONF}.orig"
    fi

    local share
    for share in "${SHARE_LIST[@]}"; do
        upsert_smb_share "${share}"
    done
}

# Step 5: Set and enable the Samba password (stored separately from /etc/shadow).
configure_smb_password() {
    log_step "[5/6] Setting Samba password for '${SMB_USER}'..."
    log_info "Enter the SMB password '${SMB_USER}' will use in the iPhone Files app / SMB client:"
    smbpasswd -a "${SMB_USER}"
    smbpasswd -e "${SMB_USER}"
}

# Step 6: Validate smb.conf syntax, restart smbd, and open UFW ports if active.
validate_and_restart_samba() {
    log_step "[6/6] Validating Samba config and restarting smbd..."
    testparm -s >/dev/null
    log_info "Samba configuration syntax OK."

    systemctl enable --now smbd
    systemctl restart smbd
}

configure_firewall() {
    if command -v ufw >/dev/null 2>&1 && ufw status | grep -qw active; then
        log_step "UFW is active; allowing OpenSSH and Samba firewall ports..."
        ufw allow OpenSSH
        ufw allow samba
    else
        log_step "UFW is inactive (or not installed); skipping firewall rules."
        log_info "(If you enable UFW later, run: sudo ufw allow OpenSSH && sudo ufw allow samba)"
    fi
}

# Print connection details and path mappings for the newly configured shares.
print_summary() {
    local server_ips primary_ip share share_path
    server_ips="$(hostname -I 2>/dev/null | xargs || true)"
    primary_ip="${server_ips%% *}"

    echo ""
    echo "Done! User and Samba shares are ready:"
    echo "  User:      ${SMB_USER} (home: ${USER_HOME}, shell: ${USER_SHELL})"
    if [[ -n "${primary_ip}" ]]; then
        echo "  SSH login: ssh ${SMB_USER}@${primary_ip}"
        echo "  SMB root:  smb://${primary_ip} (lists all configured shares after login)"
    fi
    echo "  Shares:"
    for share in "${SHARE_LIST[@]}"; do
        share_path="${SHARE_BASE_DIR}/${SMB_USER}/${share}"
        if [[ -n "${primary_ip}" ]]; then
            echo "    - [${share}]: ${USER_HOME}/${share} -> ${share_path} (smb://${primary_ip}/${share})"
        else
            echo "    - [${share}]: ${USER_HOME}/${share} -> ${share_path}"
        fi
    done
}

# --- Main entrypoint ----------------------------------------------------------
main() {
    parse_args "$@"
    parse_shares
    require_interactive
    require_root "$@"
    check_os
    install_samba
    setup_linux_user
    setup_share_directories
    configure_smb_shares
    configure_smb_password
    validate_and_restart_samba
    configure_firewall
    print_summary
}

main "$@"
