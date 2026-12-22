#!/bin/bash
# Test of pam_howdy.so with a real PAM stack (pam_start_confdir) against the
# daemon on a private D-Bus: who is asked to look into the camera and what the
# module returns. A video made from a still image is used as camera. The module
# only reads a configuration that belongs to root, so the test runs in a user
# namespace, in which the user is root.
# See common.sh for the environment variables.
# SANITIZE=1: the module and the programs of this test are built with the sanitizers. The daemon is not, it
# would be too slow for the times the tests expect (run_e2e.sh checks it with the sanitizers).
export HOWDY_PAM_SANITIZE="${HOWDY_PAM_SANITIZE:-${SANITIZE:-0}}"
SANITIZE=0
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

PAM_SRC_DIR="$(cd "$TEST_DIR/../../src/pam" && pwd)"
PAM_DIR="$WORK_DIR/pam"
mkdir -p "$PAM_DIR"

# The reports of the sanitizers are written to files, which fail the tests at the end. Leaks are not looked for,
# libpam and the libraries have their own. The programs load fake_logind.so before the runtime of
# AddressSanitizer, which is fine.
PAM_SANITIZE=()
if [ "$HOWDY_PAM_SANITIZE" = 1 ]; then
	PAM_SANITIZE=(-g -fsanitize=address,undefined -fno-omit-frame-pointer)
	# A thread that is ended with pthread_cancel (the password prompt) unwinds through std::future, which binds a
	# reference to the exception that is none: undefined in libstdc++, and not something the module can change
	echo 'null:*include/c++/*/future' > "$PAM_DIR/ubsan.supp"
	export ASAN_OPTIONS="detect_leaks=0:verify_asan_link_order=0:log_path=$T/sanitizer"
	export UBSAN_OPTIONS="halt_on_error=1:print_stacktrace=1:suppressions=$PAM_DIR/ubsan.supp"
	# pam_test sends the reports of UBSan there, which does not take the path from its options here
	export PAM_TEST_UBSAN_LOG="$T/sanitizer.ubsan"
fi

# The module with the paths of the test, built here, the test runs in the namespace
if [ -z "${HOWDY_IN_NAMESPACE:-}" ]; then
	configure "$PAM_SRC_DIR/vars.hh" "$PAM_DIR/vars.hh"
	sh "$ASSETS_DIR/config/embed-config.sh" "$ASSETS_DIR/config/config.ini" "$PAM_DIR/default_config.hh"
	sed -i "s|@config_file_path@|$T/etc/config.ini|" "$PAM_DIR/vars.hh"
	# The module that checks the password, from the first directory of the distributions that has it
	PAM_UNIX=""
	for dir in /usr/lib/x86_64-linux-gnu/security /usr/lib64/security /usr/lib/aarch64-linux-gnu/security /usr/lib/security /lib/security; do
		[ -f "$dir/pam_unix.so" ] && { PAM_UNIX="$dir/pam_unix.so"; break; }
	done
	# Between the two the one of the test, which writes down the arguments it gets
	"$CXX" -shared -fPIC -fexceptions -x c -DREAL_PAM_UNIX="\"${PAM_UNIX:-/nonexistent/pam_unix.so}\"" "$TEST_DIR/fake_pam_unix.c" -o "$PAM_DIR/fake_pam_unix.so" -lpam
	sed -i "s|@pam_unix_path@|$PAM_DIR/fake_pam_unix.so|" "$PAM_DIR/vars.hh"
	"$CXX" -shared -fPIC -x c "$TEST_DIR/fake_pam_kwallet.c" -o "$PAM_DIR/fake_pam_kwallet.so" -lpam
	sed -i "s|@pam_module_dir@|$PAM_DIR|" "$PAM_DIR/vars.hh"
	"$CXX" -std=c++20 "${PAM_SANITIZE[@]}" -fPIC -shared -I"$PAM_DIR" -I"$PAM_SRC_DIR" "$PAM_SRC_DIR/if_authtok.cc" -o "$PAM_DIR/pam_howdy_if_authtok.so" -lpam
	read -r -a PAM_CFLAGS <<< "$(pkg-config --cflags INIReader libsystemd libevdev | system_includes)"
	read -r -a PAM_LIBS <<< "$(pkg-config --libs INIReader libsystemd libevdev)"
	"$CXX" -std=c++20 "${PAM_SANITIZE[@]}" -fPIC -shared -DGETTEXT_PACKAGE='"howdy"' -DLOCALEDIR='"/nonexistent"' -I"$PAM_DIR" -I"$PAM_SRC_DIR" -I"$SRC_DIR/common" "${PAM_CFLAGS[@]}" \
		"$PAM_SRC_DIR"/{main,face_authenticator,fingerprint_authenticator,enter_device,keyring}.cc "$SRC_DIR/common/credentials.cc" -o "$PAM_DIR/pam_howdy.so" "${PAM_LIBS[@]}" -lpam -lpthread
	"$CXX" -std=c++20 "${PAM_SANITIZE[@]}" "$TEST_DIR/pam_test.cc" -o "$PAM_DIR/pam_test" -lpam -lpthread
	"$CXX" -std=c++20 "${PAM_SANITIZE[@]}" -I"$PAM_DIR" -I"$PAM_SRC_DIR" -I"$SRC_DIR/common" "${PAM_CFLAGS[@]}" -DGETTEXT_PACKAGE='"howdy"' -DLOCALEDIR='"/nonexistent"' \
		"$TEST_DIR/face_cancel_test.cc" "$PAM_SRC_DIR/face_authenticator.cc" -o "$PAM_DIR/face_cancel_test" "${PAM_LIBS[@]}" -lpthread
	"$CXX" -std=c++20 "${PAM_SANITIZE[@]}" -I"$PAM_DIR" -I"$PAM_SRC_DIR" -I"$SRC_DIR/common" "${PAM_CFLAGS[@]}" "$TEST_DIR/timeout_test.cc" -o "$PAM_DIR/timeout_test" "${PAM_LIBS[@]}"
	"$CXX" -shared -fPIC -x c "$TEST_DIR/fake_logind.c" -o "$PAM_DIR/fake_logind.so"
	"$CXX" -shared -fPIC "${PAM_CFLAGS[@]}" -x c "$TEST_DIR/fake_uinput.c" -o "$PAM_DIR/fake_uinput.so"
	link_daemon "$T/daemon"

	command -v unshare > /dev/null || { echo "Missing unshare"; exit 1; }
	REAL_USER="$(id -un)" HOWDY_IN_NAMESPACE=1 WORK_DIR="$WORK_DIR" exec unshare -Ur "$BASH" "${BASH_SOURCE[0]}"
fi

# The test does not depend on where it is started from, over SSH or not
unset SSH_CONNECTION SSH_CLIENT SSH_TTY SSHD_OPTS

source "$(dirname "${BASH_SOURCE[0]}")/bus.sh"
start_bus
# The reports are printed when the tests end, also when one of them ends them early
print_reports() {
	find "$T" -maxdepth 1 -name 'sanitizer.*' -exec cat {} +
}
trap 'print_reports; stop_background' EXIT

for tool in ffmpeg nm; do
	command -v "$tool" > /dev/null || { echo "Missing $tool"; exit 1; }
done

ffmpeg -loglevel error -y -loop 1 -i "$IMG_DIR/2008_001009.jpg" -t 3 -r 15 -pix_fmt yuv420p -vf scale=360:480 "$T/still.mp4"
"$HOWDY_PYTHON" -I "$TEST_DIR/parity.py" "$WORK_DIR/pyhowdy" hog "$IMG_DIR/2008_001009.jpg" "$IMG_DIR/2008_002079.jpg" > "$T/hog.json"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkmodel.py" "$T/hog.json" 2008_001009.jpg 0 "$T/genuine.dat"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkmodel.py" "$T/hog.json" 2008_002079.jpg 0 "$T/impostor.dat"

# The user whose face is checked, not root of the namespace
USER_NAME="$REAL_USER"
MODEL="$T/models/$USER_NAME.dat"
# No password prompt of the module, whatever the shipped config says: the tests that are about it turn it on
# with the argument "password"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$CONFIG_TEMPLATE" "$T/etc/config.ini" password.enable=false \
	"video.device_path=$T/still.mp4" video.recording_plugin=ffmpeg video.device_format=mov face_authentication.timeout=3 \
	face_authentication.micromotion_detection=false face_authentication.texture_detection=false face_authentication.similarity_detection=false
chmod 644 "$T/etc/config.ini"
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait_for_name org.boltgolt.howdy.authentication

CONFDIR="$PAM_DIR/pam.d"
mkdir -p "$CONFDIR"
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"

# What is preloaded into the program: the login session of the test, and no real virtual keyboard
PRELOAD="$PAM_DIR/fake_logind.so:$PAM_DIR/fake_uinput.so"

# Runs the PAM stack, sets OUT (messages and result) and SECONDS_TAKEN
run_pam() {
	local start=${EPOCHREALTIME/[.,]/}
	# fake_logind.so makes the login session a local one, or a remote one with HOWDY_TEST_REMOTE=1
	# (a program that crashes fails the checks of its output, it does not end the tests)
	OUT=$(LD_PRELOAD="$PRELOAD" "$PAM_DIR/pam_test" "$CONFDIR" howdy-test "$USER_NAME" 2>&1) || true
	SECONDS_TAKEN=$(( (${EPOCHREALTIME/[.,]/} - start) / 1000000 ))
}
result_of() { grep '^RESULT' <<< "$OUT" | cut -d' ' -f2; }
has() { grep -qF "$1" <<< "$OUT" && echo yes || echo no; }

command -v dbus-monitor > /dev/null || { echo "Missing dbus-monitor"; exit 1; }
# watch_face, then start the authentication, then wait_for_face: returns when the module has the result of the
# face (it clears the request then), however long the recognition takes
watch_face() {
	dbus-monitor --address "$ADDR" "type='method_call',member='ClearAuthentication'" > "$T/face.monitor" 2>&1 &
	monitor_pid=$!
	BACKGROUND_PIDS+=("$monitor_pid")
	sleep 0.5
}
wait_for_face() {
	local _
	for _ in $(seq 600); do
		grep -q 'member=ClearAuthentication' "$T/face.monitor" && break
		sleep 0.1
	done
	expect "the face is done" "$(grep -q 'member=ClearAuthentication' "$T/face.monitor" && echo yes || echo no)" yes
	kill "$monitor_pid" 2> /dev/null || true
	# The module takes the result right after that
	sleep 0.5
}

