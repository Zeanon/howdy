#!/bin/bash
# Test of the C++ management daemon and the C++ cli over a private D-Bus. A
# stand-in for polkit answers the authorization requests, the camera is a
# video made from a still image. No root and no system bus access is needed.
#
#   DAEMON_ONLY=1  only the management daemon over the bus and polkit (no cli, no camera
#                  stand-in, no models, no images, no ffmpeg): what the CI runs
#   SLOW_TESTS=1   additionally runs `howdy add` with the real timings
#                  (about a minute) and waits for the idle timeout of the
#                  management daemon
#
# See common.sh for the environment variables.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
source "$(dirname "${BASH_SOURCE[0]}")/bus.sh"

DAEMON_ONLY="${DAEMON_ONLY:-0}"
for tool in ffmpeg unshare; do
	[ "$DAEMON_ONLY" = 1 ] && continue
	command -v "$tool" > /dev/null || { echo "Missing $tool"; exit 1; }
done
HAS_XVFB=0
command -v xvfb-run > /dev/null && HAS_XVFB=1

link_management "$T/management"
if [ "$DAEMON_ONLY" != 1 ]; then
	link_cli "$T/howdy"
	link "$T/enroll_test" "${BASE_SOURCES[@]}" "${CORE_SOURCES[@]}" "$SRC_DIR/cli/enroll_dialog.cc" "$TEST_DIR/enroll_test.cc"
fi

# The second pass (see the end) runs as root in a user namespace, for the user that started the test
ROOT_PASS="${HOWDY_ROOT_PASS:-0}"
USER_NAME="${HOWDY_TEST_USER:-$(id -un)}"
MODEL="$T/models/$USER_NAME.dat"
HOWDY="$T/howdy"
export TZ=UTC

# --- Test data

