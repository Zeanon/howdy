#!/bin/bash

if [[ "$EUID" != 0 ]]; then
    echo "This script needs to be run as root."
    exit 1
fi

SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )
# Keeps a copy of a PAM file. An older backup stays: it may be the only one of the original file.
back_up() {
    local target="$1.bak" number=1
    while [ -e "$target" ] || [ -L "$target" ]; do
        target="$1.bak.$number"
        number=$((number + 1))
    done
    cp -- "$1" "$target" && echo "Backed up $1 to $target"
}

# The files come from next to this script, not from the directory it is started from
cd -- "$SCRIPT_DIR" || exit 1

# Asks for a group of PAM files and installs them: install_group <question> <file>...
install_group() {
    local question="$1" answer backup name
    shift
    read -p "$question [y|N] " answer
    case "${answer:-N}" in
        y|Y) ;;
        *) echo "Did not install $*"; echo; return ;;
    esac
    read -p "Back up the files that are there? [Y|n] " backup
    for name in "$@"; do
        case "${backup:-Y}" in
            n|N) ;;
            *) if [ -f "/etc/pam.d/$name" ]; then back_up "/etc/pam.d/$name" || exit 1; fi ;;
        esac
        # (cp would keep the mode of a file that is there)
        install -m 644 "bin/$name" "/etc/pam.d/$name" || exit 1
        echo "Installed the $name pam file"
    done
    echo
}

echo "These files replace PAM files of the system. A mistake in one of them can lock you out:"
echo "keep a root shell open until you have tried them."
echo

install_group "Install the KDE pam files (kde, kde-fingerprint, kde-smartcard)?" kde kde-fingerprint kde-smartcard
install_group "Install the gdm pam files (gdm-password, gdm-fingerprint)?" gdm-password gdm-fingerprint
install_group "Install the sudo and su pam files (sudo, sudo-i, su, su-l)?" sudo sudo-i su su-l
install_group "Install the polkit pam file?" polkit-1

echo "Done"