echo "--- the log of the program"
# openlog() and closelog() would change the log of the whole program that uses PAM, the module does not call them
# (pam_get_user shows that nm has read the module, without it no openlog would be found either)
symbols=$(nm -D --undefined-only "$PAM_DIR/pam_howdy.so" || true)
expect "the symbols of the module are read" "$(grep -qE ' pam_get_user(@|$)' <<< "$symbols" && echo yes || echo no)" yes
expect "the module leaves the log name of the program alone" "$(grep -cE ' (openlog|closelog)(@|$)' <<< "$symbols" || true)" 0

# What the module returns (pam_test prints the number): 7 PAM_AUTH_ERR, 9 PAM_AUTHINFO_UNAVAIL, 11 PAM_MAXTRIES, 19 PAM_CONV_ERR
echo "--- how the timeouts are read"
# (a "!" marks a value the module warns about in the log, it is still read as before)
expect "documented timeouts are read without a warning" "$("$PAM_DIR/timeout_test" -1 30 30s 5m 30min 2h 1day)" "-1=4294967295 30=30 30s=30 5m=300 30min=1800 2h=7200 1day=86400 "
expect "also with a space or capitals" "$("$PAM_DIR/timeout_test" "5 m" "7 days" 2H)" "5 m=300 7 days=604800 2H=7200 "
expect "many days do not wrap around to a short time" "$("$PAM_DIR/timeout_test" 178956971d)" "178956971d=15461882294400 "
expect "other values are warned about" "$("$PAM_DIR/timeout_test" -30 5x 5mx -1m abc 99999999999 | sed 's/=[0-9]*//g')" "-30! 5x! 5mx! -1m! abc! 99999999999! "
expect "a delay is not negative and at most a minute" "$("$PAM_DIR/timeout_test" --delay 0 2s 1m -1 -5s 5m 2x abc 99999999999)" "0=0 2s=2 1m=60 -1=2! -5s=2! 5m=60! 2x=2! abc=2! 99999999999=2! "

echo "--- no face model"
rm -f "$MODEL"
run_pam
expect "the password is asked for, the face does not authenticate" "$([ "$(result_of)" != 0 ] && echo yes || echo no)" yes
expect "without a face model the face is not available" "$(result_of)" 9
expect "returns at once" "$([ "$SECONDS_TAKEN" -lt 2 ] && echo yes || echo no)" yes
expect "nobody is asked to look into the camera" "$(has "Please look directly into the camera")" no
expect "nothing is announced" "$(has "Facial authentication")" no
expect "there is no error message for the user" "$(has "MSG 3")" no

echo "--- genuine face"
mkdir -p "$T/models"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
run_pam
expect "authenticated" "$(result_of)" 0
expect "the user is asked to look into the camera" "$(has "Please look directly into the camera")" yes
expect "the authentication is announced" "$(has "Facial authentication")" yes
expect "the user is told who authenticated" "$(has "Face authenticated as $USER_NAME")" yes
expect "the messages come in the order they always had" "$(grep '^MSG' <<< "$OUT" | head -3 | tr '\n' '|')" "MSG 4: Facial authentication...|MSG 4: Please look directly into the camera|MSG 4: |"

# A huge timeout ("-1m" is billions of minutes) is a long one, not one that has already passed
echo "auth required $PAM_DIR/pam_howdy.so global-timeout=-1m" > "$CONFDIR/howdy-test"
run_pam
expect "a huge global timeout: authenticated" "$(result_of)" 0
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"

echo "--- foreign face"
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
run_pam
expect "not authenticated" "$([ "$(result_of)" != 0 ] && echo yes || echo no)" yes
expect "a face that does not match: no tries left" "$(result_of)" 11
expect "the user was asked to look into the camera" "$(has "Please look directly into the camera")" yes

echo "--- authenticated again with the same handle"
# A program asks again with the same handle, for the next try. Nothing is kept from the time before: not the
# success (the program would crash on it) and not the failure.
# repeated <first model> <second model> sets OUT, and RESULTS to the two results and the exit status
repeated() {
	cp "$T/$1.dat" "$MODEL"
	chmod 600 "$MODEL"
	chmod 600 "$T/$2.dat"
	local status=0
	OUT=$(LD_PRELOAD="$PRELOAD" PAM_TEST_REPEAT=2 PAM_TEST_SWAP="$T/$2.dat:$MODEL" timeout 30 "$PAM_DIR/pam_test" "$CONFDIR" howdy-test "$USER_NAME" 2>&1) || status=$?
	RESULTS="$(grep '^RESULT' <<< "$OUT" | cut -d' ' -f2 | tr '\n' ' ')exit $status"
	sleep 1
}
repeated genuine genuine
expect "twice successful" "$RESULTS" "0 0 exit 0"
repeated impostor genuine
expect "a failed attempt, then the right face" "$RESULTS" "11 0 exit 0"

echo "--- the program stalls during the scan"
# The daemon does not hear from the module and ends the scan (KEEPALIVE_TIMEOUT): a failed attempt,
# the next one is started. The face of the second one is the right one. The scan takes 20 seconds to time
# out by itself, so only the stall can bring the second attempt soon
echo "auth required $PAM_DIR/pam_howdy.so face-auth:max-tries=2 face-auth:timeout=20" > "$CONFDIR/howdy-stall"
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
: > "$T/stall.out"
stall_started=$SECONDS
( LD_PRELOAD="$PRELOAD" timeout 30 "$PAM_DIR/pam_test" "$CONFDIR" howdy-stall "$USER_NAME" > "$T/stall.out" 2>&1 ) &
stall_pid=$!
# The notice comes once the scan runs, then the daemon needs a moment to read the model
for _ in $(seq 100); do grep -q "Please look directly into the camera" "$T/stall.out" && break; sleep 0.1; done
sleep 0.5
# Anchored: pam_test and not what waits for it
# (a program that has ended already fails the checks below, it does not end the tests)
pkill -STOP -f "^$PAM_DIR/pam_test $CONFDIR howdy-stall" || true
sleep 1.5
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
pkill -CONT -f "^$PAM_DIR/pam_test $CONFDIR howdy-stall" || true
wait "$stall_pid" || true
expect "a stalled program: the next attempt is made" "$(grep '^RESULT' "$T/stall.out" | cut -d' ' -f2)" 0
expect "long before the scan would have timed out" "$([ $((SECONDS - stall_started)) -lt 15 ] && echo yes || echo "$((SECONDS - stall_started)) s")" yes
sleep 1
repeated genuine impostor
expect "a success, then a face that does not match" "$RESULTS" "0 11 exit 0"
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"

echo "--- the authentication is ended during the scan"
# A cancelled face says so, and not that it is not available (the lock screen would not ask it again)
CANCEL_OUT=$("$PAM_DIR/face_cancel_test" "$USER_NAME" 1000 2>&1)
expect "cancel() during the scan: the result is cancelled" "$(awk '{print $2}' <<< "$CANCEL_OUT")" cancelled
echo "auth required $PAM_DIR/pam_howdy.so global-timeout=1" > "$CONFDIR/howdy-test"
sleep 2
run_pam
# (the face is ended by force here, the rule for a method that still says that it was cancelled is checked
# with the fingerprint below)
expect "the global timeout: a failed attempt" "$(result_of)" 7
sleep 2

echo "--- too dark"
# Every frame counts as too dark: no further tries, the same result as when they are used up
cp "$T/etc/config.ini" "$T/config.ini.saved"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.saved" "$T/etc/config.ini" video.dark_threshold=0
chmod 644 "$T/etc/config.ini"
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
run_pam
expect "too dark: PAM_MAXTRIES" "$(result_of)" 11
expect "and not taken for a timeout" "$(has "Face authentication timeout reached")" no
cp "$T/config.ini.saved" "$T/etc/config.ini"
sleep 2

echo "--- a wrong password and a face that does not match"
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay password:refuse" > "$CONFDIR/howdy-test"
run_pam
# (the face has used up its tries, which would be 11)
expect "the result of the wrong password, also with a face that does not match" "$(result_of)" 7
# A password that can not be looked up is no failed attempt
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay" > "$CONFDIR/howdy-test"
run_pam
expect "a password that can not be checked: the result of the face" "$(result_of)" 11
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"

echo "--- the daemon is restarted"
# A daemon that is restarted is gone for a few seconds. The module waits
# for it and asks again, it does not fail: a failure would be a failed attempt for the lock screen.
stop_daemon() {
	kill "$DAEMON_PID" 2> /dev/null || true
	while kill -0 "$DAEMON_PID" 2> /dev/null; do sleep 0.1; done
}
run_pam_in_background() {
	( LD_PRELOAD="$PRELOAD" "$PAM_DIR/pam_test" "$CONFDIR" howdy-test "$USER_NAME" > "$T/pam_background.out" 2>&1 ) &
	pam_pid=$!
}

# Gone when the module starts, back after two seconds
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
stop_daemon
started=$SECONDS
run_pam_in_background
sleep 2
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait "$pam_pid"
OUT=$(cat "$T/pam_background.out")
expect "a daemon that is not there at first: the face authenticates" "$(result_of)" 0
expect "after it came back" "$([ $((SECONDS - started)) -ge 2 ] && echo yes || echo no)" yes

# Restarted during the request: the first request is lost, the second one is made at the new daemon.
# The face of the first one does not match, the model is changed while the daemon is gone.
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
started=$SECONDS
run_pam_in_background
sleep 1
stop_daemon
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
sleep 1
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait "$pam_pid"
OUT=$(cat "$T/pam_background.out")
expect "a daemon that is restarted during the request: the face authenticates" "$(result_of)" 0
expect "and it took the time of the restart" "$([ $((SECONDS - started)) -ge 2 ] && echo yes || echo no)" yes
cp "$T/impostor.dat" "$MODEL"