rm -f "$T/models"/*.dat
[ "$DAEMON_ONLY" = 1 ] || make_test_videos

# The cameras are still pictures: for howdy add no frame counts as a duplicate
write_config() {
	"$HOWDY_PYTHON" -I "$TEST_DIR/mkconf.py" "$CONFIG_TEMPLATE" "$T/etc/config.ini" \
		"video.device_path=$1" video.recording_plugin=ffmpeg video.device_format=mov \
		face_authentication.identical_threshold=1000
}
write_config "$T/still.mp4"

# --- Stand-in for polkit and the management daemon

# The management daemon is started by the bus on the first call, and again after
# it stopped because it was idle, like on the system bus
register_service org.boltgolt.howdy.management "$T/management"
start_bus

echo allow > "$T/polkit.mode"
: > "$T/polkit.log"
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_polkit.py" "$T/polkit.mode" "$T/polkit.log"
wait_for_name org.freedesktop.PolicyKit1

mcall() {
	busctl --address="$ADDR" call org.boltgolt.howdy.management /org/boltgolt/howdy/Management org.boltgolt.howdy.Management "$@" 2>&1 || true
}

MODEL_JSON='{"time":1700000000,"label":"first","data":[[0.1,0.2,0.3]]}'
SECOND_JSON='{"time":1700000100,"label":"second","data":[[0.4,0.5,0.6]]}'

# Run the cli, the output and the exit code are in $output and $code
run() {
	code=0
	output=$("$@" 2>&1) || code=$?
}

# The second pass: what only root may do (Compare of the daemon, howdy test), as root like in the
# installation. The daemon and the bus run in the user namespace as well, so that the daemon sees the uid 0.
if [ "$ROOT_PASS" = 1 ]; then
	source "$TEST_DIR/compare_as_root.sh"
	echo
	[ "$failed" = 0 ] && echo "All tests passed (as root)" || echo "Some tests FAILED (as root), logs in $T"
	exit "$failed"
fi

echo "--- management daemon"
# The daemon creates the directory when the first model is saved
rm -rf "$T/models"
expect "list without models" "$(mcall List s "$USER_NAME")" 's "[]"'
expect "add" "$(mcall Add ss "$USER_NAME" "$MODEL_JSON")" "b true"
# Only root can look into the directory, so nobody else can tell who has a model
expect "the models directory is only for root" "$(stat -c %a "$T/models")" 700
expect "model file mode" "$(stat -c %a "$MODEL")" 600
expect "add as the caller, without a user" "$(mcall Add s "$SECOND_JSON")" "b true"
out="$(mcall List "")"
expect_contains "list has the first model" "$out" 'id\":0'
expect_contains "list has the second model" "$out" 'id\":1'
expect_contains "list has the labels" "$out" 'label\":\"second'
expect "list without a user" "$(mcall List)" 's "[{'
if grep -q '"data"' <<< "$out"; then echo "FAIL  list leaks the encodings"; failed=1; else echo "PASS  list does not leak the encodings"; fi
# The daemon compares a face with the models, so that howdy test needs no access to them. Only root may
# ask: a program of the user could work out the model from the answers. This pass runs as a normal user,
# which is refused (and nothing else is asked, not polkit either). The comparisons themselves are tested
# as root in compare_as_root.sh, in the second pass of this script (see the end).
asked() { grep -c "org.boltgolt.howdy.Management" "$T/polkit.log" || true; }
before="$(asked)"
expect_contains "compare is refused for a caller that is not root" "$(mcall Compare sad euclidean 3 0.1 0.2 0.3)" "Only root may compare faces"
expect_contains "also with the user name" "$(mcall Compare ssad "$USER_NAME" euclidean 3 0.1 0.2 0.3)" "Only root may compare faces"
expect_contains "and for another user, it is the first thing that is checked" "$(mcall Compare ssad root euclidean 3 0.1 0.2 0.3)" "Only root may compare faces"
echo allow > "$T/polkit.mode"
expect "polkit is not asked for it" "$(($(asked) - before))" 0
out="$("$HOWDY_PYTHON" -I "$TEST_DIR/compare_calls.py" 3 euclidean 0.1 0.2 0.3)"
expect "a program of the user is refused every time" "$(grep -c "Only root may compare\|NotAuthorized" <<< "$out")" 3
expect_contains "the models of the user can still be listed" "$(mcall List s "$USER_NAME")" 'label\":\"first'
expect_contains "KeepAlive does not exist any more" "$(mcall KeepAlive)" "Call failed"

expect "rename" "$(mcall Rename xsxs 1 second 1700000100 "Living room")" "b true"
expect_contains "the model has the new label" "$(mcall List s "$USER_NAME")" 'label\":\"Living room'
expect_contains "the other models keep theirs" "$(mcall List s "$USER_NAME")" 'label\":\"first'
expect "rename with a user" "$(mcall Rename sxsxs "$USER_NAME" 1 "Living room" 1700000100 "Office")" "b true"
expect "rename unknown id" "$(mcall Rename xsxs 9 x 1 y)" "Call failed: No model with ID 9 exists for $USER_NAME"
expect "rename with a label that is too long" "$(mcall Rename xsxs 1 Office 1700000100 "$(printf 'x%.0s' $(seq 300))")" "Call failed: Model label is too long"
expect "rename with an empty label" "$(mcall Rename xsxs 1 Office 1700000100 "")" "Call failed: Model label is empty"
expect "add with an empty label" "$(mcall Add s '{"time":1,"label":"","data":[]}')" "Call failed: Model label is empty"
expect "rename needs both arguments" "$(mcall Rename s 1)" "Call failed: Invalid arguments for Rename"
expect "rename with an old list" "$(mcall Rename xsxs 1 wrong 1700000100 x)" "Call failed: Model 1 has changed since the list was loaded, please reload the list"
expect "rename with another time" "$(mcall Rename xsxs 1 Office 5 x)" "Call failed: Model 1 has changed since the list was loaded, please reload the list"
expect "remove with an old list" "$(mcall Remove xsx 0 wrong 1700000000)" "Call failed: Model 0 has changed since the list was loaded, please reload the list"
expect "remove with another time" "$(mcall Remove xsx 0 first 5)" "Call failed: Model 0 has changed since the list was loaded, please reload the list"
expect "rename with a control character" "$(mcall Rename xsxs 1 Office 1700000100 $'a\x1b[31mb')" "Call failed: Model label has invalid characters"
expect "rename with a C1 control character" "$(mcall Rename xsxs 1 Office 1700000100 $'a\xc2\x9bb')" "Call failed: Model label has invalid characters"
expect "add with a control character" "$(mcall Add s '{"time":1,"label":"a\u001bb","data":[]}')" "Call failed: Model label has invalid characters"
expect_contains "the old list changed nothing" "$(mcall List s "$USER_NAME")" 'label\":\"first'
expect "remove" "$(mcall Remove sxsx "$USER_NAME" 0 first 1700000000)" "b true"
expect_contains "the model behind it moves up" "$(mcall List s "$USER_NAME")" 'id\":0'
expect "remove unknown id" "$(mcall Remove sxsx "$USER_NAME" 9 x 1)" "Call failed: No model with ID 9 exists for $USER_NAME"
expect "remove the last model" "$(mcall Remove xsx 0 Office 1700000100)" "b true"
expect "file is removed with the last model" "$([ -e "$MODEL" ] && echo exists || echo gone)" gone
expect "remove without models" "$(mcall Remove sxsx "$USER_NAME" 0 x 1)" "Call failed: No face model known for user $USER_NAME"
expect "clear without models" "$(mcall Clear s "$USER_NAME")" "Call failed: $USER_NAME has no models or they have already been cleared"
mcall Add s "$MODEL_JSON" > /dev/null
expect "clear" "$(mcall Clear)" "b true"
expect "clear removed the file" "$([ -e "$MODEL" ] && echo exists || echo gone)" gone

echo "--- management daemon, untrusted model file"
# The models decide who is let in, a file that others can write is not used
mcall Add s "$MODEL_JSON" > /dev/null
chmod 666 "$MODEL"
expect_contains "list refuses a model file that others can write" "$(mcall List)" "Not using"
expect_contains "add refuses it" "$(mcall Add s "$SECOND_JSON")" "Not using"
expect_contains "remove refuses it" "$(mcall Remove xsx 0 first 1700000000)" "Not using"
chmod 600 "$MODEL"
expect "list works again with the right mode" "$(mcall List)" 's "[{'
mcall Clear > /dev/null

echo "--- management daemon, invalid input"
expect "ids continue after the last one" "$(mcall Add s "$MODEL_JSON")" "b true"
expect "invalid json" "$(mcall Add s 'not json')" "Call failed: Model is not valid JSON"
expect "model is not an object" "$(mcall Add s '[]')" "Call failed: Model must be a dictionary"
expect "model without time" "$(mcall Add s '{"label":"x","data":[]}')" "Call failed: Model has no valid time"
expect "model without label" "$(mcall Add s '{"time":1,"data":[]}')" "Call failed: Model has no valid label"
expect "model with text as encoding" "$(mcall Add s '{"time":1,"label":"x","data":[["a"]]}')" "Call failed: Model has no valid data"
expect "label too long" "$(mcall Add s "{\"time\":1,\"label\":\"$(printf 'x%.0s' $(seq 300))\",\"data\":[]}")" "Call failed: Model label is too long"
expect "too many encodings" "$(mcall Add s "{\"time\":1,\"label\":\"x\",\"data\":[$(printf '[1],%.0s' $(seq 64))[1]]}")" "Call failed: Model has too many encodings"
expect "encoding too long" "$(mcall Add s "{\"time\":1,\"label\":\"x\",\"data\":[[$(printf '1,%.0s' $(seq 512))1]]}")" "Call failed: Model has no valid data"
expect "wrong arguments" "$(mcall Add i 5)" "Call failed: Invalid arguments for Add"
# Only what a model has is stored, other fields would have no limit
mcall Clear > /dev/null
mcall Add s '{"time":1,"label":"x","data":[[1]],"extra":"unlimited"}' > /dev/null
expect "other fields of a model are not stored" "$([ -s "$MODEL" ] && ! grep -q unlimited "$MODEL" && echo yes || echo no)" yes
expect_contains "unknown method" "$(mcall Frobnicate)" "Call failed"
mcall Clear > /dev/null
for _ in $(seq 64); do mcall Add s "$MODEL_JSON" > /dev/null; done
expect "too many models" "$(mcall Add s "$MODEL_JSON")" "Call failed: Too many face models, please remove one first"
expect "the limit is not reached by removing" "$(mcall Remove xsx 0 first 1700000000)" "b true"
expect "a model can be added again" "$(mcall Add s "$MODEL_JSON")" "b true"
mcall Clear > /dev/null
expect "other user" "$(mcall List s nobody)" "Call failed: Not authorized to modify models for user nobody"
expect "unknown user" "$(mcall List s nosuchuser_x)" "Call failed: Unknown user: nosuchuser_x"
expect "path as user" "$(mcall List s ../x)" "Call failed: Unknown user: ../x"
mcall Clear > /dev/null

echo "--- polkit"
echo deny > "$T/polkit.mode"
expect "denied" "$(mcall List s "$USER_NAME")" "Call failed: Polkit authorization denied"
echo challenge > "$T/polkit.mode"
expect "needs authentication" "$(mcall List s "$USER_NAME")" "Call failed: Polkit authorization denied (authentication required)"
echo allow > "$T/polkit.mode"
expect "allowed again" "$(mcall List s "$USER_NAME")" 's "[]"'
# The client is checked as system-bus-name, for the management action, with user interaction
expect_contains "polkit was asked for the right action" "$(cat "$T/polkit.log")" "system-bus-name :"
if grep -qE "^system-bus-name :[0-9.]+ org\.boltgolt\.howdy\.Management 1$" "$T/polkit.log"; then
	echo "PASS  polkit call has the action and allows user interaction"
else
	echo "FAIL  polkit call: $(tail -1 "$T/polkit.log")"
	failed=1
fi

echo "--- polkit, the error that clients can tell apart"
# A refused authorization has an error name of its own, other failures have the one of the method
if command -v gdbus > /dev/null; then
	gcall() {
		gdbus call --address "$ADDR" --dest org.boltgolt.howdy.management --object-path /org/boltgolt/howdy/Management \
			--method "org.boltgolt.howdy.Management.$1" "${@:2}" 2>&1 || true
	}
	echo deny > "$T/polkit.mode"
	expect_contains "a refusal by polkit" "$(gcall List "'$USER_NAME'")" "org.boltgolt.howdy.Management.NotAuthorized: Polkit authorization denied"
	echo allow > "$T/polkit.mode"
	expect_contains "somebody else's models" "$(gcall List "'nobody'")" "org.boltgolt.howdy.Management.NotAuthorized: Not authorized to modify models for user nobody"
	expect_contains "other failures keep the name of the method" "$(gcall Remove "'$USER_NAME'" "int64 9" "'x'" "int64 1")" "org.boltgolt.howdy.Management.Remove.Error: No face model known"
else
	echo "gdbus not found, skipping the check of the error names"
fi

# The second pass, as root in a user namespace (see compare_as_root.sh). Without user namespaces (the
# kernel or the system does not allow them to everybody) it is skipped, and what only root may do is
# not tested here: Compare is refused for a normal user above, but its answers are not checked.
second_pass() {
	echo "--- second pass, as root in a user namespace"
	if unshare -r true 2> /dev/null; then
		HOWDY_ROOT_PASS=1 HOWDY_TEST_USER="$USER_NAME" WORK_DIR="$WORK_DIR" DAEMON_ONLY="$DAEMON_ONLY" unshare -r bash "${BASH_SOURCE[0]}" || failed=1
	elif [ "${REQUIRE_ROOT_PASS:-0}" = 1 ]; then
		echo "FAIL  user namespaces are not available, but the second pass is required (REQUIRE_ROOT_PASS=1)"
		failed=1
	else
		echo "SKIP  user namespaces are not available, the tests of what only root may do did not run"
		second_pass_skipped=1
	fi
}

if [ "$DAEMON_ONLY" = 1 ]; then
	second_pass
	echo
	[ "$failed" = 0 ] && echo "All tests passed${second_pass_skipped:+, but the second pass (as root) was skipped}" || echo "Some tests FAILED, logs in $T"
	exit "$failed"
fi

echo "--- cli"
run "$HOWDY" version
expect "version" "$output" "Howdy test"
run "$HOWDY" -h
expect "help" "$output" "usage: howdy [-U USER] [--plain] [-h] [-y] command [arguments...]"
run "$HOWDY"
expect "no arguments" "$output" "current active user: $USER_NAME"
run "$HOWDY" frobnicate
expect "invalid command" "$code" 2
expect_contains "invalid command message" "$output" "invalid choice: 'frobnicate'"
run "$HOWDY" -U root list
expect_contains "no commands as root" "$output" "Can't run howdy commands as root"

run "$HOWDY" list
expect "list without models, exit code" "$code" 1
expect_contains "list without models" "$output" "No face model known for the user $USER_NAME, please run:"
run "$HOWDY" list --plain
expect "list without models, plain" "$output" ""

mcall Add s "$MODEL_JSON" > /dev/null
mcall Add s "$SECOND_JSON" > /dev/null
run "$HOWDY" list --plain
expect "list, plain" "$output" "0,2023-11-14 22:13:20,first
1,2023-11-14 22:15:00,second"
run "$HOWDY" list
expect_contains "list header" "$output" "Known face models for $USER_NAME:"
expect_contains "list row" "$output" "0   2023-11-14 22:13:20  first"
# Started with sudo or doas the commands act for the user that did
for variable in SUDO_USER DOAS_USER; do
	run env -u SUDO_USER -u DOAS_USER -u PKEXEC_UID LOGNAME=root USER=root "$variable=$USER_NAME" "$HOWDY" list
	expect_contains "list with sudo or doas ($variable)" "$output" "Known face models for $USER_NAME:"
done
run env -u SUDO_USER -u DOAS_USER -u PKEXEC_UID LOGNAME=root USER=root "$HOWDY" list
expect_contains "root itself is still refused" "$output" "Can't run howdy commands as root"

run "$HOWDY" rename
expect_contains "rename without id" "$output" "Please add the ID of the model you want to rename as an argument"
run "$HOWDY" rename 1
expect "rename without a name can not ask here" "$code" 1
expect_contains "rename without a name" "$output" "Please add the new name of the model as an argument"
# Asked on a terminal only
run bash -c "echo 'Office, 2' | script -qec \"'$HOWDY' rename 1\" /dev/null"
expect_contains "rename asks for the name" "$output" "Enter a new label for this model [second]:"
expect_contains "rename with the answer" "$output" "Renamed model 1"
run "$HOWDY" list --plain
expect_contains "list shows the answer" "$output" "1,2023-11-14 22:15:00,Office 2"
run bash -c "echo | script -qec \"'$HOWDY' rename 1\" /dev/null"
expect_contains "an empty answer keeps the name" "$output" "Renamed model 1"
run "$HOWDY" list --plain
expect_contains "the name is kept" "$output" "1,2023-11-14 22:15:00,Office 2"
run "$HOWDY" rename 7 Kitchen
expect "rename unknown id, exit code" "$code" 1
expect_contains "rename unknown id" "$output" "No model with ID 7 exists for $USER_NAME"
run "$HOWDY" rename 1 "Living room"
expect "rename" "$output" "Renamed model 1"
run "$HOWDY" list --plain
expect "list shows the new name" "$output" "0,2023-11-14 22:13:20,first
1,2023-11-14 22:15:00,Living room"
TOO_LONG="The name is longer than 24 characters, please choose a shorter one"
BAD_CHARACTERS="The name has characters that can not be used, please choose another one"
# An arrow key leaves such characters: a new name is asked for
run bash -c "printf 'Off\\033[Dice\\nDesk\\n' | script -qec \"'$HOWDY' rename 1\" /dev/null"
expect_contains "a name with the characters of an arrow key is not taken" "$output" "$BAD_CHARACTERS"
expect_contains "the next one is" "$("$HOWDY" list --plain)" ",Desk"
run "$HOWDY" rename 1 "A name with more than 24 characters"
expect "rename with a name that is too long, exit code" "$code" 1
expect_contains "and says so" "$output" "$TOO_LONG"
expect_missing "to the model nothing happens" "$("$HOWDY" list --plain)" "A name with"
# With somebody to ask: a new name until one is short enough
run bash -c "printf 'Another name that is too long\nOffice\n' | script -qec \"'$HOWDY' rename 1 'A name with more than 24 characters'\" /dev/null"
expect "asked until the name fits" "$(grep -c "$TOO_LONG" <<< "$output")" 2
expect_contains "and renamed to that one" "$("$HOWDY" list --plain)" ",Office"
run "$HOWDY" rename 1 second
expect "rename back" "$output" "Renamed model 1"
run "$HOWDY" rename 1 ","
expect "rename to nothing but a comma, exit code" "$code" 1
expect_contains "rename to nothing but a comma" "$output" "The new name of the model is empty"

run "$HOWDY" remove
expect_contains "remove without id" "$output" "Please add the ID of the model you want to remove as an argument"
run "$HOWDY" remove 7 -y
expect "remove unknown id, exit code" "$code" 1
expect_contains "remove unknown id" "$output" "No model with ID 7 exists for $USER_NAME"
run bash -c "echo n | '$HOWDY' remove 0"
expect_contains "remove declined" "$output" 'This will remove the model called "first"'
expect_contains "remove declined, aborted" "$output" 'Interpreting as a "NO", aborting'
run "$HOWDY" remove 0 -y
expect "remove" "$output" "Removed model 0"
run bash -c "echo y | '$HOWDY' remove 0"
expect_contains "remove last model, confirmed" "$output" "Removed last model, howdy disabled for user"

mcall Add s "$MODEL_JSON" > /dev/null
run bash -c "echo n | '$HOWDY' clear"
expect_contains "clear declined" "$output" 'Interpreting as a "NO", aborting'
expect "clear declined, model is kept" "$([ -e "$MODEL" ] && echo exists || echo gone)" exists
run "$HOWDY" clear -y
expect_contains "clear" "$output" "Models cleared"
run "$HOWDY" clear -y
expect "clear without models, exit code" "$code" 1
expect_contains "clear without models" "$output" "has no models or they have already been cleared"

run "$HOWDY" -U nobody list
expect "other user" "$output" "Authorization failed: Not authorized to modify models for user nobody"
echo deny > "$T/polkit.mode"
run "$HOWDY" list
expect "polkit denies" "$output" "Authorization failed: Polkit authorization denied"
echo allow > "$T/polkit.mode"

echo "--- cli, keyring"
run "$HOWDY" keyring
expect_contains "keyring needs an action" "$output" "howdy keyring set, remove or status"
run "$HOWDY" keyring status
expect_contains "no keyring password stored" "$output" "No keyring password is stored for"
run "$HOWDY" keyring set <<< "correct horse"
expect_contains "without the service of systemd nothing is stored" "$output" "The credential service of systemd can not be reached"
run "$HOWDY" keyring remove
expect_contains "nothing to remove" "$output" "No keyring password is stored for"
expect_missing "without a question" "$output" "Do you want to continue"
expect_missing "and nothing is called deleted" "$output" "is deleted"
run "$HOWDY" keyring set <<< ""
expect_contains "an empty password is not stored" "$output" "No password given"
start_background "$HOWDY_PYTHON" -I "$TEST_DIR/fake_credentials.py" "$T/credentials.sock" "$T/credentials.log"
for _ in $(seq 50); do [ -S "$T/credentials.sock" ] && break; sleep 0.1; done
run "$HOWDY" keyring set <<< "$(printf 'x%.0s' $(seq 513))"
expect_contains "a password that is too long is not cut off" "$output" "The password is too long, the limit in bytes is 512"
expect "and nothing is stored" "$([ -e "$T/models/$USER_NAME.keyring" ] && echo yes || echo no)" no
run "$HOWDY" keyring set <<< $'ab\n'"not a part of it"
expect_contains "the first line is stored" "$output" "The password is stored"
expect "and only that one" "$(base64 -d "$T/models/$USER_NAME.keyring")" "[\"howdy-keyring-$USER_NAME\", \"ab\"]"
run "$HOWDY" keyring set <<< "another one"
expect_contains "a stored password: set asks first" "$output" "This will replace the stored keyring password of"
expect_contains "and no is the default" "$output" "Interpreting as a \"NO\", aborting"
run "$HOWDY" keyring set <<< $'\nanother one'
expect_contains "an empty answer is no" "$output" "Interpreting as a \"NO\", aborting"
expect "the old one is kept" "$(base64 -d "$T/models/$USER_NAME.keyring")" "[\"howdy-keyring-$USER_NAME\", \"ab\"]"
run "$HOWDY" keyring set <<< $'y\nanother one'
expect "with yes it is replaced, the line behind it is the password" "$(base64 -d "$T/models/$USER_NAME.keyring")" "[\"howdy-keyring-$USER_NAME\", \"another one\"]"
run "$HOWDY" -y keyring set <<< "$(printf 'x%.0s' $(seq 512))"
expect_contains "the longest password is stored" "$output" "The password is stored"
expect_missing "with -y it does not ask" "$output" "This will replace"
run "$HOWDY" -y keyring set < <(printf 'correct horse')
expect "also without an end of the line" "$(base64 -d "$T/models/$USER_NAME.keyring")" "[\"howdy-keyring-$USER_NAME\", \"correct horse\"]"
run "$HOWDY" keyring remove <<< ""
expect_contains "remove asks, no is the default" "$output" "Interpreting as a \"NO\", aborting"
run "$HOWDY" keyring remove <<< "n"
expect_contains "remove: n is no" "$output" "Interpreting as a \"NO\", aborting"
expect "and it is still there" "$([ -e "$T/models/$USER_NAME.keyring" ] && echo yes || echo no)" yes
run "$HOWDY" -y keyring remove
expect_missing "remove with -y does not ask" "$output" "Do you want to continue"
expect_contains "and says that it is deleted" "$output" "The stored keyring password is deleted"
expect "which it is" "$([ -e "$T/models/$USER_NAME.keyring" ] && echo yes || echo no)" no
run "$HOWDY" keyring set < <(printf 'ab\0cd\n')
expect_contains "a null byte is refused" "$output" "The password must not contain a null byte"
# A pipe that does not wait, with only a part of the line in it
run "$HOWDY_PYTHON" -I -c 'import os, subprocess, sys
read, write = os.pipe()
os.set_blocking(read, False)
os.write(write, b"half")
sys.exit(subprocess.call(sys.argv[1:], stdin=read))' "$HOWDY" keyring set
expect_contains "a failed read is not the end of the password" "$output" "Could not read the password"
expect "and nothing of either is stored" "$([ -e "$T/models/$USER_NAME.keyring" ] && echo yes || echo no)" no

# At a terminal: tty.py types each answer once its prompt or question is there, and prints what the terminal showed
cat > "$T/tty.py" <<'PYTHON'
import os, pty, re, select, signal, sys

command, answers = sys.argv[1], sys.argv[2:]
pid, terminal = pty.fork()
if pid == 0:
	# What the terminal does with the input afterwards is said behind the command
	os.execvp("sh", ["sh", "-c", command + "; echo \"ECHO:$(stty -a | tr ' ' '\\n' | grep -x -e echo -e -echo)\""])
shown, seen = b"", 0
while True:
	if not select.select([terminal], [], [], 30)[0]:
		print("TIMEOUT")
		# Else the wait below would go on for ever
		os.kill(pid, signal.SIGKILL)
		break
	try:
		data = os.read(terminal, 4096)
	except OSError:
		break
	if not data:
		break
	shown += data
	# (not before: what is typed ahead is thrown away when the echo is turned off)
	if answers and re.compile(rb"assword: |\[y/N\]: ").search(shown, seen):
		seen = len(shown)
		os.write(terminal, answers.pop(0).encode() + b"\n")
os.waitpid(pid, 0)
sys.stdout.write(shown.decode(errors="replace").replace("\r", ""))
PYTHON
tty_run() { run "$HOWDY_PYTHON" -I "$T/tty.py" "$HOWDY keyring set" "$@"; }
tty_run "typed secret" "typed secret"
expect_contains "at a terminal: stored" "$output" "The password is stored"
expect_missing "the password is not shown" "$output" "typed secret"
expect_contains "the echo is back" "$output" "ECHO:echo"
expect "what was typed is stored" "$(base64 -d "$T/models/$USER_NAME.keyring")" "[\"howdy-keyring-$USER_NAME\", \"typed secret\"]"
tty_run "n"
expect_contains "a stored password at a terminal: asked first" "$output" "This will replace the stored keyring password of"
expect_missing "and no asks for no password" "$output" "Password: "
run "$HOWDY_PYTHON" -I "$T/tty.py" "$HOWDY keyring set > /dev/null" "n"
expect_contains "with the output in a file the question is still seen" "$output" "This will replace the stored keyring password of"
expect_missing "and answered" "$output" "TIMEOUT"
# Both lines at once, as the autotype of a password manager does it
tty_run "y" "$(printf 'at once\nat once')"
expect_contains "both passwords in one go: stored" "$output" "The password is stored"
expect_missing "and neither is shown" "$output" "at once"
tty_run "y" "one" "another"
expect_contains "two that differ are not stored" "$output" "The passwords are not the same"
tty_run "y" "$(printf 'x%.0s' $(seq 600))"
expect_contains "too long at a terminal" "$output" "The password is too long"
expect_contains "and the echo is back all the same" "$output" "ECHO:echo"
run "$HOWDY" -y keyring remove
kill "$BACKGROUND_PID"
rm -f "$T/credentials.sock"

echo "--- cli, config"
cp "$CONFIG_TEMPLATE" "$T/etc/config.ini"
chmod 640 "$T/etc/config.ini"
run "$HOWDY" disable 1
expect_contains "disable needs root" "$output" "Please run this command as root:"
run "$HOWDY" set certainty 80
expect_contains "set needs root" "$output" "sudo howdy set certainty 80"
# A user namespace is root for the cli, without being root
as_root() { unshare -r "$@"; }
run as_root "$HOWDY" disable 1
expect "disable" "$output" "Howdy has been disabled"
expect_contains "config is disabled" "$(grep '^disabled' "$T/etc/config.ini")" "disabled = true"
run as_root "$HOWDY" disable true
expect "disable twice" "$output" "The disable option has already been set to true"
run as_root "$HOWDY" disable 0
expect "enable" "$output" "Howdy has been enabled"
expect_contains "config is enabled" "$(grep '^disabled' "$T/etc/config.ini")" "disabled = false"
printf '[core]\n# disabled = false\ndisabled=false\n' > "$T/etc/config.ini"
run as_root "$HOWDY" disable 1
expect "disable, written without spaces" "$(tr '\n' '|' < "$T/etc/config.ini")" "[core]|# disabled = false|disabled = true|"
printf '[core]\n[video]\ndisabled = false\n' > "$T/etc/config.ini"
run as_root "$HOWDY" disable 1
expect "disable, only in another section: exit code" "$code" 1
printf '[Core]\n  Disabled:false ; for now\n' > "$T/etc/config.ini"
run as_root "$HOWDY" disable 1
expect "disable, written another way" "$(tr '\n' '|' < "$T/etc/config.ini")" "[Core]|disabled = true ; for now|"
printf '[Face_Authentication]\ncertainty=75\nwhitelist = a\n  certainty = x\n' > "$T/etc/config.ini"
run as_root "$HOWDY" set face_authentication.Certainty 90
expect "set, written another way" "$(tr '\n' '|' < "$T/etc/config.ini")" "[Face_Authentication]|certainty = 90|whitelist = a|  certainty = x|"
printf '[core]\n# disabled = false\ndisabled = false\n' > "$T/etc/config.ini"
run as_root "$HOWDY" disable 1
expect "disable changes the option, not the comment" "$(tr '\n' '|' < "$T/etc/config.ini")" "[core]|# disabled = false|disabled = true|"
cp "$CONFIG_TEMPLATE" "$T/etc/config.ini"
chmod 640 "$T/etc/config.ini"
run as_root "$HOWDY" disable maybe
expect "disable, invalid argument" "$output" "Please only use 0 (enable) or 1 (disable) as an argument"
expect "config permissions are kept" "$(stat -c %a "$T/etc/config.ini")" 640
run as_root "$HOWDY" set certainty 80
expect "set" "$output" "Config option updated"
expect_contains "config has the new value" "$(grep '^certainty' "$T/etc/config.ini")" "certainty = 80"
expect "set keeps the other lines" "$(diff <(sed 's/^certainty = .*//;s/^disabled = .*//' "$CONFIG_TEMPLATE") <(sed 's/^certainty = .*//;s/^disabled = .*//' "$T/etc/config.ini") && echo same)" same
run as_root "$HOWDY" set nosuchoption 1
expect "set, unknown option" "$output" 'Could not find a "nosuchoption" config option to set'
# The values of an option in each section, as "section value"
values() { awk -v option="$1" '/^\[/ { s = $0 } $1 == option { print s " " $3 }' "$T/etc/config.ini" | tr '\n' ' '; }
before=$(values max_tries)
run as_root "$HOWDY" set max_tries 7
expect_contains "set, an option of several sections is refused" "$output" "howdy set fingerprint.max_tries 7"
expect "set, nothing is changed by it" "$(values max_tries)" "$before"
run as_root "$HOWDY" set fingerprint.max_tries 7
expect "set with the section" "$output" "Config option updated"
expect "set with the section changes that one only" "$(values max_tries)" "${before/\[fingerprint\] 1/[fingerprint] 7}"
run as_root "$HOWDY" set nosection.max_tries 7
expect "set, unknown section" "$output" 'Could not find a "nosection.max_tries" config option to set'
run as_root "$HOWDY" set certainty
expect_contains "set without a value" "$output" "Please add a setting you would like to change and the value to set it to"

