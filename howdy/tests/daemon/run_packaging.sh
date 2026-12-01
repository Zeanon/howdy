#!/bin/bash
# Test of what runs during an installation: the scripts of the Debian package with
# another root directory (DPKG_ROOT) and a stand-in for pam-auth-update, and the
# script of "meson install" that puts the default config. Nothing is built.
set -uo pipefail

REPOSITORY="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
WORK_DIR="${WORK_DIR:-$(mktemp -d -t howdy-packaging-tests.XXXXXX)}"
mkdir -p "$WORK_DIR/bin"
echo "Work directory: $WORK_DIR"

failed=0
expect() {
	if [ "$2" = "$3" ]; then
		echo "PASS  $1"
	else
		echo "FAIL  $1: got '$2', expected '$3'"
		failed=1
	fi
}

echo "--- the default config of meson install"
CONFIG_SCRIPT="$REPOSITORY/howdy/assets/config/install-config.sh"
rm -rf "$WORK_DIR/config"
mkdir -p "$WORK_DIR/config"
echo default > "$WORK_DIR/config/default.ini"
DESTDIR="$WORK_DIR/config/root" sh "$CONFIG_SCRIPT" "$WORK_DIR/config/default.ini" /etc/howdy > /dev/null
INSTALLED="$WORK_DIR/config/root/etc/howdy/config.ini"
expect "installed where there is none" "$(cat "$INSTALLED")" default
expect "readable for everybody" "$(stat -c %a "$INSTALLED")" 644
echo changed > "$INSTALLED"
DESTDIR="$WORK_DIR/config/root" sh "$CONFIG_SCRIPT" "$WORK_DIR/config/default.ini" /etc/howdy > /dev/null
expect "a config that is there is kept" "$(cat "$INSTALLED")" changed
MESON_INSTALL_DESTDIR_PREFIX="$WORK_DIR/config/prefix" sh "$CONFIG_SCRIPT" "$WORK_DIR/config/default.ini" etc/howdy > /dev/null
expect "a relative directory is below the prefix" "$(cat "$WORK_DIR/config/prefix/etc/howdy/config.ini")" default

echo "--- the backups of install-additional.sh"
rm -rf "$WORK_DIR/pam"
mkdir -p "$WORK_DIR/pam"
# Only the function, the script itself writes to /etc/pam.d
eval "$(sed -n '/^back_up()/,/^}/p' "$REPOSITORY/howdy/assets/additional/install-additional.sh")"
echo original > "$WORK_DIR/pam/polkit-1"
back_up "$WORK_DIR/pam/polkit-1" > /dev/null
echo howdy > "$WORK_DIR/pam/polkit-1"
back_up "$WORK_DIR/pam/polkit-1" > /dev/null
expect "the first backup stays" "$(cat "$WORK_DIR/pam/polkit-1.bak")" original
expect "the second one has its own name" "$(cat "$WORK_DIR/pam/polkit-1.bak.1")" howdy

echo "--- set_config of howdy-manager"
MANAGER="$REPOSITORY/howdy-cli/bin/howdy-manager.sh.in"
SETTINGS="$WORK_DIR/manager.ini"
# The config after set_config of the given lines: manager_set <content> <section> <key> <value>
manager_set() {
	printf "$1" > "$SETTINGS"
	chmod 640 "$SETTINGS"
	(
		eval "$(sed -n '/^set_config()/,/^}/p' "$MANAGER")"
		CONFIG_FILE="$SETTINGS"
		shift
		set_config "$@"
	)
	tr '\n' '|' < "$SETTINGS"
}
expect "the option is changed in its place" "$(manager_set '[video]\ntimeout = 1\n# c\nx = 2\n' video timeout 5)" "[video]|timeout = 5|# c|x = 2|"
expect "only in its section" "$(manager_set '[a]\ntimeout = 1\n[b]\ntimeout = 2\n' b timeout 5)" "[a]|timeout = 1|[b]|timeout = 5|"
expect "written another way" "$(manager_set '[Video]\n  Device_Path:/dev/video0\n' video device_path /dev/video9)" "[Video]|device_path = /dev/video9|"
expect "there twice, once afterwards" "$(manager_set '[core]\ndisabled=false\nquiet = true\nDisabled = false\n' core disabled true)" "[core]|disabled = true|quiet = true|"
expect "the lines of its value go with it" "$(manager_set '[v]\nd = a\n\n# c\n  b\ne = 1\n' v d z)" "[v]|d = z||# c|e = 1|"
expect "a line of another value stays" "$(manager_set '[v]\nl = a\n  d = b\n' v d z)" "[v]|d = z|l = a|  d = b|"
expect "added to its section" "$(manager_set '[core]\nquiet = true\n[v]\n' core disabled true)" "[core]|disabled = true|quiet = true|[v]|"
expect "added with its section" "$(manager_set '[v]\n' core disabled true)" "[v]||[core]|disabled = true|"
expect "a value with special characters" "$(manager_set '[v]\nd = a\n' v d '/dev/a&b|c\d')" '[v]|d = /dev/a&b|c\d|'
expect "the permissions are kept" "$(stat -c %a "$SETTINGS")" 640
expect "no file is left beside it" "$(ls "$WORK_DIR" | grep -c '^manager\.ini')" 1

