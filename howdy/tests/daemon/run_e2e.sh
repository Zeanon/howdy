#!/bin/bash
# End-to-end test of the C++ daemon over a private D-Bus. A video made from
# a still image is used as camera through the ffmpeg recorder, no camera,
# root or system bus access is needed.
# See common.sh for the environment variables.
# The daemon of this test finds the dlib models in a directory of links, so that one of them can be broken
WORK_DIR="${WORK_DIR:-$(mktemp -d -t howdy-daemon-tests.XXXXXX)}"
REAL_DLIB_DATA_DIR="${DLIB_DATA_DIR:-/usr/local/share/howdy/dlib-models}"
DLIB_DATA_DIR="$WORK_DIR/dlib-models"
mkdir -p "$DLIB_DATA_DIR"
ln -sf "$REAL_DLIB_DATA_DIR"/*.dat "$DLIB_DATA_DIR/"
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

source "$(dirname "${BASH_SOURCE[0]}")/bus.sh"
start_bus

for tool in dbus-monitor ffmpeg; do
	command -v "$tool" > /dev/null || { echo "Missing $tool"; exit 1; }
done

link_daemon "$T/daemon"

# Test data: the video and the models of a genuine and a foreign face
ffmpeg -loglevel error -y -loop 1 -i "$IMG_DIR/2008_001009.jpg" -t 3 -r 15 -pix_fmt yuv420p -vf scale=360:480 "$T/still.mp4"
"$HOWDY_PYTHON" -I "$TEST_DIR/parity.py" "$WORK_DIR/pyhowdy" hog "$IMG_DIR/2008_001009.jpg" "$IMG_DIR/2008_002079.jpg" > "$T/hog.json"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkmodel.py" "$T/hog.json" 2008_001009.jpg 0 "$T/genuine.dat"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkmodel.py" "$T/hog.json" 2008_002079.jpg 0 "$T/impostor.dat"

USER_NAME="$(id -un)"
export USER_NAME
MODEL="$T/models/$USER_NAME.dat"

BASE=(
	"video.device_path=$T/still.mp4"
	video.recording_plugin=ffmpeg
	video.device_format=mov
	face_authentication.timeout=3
)
NOLIVE=(
	face_authentication.micromotion_detection=false
	face_authentication.texture_detection=false
	face_authentication.similarity_detection=false
)

# The daemon reads the config once at startup
DPID=""
# change_config [SECTION.KEY=VALUE ...], the running daemon reads it at the next request
change_config() {
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$CONFIG_TEMPLATE" "$T/etc/config.ini" "${BASE[@]}" "$@"
}

start_daemon() {
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$CONFIG_TEMPLATE" "$T/etc/config.ini" "${BASE[@]}" "$@"
	if [ -n "$DPID" ]; then
		kill "$DPID"
		wait "$DPID" 2>/dev/null || true
	fi
	start_background "$T/daemon"
	DPID=$BACKGROUND_PID
	wait_for_name org.boltgolt.howdy.authentication
}

call() {
	busctl --address="$ADDR" call org.boltgolt.howdy.authentication /org/boltgolt/howdy/Authentication \
		org.boltgolt.howdy.Authentication "$@" 2>&1
}

E() { "$TEST_DIR/e2e.sh" "$@" || failed=1; }

echo "--- dlib HOG, liveness disabled"
start_daemon "${NOLIVE[@]}"
rm -f "$MODEL"
E "no model" NO_ENROLLED_FACE
cp "$T/genuine.dat" "$MODEL"
E "genuine face" SUCCESS
# The thresholds come from the config file, a change counts without a restart of the daemon
change_config "${NOLIVE[@]}" face_authentication.certainty=99
E "genuine, strict certainty=99 in the changed config" TIMEOUT
: > "$T/etc/config.ini"
E "an empty config, as while it is saved, keeps the settings" TIMEOUT
change_config "${NOLIVE[@]}"
rm -f "$MODEL"
E "no model, right after the config was changed" NO_ENROLLED_FACE
cp "$T/genuine.dat" "$MODEL"
change_config "${NOLIVE[@]}" face_authentication.use_cnn=true face_authentication.timeout=120
E "the changed config takes other models" SUCCESS
change_config "${NOLIVE[@]}" face_authentication.timeout=nonsense
E "a changed config that can not be applied" NOT_INITIALIZED
change_config "${NOLIVE[@]}"
E "the repaired config" SUCCESS
# Only a few options: the others are the ones of the default config, the liveness checks among them, which
# do not take a still picture
printf '[video]\ndevice_path = %s\nrecording_plugin = ffmpeg\ndevice_format = mov\n' "$T/still.mp4" > "$T/etc/config.ini"
E "a config with a few options only: the default checks reject a picture" TIMEOUT
printf '[face_authentication]\nmicromotion_detection = false\ntexture_detection = false\nsimilarity_detection = false\ncertainty = perhaps\n' >> "$T/etc/config.ini"
E "a value that can not be read: the one of the default config" SUCCESS
change_config "${NOLIVE[@]}"
# The face recognition fails with an error: the models are loaded anew for the next request
change_config "${NOLIVE[@]}" face_authentication.texture_detection=true face_authentication.texture_detection_buffer_size=0
E "the face recognition fails" ERROR
E "and again, with models that were loaded anew" ERROR
change_config "${NOLIVE[@]}"
E "the repaired config" SUCCESS
E "invalid argument" ERROR timeout=abc
E "a threshold can not be set by an argument" SUCCESS certainty=1 confirmations=99 anti-spoof-threshold=0
# The ffmpeg reader scales the picture to the size of the config, here only the width is set
start_daemon "${NOLIVE[@]}" video.frame_width=400
E "genuine face, scaled picture" SUCCESS
start_daemon "${NOLIVE[@]}"
cp "$T/impostor.dat" "$MODEL"
E "foreign face" TIMEOUT
USER_NAME=nosuchuser E "unknown user" "Call failed: Unknown user"
NOPOLL=4 E "client stops polling" KEEPALIVE_TIMEOUT timeout=0

# The result of a request once it is scanned: LOADING before that
scanning() {
	local result=""
	for _ in $(seq 300); do
		result=$(call GetResult s "$1") || true
		[ "$result" = 's "LOADING"' ] || break
		sleep 0.1
	done
	echo "$result"
}

echo "--- busy / cancel / clear"
id=$(call StartAuthentication sas "$USER_NAME" 1 timeout=0 | cut -d'"' -f2)
expect "second start while running" "$(call StartAuthentication sas "$USER_NAME" 0)" "Call failed: An authentication is already running"
USER_NAME=nobody E "a user without a model is answered while a scan is running" NO_ENROLLED_FACE
sleep 0.5
expect "running" "$(scanning "$id")" 's "RUNNING"'
expect "cancel" "$(call CancelAuthentication s "$id")" "b true"
# The daemon says CANCELLING until the scan has ended, that takes longer on a slow computer: waited for up to 10 seconds
for _ in $(seq 100); do
	# (a call that fails is the failure of the check below, not the end of the tests)
	result=$(call GetResult s "$id") || true
	[ "$result" = 's "CANCELLING"' ] || break
	sleep 0.1
done
expect "cancelled" "$result" 's "CANCELLED"'
expect "cancel again" "$(call CancelAuthentication s "$id")" "b false"
expect "clear" "$(call ClearAuthentication s "$id")" "b true"
expect "result after clear" "$(call GetResult s "$id")" "Call failed: Unknown authentication request"
expect "clear unknown" "$(call ClearAuthentication s nope)" "b false"

echo "--- the client that has started a request is gone"
# A client that asks for it (track-client, as the PAM module does) is followed: when its connection is gone,
# the running scan is cancelled. Without the argument the keepalive is all there is, as with busctl, which
# has a connection of its own for each call
wait_for_result() {
	local result=""
	for _ in $(seq 100); do
		result=$(call GetResult s "$1") || true
		[ "$result" = 's "CANCELLING"' ] || break
		sleep 0.1
	done
	echo "$result"
}
"$HOWDY_PYTHON" -I "$TEST_DIR/track_client.py" "$USER_NAME" 2 timeout=0 track-client > "$T/tracked.id" &
TRACKED=$!
for _ in $(seq 100); do [ -s "$T/tracked.id" ] && break; sleep 0.1; done
id=$(tr -d '\n' < "$T/tracked.id")
# Polled all the time, the keepalive must not be what ends it
poll_while_running() {
	local result=""
	for _ in $(seq 60); do
		result=$(call GetResult s "$1") || true
		[ "$result" = 's "RUNNING"' ] || [ "$result" = 's "LOADING"' ] || [ "$result" = 's "CANCELLING"' ] || break
		sleep 0.1
	done
	echo "$result"
}
sleep 0.2
expect "a request of a client that is there" "$(scanning "$id")" 's "RUNNING"'
started=${EPOCHREALTIME/[.,]/}
expect "the client is gone: the scan is cancelled" "$(poll_while_running "$id")" 's "CANCELLED"'
wait "$TRACKED"
# The daemon goes on answering (a handler of sd-bus that is queued again would hold its event loop)
expect "and the daemon answers at once" "$([ $(((${EPOCHREALTIME/[.,]/} - started) / 1000)) -lt 4000 ] && echo yes || echo no)" yes
expect "and goes on to answer" "$(timeout 3 busctl --address="$ADDR" call org.boltgolt.howdy.authentication /org/boltgolt/howdy/Authentication org.boltgolt.howdy.Authentication GetResult s nope 2>&1)" "Call failed: Unknown authentication request"
# The process is gone, its connection is held by a child: only the process tells. The calls of
# GetResult keep the keepalive going meanwhile
LEAVE_CHILD=1 "$HOWDY_PYTHON" -I "$TEST_DIR/track_client.py" "$USER_NAME" 4 timeout=0 track-client > "$T/forked.id"
id=$(tr -d '\n' < "$T/forked.id")
result=""
for _ in $(seq 20); do
	result=$(call GetResult s "$id") || true
	[ "$result" != 's "RUNNING"' ] && [ "$result" != 's "LOADING"' ] && [ "$result" != 's "CANCELLING"' ] && break
	sleep 0.1
done
expect "the process is gone, the connection is not: the scan is cancelled" "$result" 's "CANCELLED"'
"$HOWDY_PYTHON" -I "$TEST_DIR/track_client.py" "$USER_NAME" 1 timeout=0 > "$T/untracked.id"
id=$(tr -d '\n' < "$T/untracked.id")
expect "without track-client the request goes on" "$(scanning "$id")" 's "RUNNING"'
call CancelAuthentication s "$id" > /dev/null
wait_for_result "$id" > /dev/null

echo "--- the computer goes to sleep"
# The daemon holds a delay lock of logind and ends a running scan before it releases it. fake_logind1.py is
# logind here, the daemon is started anew so that it takes its lock
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_logind1.py"
LOGIND=$BACKGROUND_PID
wait_for_name org.freedesktop.login1
start_daemon "${NOLIVE[@]}"
logind() {
	busctl --address="$ADDR" call org.freedesktop.login1 /org/freedesktop/login1 org.howdy.Test "$@" 2>&1
}
cp "$T/impostor.dat" "$MODEL"
chmod 600 "$MODEL"
sleep 0.5
expect "the daemon holds a lock" "$(logind Held)" "u 1"
id=$(call StartAuthentication sas "$USER_NAME" 1 timeout=0 | cut -d'"' -f2)
sleep 0.3
expect "a scan runs" "$(scanning "$id")" 's "RUNNING"'
logind Sleep b true > /dev/null
sleep 1
expect "going to sleep: the request is gone, its client starts a new one" "$(call GetResult s "$id")" "Call failed: Unknown authentication request"
expect "and the lock is released" "$(logind Held)" "u 0"
expect "no new scan on the way to sleep" "$(call StartAuthentication sas "$USER_NAME" 0)" "Call failed: The computer goes to sleep"
logind Sleep b false > /dev/null
sleep 0.5
expect "awake: a lock is held again" "$(logind Held)" "u 1"
out=$(call StartAuthentication sas "$USER_NAME" 0)
expect "and a scan is taken again" "$(cut -d' ' -f1 <<< "$out")" "s"
call CancelAuthentication s "$(cut -d'"' -f2 <<< "$out")" > /dev/null
sleep 1
kill "$LOGIND"
wait "$LOGIND" 2> /dev/null || true
cp "$T/genuine.dat" "$MODEL"
start_daemon "${NOLIVE[@]}"

echo "--- popup signals"
cp "$T/genuine.dat" "$MODEL"
dbus-monitor --address "$ADDR" "type='signal',interface='org.boltgolt.howdy.AuthPopup'" > "$T/monitor.log" 2>&1 &
MPID=$!
sleep 0.5
E "genuine with popup" SUCCESS show-auth-popup
sleep 0.5
kill "$MPID"
# UpdateMessage is left out: the text of Show is sent again as a sign of life
members=$(grep -oE "member=(Show|UpdateSubtext|Close)" "$T/monitor.log" | uniq | cut -d= -f2 | tr '\n' ' ' || true)
expect "popup signal order" "$members" "Show UpdateSubtext Close"

echo "--- untrusted model file"
# The models decide who is let in, a file that others can change is not used
start_daemon "${NOLIVE[@]}"
cp "$T/genuine.dat" "$MODEL"
chmod 666 "$MODEL"
E "model writable by everybody" ERROR
chmod 660 "$MODEL"
E "model writable by the group" ERROR
chmod 644 "$MODEL"
E "model readable by others" SUCCESS
chmod 600 "$MODEL"
E "model of the owner only" SUCCESS
mv "$MODEL" "$T/genuine-link.dat"
ln -s "$T/genuine-link.dat" "$MODEL"
E "model is a link" ERROR
rm "$MODEL"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"

echo "--- snapshot retention"
# A snapshot of an earlier time is deleted when the daemon starts, of the failed
# attempts only the newest ones are kept
rm -rf "$T/log/snapshots"
mkdir -p "$T/log/snapshots"
touch -d "30 days ago" "$T/log/snapshots/20200101T000000.jpg"
start_daemon "${NOLIVE[@]}" snapshots.save_failed=true snapshots.max_snapshots=2 snapshots.retention=7d
expect "an old snapshot is deleted when the daemon starts" "$(find "$T/log/snapshots" -name '*.jpg' | wc -l)" 0
cp "$T/impostor.dat" "$MODEL"
for _ in 1 2 3; do E "foreign face, the snapshot is saved" TIMEOUT; done
expect "only the newest two snapshots are kept" "$(find "$T/log/snapshots" -name '*.jpg' | wc -l)" 2
touch -d "30 days ago" "$T/log/snapshots/20200101T000000.jpg"
start_daemon "${NOLIVE[@]}" "snapshots.retention=2w"
expect "a retention that can not be read deletes nothing" "$(find "$T/log/snapshots" -name '*.jpg' | wc -l)" 3
start_daemon "${NOLIVE[@]}" "snapshots.retention=7 d" "face_authentication.timeout=1 min"
expect "a space before the unit: seven days, not seven seconds" "$(find "$T/log/snapshots" -name '*.jpg' | wc -l)" 2

echo "--- dlib HOG, liveness enabled"
start_daemon
E "photo is rejected by liveness detection" TIMEOUT

echo "--- no camera"
start_daemon video.device_path=/dev/does-not-exist
E "missing device" NO_DEVICE
start_daemon video.device_path=/etc/hostname video.recording_plugin=opencv
E "a device that can not be opened" NO_DEVICE

# unloads LABEL: two scans right after each other, the models are unloaded 5 s after the last one
unload_checks() {
	E "$1 unload: genuine face, the models are loaded" SUCCESS
	E "$1 unload: and again, they are still there" SUCCESS
	sleep 7
	if journalctl -n 1 > /dev/null 2>&1; then
		daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
		expect "$1 unload: once after the scans" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 1
	fi
}

echo "--- dlib, the models unloaded after a while"
cp "$T/genuine.dat" "$MODEL"
# With 0 they are gone right after every scan
start_daemon "${NOLIVE[@]}" face_authentication.timeout=10 face_authentication.unload_models_after=0
sleep 1
E "dlib unload at once: genuine face" SUCCESS
sleep 1
E "dlib unload at once: and again" SUCCESS
sleep 1
if journalctl -n 1 > /dev/null 2>&1; then
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "dlib unload at once: after every scan" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 2
fi
# The camera is opened once the first model is there, it goes again if a later one fails
start_daemon "${NOLIVE[@]}" face_authentication.timeout=10 face_authentication.unload_models_after=0
encoder=dlib_face_recognition_resnet_model_v1.dat
ln -sf /dev/null "$DLIB_DATA_DIR/$encoder"
E "a model that fails after the first one" NOT_INITIALIZED
if journalctl -n 1 > /dev/null 2>&1; then
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "a failed load: the camera was opened" "$(grep -c 'The camera is open$' <<< "$daemon_log")" 1
	expect "a failed load: the camera is released" "$(grep -c 'The camera is released$' <<< "$daemon_log")" 1
fi
ln -sf "$REAL_DLIB_DATA_DIR/$encoder" "$DLIB_DATA_DIR/$encoder"
E "a failed load: the next one loads them" SUCCESS
if journalctl -n 1 > /dev/null 2>&1; then
	# The library holds up the load at the encoder for as long as the gate is there
	"$CXX" -shared -fPIC -x c "$TEST_DIR/fake_slow_open.c" -o "$T/slow_open.so"
	LD_PRELOAD="$T/slow_open.so" ASAN_OPTIONS="${ASAN_OPTIONS:+$ASAN_OPTIONS:}verify_asan_link_order=0" \
		HOWDY_SLOW_FILE="$encoder" HOWDY_SLOW_GATE="$T/load.gate" \
		start_daemon "${NOLIVE[@]}" face_authentication.timeout=10 face_authentication.unload_models_after=0
	daemon_says() {
		for _ in $(seq 50); do
			journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager | grep -q "$1" && { echo yes; return; }
			sleep 0.1
		done
		echo no
	}
	touch "$T/load.gate"
	id=$(call StartAuthentication sas "$USER_NAME" 0 | cut -d'"' -f2)
	expect "a slow load: the camera is opened" "$(daemon_says 'The camera is open$')" yes
	call CancelAuthentication s "$id" > /dev/null
	expect "cancelled during a load: the camera is released at once" "$(daemon_says 'The camera is released$')" yes
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "and the load still goes on" "$(grep -cE 'Loading the models took|Authentication ended with' <<< "$daemon_log")" 0
	rm "$T/load.gate"
fi
start_daemon "${NOLIVE[@]}" face_authentication.timeout=10 face_authentication.unload_models_after=5s
unload_checks dlib
# With preload_models = always they are loaded at the start and go again after the time, without any scan
start_daemon "${NOLIVE[@]}" face_authentication.unload_models_after=3s face_authentication.preload_models=always
sleep 6
if journalctl -n 1 > /dev/null 2>&1; then
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "dlib preload: unloaded without a scan" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 1
fi
E "dlib preload: a face after that" SUCCESS
# A preload_for shorter than unload_models_after counts too
start_daemon "${NOLIVE[@]}" face_authentication.unload_models_after=60s face_authentication.preload_models=always \
	face_authentication.preload_for=2s
sleep 5
if journalctl -n 1 > /dev/null 2>&1; then
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "dlib short preload_for: unloaded after it" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 1
fi
# preload_for keeps them longer than unload_models_after
start_daemon "${NOLIVE[@]}" face_authentication.unload_models_after=1s face_authentication.preload_models=always \
	face_authentication.preload_for=8s
sleep 4
if journalctl -n 1 > /dev/null 2>&1; then
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "dlib preload_for: still loaded" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 0
	sleep 7
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "dlib preload_for: unloaded after that" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 1
fi
# With preload_for = -1 they are kept until the first authentication, after that as usual
start_daemon "${NOLIVE[@]}" face_authentication.unload_models_after=1s face_authentication.preload_models=always \
	face_authentication.preload_for=-1
sleep 4
if journalctl -n 1 > /dev/null 2>&1; then
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "dlib preload_for -1: kept without a scan" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 0
fi
E "dlib preload_for -1: a face" SUCCESS
sleep 4
if journalctl -n 1 > /dev/null 2>&1; then
	daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
	expect "dlib preload_for -1: unloaded after the first scan" "$(grep -c 'The models are unloaded' <<< "$daemon_log")" 1
fi
# A preload_for that can not be read does not stop the daemon
start_daemon "${NOLIVE[@]}" face_authentication.unload_models_after=60s "face_authentication.preload_for=10 mn"
E "dlib unreadable preload_for: a face" SUCCESS
# The first start since the boot (the directory of the unit is still empty) loads them without the option
mkdir -p "$T/runtime"
rm -f "$T/runtime/started"
export RUNTIME_DIRECTORY="$T/runtime"
for start in first second; do
	start_daemon "${NOLIVE[@]}" face_authentication.unload_models_after=3s
	sleep 1
	if journalctl -n 1 > /dev/null 2>&1; then
		daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
		expect "dlib $start start since the boot: loads" "$(grep -c 'Loading the models took' <<< "$daemon_log")" "$([ "$start" = first ] && echo 1 || echo 0)"
	fi
done
unset RUNTIME_DIRECTORY
expect "the first start is noted" "$([ -f "$T/runtime/started" ] && echo yes || echo no)" yes
start_daemon "${NOLIVE[@]}" face_authentication.unload_models_after=0
id=$(call StartAuthentication sas "$USER_NAME" 0 | cut -d'"' -f2)
expect "while the models are loaded" "$(call GetResult s "$id")" 's "LOADING"'

if [ "$HAS_OPENVINO" = 1 ]; then
	echo "--- OpenVINO CPU, liveness and anti-spoof disabled"
	"$HOWDY_PYTHON" -I "$TEST_DIR/parity.py" "$WORK_DIR/pyhowdy" openvino "$IMG_DIR/2008_001009.jpg" > "$T/openvino.json"
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkmodel.py" "$T/openvino.json" 2008_001009.jpg 0 "$MODEL"
	start_daemon "${NOLIVE[@]}" face_authentication.use_openvino=true video.openvino_device=CPU \
		face_authentication.use_anti_spoof=false face_authentication.use_damo_flir=false
	E "openvino genuine face" SUCCESS
	# A preload that fails only leaves the models to the first request, the daemon starts
	start_daemon "${NOLIVE[@]}" face_authentication.use_openvino=true video.openvino_device=NOSUCHDEVICE \
		face_authentication.use_anti_spoof=false face_authentication.use_damo_flir=false \
		face_authentication.unload_models_after=30s face_authentication.preload_models=always
	E "openvino preload: a device that does not exist" NOT_INITIALIZED
	if journalctl -n 1 > /dev/null 2>&1; then
		daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
		expect_contains "openvino preload: the failure is logged" "$daemon_log" "Preloading the models failed"
	fi
	# The OpenVINO context and the models are made anew when the computer wakes up: a GPU can lose what was
	# loaded onto it while it sleeps
	start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_logind1.py"
	LOGIND=$BACKGROUND_PID
	wait_for_name org.freedesktop.login1
	start_daemon "${NOLIVE[@]}" face_authentication.use_openvino=true video.openvino_device=CPU \
		face_authentication.use_anti_spoof=false face_authentication.use_damo_flir=false
	sleep 0.5
	E "openvino genuine face, before the computer sleeps" SUCCESS
	logind Sleep b true > /dev/null
	sleep 1
	logind Sleep b false > /dev/null
	if journalctl -n 1 > /dev/null 2>&1; then
		for _ in $(seq 100); do
			daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
			[[ "$daemon_log" == *"The models are ready again after "* ]] && break
			sleep 0.2
		done
		expect_contains "awake: the models are made anew" "$daemon_log" "The computer has woken up, the OpenVINO context and the models are loaded anew"
	else
		echo "SKIPPING: the journal can not be read"
		# The daemon takes the signal, then the next request waits for the models
		sleep 2
	fi
	E "openvino genuine face, after the computer woke up" SUCCESS
	# Within preload_for the models of the start are loaded anew, not only dropped
	start_daemon "${NOLIVE[@]}" face_authentication.use_openvino=true video.openvino_device=CPU \
		face_authentication.use_anti_spoof=false face_authentication.use_damo_flir=false \
		face_authentication.unload_models_after=30s face_authentication.preload_models=always face_authentication.preload_for=-1
	sleep 0.5
	logind Sleep b true > /dev/null
	sleep 1
	logind Sleep b false > /dev/null
	if journalctl -n 1 > /dev/null 2>&1; then
		for _ in $(seq 100); do
			daemon_log=$(journalctl -b -q _PID="$DPID" SYSLOG_IDENTIFIER=howdy-authentication -o cat --no-pager)
			[[ "$daemon_log" == *"The models are ready again after "* ]] && break
			sleep 0.2
		done
		expect_contains "awake within preload_for: loaded anew" "$daemon_log" "The models are ready again after "
	fi
	kill "$LOGIND"
	wait "$LOGIND" 2> /dev/null || true
	# With unload_models_after the models are only there for a while after a scan
	rss() { awk '/^VmRSS/ { print $2 }' "/proc/$DPID/status"; }
	sleep 1
	kept=$(rss)
	UNLOAD=("${NOLIVE[@]}" face_authentication.use_openvino=true video.openvino_device=CPU
		face_authentication.use_anti_spoof=false face_authentication.use_damo_flir=false
		face_authentication.unload_models_after=5s)
	start_daemon "${UNLOAD[@]}"
	unload_checks openvino
	unloaded=$(rss)
	echo "Memory of the daemon: $kept kB with the models kept, $unloaded kB with them unloaded"
	expect "openvino unload: the daemon holds less memory" "$([ "$unloaded" -lt "$kept" ] && echo yes || echo no)" yes
	# A config that can not be loaded is taken back: the next request reads the file again
	change_config "${UNLOAD[@]}" video.openvino_device=NOSUCHDEVICE
	E "openvino unload: a device that does not exist" NOT_INITIALIZED
	sleep 7
	change_config "${UNLOAD[@]}"
	E "openvino unload: the old config again" SUCCESS
	# A face that does not move but has the noise of a camera is no nod and no shake, the stamp waits
	# (the stamp waits for exactly one face, the picture shows two people)
	"$HOWDY_PYTHON" -I "$TEST_DIR/crop_face.py" "$T/openvino.json" "$IMG_DIR/2008_001009.jpg" "$T/single.jpg"
	ffmpeg -loglevel error -y -loop 1 -i "$T/single.jpg" -t 8 -r 15 -pix_fmt yuv420p -vf noise=alls=6:allf=t -crf 0 "$T/noisy.mp4"
	start_daemon "${NOLIVE[@]}" "video.device_path=$T/noisy.mp4" face_authentication.use_openvino=true video.openvino_device=CPU \
		face_authentication.use_anti_spoof=false face_authentication.use_damo_flir=false \
		face_authentication.micromotion_detection=true face_authentication.micromotion_threshold=0 \
		rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 4s failsafe"
	started=$SECONDS
	E "openvino nod: a still face does not confirm" NO_MATCH
	expect "and does not abort either" "$([ $((SECONDS - started)) -ge 4 ] && echo yes || echo "$((SECONDS - started)) s")" yes
fi

# A caller without privileges that was told that an authentication is running is told so again without the
# daemon reading the model once more (the PAM module asks every 250 ms while it waits), until that one is over.
# The daemon runs as another user for this, in a user namespace, so that the tests are a caller without
# privileges.
echo "--- a caller without privileges while an authentication runs"
if unshare --user --map-user=12345 true 2> /dev/null; then
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$CONFIG_TEMPLATE" "$T/etc/config.ini" "${BASE[@]}" "${NOLIVE[@]}" \
		face_authentication.timeout=8 face_authentication.start_cooldown=0
	kill "$DPID"
	wait "$DPID" 2> /dev/null || true
	start_background unshare --user --map-user=12345 "$T/daemon"
	DPID=$BACKGROUND_PID
	wait_for_name org.boltgolt.howdy.authentication
	cp "$T/impostor.dat" "$MODEL"
	chmod 600 "$MODEL"
	expect "the tests are a caller without privileges" "$(call StartAuthentication sas nobody 0)" "Call failed: Only the own user can be authenticated"
	id=$(call StartAuthentication sas "$USER_NAME" 0 | cut -d'"' -f2)
	expect "a second start while one runs" "$(call StartAuthentication sas "$USER_NAME" 0)" "Call failed: An authentication is already running"
	# The scan has read the model once it runs, it is removed only then
	scanning "$id" > /dev/null
	# Without the model the answer would be that there is none, if the daemon looked for it again
	rm -f "$MODEL"
	expect "asked again: busy, the model is not read again" "$(call StartAuthentication sas "$USER_NAME" 0)" "Call failed: An authentication is already running"
	expect "the first one still runs" "$(scanning "$id")" 's "RUNNING"'
	expect "cancel the first one" "$(call CancelAuthentication s "$id")" "b true"
	for _ in $(seq 100); do
		result=$(call GetResult s "$id") || true
		[ "$result" = 's "CANCELLING"' ] || break
		sleep 0.1
	done
	expect "the first one is over" "$result" 's "CANCELLED"'
	id=$(call StartAuthentication sas "$USER_NAME" 0 | cut -d'"' -f2)
	expect "then the caller is looked at again: no model" "$(call GetResult s "$id")" 's "NO_ENROLLED_FACE"'
	# It can not keep the camera for as long as it wants: no timeout it asks for is longer than the one of the
	# config or 60 seconds (the face does not match here, so the scan ends with the timeout)
	cp "$T/impostor.dat" "$MODEL"
	chmod 600 "$MODEL"
	id=$(call StartAuthentication sas "$USER_NAME" 1 timeout=-1 | cut -d'"' -f2)
	started=$SECONDS
	result=""
	while [ $((SECONDS - started)) -lt 75 ]; do
		result=$(call GetResult s "$id") || true
		[ "$result" = 's "RUNNING"' ] || [ "$result" = 's "LOADING"' ] || break
		sleep 0.1
	done
	expect "no timeout of a caller without privileges ends all the same" "$result" 's "TIMEOUT"'
	expect "after a minute" "$([ $((SECONDS - started)) -ge 55 ] && [ $((SECONDS - started)) -le 70 ] && echo yes || echo "$((SECONDS - started)) s")" yes
else
	echo "SKIPPING: no user namespace with another user"
fi

echo "--- a rubber stamp rule with a typo"
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nodd 5s faildeadly"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
E "a stamp that is not installed denies" NO_MATCH
# All rules are read first: the nod (20 seconds) is not asked for
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true $'rubberstamps.stamp_rules=nod 20s failsafe\nnodd 5s faildeadly'
started=$SECONDS
E "a later rule that is not valid denies" NO_MATCH
expect "before the first stamp runs" "$([ $((SECONDS - started)) -le 10 ] && echo yes || echo "$((SECONDS - started)) s")" yes
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 20s faildeadly min_distance"
E "an argument without = denies" NO_MATCH
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 20s faildeadly min_directons=4"
E "an option the stamp does not have denies" NO_MATCH
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 20s faildeadly min_distance=5x"
E "a value that is no number denies" NO_MATCH
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 1.2.3s faildeadly"
E "a timeout that is no number denies" NO_MATCH
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 1s FailDeadly"
E "faildeadly in capitals passes after the timeout" SUCCESS

# Only what the config file describes runs: no rules, no stamp
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true
E "rubber stamps without rules: none runs" SUCCESS

# A unit that is not known is not read as seconds, minutes are minutes
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 1x faildeadly"
E "a timeout with an unknown unit denies" NO_MATCH
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 0.05m faildeadly"
started=$SECONDS
E "a timeout in minutes" SUCCESS
expect "lasts that long" "$([ $((SECONDS - started)) -ge 3 ] && echo yes || echo "$((SECONDS - started)) s")" yes

echo "--- several people in the picture"
# Each of them can log in, the checks that compare the frames look at one person only
ffmpeg -loglevel error -y -loop 1 -i "$IMG_DIR/2008_002079.jpg" -t 3 -r 15 -pix_fmt yuv420p -vf "scale=trunc(iw/2)*2:trunc(ih/2)*2" "$T/crowd.mp4"
for face in 0 2; do
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkmodel.py" "$T/hog.json" 2008_002079.jpg "$face" "$MODEL"
	chmod 600 "$MODEL"
	start_daemon "${NOLIVE[@]}" "video.device_path=$T/crowd.mp4" video.max_height=2000 \
		face_authentication.similarity_detection=true face_authentication.confirmations=2 face_authentication.timeout=10
	E "face $face of several, with the similarity check" SUCCESS
done
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"

echo "--- two pictures that take turns in two places"
# The same still face, five frames on the left and five on the right: the jump is no movement
ffmpeg -loglevel error -y -f lavfi -i "color=c=gray:s=720x480:r=15:d=3" -loop 1 -i "$IMG_DIR/2008_001009.jpg" \
	-filter_complex "[1:v]scale=360:480[face];[0:v][face]overlay=x='if(lt(mod(n,10),5),0,360)':y=0:shortest=0" -t 3 -pix_fmt yuv420p "$T/jump.mp4"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
start_daemon "${NOLIVE[@]}" "video.device_path=$T/jump.mp4" face_authentication.micromotion_detection=true \
	face_authentication.confirmations=2
E "pictures that take turns are rejected" TIMEOUT

echo "--- the nod stamp with a camera that is turned either way"
# One face that nods, filmed sideways: only a frame that is turned shows it upright
"$HOWDY_PYTHON" -I "$TEST_DIR/crop_face.py" "$T/hog.json" "$IMG_DIR/2008_001009.jpg" "$T/single.jpg"
ffmpeg -loglevel error -y -loop 1 -i "$T/single.jpg" -t 3 -r 15 -pix_fmt yuv420p \
	-vf "pad=360:440:0:40:gray,crop=360:400:0:'20+20*sin(2*PI*n/10)',transpose=1" "$T/nod.mp4"
for rotate in 3 2; do
	start_daemon "${NOLIVE[@]}" "video.device_path=$T/nod.mp4" "video.rotate=$rotate" rubberstamps.enabled=true \
		"rubberstamps.stamp_rules=nod 15s failsafe"
	E "a nod is seen with rotate = $rotate" SUCCESS
done
# An IR emitter that lights only every second frame: the dark ones do not say that the frames are turned wrongly
DARK="drawbox=c=black:t=fill:enable='eq(mod(n,2),1)'"
ffmpeg -loglevel error -y -loop 1 -i "$T/single.jpg" -t 3 -r 15 -pix_fmt yuv420p \
	-vf "pad=360:440:0:40:gray,crop=360:400:0:'20+20*sin(2*PI*n/10)',$DARK" "$T/nod-upright-ir.mp4"
ffmpeg -loglevel error -y -i "$T/nod.mp4" -vf "$DARK" -pix_fmt yuv420p "$T/nod-sideways-ir.mp4"
for setup in "1 nod-upright-ir" "2 nod-sideways-ir"; do
	read -r rotate video <<< "$setup"
	start_daemon "${NOLIVE[@]}" "video.device_path=$T/$video.mp4" "video.rotate=$rotate" rubberstamps.enabled=true \
		"rubberstamps.stamp_rules=nod 15s failsafe"
	E "a nod is seen with rotate = $rotate and a blinking IR emitter" SUCCESS
done

echo "--- turned frames with a detector that finds turned faces"
# The CNN detector finds the face in every way the frames are turned, each in another place: the checks that
# compare the frames keep them apart. It takes long without a GPU.
ffmpeg -loglevel error -y -loop 1 -i "$T/single.jpg" -t 3 -r 15 -pix_fmt yuv420p \
	-vf "pad=480:400:20:20:gray,crop=480:360:0:'20+20*sin(2*PI*n/10)'" "$T/moving.mp4"
start_daemon "${NOLIVE[@]}" "video.device_path=$T/moving.mp4" video.rotate=1 face_authentication.use_cnn=true \
	face_authentication.micromotion_detection=true face_authentication.confirmations=2 face_authentication.timeout=120
E "CNN, rotate = 1, a moving face" SUCCESS

echo "--- the popup stays while a rubber stamp waits"
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 4s failsafe"
dbus-monitor --address "$ADDR" "type='signal',interface='org.boltgolt.howdy.AuthPopup'" > "$T/monitor.log" 2>&1 &
MPID=$!
sleep 0.5
E "a nod that does not come, with popup" NO_MATCH show-auth-popup
sleep 0.5
kill "$MPID"
# The longest time without a signal while the stamp ran, the popup hides itself after one second
gap=$(awk '/member=(Show|UpdateMessage|UpdateSubtext|Close)/ {
	match($0, /time=[0-9.]+/)
	now = substr($0, RSTART + 5, RLENGTH - 5)
	if (stamp) { if (last != "" && now - last > longest) longest = now - last; last = now }
} /string "[^"]*[Nn]od/ { stamp = 1 }
END { if (!stamp) print "no stamp"; else print (longest < 0.9 ? "short" : longest) }' "$T/monitor.log")
expect "no long pause between the signals" "$gap" short

echo "--- empty durations in the config"
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
start_daemon "${NOLIVE[@]}" face_authentication.timeout= face_authentication.start_cooldown=
E "the default ones are taken" SUCCESS

echo "--- a client that goes while a rubber stamp waits"
start_daemon "${NOLIVE[@]}" rubberstamps.enabled=true "rubberstamps.stamp_rules=nod 10s failsafe"
NOPOLL=5 E "the stamp is given up" KEEPALIVE_TIMEOUT
# The camera is free again, the next one does not get a busy answer
E "the next authentication runs" NO_MATCH

echo "--- a camera that delivers nothing"
# ffmpeg is a stand-in that never ends, the daemon gives it up
mkdir -p "$T/hang"
printf '#!/bin/sh\nexec sleep 60\n' > "$T/hang/ffmpeg"
chmod +x "$T/hang/ffmpeg"
"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$CONFIG_TEMPLATE" "$T/etc/config.ini" "${BASE[@]}" "${NOLIVE[@]}"
kill "$DPID"
wait "$DPID" 2> /dev/null || true
start_background env PATH="$T/hang:$PATH" "$T/daemon"
DPID=$BACKGROUND_PID
wait_for_name org.boltgolt.howdy.authentication
cp "$T/genuine.dat" "$MODEL"
chmod 600 "$MODEL"
started=$SECONDS
NOPOLL= E "a camera that delivers nothing: given up" NO_DEVICE
expect "after some seconds" "$([ $((SECONDS - started)) -le 25 ] && echo yes || echo "$((SECONDS - started)) s")" yes

echo "--- shutdown"
kill "$DPID"
rc=0
wait "$DPID" || rc=$?
expect "exit code after SIGTERM" "$rc" 0
DPID=""

echo
[ "$failed" = 0 ] && echo "All tests passed" || echo "Some tests FAILED, logs in $T"
exit $failed