# A value on several lines is replaced as a whole, also behind an empty line and a comment
cp "$CONFIG_TEMPLATE" "$T/etc/config.ini"
chmod 640 "$T/etc/config.ini"
printf '[rubberstamps]\nstamp_rules =\n\tnod 5s failsafe\n\n# a comment\n\tnod 6s failsafe\n\n[debug]\nend_report = false\n' > "$T/etc/config.ini"
run as_root "$HOWDY" set stamp_rules "hotkey 10s faildeadly"
expect "set replaces all lines of a value" "$(tr '\n' '|' < "$T/etc/config.ini")" \
	"[rubberstamps]|stamp_rules = hotkey 10s faildeadly||# a comment||[debug]|end_report = false|"
printf '[rubberstamps]\nstamp_rules = nod 5s failsafe\nenabled = true\nstamp_rules =\n\tnod 6s failsafe\n' > "$T/etc/config.ini"
run as_root "$HOWDY" set stamp_rules "hotkey 10s faildeadly"
expect "set, a list on several lines is there once afterwards" "$(tr '\n' '|' < "$T/etc/config.ini")" \
	"[rubberstamps]|stamp_rules = hotkey 10s faildeadly|enabled = true|"
printf '[core]\nquiet = true\nquiet = true\n' > "$T/etc/config.ini"
run as_root "$HOWDY" set quiet false
expect "set, every line of another option gets the value" "$(tr '\n' '|' < "$T/etc/config.ini")" "[core]|quiet = false|quiet = false|"
cp "$CONFIG_TEMPLATE" "$T/etc/config.ini"
chmod 640 "$T/etc/config.ini"