# Lost during a scan that has run for longer than the module waits for a daemon (20 s), as when the computer
# goes to sleep late: the time counts from the loss, the request is made again
echo "auth required $PAM_DIR/pam_howdy.so face-auth:timeout=40" > "$CONFDIR/howdy-test"
run_pam_in_background
sleep 23
stop_daemon
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait "$pam_pid"
OUT=$(cat "$T/pam_background.out")
expect "lost after a long scan: the face authenticates" "$(result_of)" 0
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"

# Lost a second time, more than 20 s after the first one, with short requests that have come to their end
# between the two (a lock screen with unlimited tries): that one is made again as well
echo "auth required $PAM_DIR/pam_howdy.so face-auth:max-tries=-1 global-timeout=90" > "$CONFDIR/howdy-test"
run_pam_in_background
sleep 1
stop_daemon
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
sleep 25
stop_daemon
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait "$pam_pid"
OUT=$(cat "$T/pam_background.out")
expect "lost a second time: the face authenticates" "$(result_of)" 0
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"

echo "--- the computer goes to sleep"
# The daemon takes no request until the computer is awake again. That is waited for longer than for another
# authentication (5 s). fake_logind1.py is logind here, the daemon is started anew so that it takes its lock
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_logind1.py"
LOGIND_PID=$BACKGROUND_PID
wait_for_name org.freedesktop.login1
stop_daemon
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait_for_name org.boltgolt.howdy.authentication
logind() {
	busctl --address="$ADDR" call org.freedesktop.login1 /org/freedesktop/login1 org.howdy.Test "$@" > /dev/null
}
logind Sleep b true
sleep 0.5
run_pam_in_background
sleep 8
expect "on the way to sleep: the module waits" "$(kill -0 "$pam_pid" 2> /dev/null && echo yes || echo no)" yes
logind Sleep b false
wait "$pam_pid"
OUT=$(cat "$T/pam_background.out")
expect "awake again: the face authenticates" "$(result_of)" 0
kill "$LOGIND_PID"
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"

echo "--- the daemon starts late"
# A daemon that is still starting (after a restart) does not say yet whether the user has a face
# model. The method that has not answered after a second is not announced, a user without a model would
# be told to look into the camera. The notices of the face come when the daemon answers.
echo "auth required $PAM_DIR/pam_howdy.so init-message" > "$CONFDIR/howdy-test"
late_daemon() {
	stop_daemon
	run_pam_in_background
	sleep 1.6
	start_background "$T/daemon"
	DAEMON_PID=$BACKGROUND_PID
	wait "$pam_pid"
	OUT=$(cat "$T/pam_background.out")
}
rm -f "$MODEL"
late_daemon
expect "a late daemon, no face model: nothing is announced" "$(has "Look directly into the camera")$(has "Facial authentication...")" nono
expect "a late daemon, no face model: not authenticated" "$([ "$(result_of)" != 0 ] && echo yes || echo no)" yes
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
late_daemon
expect "a late daemon: the face authenticates" "$(result_of)" 0
expect "a late daemon: the first notice is not given, the face has not answered" "$(has "Look directly into the camera")" no
expect "a late daemon: the notices come when the face answers" "$(has "Facial authentication...")$(has "Please look directly into the camera")" yesyes
# Without the detection notices the start message itself names the face when it answers
cp "$T/etc/config.ini" "$T/config.ini.late"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.late" "$T/etc/config.ini" core.detection_notice=false
chmod 644 "$T/etc/config.ini"
late_daemon
expect "a late daemon, no detection notices: the face is named when it answers" "$(has "Look directly into the camera")$(has "Facial authentication...")" yesno
cp "$T/config.ini.late" "$T/etc/config.ini"
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
cp "$T/impostor.dat" "$MODEL"

echo "--- the daemon is busy"
# Another authentication of the user runs (the face of the first one does not match, it ends after the
# timeout of the face): the daemon says Busy to the second one, and it is asked again until the first one is over
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
run_pam_in_background
first_pid=$pam_pid
sleep 1
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
run_pam
wait "$first_pid" || true
expect "a daemon that is busy: the face authenticates when it is free" "$(result_of)" 0
expect "a daemon that is busy: it waited for the first request" "$([ "$SECONDS_TAKEN" -ge 1 ] && echo yes || echo no)" yes
cp "$T/impostor.dat" "$MODEL"

echo "--- a daemon that never comes"
# The module waits 20 seconds for a daemon that is not there. Then the face has failed like without a
# daemon: the program is not ended (a signal would end sudo or the lock screen), the others go on.
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
stop_daemon
started=$SECONDS
run_pam_in_background
status=0
wait "$pam_pid" || status=$?
OUT=$(cat "$T/pam_background.out")
expect "no daemon: the face does not authenticate" "$([ "$(result_of)" != 0 ] && echo yes || echo no)" yes
expect "no daemon: an error, not 'not available' (the lock screen asks again)" "$(result_of)" 19
expect "no daemon: the program ends normally, not by a signal" "$status" 0
expect "no daemon: the module waited for the daemon" "$([ $((SECONDS - started)) -ge 19 ] && echo yes || echo no)" yes

# The global timeout is counted from the start, also while the module waits to announce a method that has
# not answered
echo "auth required $PAM_DIR/pam_howdy.so global-timeout=3" > "$CONFDIR/howdy-test"
run_pam
expect "no daemon, a global timeout: a failed attempt" "$(result_of)" 7
expect "no daemon, a global timeout: it ends the wait for the notices" "$([ "$SECONDS_TAKEN" -lt 8 ] && echo yes || echo no)" yes
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
# The same from the config file
cp "$T/etc/config.ini" "$T/config.ini.saved"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.saved" "$T/etc/config.ini" "core.global_timeout=3"
chmod 644 "$T/etc/config.ini"
run_pam
expect "global_timeout in the config file: a failed attempt after it" "$(result_of) $([ "$SECONDS_TAKEN" -lt 8 ] && echo in-time)" "7 in-time"
cp "$T/config.ini.saved" "$T/etc/config.ini"
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
cp "$T/impostor.dat" "$MODEL"

echo "--- the signals are only taken at a terminal"
# The module catches SIGINT, SIGTERM and SIGQUIT at a terminal, with and without a password prompt, so that a
# Ctrl+C ends the authentication, and gives the same signal back to the program when it is done. A program that
# does not handle it is ended by it, like without the module (and not by another signal). That is also so when the
# input of the program comes from somewhere else. Without a terminal the signals are left to the program.
for tool in script setsid pgrep mkfifo; do
	command -v "$tool" > /dev/null || { echo "Missing $tool"; exit 1; }