echo "--- the menu of howdy-manager"
sed 's|@config_file_path@|'"$SETTINGS"'|' "$MANAGER" > "$WORK_DIR/howdy-manager"
TERM=dumb timeout 5 bash "$WORK_DIR/howdy-manager" < /dev/null > "$WORK_DIR/manager.log" 2>&1
expect "the end of the input ends it" "$?" 0

echo "--- the completion of howdy disable"
# What is suggested after "howdy disable" with this config
suggested() {
	printf "$1" > "$SETTINGS"
	sed 's|@config_path@|'"$SETTINGS"'|' "$REPOSITORY/howdy/assets/autocomplete/howdy.in" > "$WORK_DIR/completion"
	bash -c '. "$1"; COMP_WORDS=(howdy disable ""); COMP_CWORD=2; _howdy; echo "$COMPREPLY"' bash "$WORK_DIR/completion"
}
expect "enabled" "$(suggested '[core]\ndisabled = false\n')" true
expect "disabled" "$(suggested '[core]\ndisabled = true\n')" false
expect "written another way" "$(suggested '[core]\n  Disabled:False ; for now\n')" true
expect "the last line counts" "$(suggested '[core]\ndisabled = false\ndisabled=yes\n')" false
expect "a comment does not count" "$(suggested '[core]\ndisabled = false\n# disabled = true\n')" true
expect "without the option" "$(suggested '[core]\n')" true

echo "--- the sleep hook"
# With a stand-in for systemctl that notes what it is asked, fprintd is installed
HOOK="$WORK_DIR/hook"
rm -rf "$HOOK"
mkdir -p "$HOOK/bin"
printf '#!/bin/sh\necho "$*" >> "%s/calls"\n' "$HOOK" > "$HOOK/bin/systemctl"
chmod +x "$HOOK/bin/systemctl"
# What the hook asks for, with the lines meson puts in for wakeup_restart_auth_daemon or without them:
# hook_calls <true|false> <pre|post>
hook_calls() {
	local script stop="" restart=""
	if [ "$1" = true ]; then
		stop=$'\n        systemctl stop howdy.service &'
		restart=$'\n        systemctl --no-block restart howdy.service'
	fi
	script="$(< "$REPOSITORY/howdy/assets/bin/howdy-restart")"
	script="${script//@stop_auth_daemon@/"$stop"}"
	printf '%s\n' "${script//@restart_auth_daemon@/"$restart"}" > "$HOOK/hook"
	: > "$HOOK/calls"
	PATH="$HOOK/bin:$PATH" bash "$HOOK/hook" "$2" || echo "exit $?"
	grep -v '^cat ' "$HOOK/calls" | sort | tr '\n' '|'
}
expect "before the sleep: fprintd only" "$(hook_calls false pre)" "stop fprintd.service|"
expect "after the wakeup: fprintd only" "$(hook_calls false post)" "--no-block restart fprintd.service|"
expect "with the daemon, before the sleep" "$(hook_calls true pre)" "stop fprintd.service|stop howdy.service|"
expect "with the daemon, after the wakeup" "$(hook_calls true post)" \
	"--no-block restart fprintd.service|--no-block restart howdy.service|"