# A line of a value that is not indented would be an option or a section of its own
for value in $'true\ndisabled = true' $'true\n\tindented' $'true\r[core]'; do
	run as_root "$HOWDY" set quiet "$value"
	expect "set, several lines for an option that is no list: ${value@Q}" "$code $(cmp "$CONFIG_TEMPLATE" "$T/etc/config.ini" && echo same)" "1 same"
done
for value in $'alice\ndisabled = true' $'\n\talice\n[core]' $'alice\rdisabled = true'; do
	run as_root "$HOWDY" set blacklist "$value"
	expect "set, a further line of a list that is not indented: ${value@Q}" "$code $(cmp "$CONFIG_TEMPLATE" "$T/etc/config.ini" && echo same)" "1 same"
done
printf '[rubberstamps]\nstamp_rules =\n' > "$T/etc/config.ini"
run as_root "$HOWDY" set stamp_rules $'\n\tnod 5s failsafe\n\n\thotkey 10s faildeadly'
expect "set, a list over indented lines" "$code $(tr '\n' '|' < "$T/etc/config.ini")" \
	"0 [rubberstamps]|stamp_rules = |	nod 5s failsafe||	hotkey 10s faildeadly|"
cp "$CONFIG_TEMPLATE" "$T/etc/config.ini"
chmod 640 "$T/etc/config.ini"