done
stop_daemon
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay" > "$CONFDIR/howdy-terminal"
# (a background job of a shell ignores SIGINT and SIGQUIT, the program must not)
signal_command() {
	echo "ulimit -c 0; exec env --default-signal=INT,QUIT LD_PRELOAD='$PRELOAD' '$PAM_DIR/pam_test' '$CONFDIR' $1 '$USER_NAME' > '$T/pam_signal.out' 2>&1"
}
# blocked <pid>: whether the first thread of the process blocks SIGINT
blocked() { echo $(( (16#$(awk '/^SigBlk/ {print $2}' "/proc/$1/status") & 2) != 0 )); }
# The input of script, which stays open without anything to read
rm -f "$T/no_input"
mkfifo "$T/no_input"
exec 9<> "$T/no_input"
for signal in INT TERM QUIT; do
	# script runs the program at a terminal of its own, and returns what it returns
	script -qec "$(signal_command howdy-terminal)" /dev/null <&9 > /dev/null &
	script_pid=$!
	# The module waits for the daemon, which is not there
	sleep 1
	signal_pid=$(pgrep -n -f "pam_test $CONFDIR howdy-terminal")
	expect "at a terminal: the signals are taken" "$(blocked "$signal_pid")" 1
	kill "-$signal" "$signal_pid"
	status=0
	# (the shell reports a program that is ended by SIGQUIT)
	{ wait "$script_pid" || status=$?; } 2> /dev/null
	expected="$((128 + $(kill -l "$signal")))"
	expect "SIG$signal ends the program with SIG$signal" "$status" "$expected"
done
# (service howdy-terminal without a terminal, then howdy-test, without a password, at a terminal)
# (setsid: without the terminal the tests may be run from)
setsid bash -c "$(signal_command howdy-terminal)" < /dev/null &
signal_pid=$!
sleep 1
expect "without a terminal: the signals are left to the program" "$(blocked "$signal_pid")" 0
kill -INT "$signal_pid"
status=0
wait "$signal_pid" || status=$?
expect "without a terminal: SIGINT ends the program" "$status" 130
script -qec "$(signal_command howdy-test)" /dev/null <&9 > /dev/null &
script_pid=$!
sleep 1
signal_pid=$(pgrep -n -f "pam_test $CONFDIR howdy-test")
expect "at a terminal without a password: the signals are taken" "$(blocked "$signal_pid")" 1
kill -INT "$signal_pid"
status=0
wait "$script_pid" || status=$?
expect "at a terminal without a password: SIGINT ends the program" "$status" 130
# The input is not the terminal, the program runs at it all the same
script -qec "$(signal_command howdy-terminal) < /dev/null" /dev/null <&9 > /dev/null &
script_pid=$!
sleep 1
signal_pid=$(pgrep -n -f "pam_test $CONFDIR howdy-terminal")
expect "at a terminal with the input from elsewhere: the signals are taken" "$(blocked "$signal_pid")" 1
kill -INT "$signal_pid"
status=0
wait "$script_pid" || status=$?
expect "at a terminal with the input from elsewhere: SIGINT ends the program" "$status" 130
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait_for_name org.boltgolt.howdy.authentication

echo "--- the terminal echoes again when the face wins over the password prompt"
# The prompt turns the echo off and its thread is ended (workaround=native), the module puts the flags back.
# The password is asked for at the terminal, also when the input of the program comes from somewhere else.
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay workaround=native" > "$CONFDIR/howdy-prompt"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
for input in "the terminal:" "from elsewhere:< /dev/null"; do
	status=0
	timeout 30 script -qec "PAM_TEST_TTY_PROMPT=1 sh -c \"$(signal_command howdy-prompt) ${input#*:}\"" /dev/null <&9 > /dev/null || status=$?
	expect "input ${input%:*}: authenticated by the face" "$(grep '^RESULT' "$T/pam_signal.out" | cut -d' ' -f2)" 0
	expect "input ${input%:*}: the terminal echoes" "$(grep '^ECHO' "$T/pam_signal.out" | cut -d' ' -f2)" on
done
# The same when the global timeout ends the prompt
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay global-timeout=3" > "$CONFDIR/howdy-prompt"
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
timeout 30 script -qec "PAM_TEST_TTY_PROMPT=1 sh -c \"$(signal_command howdy-prompt)\"" /dev/null <&9 > /dev/null || true
expect "after the global timeout: the terminal echoes" "$(grep '^ECHO' "$T/pam_signal.out" | cut -d' ' -f2)" on

# A job in the background does not touch the terminal, which belongs to the program in the foreground: it would
# be stopped (SIGTTOU) for it
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay workaround=native" > "$CONFDIR/howdy-prompt"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
# Runs the command $1 as a background job, writes to $2 whether it has finished or was stopped
cat > "$T/background.sh" << 'SCRIPT'
set -m
bash -c "$1" < /dev/null &
job=$!
for _ in $(seq 150); do
	state=$(awk '/^State/ {print $2}' "/proc/$job/status" 2> /dev/null)
	case "$state" in
		"" | Z) echo finished > "$2" && break ;;
		T) echo stopped > "$2" && break ;;
	esac
	sleep 0.1
done
kill -KILL -- "-$job" 2> /dev/null
SCRIPT
rm -f "$T/background.state" "$T/pam_signal.out"
timeout 30 script -qec "bash '$T/background.sh' \"$(signal_command howdy-prompt)\" '$T/background.state'" /dev/null <&9 > /dev/null || true
expect "in the background: the program is not stopped" "$(cat "$T/background.state" 2> /dev/null)" finished
expect "in the background: authenticated by the face" "$(grep '^RESULT' "$T/pam_signal.out" | cut -d' ' -f2)" 0

# Started in the background and brought to the foreground while it authenticates: nothing was saved at the
# start, the echo that the prompt turns off is turned on again all the same. The prompt stops the job in the
# background, then it is brought to the foreground.
cat > "$T/foreground.sh" << 'SCRIPT'
set -m
PAM_TEST_TTY_PROMPT=1 bash -c "$1" < /dev/null &
job=$!
for _ in $(seq 100); do
	[ "$(awk '/^State/ {print $2}' "/proc/$job/status" 2> /dev/null)" = T ] && break
	sleep 0.05
done
fg %1 > /dev/null
SCRIPT
rm -f "$T/pam_signal.out"
timeout 30 script -qec "bash '$T/foreground.sh' \"$(signal_command howdy-prompt)\"" /dev/null <&9 > /dev/null || true
expect "brought to the foreground: authenticated by the face" "$(grep '^RESULT' "$T/pam_signal.out" | cut -d' ' -f2)" 0
expect "brought to the foreground: the terminal echoes" "$(grep '^ECHO' "$T/pam_signal.out" | cut -d' ' -f2)" on

# SIGINT after the face has won, while the module still shows a message: the signal ends the program all the same
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-late"
rm -f "$T/pam_signal.out" "$T/show_message"
watch_face
PAM_TEST_HOLD_MESSAGE="$T/show_message" script -qec "$(signal_command howdy-late)" /dev/null <&9 > /dev/null &
script_pid=$!
# The face is done, the message is still on its way
wait_for_face
signal_pid=$(pgrep -n -f "pam_test $CONFDIR howdy-late")
kill -INT "$signal_pid"
sleep 0.5
touch "$T/show_message"
status=0
wait "$script_pid" || status=$?
expect "SIGINT after a method has won: ends the program" "$status" 130
exec 9>&-

echo "--- the methods that can be used are announced"
# fprintd on the private bus, its mode is read at every call
export FPRINTD_MODE_FILE="$T/fprintd.mode"
echo wait > "$FPRINTD_MODE_FILE"
export FPRINTD_LOG="$T/fprintd.log"
: > "$FPRINTD_LOG"
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
FPRINTD_PID=$BACKGROUND_PID
wait_for_name net.reactivated.Fprint
echo "auth required $PAM_DIR/pam_howdy.so init-message" > "$CONFDIR/howdy-test"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/etc/config.ini" "$T/etc/config.ini" fingerprint.enable=true fingerprint.timeout=6s
chmod 644 "$T/etc/config.ini"

position() { grep -nF "$1" <<< "$OUT" | head -1 | cut -d: -f1; }
INIT_FACE="Look directly into the camera"
INIT_FINGER="Place your finger on the fingerprint reader"

# scenario <name> <fprintd mode> <face model: yes|no> sets OUT
scenario() {
	echo "$2" > "$FPRINTD_MODE_FILE"
	if [ "$3" = yes ]; then cp "$T/genuine.dat" "$MODEL"; chmod 600 "$MODEL"; else rm -f "$MODEL"; fi
	run_pam
	[ -z "${SHOW:-}" ] || echo "$OUT" | sed "s/^/    | /"
}

scenario "both" wait yes
expect "face and fingerprint: authenticated by the face" "$(result_of)" 0
expect "face and fingerprint: both are offered" "$(has "$INIT_FINGER")$(has "Or look directly into the camera")" yesyes
expect "face and fingerprint: the face is announced" "$(has "Facial authentication...")" yes
expect "face and fingerprint: the fingerprint is announced" "$(has "Fingerprint authentication...")" yes
expect "face and fingerprint: the order of the messages" "$([ "$(position "$INIT_FINGER")" -lt "$(position "Facial authentication...")" ] && [ "$(position "Please look directly into the camera")" -lt "$(position "Fingerprint authentication...")" ] && echo ordered)" ordered
expect "face and fingerprint: the messages are in the order of the console" "$(grep -v '^RESULT' <<< "$OUT" | sed 's/^MSG [0-9]*: //' | head -7 | tr '\n' '|')" "Place your finger on the fingerprint reader|Or look directly into the camera|Facial authentication...|Please look directly into the camera||Fingerprint authentication...|Place your finger on the fingerprint reader|"

# A slow reader holds back only its own notice, the face is announced at once
# (without init-message, which waits for both methods)
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
export PAM_TEST_TIMES="$T/pam_times"
rm -f "$PAM_TEST_TIMES"
scenario "slow reader" slow yes
unset PAM_TEST_TIMES
echo "auth required $PAM_DIR/pam_howdy.so init-message" > "$CONFDIR/howdy-test"
at() { awk -F'\t' -v text="$1" '$2 == text { print $1; exit }' "$T/pam_times"; }
expect "a slow reader: authenticated by the face" "$(result_of)" 0
expect "a slow reader: the face is announced at once" "$([ "$(at "Facial authentication...")" -lt 300 ] && echo yes)" yes
expect "a slow reader: the fingerprint is announced when its reader answers" "$([ "$(at "Fingerprint authentication...")" -ge 500 ] && echo yes)" yes
expect "a slow reader: the messages are in the usual order" "$(grep -v '^RESULT' <<< "$OUT" | sed 's/^MSG [0-9]*: //' | head -5 | tr '\n' '|')" "Facial authentication...|Please look directly into the camera||Fingerprint authentication...|Place your finger on the fingerprint reader|"

scenario "no fingerprints" no-prints yes
expect "no fingerprints: authenticated by the face" "$(result_of)" 0
expect "no fingerprints: only the face is offered" "$(has "$INIT_FACE")$(has "$INIT_FINGER")" yesno
expect "no fingerprints: the fingerprint is not announced" "$(has "Fingerprint authentication...")" no
expect "no fingerprints: the face is announced" "$(has "Facial authentication...")" yes

scenario "no face model" match no
expect "no face model: authenticated by the finger" "$(result_of)" 0
expect "no face model: only the fingerprint is offered" "$(has "$INIT_FINGER")$(has "$INIT_FACE")" yesno
expect "no face model: the face is not announced" "$(has "Facial authentication...")$(has "Please look directly into the camera")" nono
expect "no face model: the fingerprint is announced" "$(has "Fingerprint authentication...")" yes
expect "no face model: the user is told who authenticated" "$(has "Fingerprint authenticated as $USER_NAME")" yes

scenario "no reader" no-device no
expect "nothing to use: not authenticated" "$([ "$(result_of)" != 0 ] && echo yes || echo no)" yes
expect "a missing reader may come back: a failed attempt" "$(result_of)" 7
expect "nothing to use: nothing is said to the user" "$(grep -c '^MSG' <<< "$OUT" || true)" 0

scenario "no fingerprints, no face model" no-prints no
expect "nothing to use with enrolled fingerprints missing: nothing is said" "$(grep -c '^MSG' <<< "$OUT" || true)" 0
expect "and it does not take long" "$([ "$SECONDS_TAKEN" -lt 3 ] && echo yes || echo no)" yes
expect "nothing that can be used: not available" "$(result_of)" 9

# The face can not be used (no model), its result does not hide the one of the finger that does not match
scenario "wrong finger" nomatch-slow-stop no
expect "no face model, a wrong finger: the result of the fingerprint" "$(result_of)" 11

# The face has an error (its daemon never comes, 20 seconds), the finger does not match: the failed attempt
# is the result, not the error of the face
stop_daemon
scenario "wrong finger, no daemon" nomatch-slow-stop yes
expect "no daemon, a wrong finger: the failed attempt, not the error of the face" "$(result_of)" 11
start_background "$T/daemon"
DAEMON_PID=$BACKGROUND_PID
wait_for_name org.boltgolt.howdy.authentication

# The global timeout ends the wait for the finger. The fingerprint says that it was cancelled, the module
# that the attempt has failed.
echo "auth required $PAM_DIR/pam_howdy.so global-timeout=2" > "$CONFDIR/howdy-test"
scenario "global timeout" wait no
expect "the global timeout, a cancelled fingerprint: a failed attempt" "$(result_of)" 7

# Two authentications of one program at the same time (two threads, as the lock screen has them): the success
# of the face in one is not the success of the other, which waits for a finger until its timeout
echo "auth required $PAM_DIR/pam_howdy.so face-auth=false global-timeout=5" > "$CONFDIR/howdy-finger"
echo "auth required $PAM_DIR/pam_howdy.so fingerprint=false" > "$CONFDIR/howdy-face"
echo wait > "$FPRINTD_MODE_FILE"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
status=0
OUT=$(LD_PRELOAD="$PRELOAD" PAM_TEST_PARALLEL=howdy-face timeout 30 "$PAM_DIR/pam_test" "$CONFDIR" howdy-finger "$USER_NAME" 2>&1) || status=$?
expect "at the same time: the face authenticates its own" "$(grep '^PARALLEL' <<< "$OUT" | cut -d' ' -f2)" 0
expect "at the same time: the other one is not authenticated by it" "$(result_of)" 7
expect "at the same time: the program goes on" "$status" 0
echo "auth required $PAM_DIR/pam_howdy.so init-message" > "$CONFDIR/howdy-test"

# A reader that is stuck (it does not answer Claim) does not hold the end of the authentication: the face
# is done, the thread of the fingerprint is asked to stop and gives its call up
# The Claim that was given up is put back: fprintd may have claimed the reader
: > "$FPRINTD_LOG"
scenario "stuck reader" stuck-claim yes
expect "a stuck reader: authenticated by the face" "$(result_of)" 0
expect "a stuck reader: the authentication is not held up by the reader" "$([ "$SECONDS_TAKEN" -lt 4 ] && echo yes || echo no)" yes
expect "a stuck reader: the Claim that was given up is released" "$(grep -c '^Release$' "$FPRINTD_LOG")" 1

# fprintd is lost during the verification (the reader was reset): that is the failure of the fingerprint
# and the others go on, the face authenticates. Nothing is sent to an fprintd that is gone.
: > "$FPRINTD_LOG"
scenario "fprintd lost" lose yes
expect "fprintd lost: the face authenticates" "$(result_of)" 0
expect "fprintd lost: the face is not held up" "$([ "$SECONDS_TAKEN" -lt 4 ] && echo yes || echo no)" yes
expect "fprintd lost: the verification was started" "$(grep -c '^VerifyStart$' "$FPRINTD_LOG")" 1
kill "$FPRINTD_PID" 2> /dev/null || true
wait "$FPRINTD_PID" 2> /dev/null || true
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
FPRINTD_PID=$BACKGROUND_PID
wait_for_name net.reactivated.Fprint

# fprintd is replaced during the verification, by a new one that takes the name over at once (it was
# restarted faster than it is noticed that it was gone). The verification does not go on there: the
# fingerprint is over at once and not at the timeout (6 seconds), and no signal ends the program.
echo wait > "$FPRINTD_MODE_FILE"
rm -f "$MODEL"
started=$SECONDS
run_pam_in_background
sleep 1
start_background env FPRINTD_REPLACE=1 "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
replacing_pid=$BACKGROUND_PID
status=0
wait "$pam_pid" || status=$?
OUT=$(cat "$T/pam_background.out")
expect "fprintd replaced: the fingerprint is over before its timeout" "$([ $((SECONDS - started)) -lt 5 ] && echo yes || echo no)" yes
expect "fprintd replaced: not authenticated" "$([ "$(result_of)" != 0 ] && echo yes || echo no)" yes
expect "fprintd replaced: the program is not ended by a signal" "$status" 0
kill "$FPRINTD_PID" "$replacing_pid" 2> /dev/null || true
wait "$FPRINTD_PID" "$replacing_pid" 2> /dev/null || true
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
FPRINTD_PID=$BACKGROUND_PID
wait_for_name net.reactivated.Fprint

# Waits until the stand-in of fprintd has got VerifyStop (it logs it, and answers a while later)
wait_for_verify_stop() {
	local _
	for _ in $(seq 100); do
		grep -q '^VerifyStop$' "$FPRINTD_LOG" && return
		sleep 0.1
	done
	expect "fprintd got VerifyStop in time" no yes
}

# fprintd is replaced after the finger matched, while the module puts the reader back (VerifyStop takes
# a while). The match stays: it is not turned into a lost fprintd.
echo match-slow-stop > "$FPRINTD_MODE_FILE"
rm -f "$MODEL"
: > "$FPRINTD_LOG"
run_pam_in_background
wait_for_verify_stop
start_background env FPRINTD_REPLACE=1 "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
replacing_pid=$BACKGROUND_PID
wait "$pam_pid"
OUT=$(cat "$T/pam_background.out")
expect "fprintd replaced after the match: authenticated by the finger" "$(result_of)" 0
kill "$FPRINTD_PID" "$replacing_pid" 2> /dev/null || true
wait "$FPRINTD_PID" "$replacing_pid" 2> /dev/null || true
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
FPRINTD_PID=$BACKGROUND_PID
wait_for_name net.reactivated.Fprint

# fprintd is replaced after a try that did not match, while the module puts the reader back. The next try is
# not made at the new fprintd (the reader is not claimed there): the fingerprint is over, with one VerifyStart.
echo "auth required $PAM_DIR/pam_howdy.so fingerprint:max-tries=2" > "$CONFDIR/howdy-test"
echo nomatch-slow-stop > "$FPRINTD_MODE_FILE"
rm -f "$MODEL"
: > "$FPRINTD_LOG"
run_pam_in_background
wait_for_verify_stop
start_background env FPRINTD_REPLACE=1 "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
replacing_pid=$BACKGROUND_PID
wait "$pam_pid"
OUT=$(cat "$T/pam_background.out")
expect "fprintd replaced between two tries: not authenticated" "$([ "$(result_of)" != 0 ] && echo yes || echo no)" yes
expect "fprintd replaced between two tries: the second try is not made" "$(grep -c '^VerifyStart$' "$FPRINTD_LOG")" 1
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
kill "$FPRINTD_PID" "$replacing_pid" 2> /dev/null || true
wait "$FPRINTD_PID" "$replacing_pid" 2> /dev/null || true
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_fprintd.py"
FPRINTD_PID=$BACKGROUND_PID
wait_for_name net.reactivated.Fprint

# The daemon of the face does not answer StartAuthentication (it is stopped, as slow after the computer woke
# up) and the finger matches: the module does not wait for the face, it gives the call up
echo match > "$FPRINTD_MODE_FILE"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
kill -STOP "$DAEMON_PID"
started=$SECONDS
run_pam
kill -CONT "$DAEMON_PID"
expect "a face daemon that does not answer: authenticated by the finger" "$(result_of)" 0
expect "a face daemon that does not answer: the module is not held up by the face" "$([ $((SECONDS - started)) -lt 6 ] && echo yes || echo no)" yes

# The daemon stops to answer during the scan (it hangs) and the finger matches: the thread of the face is asked
# to stop, not ended by force, and the module does not wait long for the daemon.
echo match > "$FPRINTD_MODE_FILE"
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
: > "$FPRINTD_LOG"
start=${EPOCHREALTIME/[.,]/}
run_pam_in_background
for _ in $(seq 100); do
	grep -q '^VerifyStart$' "$FPRINTD_LOG" && break
	sleep 0.05
done
sleep 0.5
kill -STOP "$DAEMON_PID"
status=0
wait "$pam_pid" || status=$?
took=$(((${EPOCHREALTIME/[.,]/} - start) / 1000))
kill -CONT "$DAEMON_PID"
OUT=$(cat "$T/pam_background.out")
expect "a face daemon that hangs during the scan: authenticated by the finger" "$(result_of) $status" "0 0"
expect "a face daemon that hangs during the scan: the module does not wait for it" "$([ "$took" -lt 4500 ] && echo yes || echo "$took ms")" yes
sleep 2

# A program whose conversation waits while its password prompt is open: the thread of the face is stuck with
# its message when the finger matches. The prompt is ended first, then the threads are waited for. (Without
# notices of the module, which would wait for the prompt, too.)
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay workaround=native detection-notice=false blank-lines=false" > "$CONFDIR/howdy-serial"
echo late-match > "$FPRINTD_MODE_FILE"
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
rm -f "$T/no_input_serial"
mkfifo "$T/no_input_serial"
exec 9<> "$T/no_input_serial"
rm -f "$T/pam_signal.out"
status=0
timeout 20 script -qec "PAM_TEST_SERIAL=1 PAM_TEST_TTY_PROMPT=1 sh -c \"$(signal_command howdy-serial)\"" /dev/null <&9 > /dev/null || status=$?
exec 9>&-
expect "a conversation that waits at the prompt: authenticated by the finger" "$(grep '^RESULT' "$T/pam_signal.out" | cut -d' ' -f2) $status" "0 0"
expect "a conversation that waits at the prompt: the face was stuck with its message" "$(grep -c 'Face authentication timeout reached' "$T/pam_signal.out" || true)" 1

# cancel() ends the wait for the answer of StartAuthentication, here with FaceAuthenticator alone
kill -STOP "$DAEMON_PID"
CANCEL_OUT=$("$PAM_DIR/face_cancel_test" "$USER_NAME" 1000 2>&1)
kill -CONT "$DAEMON_PID"
expect "cancel() ends the wait for a daemon that does not answer" "$(awk '{print $2}' <<< "$CANCEL_OUT")" cancelled
expect "and it does so at once" "$([ "$(awk '{print $3}' <<< "$CANCEL_OUT")" -lt 3000 ] && echo yes || echo no)" yes

# The face answers last when its daemon starts late, its notice comes after the one of the fingerprint,
# set apart from it by a blank line like in the other order
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
echo wait > "$FPRINTD_MODE_FILE"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
export PAM_TEST_TIMES="$T/pam_times"
rm -f "$PAM_TEST_TIMES"
late_daemon
unset PAM_TEST_TIMES
expect "a late daemon and a reader: without init-message the fingerprint does not wait for the face" \
	"$([ "$(at "Fingerprint authentication...")" -lt 900 ] && echo yes || echo "$(at "Fingerprint authentication...") ms")" yes
expect "a late daemon and a reader: authenticated by the face" "$(result_of)" 0
expect "a late daemon and a reader: the face comes last, set apart by a blank line" "$(grep -v '^RESULT' <<< "$OUT" | sed 's/^MSG [0-9]*: //' | head -5 | tr '\n' '|')" "Fingerprint authentication...|Place your finger on the fingerprint reader||Facial authentication...|Please look directly into the camera|"
# With init-message the fingerprint gets its start message all the same when the face is late
echo "auth required $PAM_DIR/pam_howdy.so init-message" > "$CONFDIR/howdy-test"
late_daemon
expect "a late daemon, a reader and init-message: the start message of the fingerprint" \
	"$(grep -v '^RESULT' <<< "$OUT" | sed 's/^MSG [0-9]*: //' | head -1)" "Place your finger on the fingerprint reader"

echo "--- the options of the module"
echo no-prints > "$FPRINTD_MODE_FILE"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
# Runs the stack with the module and the options $*
with_options() {
	echo "auth required $PAM_DIR/pam_howdy.so $*" > "$CONFDIR/howdy-test"
	run_pam
}
for value in true yes 1; do
	with_options "face-auth=$value"
	expect "face-auth=$value: the face authenticates" "$(result_of)" 0
done
with_options face-auth=false
expect "face-auth=false: the face does not authenticate" "$([ "$(result_of)" != 0 ] && echo yes || echo no) $(has "Please look directly into the camera")" "yes no"
with_options no-confirmation=true
expect "no-confirmation=true: nobody is told who authenticated" "$(result_of) $(has "Face authenticated as")" "0 no"
with_options no-confirmation=false
expect "no-confirmation=false: the user is told" "$(result_of) $(has "Face authenticated as")" "0 yes"
# A number that can not be read leaves the one of the config file, the program goes on
for option in face-auth:max-tries= fingerprint:max-tries=99999999999 password:max-tries=x password:max-enter-tries=y; do
	with_options "$option"
	expect "$option: the program goes on, the face authenticates" "$(result_of)" 0
done
# -1 is no limit, also for the methods that count in an int (it was no try at all there), other negative
# numbers are read like it
for tries in -1 -5; do
	with_options "face-auth:max-tries=$tries"
	expect "face-auth:max-tries=$tries: the face authenticates" "$(result_of)" 0
	echo match > "$FPRINTD_MODE_FILE"
	with_options face-auth=false "fingerprint:max-tries=$tries"
	expect "fingerprint:max-tries=$tries: the finger authenticates" "$(result_of)" 0
	echo no-prints > "$FPRINTD_MODE_FILE"
done
cp "$T/etc/config.ini" "$T/config.ini.saved"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.saved" "$T/etc/config.ini" face_authentication.max_tries=-1 fingerprint.max_tries=-1
chmod 644 "$T/etc/config.ini"
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
run_pam
expect "max_tries=-1 in the config file: the face authenticates" "$(result_of)" 0
echo match > "$FPRINTD_MODE_FILE"
with_options face-auth=false
expect "max_tries=-1 in the config file: the finger authenticates" "$(result_of)" 0
echo no-prints > "$FPRINTD_MODE_FILE"
cp "$T/config.ini.saved" "$T/etc/config.ini"
# Without a camera the face fails (7), tries of the finger that are used up say more (11)
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.saved" "$T/etc/config.ini" video.device_path=/dev/does-not-exist
chmod 644 "$T/etc/config.ini"
echo nomatch-slow-stop > "$FPRINTD_MODE_FILE"
with_options fingerprint:max-tries=1
expect "no camera and a finger that does not match: the used up tries count" "$(result_of)" 11
echo no-prints > "$FPRINTD_MODE_FILE"
with_options
expect "no camera and no finger: a failed attempt" "$(result_of)" 7
cp "$T/config.ini.saved" "$T/etc/config.ini"
sleep 2
echo "--- the application ends the authentication"
PAM_TEST_CANCEL_STALE=1 with_options
expect "what is in the descriptor at the start does not end it" "$(result_of)" 0
# A lock screen whose user has pressed Escape writes to HOWDY_CANCEL_FD: face and finger end at once
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
echo wait > "$FPRINTD_MODE_FILE"
start=${EPOCHREALTIME/[.,]/}
PAM_TEST_CANCEL_AFTER=1000 with_options fingerprint fingerprint:timeout=30 face-auth:timeout=30
took=$(((${EPOCHREALTIME/[.,]/} - start) / 1000))
expect "during the scan: ended at once" "$(result_of) $([ "$took" -lt 4000 ] && echo at-once || echo "$took ms")" "19 at-once"
start=${EPOCHREALTIME/[.,]/}
PAM_TEST_CANCEL_AFTER=1000 with_options face-auth=false fingerprint fingerprint:timeout=30
took=$(((${EPOCHREALTIME/[.,]/} - start) / 1000))
expect "waiting for the finger alone: ended at once" "$(result_of) $([ "$took" -lt 4000 ] && echo at-once || echo "$took ms")" "19 at-once"
echo no-prints > "$FPRINTD_MODE_FILE"
cp "$T/config.ini.saved" "$T/etc/config.ini"
sleep 2
# A timeout is only said with timeout_notice
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
with_options
expect "a timeout is said" "$(result_of) $(has "Face authentication timeout reached")" "11 yes"
with_options timeout-notice=false face-auth:max-tries=2
expect "timeout-notice=false: no timeout is said" "$(result_of) $(has "Face authentication timeout reached")" "11 no"
# A face that a rubber stamp denies is no timeout
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.saved" "$T/etc/config.ini" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 1s failsafe"
chmod 644 "$T/etc/config.ini"
with_options timeout-notice=false face-auth:max-tries=2
expect "a stamp denies: said so, and not a timeout" \
	"$(result_of) $(has "Face authentication denied, please try again") $(has "Face authentication denied") $(has "timeout reached")" "11 yes yes no"
cp "$T/config.ini.saved" "$T/etc/config.ini"
# With use_first_pass only the password of a module before is tried, nobody is asked
for before in "$PAM_DIR/fake_pam_unix.so set_authtok" ""; do
	: > "$CONFDIR/howdy-test"
	[ -z "$before" ] || echo "auth optional $before" >> "$CONFDIR/howdy-test"
	printf 'auth optional %s\n' "$PAM_DIR/pam_howdy.so face-auth=false fingerprint=false password password:max-tries=3 password:use_first_pass workaround=off" \
		"$PAM_DIR/fake_pam_unix.so show_authtok" >> "$CONFDIR/howdy-test"
	run_pam
	what="$([ -n "$before" ] && echo "a password is there" || echo "no password is there")"
	expect "use_first_pass, $what: nobody is asked" "$(grep -c '^MSG .*Password:' <<< "$OUT" || true)" 0
	expect "use_first_pass, $what: no failure of a prompt is told" "$(has "Password authentication failed, please")$(grep -c '^MSG .*Password authentication failed' <<< "$OUT" || true)" no0
	expect "use_first_pass, $what: it stays as it was" "$(grep -o 'AUTHTOK [a-z]*' <<< "$OUT" || true)" "AUTHTOK $([ -n "$before" ] && echo set || echo unset)"
done
# The options after "password:" go to pam_unix, with the ones the module adds
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
export PAM_TEST_UNIX_ARGS="$T/pam_unix.args"
rm -f "$PAM_TEST_UNIX_ARGS"
with_options password password:nodelay password:max-tries=1 password:nullok password:authtok_type=HOWDY
expect "the options after password: reach pam_unix" "$(tr '\n' ' ' < "$PAM_TEST_UNIX_ARGS" || true)" "nullok authtok_type=HOWDY nodelay "
unset PAM_TEST_UNIX_ARGS
# The face authenticates during the delay after a wrong password: the password is not asked for again, and
# the delay is not waited for
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
with_options password password:delay=20s password:max-tries=3 workaround=off
expect "the face wins during the delay: authenticated" "$(result_of)" 0
expect "the face wins during the delay: asked for the password once" "$(grep -c '^MSG 1:' <<< "$OUT" || true)" 1
expect "the face wins during the delay: the delay is not waited for" "$([ "$SECONDS_TAKEN" -lt 8 ] && echo yes || echo "$SECONDS_TAKEN s")" yes
# The module after this one does not get the wrong password
printf 'auth required %s\n' "$PAM_DIR/pam_howdy.so password password:delay=20s password:max-tries=3 workaround=off" \
	"$PAM_DIR/fake_pam_unix.so show_authtok" > "$CONFDIR/howdy-test"
run_pam
expect "the face wins during the delay: the next module gets no password" "$(result_of) $(grep -o 'AUTHTOK [a-z]*' <<< "$OUT" || true)" "0 AUTHTOK unset"
# The same when the face wins after the last try has failed, and while the prompt is still open
printf 'auth required %s\n' "$PAM_DIR/pam_howdy.so password password:nodelay password:max-tries=1 workaround=off" \
	"$PAM_DIR/fake_pam_unix.so show_authtok" > "$CONFDIR/howdy-test"
run_pam
expect "the face wins after the last try: the next module gets no password" "$(result_of) $(grep -o 'AUTHTOK [a-z]*' <<< "$OUT" || true)" "0 AUTHTOK unset"
printf 'auth required %s\n' "$PAM_DIR/pam_howdy.so password password:nodelay password:max-tries=3 workaround=off" \
	"$PAM_DIR/fake_pam_unix.so show_authtok" > "$CONFDIR/howdy-test"
rm -f "$T/answer_prompt"
watch_face
export PAM_TEST_HOLD_PROMPT="$T/answer_prompt"
run_pam_in_background
unset PAM_TEST_HOLD_PROMPT
wait_for_face
touch "$T/answer_prompt"
wait "$pam_pid" || true
OUT=$(cat "$T/pam_background.out")
expect "the face wins while the prompt is open: the next module gets no password" "$(result_of) $(grep -o 'AUTHTOK [a-z]*' <<< "$OUT" || true)" "0 AUTHTOK unset"
# A wrong password that a module before has left: the next try asks for one, and the module after this one
# gets the one that was there
printf 'auth optional %s\n' "$PAM_DIR/fake_pam_unix.so set_authtok" > "$CONFDIR/howdy-test"
printf 'auth optional %s\n' "$PAM_DIR/pam_howdy.so face-auth=false fingerprint=false password password:nodelay password:max-tries=2 workaround=off" \
	"$PAM_DIR/fake_pam_unix.so show_authtok" >> "$CONFDIR/howdy-test"
run_pam
expect "a password that is there already: asked for another one at the next try" "$(grep -c '^MSG 1:' <<< "$OUT" || true)" 1
expect "a password that is there already: the next module still has one" "$(grep -o 'AUTHTOK [a-z]*' <<< "$OUT" || true)" "AUTHTOK set"
# A prompt that can not be answered is not asked again at once, also without a delay and without a limit
PAM_TEST_PROMPT_FAIL=1 with_options face-auth=false fingerprint=false password password:nodelay password:max-tries=-1 global-timeout=3
prompts=$(grep -c '^MSG 1:' <<< "$OUT" || true)
expect "a prompt that fails: asked again with a pause" "$([ "$prompts" -ge 2 ] && [ "$prompts" -le 4 ] && echo yes || echo "$prompts prompts")" yes
# No pause when it is not asked again
start=${EPOCHREALTIME/[.,]/}
PAM_TEST_PROMPT_FAIL=1 with_options face-auth=false fingerprint=false password password:nodelay password:max-tries=1
took=$(((${EPOCHREALTIME/[.,]/} - start) / 1000))
expect "a prompt that fails at the last try: no pause" "$(grep -c '^MSG 1:' <<< "$OUT" || true) $([ "$took" -lt 900 ] && echo at-once || echo "$took ms")" "1 at-once"
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"

echo "--- the workaround with an Enter press"
# fake_uinput.so stands in for the virtual keyboard
export PAM_TEST_UINPUT_LOG="$T/uinput.log"
# with_keyboard <ok|fail> <options of the module>, sets OUT and PRESSES
with_keyboard() {
	local state=$1
	shift
	rm -f "$PAM_TEST_UINPUT_LOG"
	PAM_TEST_UINPUT=$state with_options workaround=input "$@"
	PRESSES=$(grep -c ENTER "$PAM_TEST_UINPUT_LOG" 2> /dev/null || true)
	PRESSES=${PRESSES:-0}
}
rm -f "$T/enter_pressed"
PAM_TEST_HOLD_PROMPT="$T/enter_pressed" PAM_TEST_UINPUT_ANSWER="$T/enter_pressed" with_keyboard ok password password:nodelay password:max-tries=1 password:max-enter-tries=1
expect "one press ends the prompt: authenticated, one press" "$(result_of) $PRESSES" "0 1"
expect "one press ends the prompt: no error is shown" "$(has "Failed to send Enter")" no
with_keyboard ok password=false password:max-enter-tries=0
expect "no password: authenticated, no press and no message about it" "$(result_of) $PRESSES $(has "Enter press")" "0 0 no"
with_keyboard ok password password:nodelay password:max-tries=1
expect "no prompt that is open any more: authenticated, no press" "$(result_of) $PRESSES $(has "Enter press")" "0 0 no"
with_keyboard fail password password:nodelay password:max-tries=1
expect "the device can not be created: the program goes on" "$(result_of)" 0
unset PAM_TEST_UINPUT_LOG
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"

echo "--- a remote session is skipped"
# The environment can be changed by the user, the login session of logind can not
echo no-prints > "$FPRINTD_MODE_FILE"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"
run_pam
expect "a local session: the face authenticates" "$(result_of)" 0
SSH_TTY_OLD=/dev/pts/9 SSH_CLIENT_CONFIG=x run_pam
expect "variables that only start like those of ssh: not skipped" "$(result_of)" 0
SSH_CONNECTION="192.0.2.1 5000 192.0.2.2 22" run_pam
# The module returns PAM_IGNORE, which libpam makes PAM_PERM_DENIED (6) if it is the only module. A face that does not match would be 7.
expect "ssh in the environment: skipped" "$(result_of)" 6
expect "ssh in the environment: nothing is said" "$(grep -c '^MSG' <<< "$OUT" || true)" 0
HOWDY_TEST_REMOTE=1 run_pam
expect "remote session of logind, the environment is clean: skipped" "$(result_of)" 6
expect "remote session of logind: nothing is said" "$(grep -c '^MSG' <<< "$OUT" || true)" 0
# A user service belongs to no session, it can have been started over SSH
HOWDY_TEST_NO_SESSION=1 run_pam
expect "no session, nobody logged in remotely: the face authenticates" "$(result_of)" 0
HOWDY_TEST_NO_SESSION=1 HOWDY_TEST_OTHER_UID=4242 HOWDY_TEST_OTHER=remote run_pam
expect "no session, its user is logged in remotely: skipped" "$(result_of)" 6
HOWDY_TEST_NO_SESSION=1 HOWDY_TEST_NO_OWNER=1 HOWDY_TEST_OTHER_UID="$(id -u "$USER_NAME")" HOWDY_TEST_OTHER=remote run_pam
expect "no session, the authenticated user is logged in remotely: skipped" "$(result_of)" 6
HOWDY_TEST_NO_SESSION=1 HOWDY_TEST_OTHER_UID=4242 HOWDY_TEST_OTHER=closing run_pam
expect "no session, only what is left of an ended remote login: not skipped" "$(result_of)" 0
HOWDY_TEST_NO_SESSION=1 HOWDY_TEST_OTHER_UID=4242 HOWDY_TEST_OTHER=local run_pam
expect "no session, the other session is a local one: not skipped" "$(result_of)" 0
HOWDY_TEST_OTHER_UID="$(id -u "$USER_NAME")" HOWDY_TEST_OTHER=remote run_pam
expect "a local session is not skipped for a remote one besides it" "$(result_of)" 0
echo "auth required $PAM_DIR/pam_howdy.so abort-if-ssh=false" > "$CONFDIR/howdy-test"
HOWDY_TEST_REMOTE=1 run_pam
expect "abort-if-ssh=false: the remote session is not skipped" "$(result_of)" 0
echo "auth required $PAM_DIR/pam_howdy.so" > "$CONFDIR/howdy-test"

echo "--- the lists of users"
# Spaces and quotes do not keep a name from being found. An ignored module is 6, see above
cp "$T/etc/config.ini" "$T/config.ini.lists"
for list in "$USER_NAME" "somebody, $USER_NAME" "\"somebody,$USER_NAME\"" "\"$USER_NAME\""; do
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.lists" "$T/etc/config.ini" "core.blacklist=$list"
	chmod 644 "$T/etc/config.ini"
	run_pam
	expect "blacklist = $list: skipped" "$(result_of)" 6
done
# A list that is there twice takes the names of both lines
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.lists" "$T/etc/config.ini" "core.blacklist=$USER_NAME"
sed -i '/^blacklist/a blacklist = somebody' "$T/etc/config.ini"
chmod 644 "$T/etc/config.ini"
run_pam
expect "a blacklist that is there twice: both count" "$(result_of)" 6
# A list can go on over indented lines, one name or several on each, with or without a comma at the end
for option in blacklist whitelist; do
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.lists" "$T/etc/config.ini" "core.$option="
	sed -i "/^$option/a \\\tsomebody,\n# a comment\n\n\t$USER_NAME\n\tanother" "$T/etc/config.ini"
	chmod 644 "$T/etc/config.ini"
	run_pam
	expect "$option over several lines" "$(result_of)" "$([ "$option" = blacklist ] && echo 6 || echo 0)"
done
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.lists" "$T/etc/config.ini" "core.whitelist="
sed -i '/^whitelist/a \\tsomebody\n\tanother' "$T/etc/config.ini"
chmod 644 "$T/etc/config.ini"
run_pam
expect "a whitelist over several lines without the user: skipped" "$(result_of)" 6
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.lists" "$T/etc/config.ini" 'core.whitelist=""' "core.blacklist=somebody"
chmod 644 "$T/etc/config.ini"
run_pam
expect "an empty whitelist, somebody else on the blacklist: the face authenticates" "$(result_of)" 0
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.lists" "$T/etc/config.ini" "core.whitelist=somebody, $USER_NAME"
chmod 644 "$T/etc/config.ini"
run_pam
expect "a name after a space on the whitelist: the face authenticates" "$(result_of)" 0

echo "--- a config file that is being saved"
: > "$T/etc/config.ini"
run_pam
expect "an empty file: the module is skipped" "$(result_of)" 6
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/config.ini.lists" "$T/saved.ini" "core.blacklist=$USER_NAME"
: > "$T/etc/config.ini"
(sleep 0.15 && cat "$T/saved.ini" > "$T/etc/config.ini") &
run_pam
wait $!
expect "a file that is written meanwhile: its blacklist counts" "$(result_of) $(grep -c '^MSG' <<< "$OUT" || true)" "6 0"
cp "$T/config.ini.lists" "$T/etc/config.ini"
chmod 644 "$T/etc/config.ini"

echo "--- the password prompt comes first"
# The prompt is printed by the password task, the notices by the module. Without a wait between them the
# order depends on which is faster, so it is tried more than once.
echo wait > "$FPRINTD_MODE_FILE"
echo "auth required $PAM_DIR/pam_howdy.so password password:nodelay" > "$CONFDIR/howdy-test"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
prompt_first=0
runs=10
for _ in $(seq "$runs"); do
	run_pam
	[ -z "${SHOW:-}" ] || echo "$OUT" | sed "s/^/    | /"
	[ -n "$(position "MSG 1:")" ] && [ -n "$(position "Facial authentication...")" ] && [ "$(position "MSG 1:")" -lt "$(position "Facial authentication...")" ] && prompt_first=$((prompt_first + 1))
done
expect "the password prompt comes before the notices in every run" "$prompt_first" "$runs"

echo "--- the password prompt comes first, with the password only"
# Nothing to wait for and nothing to set apart from the prompt here, so there are no blank lines
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/etc/config.ini" "$T/etc/config.ini" face_authentication.enable=false fingerprint.enable=false
chmod 644 "$T/etc/config.ini"
prompt_first=0
for _ in $(seq "$runs"); do
	run_pam
	[ -z "${SHOW:-}" ] || echo "$OUT" | sed "s/^/    | /"
	[ -n "$(position "MSG 1:")" ] && { [ -z "$(position "MSG 4:")" ] || [ "$(position "MSG 1:")" -lt "$(position "MSG 4:")" ]; } && prompt_first=$((prompt_first + 1))
done
expect "the password prompt is there in every run, before any blank line" "$prompt_first" "$runs"
expect "there are no blank lines, nothing follows them" "$(has "MSG 4")" no

echo "--- the password of the wallet"
# The management daemon seals it with the stand-in for systemd, the module (root of the namespace) unseals it
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$CONFIG_TEMPLATE" "$T/etc/config.ini" password.enable=false core.keyring_services=howdy-keyring \
	"video.device_path=$T/still.mp4" video.recording_plugin=ffmpeg video.device_format=mov face_authentication.timeout=3 \
	face_authentication.micromotion_detection=false face_authentication.texture_detection=false face_authentication.similarity_detection=false
chmod 644 "$T/etc/config.ini"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
chmod 700 "$T/models"
link_management "$T/management"
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_credentials.py" "$T/credentials.sock" "$T/credentials.log"
echo allow > "$T/polkit.mode"
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_polkit.py" "$T/polkit.mode" "$T/polkit.log"
wait_for_name org.freedesktop.PolicyKit1
start_background "$T/management"
MANAGEMENT_PID=$BACKGROUND_PID
wait_for_name org.boltgolt.howdy.management
manage() {
	busctl --address="$ADDR" call org.boltgolt.howdy.management /org/boltgolt/howdy/Management org.boltgolt.howdy.Management "$@" 2>&1
}
printf 'auth required %s\nauth required %s print_authtok\n' "$PAM_DIR/pam_howdy.so" "$PAM_DIR/fake_pam_unix.so" > "$CONFDIR/howdy-keyring"
cp "$CONFDIR/howdy-keyring" "$CONFDIR/howdy-other"
run_service() { OUT=$(LD_PRELOAD="$PRELOAD" "$PAM_DIR/pam_test" "$CONFDIR" "$1" "$USER_NAME" 2>&1) || true; }
run_service howdy-keyring
expect "without a stored password: authenticated" "$(result_of)" 0
expect "and none is made up" "$(has "TOKEN <(null)>")" yes
# pam_howdy_if_authtok.so only calls the module of its argument with a password
printf 'auth required %s\nauth optional %s fake_pam_kwallet.so kdehome=x\nsession required %s\n' "$PAM_DIR/pam_howdy.so" "$PAM_DIR/pam_howdy_if_authtok.so" "$PAM_DIR/fake_pam_kwallet.so" > "$CONFDIR/howdy-kwallet"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/etc/config.ini" "$T/etc/config.ini" core.keyring_services=howdy-keyring,howdy-kwallet
chmod 644 "$T/etc/config.ini"
export PAM_TEST_SESSION=1
run_service howdy-kwallet
expect "the wrapper without a password: authenticated" "$(result_of)" 0
expect "the module is not called" "$(has "KWALLET")" no
expect "nor for the credentials" "$(has "SETCRED")" no
# The password comes through a pipe, here the one of stdin
set_secret() { "$HOWDY_PYTHON" -I "$TEST_DIR/set_secret.py" "$ADDR" "$USER_NAME" 2>&1 || true; }
expect "the password is stored" "$(printf 'correct horse' | set_secret)" "b true"
expect "and known to be there" "$(manage HasSecret s "$USER_NAME")" "b true"
expect "sealed to the TPM" "$(head -1 "$T/credentials.log")" "io.systemd.Credentials.Encrypt howdy-keyring-$USER_NAME tpm2"
expect_missing "not on the disk in the clear" "$(cat "$T/models/$USER_NAME.keyring")" "correct horse"
expect "a file is no pipe" "$(set_secret < "$T/etc/config.ini")" "Call failed: The password has to come through a pipe"
# (not a pipeline: the answer is not waited for longer than it takes, however late the client starts)
expect "an empty pipe is not waited for" "$(set_secret < <(sleep 60))" "Call failed: Failed to read the password"
expect "no UTF-8" "$(printf 'a\377' | set_secret)" "Call failed: The text for the credential service of systemd is not valid UTF-8"
expect "too long" "$(printf 'x%.0s' $(seq 513) | set_secret)" "Call failed: The password must not be empty or longer than 512 bytes"
run_service howdy-keyring
expect "with a stored password: authenticated" "$(result_of)" 0
expect "the next modules get it" "$(has "TOKEN <correct horse>")" yes
run_service howdy-kwallet
expect "the wrapper with a password: the module gets it and its arguments" "$(has "KWALLET <correct horse> kdehome=x")" yes
expect "it sets the credentials too" "$(has "SETCRED")" yes
expect "what it keeps is there at the session" "$(has "SESSION <correct horse>")" yes
unset PAM_TEST_SESSION
# The same module on a line before the password is there and on one after it: only the second one is called,
# also for the credentials
printf 'auth optional %s %s before\nauth required %s\nauth optional %s %s after\n' "$PAM_DIR/pam_howdy_if_authtok.so" fake_pam_kwallet.so \
	"$PAM_DIR/pam_howdy.so" "$PAM_DIR/pam_howdy_if_authtok.so" fake_pam_kwallet.so > "$CONFDIR/howdy-kwallet"
PAM_TEST_SESSION=1 run_service howdy-kwallet
expect "two lines with one module: each has its own credentials" "$(grep -c 'SETCRED' <<< "$OUT" || true)" 1
# A full path, and what can not be called is an error, not a silent success
for module in "$PAM_DIR/fake_pam_kwallet.so:0" "no_such_module.so:28" ":3"; do
	printf 'auth required %s\nauth required %s %s\n' "$PAM_DIR/pam_howdy.so" "$PAM_DIR/pam_howdy_if_authtok.so" "${module%:*}" > "$CONFDIR/howdy-kwallet"
	run_service howdy-kwallet
	expect "the wrapper with the argument '${module%:*}'" "$(result_of)" "${module##*:}"
done
# A module that is not there is written to the log, not with quiet_missing. The options of the module stay its own.
"$CXX" -shared -fPIC -x c "$TEST_DIR/fake_syslog.c" -o "$PAM_DIR/fake_syslog.so"
for case in "no_such_module.so:28:yes" "quiet_missing no_such_module.so:28:no" "quiet_missing fake_pam_kwallet.so quiet_missing:0:no"; do
	IFS=: read -r arguments result logged <<< "$case"
	printf 'auth required %s\nauth required %s %s\n' "$PAM_DIR/pam_howdy.so" "$PAM_DIR/pam_howdy_if_authtok.so" "$arguments" > "$CONFDIR/howdy-kwallet"
	PRELOAD="$PRELOAD:$PAM_DIR/fake_syslog.so" run_service howdy-kwallet
	expect "the wrapper with '$arguments'" "$(result_of) $(has "SYSLOG pam_howdy: Failed to load")" "$result $logged"
done
expect "the module gets what comes after its name" "$(has "KWALLET <correct horse> quiet_missing")" yes
run_service howdy-other
expect "a service that is not listed: authenticated" "$(result_of)" 0
expect "and gets no password" "$(has "TOKEN <(null)>")" yes
cp "$CONFDIR/howdy-keyring" "$CONFDIR/howdy-password"
printf 'auth required %s password password:accept face-auth=false\nauth required %s print_authtok\n' "$PAM_DIR/pam_howdy.so" "$PAM_DIR/fake_pam_unix.so" > "$CONFDIR/howdy-password"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/etc/config.ini" "$T/etc/config.ini" core.keyring_services=howdy-keyring,howdy-password
chmod 644 "$T/etc/config.ini"
run_service howdy-password
expect "the password: authenticated" "$(result_of)" 0
expect "the next modules get the stored one" "$(has "TOKEN <correct horse>")" yes
printf 'auth required %s fingerprint face-auth=false\nauth required %s print_authtok\n' "$PAM_DIR/pam_howdy.so" "$PAM_DIR/fake_pam_unix.so" > "$CONFDIR/howdy-finger"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$T/etc/config.ini" "$T/etc/config.ini" core.keyring_services=howdy-keyring,howdy-password,howdy-finger
chmod 644 "$T/etc/config.ini"
echo match > "$FPRINTD_MODE_FILE"
run_service howdy-finger
expect "the fingerprint: authenticated" "$(result_of)" 0
expect "the next modules get the stored password" "$(has "TOKEN <correct horse>")" yes
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
run_service howdy-keyring
expect "a face that does not match" "$(result_of)" 11
expect_missing "gets no password" "$OUT" "correct horse"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
# Sealed for another name: as the file of another user
printf '["howdy-keyring-somebody", "not yours"]' | base64 -w0 > "$T/models/$USER_NAME.keyring"
run_service howdy-keyring
expect "a password of another user: authenticated all the same" "$(result_of)" 0
expect "and it is not handed on, nothing is there" "$(has "TOKEN <(null)>")" yes
# It ends when nobody has called it for a while, as the authentications since then may take, and this bus does
# not start it again
kill "$MANAGEMENT_PID" 2> /dev/null || true
wait "$MANAGEMENT_PID" 2> /dev/null || true
start_background "$T/management"
wait_for_name org.boltgolt.howdy.management
expect "the password is removed" "$(manage RemoveSecret s "$USER_NAME")" "b true"
expect "and gone" "$(manage HasSecret s "$USER_NAME")" "b false"

if [ "$HOWDY_PAM_SANITIZE" = 1 ]; then
	echo "--- the sanitizers"
	reports=$(find "$T" -maxdepth 1 -name 'sanitizer.*')
	expect "no report of the sanitizers" "$([ -z "$reports" ] && echo none || echo "$reports" | wc -l)" none
fi

exit $failed