echo "--- the download of the OpenVINO models"
# With stand-ins for the download, the checksum and Python. It wants to be root, which a user namespace gives
if unshare -r true 2> /dev/null; then
	OV="$WORK_DIR/openvino"
	rm -rf "$OV"
	mkdir -p "$OV/bin" "$OV/models"
	printf '#!/bin/sh\nfor a in "$@"; do case "$a" in --output-document=*) out="${a#*=}" ;; --help) exit 0 ;; esac; done\necho model > "$out"\ncase "$out" in *"$BREAK_AT"*) exit 1 ;; esac\n' > "$OV/bin/wget"
	printf '#!/bin/sh\ncat > /dev/null\n' > "$OV/bin/sha256sum"
	printf '#!/bin/sh\nexit 1\n' > "$OV/bin/python-without"
	chmod +x "$OV/bin/"*
	sed -e "s|@openvino_cache_dir@|$OV/cache|" -e "s|@python_path@|$OV/bin/python-without|g" \
		"$REPOSITORY/howdy/assets/openvino-models/install.sh.in" > "$OV/models/install.sh"
	BREAK_AT=reidentification-retail-0095.bin PATH="$OV/bin:$PATH" unshare -r bash "$OV/models/install.sh" > "$OV/log" 2>&1
	expect "a download that breaks off fails" "$([ $? = 0 ] && echo no || echo yes)" yes
	expect "no file with a part of the content" "$(cd "$OV/models" && ls *reidentification-retail-0095.bin* *.part 2> /dev/null)" ""
	BREAK_AT=nothing PATH="$OV/bin:$PATH" unshare -r bash "$OV/models/install.sh" > "$OV/log" 2>&1
	expect "without the Python package the script ends well" "$?" 0
	expect "it says what is missing" "$(grep -c 'damo-flir was not converted' "$OV/log")" 1
	expect "the other models are there" "$(cd "$OV/models" && ls *.xml *.bin | wc -l)" 8
	# A conversion that breaks off after it has made its files
	printf '#!/bin/sh\n[ "$1" = -c ] && exit 0\neval "out=\\${$#}"\necho x > "$out"\necho x > "${out%%.xml}.bin"\nexit 1\n' > "$OV/bin/python-broken"
	chmod +x "$OV/bin/python-broken"
	sed -e "s|@openvino_cache_dir@|$OV/cache|" -e "s|@python_path@|$OV/bin/python-broken|g" \
		"$REPOSITORY/howdy/assets/openvino-models/install.sh.in" > "$OV/models/install.sh"
	BREAK_AT=nothing PATH="$OV/bin:$PATH" unshare -r bash "$OV/models/install.sh" > "$OV/log" 2>&1
	expect "a conversion that breaks off fails" "$([ $? = 0 ] && echo no || echo yes)" yes
	expect "nothing of it is left" "$(cd "$OV/models" && ls damo-flir* 2> /dev/null)" ""

	echo "--- the download of the dlib models"
	DLIB="$WORK_DIR/dlib"
	rm -rf "$DLIB"
	mkdir -p "$DLIB"
	cp "$REPOSITORY/howdy/assets/dlib-models/install.sh" "$DLIB/install.sh"
	# A full disk: one file is unpacked, the next one not
	printf '#!/bin/sh\necho model > first.dat\nexit 1\n' > "$OV/bin/bzip2"
	chmod +x "$OV/bin/bzip2"
	BREAK_AT=nothing PATH="$OV/bin:$PATH" unshare -r bash "$DLIB/install.sh" > "$DLIB/log" 2>&1
	expect "unpacking that fails fails the script" "$([ $? = 0 ] && echo no || echo yes)" yes
else
	echo "SKIP  no user namespace, the download of the OpenVINO models is not tested"
fi

if ! command -v dpkg > /dev/null; then
	echo "SKIP  there is no dpkg, the scripts of the Debian package are not tested"
	exit $failed
fi

# As root a script that does not keep to DPKG_ROOT would change the models of this computer
if [ "$(id -u)" = 0 ]; then
	echo "SKIP  run as root, the scripts of the Debian package are only tested without root"
	exit $failed
fi

printf '#!/bin/sh\nexit 0\n' > "$WORK_DIR/bin/pam-auth-update"
chmod +x "$WORK_DIR/bin/pam-auth-update"
ROOT="$WORK_DIR/root"
OLD_ETC="$ROOT/etc/howdy/models"
OLD_LIB="$ROOT/lib/security/howdy/models"
NEW="$ROOT/var/lib/howdy/models"