# Options that are empty by default have a line too, so that they can be set
for option in whitelist blacklist stamp_rules brightness init_message; do
	run as_root "$HOWDY" set "$option" somebody
	expect "set $option on the default config" "$output $(grep -c "^$option = somebody$" "$T/etc/config.ini")" "Config option updated 1"
done
cp "$CONFIG_TEMPLATE" "$T/etc/config.ini"
chmod 640 "$T/etc/config.ini"
run as_root "$HOWDY" set blacklist alice, bob
expect "set, a value that is not in quotes: exit code" "$code" 1
expect_contains "set says how to write it" "$output" 'howdy set blacklist "alice, bob"'
expect "set, nothing of it is written" "$(cmp "$CONFIG_TEMPLATE" "$T/etc/config.ini" && echo same)" same

# The editor and systemctl are stand-ins, the real service must not be restarted
mkdir -p "$T/bin"
printf '#!/bin/sh\necho "$@" >> "%s/systemctl.log"\n' "$T" > "$T/bin/systemctl"
printf '#!/bin/sh\necho "# edited" >> "$1"\n' > "$T/bin/fake-editor"
chmod +x "$T/bin/systemctl" "$T/bin/fake-editor"
: > "$T/systemctl.log"
run env EDITOR="$T/bin/fake-editor" PATH="$T/bin:$PATH" unshare -r "$HOWDY" config
expect "config opens the editor" "$output" "Opening config.ini in fake-editor"
expect "config was edited" "$(tail -1 "$T/etc/config.ini")" "# edited"
expect "config leaves the services alone, they read it themselves" "$(cat "$T/systemctl.log")" ""
# An editor that others can change is not run as root, EDITOR is the environment of the user
cp "$T/bin/fake-editor" "$T/bin/open-editor"
chmod 777 "$T/bin/open-editor"
before=$(cksum < "$T/etc/config.ini")
run env EDITOR="$T/bin/open-editor" PATH="$T/bin:$PATH" unshare -r "$HOWDY" config
expect_contains "config ignores an editor that others can change" "$output" "Ignoring EDITOR $T/bin/open-editor: it is not an executable of root"
expect "config did not run the editor that others can change" "$(cksum < "$T/etc/config.ini")" "$before"
# An editor that is a link is started under the name of the link
ln -s fake-editor "$T/bin/linked-editor"
run env EDITOR="$T/bin/linked-editor" PATH="$T/bin:$PATH" unshare -r "$HOWDY" config
expect "config shows the name of a linked editor" "$output" "Opening config.ini in linked-editor"
before=$(cksum < "$T/etc/config.ini")
mkdir -p "$T/open-dir"
cp "$T/bin/fake-editor" "$T/open-dir/fake-editor"
chmod 777 "$T/open-dir"
run env EDITOR="$T/open-dir/fake-editor" PATH="$T/bin:$PATH" unshare -r "$HOWDY" config
expect_contains "config ignores an editor in a directory that others can change" "$output" "Ignoring EDITOR $T/open-dir/fake-editor: it is not an executable of root"
expect "config did not run the editor of that directory" "$(cksum < "$T/etc/config.ini")" "$before"
run env EDITOR="$T/bin/not-there" PATH="$T/bin:$PATH" unshare -r "$HOWDY" config
expect_contains "config says an editor was not found" "$output" "Ignoring EDITOR $T/bin/not-there: could not find it."

