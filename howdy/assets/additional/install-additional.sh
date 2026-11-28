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

read -p "Install kde-fingerprint pam file? [y|N]" kde
kde="${kde:=N}"
case $kde in
    y|Y)
        if [ -f /etc/pam.d/kde-fingerprint ]; then
            read -p "Back up kde-fingerprint pam file? [y|N]" backup
            backup="${backup:=N}"
            case $backup in
                y|Y) back_up /etc/pam.d/kde-fingerprint || exit 1 ;;
                *) echo "Did not back up kde-fingerprint pam file" ;;
            esac
        fi
        cp bin/kde-fingerprint /etc/pam.d/ && echo "Installed kde-fingerprint pam file" ;;
    *) echo "Did not install kde-fingerprint pam file" ;;
esac
echo

read -p "Install polkit pam file? [y|N]" polkit
polkit="${polkit:=N}"
case $polkit in
    y|Y)
        if [ -f /etc/pam.d/polkit-1 ]; then
            read -p "Back up polkit pam file? [y|N]" backup
            backup="${backup:=N}"
            case $backup in
                y|Y) back_up /etc/pam.d/polkit-1 || exit 1 ;;
                *) echo "Did not back up polkit pam file" ;;
            esac
        fi 
        cp bin/polkit-1 /etc/pam.d/ && echo "Installed polkit pam file" ;;
    *) echo "Did not install polkit pam file" ;;
esac
echo

echo "Done"