# A system with models of older packages, readable for everybody as they were left
old_system() {
	rm -rf "$ROOT"
	mkdir -p "$OLD_ETC" "$OLD_LIB" "$ROOT/var/lib/howdy"
	echo etc > "$OLD_ETC/anna.dat"
	echo lib > "$OLD_LIB/anna.dat"
	echo lib > "$OLD_LIB/ben.dat"
	chmod 755 "$OLD_ETC" "$OLD_LIB" "$OLD_ETC"/*.dat "$OLD_LIB"/*.dat
}
configure() {
	PATH="$WORK_DIR/bin:$PATH" DPKG_ROOT="$ROOT" sh "$REPOSITORY/debian/postinst" configure "$1" > "$WORK_DIR/postinst.log" 2>&1 ||
		{ echo "FAIL  postinst failed"; cat "$WORK_DIR/postinst.log"; failed=1; }
}
files() { (cd "$ROOT" && find etc lib var -name '*.dat' -printf '%p %m\n' 2> /dev/null | sort | tr '\n' '|'); }

echo "--- upgrade from 2.x"
old_system
configure 2.6.1
expect "the models are moved, the one in /etc goes first" "$(cat "$NEW/anna.dat") $(cat "$NEW/ben.dat")" "etc lib"
expect "another model of a user stays, only for root" "$(files)" \
	"lib/security/howdy/models/anna.dat 600|var/lib/howdy/models/anna.dat 600|var/lib/howdy/models/ben.dat 600|"
expect "its directory is only for root" "$(stat -c %a "$OLD_LIB")" 700
expect "an empty directory is removed" "$([ -e "$OLD_ETC" ] && echo there || echo gone)" gone

echo "--- upgrade from 3.0.2"
old_system
configure 3.0.2
expect "what was left in /lib does not come back" "$([ -e "$NEW/ben.dat" ] && echo there || echo gone)" gone
expect "the one in /etc is moved" "$(cat "$NEW/anna.dat")" etc

echo "--- no upgrade from an old package"
old_system
configure 3.0.3
expect "nothing is moved" "$([ -e "$NEW" ] && ls "$NEW" | wc -l || echo 0)" 0

echo "--- an old directory that is a link to the new one, and the other way round"
for direction in old new file; do
	rm -rf "$ROOT"
	mkdir -p "$ROOT/etc/howdy" "$ROOT/var/lib/howdy"
	case "$direction" in
		old)
			mkdir -p "$NEW"
			ln -s ../../var/lib/howdy/models "$OLD_ETC"
			echo model > "$NEW/anna.dat"
			;;
		new)
			mkdir -p "$OLD_ETC"
			ln -s ../../../etc/howdy/models "$NEW"
			echo model > "$OLD_ETC/anna.dat"
			;;
		file)
			mkdir -p "$OLD_ETC" "$NEW"
			echo model > "$OLD_ETC/anna.dat"
			ln -s ../../../../etc/howdy/models/anna.dat "$NEW/anna.dat"
			;;
	esac
	configure 3.0.2
	expect "the model is still there, link: $direction" "$(cat "$NEW/anna.dat" 2> /dev/null)" model
done

echo "--- a copy that breaks off"
old_system
# A full disk: the copy is cut off and fails
printf '#!/bin/sh\ncase "$*" in *-d*) exec %s "$@" ;; esac\neval "target=\\${$#}"\nprintf e > "$target"\nexit 1\n' "$(command -v install)" > "$WORK_DIR/bin/install"
chmod +x "$WORK_DIR/bin/install"
PATH="$WORK_DIR/bin:$PATH" DPKG_ROOT="$ROOT" sh "$REPOSITORY/debian/postinst" configure 3.0.2 > "$WORK_DIR/postinst.log" 2>&1
expect "postinst fails" "$([ $? = 0 ] && echo no || echo yes)" yes
expect "no model with a part of the content" "$([ -e "$NEW/anna.dat" ] && echo there || echo none)" none
rm "$WORK_DIR/bin/install"
configure 3.0.2
expect "the next time the whole model is moved" "$(cat "$NEW/anna.dat")" etc

echo "--- purge"
old_system
configure 2.6.1
DPKG_ROOT="$ROOT" sh "$REPOSITORY/debian/postrm" purge
expect "no face model is left" "$(files)" ""

exit $failed