# A named editor runs as the user: Kate directly, others through sudoedit, which is a
# stand-in as well
printf '#!/bin/sh\necho "$SUDO_EDITOR|$*"\n' > "$T/bin/sudoedit"
printf '#!/bin/sh\necho "kate got $*"\n' > "$T/bin/kate"
printf '#!/bin/sh\n' > "$T/bin/gedit"
chmod +x "$T/bin/sudoedit" "$T/bin/kate" "$T/bin/gedit"
run env PATH="$T/bin:$PATH" "$HOWDY" config kate
expect_contains "config kate opens the file itself" "$output" "kate got $T/etc/config.ini"
run env PATH="$T/bin:$PATH" "$HOWDY" config gedit
expect_contains "config with a graphical editor waits for the window" "$output" "gedit --wait|-- $T/etc/config.ini"
run env PATH="$T/bin:$PATH" "$HOWDY" config "fake-editor -x"
expect_contains "config with an editor and its options" "$output" "fake-editor -x|-- $T/etc/config.ini"
run env PATH="$T/bin:$PATH" unshare -r "$HOWDY" config kate
expect_contains "config kate as root is refused" "$output" "kate can not run as root"
run env PATH="$T/bin:$PATH" unshare -r "$HOWDY" config fake-editor
expect_contains "config as root with a named editor" "$output" "Opening config.ini in fake-editor"
run env PATH="$T/bin:$PATH" "$HOWDY" config no-such-editor
expect_contains "config with an editor that is not installed" "$output" "Could not find the editor no-such-editor"

echo "--- cli, snapshot"
write_config "$T/still.mp4"
run "$HOWDY" snapshot
expect "snapshot without root, exit code" "$code" 1
expect_contains "snapshot needs root" "$output" "sudo howdy snapshot"
expect_missing "and does not touch the camera" "$output" "Generated snapshot"
run as_root env LOGNAME=root USER=root "$HOWDY" snapshot
expect_contains "snapshot in a shell of root" "$output" "Generated snapshot saved as"
run as_root "$HOWDY" snapshot
expect_contains "snapshot" "$output" "Generated snapshot saved as"
SNAPSHOT="$(tail -1 <<< "$output")"
expect "snapshot file mode" "$(stat -c %a "$SNAPSHOT")" 600
expect "snapshot directory mode" "$(stat -c %a "$(dirname "$SNAPSHOT")")" 700
# 4 frames next to each other, 4 lines of text below
expect "snapshot size" "$("$HOWDY_PYTHON" -I -c "import cv2; print(cv2.imread('$SNAPSHOT').shape[:2])")" "(600, 1440)"
write_config /dev/does-not-exist
run as_root "$HOWDY" snapshot
expect "snapshot without camera, exit code" "$code" 13
expect_contains "snapshot without camera" "$output" "Howdy could not find a camera device"
write_config "$T/still.mp4"

# A name that can not be stored is refused before the camera and the display are needed
run "$HOWDY" add -y -- "A name with more than 24 characters"
expect "add with a name that is too long, exit code" "$code" 1
expect_contains "add with a name that is too long says so" "$output" "$TOO_LONG"
run "$HOWDY" add -y -- $'a\tb'
expect_contains "add with a control character fails before the recording" "$output" "$BAD_CHARACTERS"
# With somebody to ask the name is asked for again, then the camera is needed
write_config /dev/does-not-exist
run bash -c "printf 'Another name that is too long\\nOffice\\n' | script -qec \"'$HOWDY' add 'A name with more than 24 characters'\" /dev/null"
expect "add asks until the name fits" "$(grep -c "$TOO_LONG" <<< "$output")" 2
expect_contains "and goes on with that one" "$output" "Howdy could not find a camera device"
write_config "$T/still.mp4"

echo "--- which frames of an enrollment become samples"
link "$T/enroll_rules_test" "$TEST_DIR/enroll_rules_test.cc"
run "$T/enroll_rules_test"
echo "$output"
expect "the rules are checked" "$(grep -c '^PASS' <<< "$output")" 11

if [ "$HAS_XVFB" = 1 ]; then
	echo "--- enrollment dialog (xvfb)"
	write_config "$T/single.mp4"
	run xvfb-run -a "$T/enroll_test" "$T/genuine.dat"
	expect_contains "every step has its two samples" "$output" "samples: 13"
	expect_contains "the user is guided" "$output" "say: Turn your head slightly to the left"
	distance="$(grep -oE 'distance: [0-9.e-]+' <<< "$output" | cut -d' ' -f2)"
	expect "the first sample is the face" "$(awk "BEGIN { print (${distance:-9} < 0.4) ? \"close\" : \"far\" }")" close

	# The dialog belongs to the window of the program that asked for it
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" transient "$T/enroll_test"
	parent="$(grep -oE 'parent: 0x[0-9a-f]+' <<< "$output" | cut -d' ' -f2)"
	expect_contains "the dialog belongs to the window that asked for it" "$output" "WM_TRANSIENT_FOR(WINDOW): window id # $parent"
	# The user closes the dialog: a frontend can tell it from a failure
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" cancel "$HOWDY" add -y -- "cancelled"
	expect_contains "closing the dialog has an exit code of its own" "$output" "exit code: 3"
	# The setup assistant ends the command like this: it has to release the camera
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" terminate "$HOWDY" add -y -- "terminated"
	expect_contains "SIGTERM cancels the capture" "$output" "exit code: 3"
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" interrupt "$HOWDY" add -y -- "interrupted"
	expect_contains "so does Ctrl+C" "$output" "exit code: 3"
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" hangup "$HOWDY" add -y -- "hung up"
	expect_contains "and a closed terminal" "$output" "exit code: 3"
	# Nothing ever writes into the pipe: the opening of this camera does not return
	mkfifo "$T/hanging.mp4"
	write_config "$T/hanging.mp4"
	"$HOWDY" add -y -- "hanging" > /dev/null 2>&1 &
	hanging=$!
	# Until it takes SIGTERM itself, which it does right before it opens the camera
	for _ in $(seq 150); do
		caught="$(awk '/^SigCgt:/ { print $2 }' "/proc/$hanging/status" 2> /dev/null)"
		((0x${caught:-0} & 0x4000)) && break
		sleep 0.2
	done
	sleep 1
	expect "a camera that hangs holds howdy add up" "$(kill -0 "$hanging" 2> /dev/null && echo running || echo ended)" running
	started=$SECONDS
	kill -TERM "$hanging"
	( sleep 20; kill -KILL "$hanging" 2> /dev/null ) &
	watchdog=$!
	code=0
	wait "$hanging" || code=$?
	kill "$watchdog" 2> /dev/null || true
	expect "SIGTERM ends it all the same, by SIGALRM" "$code" 142
	expect "soon" "$([ $((SECONDS - started)) -le 10 ] && echo yes || echo "$((SECONDS - started)) s")" yes
	sleep 1
	expect "and ends the ffmpeg that waits for the camera with it" "$(pgrep -cf -- "-i $T/hanging.mp4")" 0
	# Not left behind if that fails. It takes SIGTERM without acting on it while it waits
	pkill -KILL -f -- "-i $T/hanging.mp4" || true
	write_config "$T/single.mp4"
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" cancel "$T/enroll_test"
	expect_contains "the enrollment reports the cancellation" "$output" "exit code: 1"
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" escape "$T/enroll_test"
	expect_contains "Escape cancels" "$output" "cancelled"
	expect_contains "and nothing breaks" "$output" "exit code: 1"
	expect_missing "no destroyed widget is used" "$output" "Gtk-CRITICAL"
	# The capture is done after some seconds and shown for a minute: closing it then keeps the samples
	started=$SECONDS
	run xvfb-run -a "$TEST_DIR/dialog_check.sh" late-cancel 20 "$T/enroll_test" --keep-open
	expect_contains "Cancel after the capture keeps the samples" "$output" "samples: "
	expect_contains "and ends well" "$output" "exit code: 0"
	expect "without the rest of the wait" "$([ $((SECONDS - started)) -le 45 ] && echo yes || echo "$((SECONDS - started)) s")" yes

	write_config "$T/blank.mp4"
	run xvfb-run -a "$T/enroll_test"
	expect_contains "no face" "$output" "error: No face detected, aborting"
	write_config /dev/does-not-exist
	run xvfb-run -a "$T/enroll_test"
	expect_contains "enrollment without camera" "$output" "error: Howdy could not find a camera device"
	write_config "$T/still.mp4"

	echo "--- cli, test window"
	# Only root compares faces: without root the command says so before it touches the display or the camera.
	# The window itself is tested as root in compare_as_root.sh.
	write_config /dev/does-not-exist
	run "$HOWDY" test
	expect_contains "test needs root" "$output" "Please run this command as root:"
	expect_contains "and says how" "$output" "sudo howdy test"
	expect_missing "and does not look for the camera" "$output" "camera device"
	write_config "$T/still.mp4"
else
	echo "xvfb-run not found, skipping the tests that need a display"
fi

if [ "${SLOW_TESTS:-0}" = 1 ]; then
	if [ "$HAS_XVFB" = 1 ]; then
		echo "--- cli, add (xvfb, real timings)"
		write_config "$T/single.mp4"
		run xvfb-run -a "$HOWDY" add -y "my face"
		expect_contains "add" "$output" "Added a new model to $USER_NAME"
		expect_contains "the model is listed" "$("$HOWDY" list --plain)" ",my face"
		expect "the model is stored by the daemon" "$(stat -c %a "$MODEL")" 600
		"$HOWDY" clear -y > /dev/null
	fi

	echo "--- management daemon, idle timeout"
	mcall List s "$USER_NAME" > /dev/null
	expect "daemon was started by the bus" "$(pgrep -f "^$T/management" > /dev/null && echo running || echo stopped)" running
	sleep 33
	expect "daemon stops after the idle timeout" "$(pgrep -f "^$T/management" > /dev/null && echo running || echo stopped)" stopped
	expect "daemon is started again by the next call" "$(mcall List s "$USER_NAME")" 's "[]"'
	# A call around the moment it gives up its name is answered, by it or by the next one
	sleep 29.9
	answers=""
	for _ in 1 2 3 4 5 6; do
		answers+="$(mcall List s "$USER_NAME");"
		sleep 0.05
	done
	expect "calls while the daemon stops are answered" "$answers" "$(printf 's "[]";%.0s' 1 2 3 4 5 6)"
fi

second_pass

echo
[ "$failed" = 0 ] && echo "All tests passed${second_pass_skipped:+, but the second pass (as root) was skipped}" || echo "Some tests FAILED, logs in $T"
exit $failed
