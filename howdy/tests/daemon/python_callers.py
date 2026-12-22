"""Test of the Python daemons that needs no bus: the checks who calls them (the
common caller checks, the authentication daemon: who may see, cancel and clear a
request and who may start one, the management daemon with the polkit check of
the cli package), the retention of the snapshots and which model files are used.

Usage: python_callers.py <src/python dir> <work dir>

The sources are staged like the installation does, with the placeholders of meson
filled in. The bus is a stand-in that answers GetConnectionUnixUser from a table,
so neither a bus nor polkit is needed.
"""

import asyncio
import base64
import builtins
import contextlib
import ctypes
import importlib
import io
import itertools
import json
import os
import select
import pty
import pwd
import re
import shutil
import subprocess
import signal
import sys
import threading
import tempfile
import time
import types
from unittest import mock

SOURCE_DIR, WORK_DIR = sys.argv[1:3]

PLACEHOLDERS = {
	"version": "test",
	"config_dir": f"{WORK_DIR}/etc",
	"user_models_dir": f"{WORK_DIR}/models",
	"credentials_socket": f"{WORK_DIR}/credentials.sock",
	"openvino_cache_dir": f"{WORK_DIR}/cache",
	"dlib_data_dir": f"{WORK_DIR}/dlib",
	"openvino_data_dir": f"{WORK_DIR}/openvino",
	"log_path": f"{WORK_DIR}/log",
	"data_dir": f"{WORK_DIR}/data",
	"gtk_data_dir": f"{WORK_DIR}/gtkdata",
	"authentication_bus": "org.boltgolt.howdy.authentication",
	"authentication_path": "/org/boltgolt/howdy/Authentication",
	"authentication_interface": "org.boltgolt.howdy.Authentication",
	"howdy_authentication_service_name": "howdy-authentication-test.service",
	"popup_path": "/org/boltgolt/howdy/AuthPopup",
	"popup_interface": "org.boltgolt.howdy.AuthPopup",
	"management_bus": "org.boltgolt.howdy.management",
	"management_path": "/org/boltgolt/howdy/Management",
	"management_interface": "org.boltgolt.howdy.Management",
}


def stage():
	"""Copy the package the way it is installed (flat, plus the sub packages)"""
	package = os.path.join(WORK_DIR, "pyhowdy", "howdy")
	shutil.rmtree(os.path.join(WORK_DIR, "pyhowdy"), ignore_errors=True)
	os.makedirs(package)
	flat = [
		os.path.join(SOURCE_DIR, d) for d in ("services", "face", "enroll", "common")
	]
	files = [
		(os.path.join(d, f), os.path.join(package, f))
		for d in flat
		for f in os.listdir(d)
		if f.endswith(".py")
	]
	for sub in ("cli", "recorders", "rubberstamps"):
		os.makedirs(os.path.join(package, sub))
		for f in os.listdir(os.path.join(SOURCE_DIR, sub)):
			if f.endswith(".py"):
				files.append(
					(os.path.join(SOURCE_DIR, sub, f), os.path.join(package, sub, f))
				)

	for source, target in files:
		with open(source) as handle:
			text = handle.read()
		text = re.sub(
			r"@([a-z_]+)@", lambda m: PLACEHOLDERS.get(m.group(1), m.group(0)), text
		)
		with open(target, "w") as handle:
			handle.write(text)
	open(os.path.join(package, "__init__.py"), "a").close()
	# The default config, built into the package as meson does it
	assets = os.path.join(SOURCE_DIR, "..", "..", "assets", "config")
	subprocess.check_call(
		[
			"sh",
			os.path.join(assets, "embed-config.sh"),
			os.path.join(assets, "config.ini"),
			os.path.join(package, "default_config.py"),
		]
	)
	return os.path.join(WORK_DIR, "pyhowdy")


sys.path.insert(0, stage())

import numpy as np  # noqa: E402
from dbus_next import DBusError, MessageType  # noqa: E402
from dbus_next.service import ServiceInterface  # noqa: E402

from howdy import anti_spoof_core  # noqa: E402
from howdy import howdy_authentication_interface as auth_module  # noqa: E402
from howdy import howdy_management_daemon as management_module  # noqa: E402
from howdy.caller import (  # noqa: E402
	CallerError,
	MissingSenderError,
	is_privileged,
	may_access,
	query_caller_uid,
)
from howdy.cli.auth import check_authorization  # noqa: E402
from howdy.config_file import read_config  # noqa: E402

failed = False


def check(name, got, want):
	global failed
	ok = got == want
	failed = failed or not ok
	print(
		("PASS  " if ok else "FAIL  ")
		+ name
		+ ("" if ok else f": got {got!r}, expected {want!r}")
	)


class Bus:
	"""Answers GetConnectionUnixUser from a table of bus name to uid"""

	def __init__(self, uids=None, error=None):
		self.uids = uids or {}
		self.error = error

	async def call(self, msg):
		if self.error:
			return types.SimpleNamespace(
				message_type=MessageType.ERROR, body=[self.error]
			)
		return types.SimpleNamespace(
			message_type=MessageType.METHOD_RETURN, body=[self.uids[msg.body[0]]]
		)


async def outcome(coroutine):
	"""The result of a call, or the name of its error"""
	try:
		return await coroutine
	except DBusError as exc:
		return exc.type
	except Exception as exc:
		return type(exc).__name__


DAEMON = os.geteuid()
OWNER, OTHER = 4242, 4243
# A uid that is neither root nor the user of the daemon, whoever runs the test
if DAEMON in (OWNER, OTHER):
	OWNER, OTHER = 5252, 5253

print("--- common caller checks")
check("root is privileged", is_privileged(0), True)
check(
	"the daemon user is not privileged by default", is_privileged(DAEMON), DAEMON == 0
)
check("the daemon user is privileged if trusted", is_privileged(DAEMON, True), True)
check("somebody else is not privileged", is_privileged(OTHER, True), False)
check("the owner may access", may_access(OWNER, OWNER), True)
check("somebody else may not access", may_access(OTHER, OWNER), False)
check("root may access", may_access(0, OWNER), True)
check("the daemon user may access if trusted", may_access(DAEMON, OWNER, True), True)
check(
	"the daemon user may not access by default", may_access(DAEMON, OWNER), DAEMON == 0
)


async def common():
	check("uid from the bus", await query_caller_uid(Bus({":1.1": 1234}), ":1.1"), 1234)
	for sender in (None, ""):
		try:
			await query_caller_uid(Bus(), sender)
			result = "no error"
		except MissingSenderError:
			result = "missing sender"
		check(f"sender {sender!r}", result, "missing sender")
	try:
		await query_caller_uid(Bus(error="gone"), ":1.1")
		result = "no error"
	except MissingSenderError:
		result = "missing sender"
	except CallerError:
		result = "caller error"
	check("error of the bus", result, "caller error")


asyncio.run(common())

print("--- authentication daemon")
INTERFACE = object.__new__(auth_module.AuthenticationInterface)
INTERFACE.unload_timer = None
ServiceInterface.__init__(INTERFACE, "org.boltgolt.howdy.Authentication")
METHODS = {m.name: m.fn for m in ServiceInterface._get_methods(INTERFACE)}


def new_interface(uids):
	import threading

	interface = INTERFACE
	interface.bus = Bus(uids)
	interface.lock = threading.Lock()
	interface.requests = {}
	interface.cooldown_until = {}
	interface.busy_callers = set()
	interface.active_request = None
	interface.sleeping = False
	interface.sleep_lock = None
	interface.sleep_tasks = set()
	return interface


def request(status=auth_module.HowdyStatus.Running):
	import threading

	return {
		"owner": OWNER,
		"status": status,
		"cancel": threading.Event(),
		"timeout": auth_module.Timeout(0),
	}


UIDS = {":owner": OWNER, ":other": OTHER, ":root": 0, ":daemon": DAEMON}


async def as_caller(name, method, *args):
	auth_module.current_sender.set(name)
	return await outcome(METHODS[method](INTERFACE, *args))


async def authentication():
	new_interface(UIDS)

	INTERFACE.requests["r1"] = request()
	check(
		"nothing is scanned yet",
		await as_caller(":owner", "GetResult", "r1"),
		"LOADING",
	)
	INTERFACE.requests["r1"]["timeout"].camera_open = True
	check(
		"owner sees the result",
		await as_caller(":owner", "GetResult", "r1"),
		str(auth_module.HowdyStatus.Running),
	)
	check(
		"somebody else does not see it",
		await as_caller(":other", "GetResult", "r1"),
		"org.howdy.Authentication.UnknownRequest",
	)
	check(
		"root sees the result",
		await as_caller(":root", "GetResult", "r1"),
		str(auth_module.HowdyStatus.Running),
	)
	check(
		"the daemon user sees the result",
		await as_caller(":daemon", "GetResult", "r1"),
		str(auth_module.HowdyStatus.Running),
	)

	check(
		"somebody else can not cancel",
		await as_caller(":other", "CancelAuthentication", "r1"),
		False,
	)
	check(
		"the request keeps running",
		INTERFACE.requests["r1"]["status"],
		auth_module.HowdyStatus.Running,
	)
	check(
		"owner cancels", await as_caller(":owner", "CancelAuthentication", "r1"), True
	)
	check(
		"the request is cancelling",
		INTERFACE.requests["r1"]["status"],
		auth_module.HowdyStatus.Cancelling,
	)

	check(
		"somebody else can not clear",
		await as_caller(":other", "ClearAuthentication", "r1"),
		False,
	)
	check("the request still exists", "r1" in INTERFACE.requests, True)
	check("owner clears", await as_caller(":owner", "ClearAuthentication", "r1"), True)
	check("the request is gone", "r1" in INTERFACE.requests, False)
	INTERFACE.requests["r2"] = request()
	check("root clears", await as_caller(":root", "ClearAuthentication", "r2"), True)
	check(
		"unknown request is not cleared",
		await as_caller(":root", "ClearAuthentication", "r2"),
		False,
	)

	INTERFACE.requests["r3"] = request()
	check("the cleanup clears every request", INTERFACE.clear("r3"), True)

	check(
		"a call without a sender is not authorized",
		await as_caller(None, "GetResult", "r1"),
		"org.howdy.Authentication.NotAuthorized",
	)
	INTERFACE.bus = Bus(error="gone")
	check(
		"a caller that is not known is not authorized",
		await as_caller(":owner", "GetResult", "r1"),
		"org.howdy.Authentication.NotAuthorized",
	)
	INTERFACE.bus = Bus(UIDS)

	# A user without a face model is answered at once, also while a scan runs, and is not made to wait
	INTERFACE.authenticator = types.SimpleNamespace(
		unload_after=-1,
		preview=lambda username: auth_module.Preview(False, False),
		start_cooldown=0,
	)
	INTERFACE.active_request = "running"
	started = await as_caller(":daemon", "StartAuthentication", "root", [])
	check(
		"no model: the request is accepted while a scan runs",
		isinstance(started, str) and len(started) > 0,
		True,
	)
	check(
		"no model: the result is known at once",
		await as_caller(":daemon", "GetResult", started),
		str(auth_module.HowdyStatus.NoEnrolledFaces),
	)
	check(
		"no model: the scan that runs is not touched",
		INTERFACE.active_request,
		"running",
	)
	INTERFACE.authenticator = types.SimpleNamespace(
		unload_after=-1,
		preview=lambda username: auth_module.Preview(True, False),
		start_cooldown=0,
	)
	check(
		"with a model the running scan makes the caller wait",
		await as_caller(":daemon", "StartAuthentication", "root", []),
		"org.howdy.Authentication.Busy",
	)
	INTERFACE.active_request = None
	INTERFACE.sleeping = True
	check(
		"on the way to sleep: a refusal of its own",
		await as_caller(":daemon", "StartAuthentication", "root", []),
		"org.howdy.Authentication.Sleeping",
	)
	INTERFACE.sleeping = False

	# Nobody can ask again and again, the cooldown applies to a user without a model, too
	nobody = pwd.getpwnam("nobody").pw_uid
	INTERFACE.bus = Bus({":nobody": nobody})
	INTERFACE.authenticator = types.SimpleNamespace(
		unload_after=-1,
		preview=lambda username: auth_module.Preview(False, False),
		start_cooldown=60,
	)
	first = await as_caller(":nobody", "StartAuthentication", "nobody", [])
	check("cooldown: the first request is accepted", isinstance(first, str), True)
	check(
		"cooldown: the next one has to wait",
		await as_caller(":nobody", "StartAuthentication", "nobody", []),
		"org.howdy.Authentication.Busy",
	)

	# A caller without privileges that was told that an authentication is running is told so again without
	# its model being read once more, until that one is over
	INTERFACE.bus = Bus({**UIDS, ":nobody": nobody})
	reads = []
	model = [True]

	def preview(username):
		reads.append(username)
		return auth_module.Preview(model[0], False)

	INTERFACE.authenticator = types.SimpleNamespace(
		unload_after=-1,
		preview=preview,
		start_cooldown=60,
		authenticate=lambda *args: auth_module.HowdyStatus.Success,
	)
	check(
		"in its cooldown: refused",
		await as_caller(":nobody", "StartAuthentication", "nobody", []),
		"org.howdy.Authentication.Busy",
	)
	check("in its cooldown: the model is not read", len(reads), 0)
	INTERFACE.cooldown_until.clear()
	INTERFACE.authenticator.start_cooldown = 0
	INTERFACE.active_request = "running"
	check(
		"while a scan runs: refused",
		await as_caller(":nobody", "StartAuthentication", "nobody", []),
		"org.howdy.Authentication.Busy",
	)
	check("while a scan runs: the model was read", len(reads), 1)
	# Without the model the answer would be that there is none, if the daemon looked for it again
	model[0] = False
	check(
		"asked again: refused",
		await as_caller(":nobody", "StartAuthentication", "nobody", []),
		"org.howdy.Authentication.Busy",
	)
	check("asked again: the model is not read again", len(reads), 1)
	model[0] = True
	for _ in range(2):
		await as_caller(":daemon", "StartAuthentication", "root", [])
	check("a caller with privileges is looked at every time", len(reads), 3)
	check("and is not remembered", INTERFACE.busy_callers, {nobody})

	# The next authentication that starts forgets who was refused, and so does its end
	workers = []
	INTERFACE.executor = types.SimpleNamespace(submit=workers.append)
	INTERFACE._clear_later = lambda request_id: None
	INTERFACE.active_request = None
	started = await as_caller(":daemon", "StartAuthentication", "root", [])
	check("the next scan starts", INTERFACE.active_request, started)
	check("a new scan forgets who was refused", INTERFACE.busy_callers, set())
	await as_caller(":nobody", "StartAuthentication", "nobody", [])
	check("refused during it: remembered", INTERFACE.busy_callers, {nobody})
	workers[0]()
	check("the scan is over", INTERFACE.active_request, None)
	check("its end forgets who was refused", INTERFACE.busy_callers, set())
	model[0] = False
	again = await as_caller(":nobody", "StartAuthentication", "nobody", [])
	check(
		"then the caller is looked at again: no model",
		await as_caller(":nobody", "GetResult", again),
		str(auth_module.HowdyStatus.NoEnrolledFaces),
	)
	del INTERFACE._clear_later
	INTERFACE.bus = Bus(UIDS)

	# Only the own user can be authenticated, everybody else is refused before anything starts
	check(
		"an ordinary user can not authenticate somebody else",
		await as_caller(":other", "StartAuthentication", "root", []),
		"org.howdy.Authentication.NotAuthorized",
	)
	check(
		"unknown user",
		await as_caller(":owner", "StartAuthentication", "no-such-user-howdy", []),
		"org.howdy.Authentication.InvalidUser",
	)


asyncio.run(authentication())

print("--- the client of a request is gone")


class BusDaemon:
	"""Answers what following a client asks the bus for"""

	def __init__(self, pid, there=True):
		self.answers = {"GetConnectionUnixProcessID": pid, "NameHasOwner": there}

	async def call(self, msg):
		# As the bus does it: nobody can be asked for the process ID of one who has left
		if msg.member == "GetConnectionUnixProcessID":
			if not self.answers["NameHasOwner"]:
				return types.SimpleNamespace(
					message_type=MessageType.ERROR, body=["no such name"]
				)
		return types.SimpleNamespace(
			message_type=MessageType.METHOD_RETURN, body=[self.answers[msg.member]]
		)


def name_gone(name):
	return types.SimpleNamespace(
		message_type=MessageType.SIGNAL,
		member="NameOwnerChanged",
		sender="org.freedesktop.DBus",
		body=[name, name, ""],
	)


async def clients():
	interface = new_interface(UIDS)
	program = subprocess.Popen(["sleep", "30"])
	interface.bus = BusDaemon(program.pid)
	interface.requests = {"r1": request(), "r2": request()}
	await interface.follow_client("r1", ":one", interface.requests["r1"]["timeout"])
	await interface.follow_client("r2", ":two", interface.requests["r2"]["timeout"])
	timeout = interface.requests["r1"]["timeout"]
	check("the program is there", timeout.process_ended(), False)
	interface.on_message(name_gone(":one"))
	check(
		"the connection is gone: that request is cancelled",
		[
			(r["cancel"].is_set(), r["timeout"].connection_lost, str(r["status"]))
			for r in interface.requests.values()
		],
		[(True, True, "CANCELLING"), (False, False, "RUNNING")],
	)
	program.kill()
	program.wait()
	check("the program has ended", timeout.process_ended(), True)
	timeout.close()
	check("closed: nothing is said about it", timeout.process_ended(), False)
	interface.requests["r2"]["timeout"].close()

	interface.requests = {"r3": request()}
	interface.bus = BusDaemon(os.getpid(), there=False)
	await interface.follow_client("r3", ":three", interface.requests["r3"]["timeout"])
	check(
		"gone before it was followed: cancelled",
		interface.requests["r3"]["cancel"].is_set(),
		True,
	)
	interface.requests["r3"]["timeout"].close()


asyncio.run(clients())

def camera_during_load(loaded, enrolled=True, broken=False):
	"""(status, cameras opened before the load ended, opened in all, released) of a scan
	whose models are loaded first"""
	daemon = object.__new__(auth_module.HowdyAuthenticator)
	opened = []
	released = []
	during = []

	class Camera:
		def __init__(self, config):
			opened.append(True)
			if broken:
				raise RuntimeError("no such camera")

		def release(self):
			released.append(True)

	def load(changed):
		daemon._model_loaded()
		# The camera opens on a thread of its own
		for _ in range(100 if enrolled else 5):
			if opened:
				break
			time.sleep(0.01)
		during.append(len(opened))
		return loaded

	daemon.__dict__.update(
		_camera_lock=threading.Lock(),
		_load_if_needed=load,
		_has_encodings=lambda username, sizes: enrolled,
		_encoding_size=lambda: 128,
		use_openvino=True,
		_parse_args=lambda args, limit: auth_module.Args(auth_popup=False, timeout=1),
		_authenticate=lambda *args: auth_module.HowdyStatus.Success,
		_cleaned_up=True,
		config=None,
		video_capture=None,
		ui_uid=None,
		micromotion_detector=None,
		texture_detector=None,
		similarity_detector=None,
	)
	original = auth_module.VideoCapture
	auth_module.VideoCapture = Camera
	try:
		status = daemon.authenticate(
			"someone",
			[],
			threading.Event(),
			auth_module.Timeout(time.monotonic() + 30),
		)
	finally:
		auth_module.VideoCapture = original
	return status, during[0], len(opened), len(released)


print("--- the camera is opened while the models are loaded")
check(
	"the scan takes the camera of the load",
	camera_during_load(True),
	(auth_module.HowdyStatus.Success, 1, 1, 1),
)
check(
	"a load that fails after the first model: the camera is released",
	camera_during_load(False),
	(auth_module.HowdyStatus.NotInitialized, 1, 1, 1),
)
def camera_that_fails_during_load():
	"""Whether the log names the camera that failed, with a load that fails too"""
	with mock.patch.object(auth_module.syslog, "syslog") as log:
		camera_during_load(False, broken=True)
	return any(
		"Opening the camera failed: no such camera" in str(call)
		for call in log.call_args_list
	)


check("a camera that fails is logged", camera_that_fails_during_load(), True)
check(
	"no face model: the camera is not opened",
	camera_during_load(True, enrolled=False),
	(auth_module.HowdyStatus.NoEnrolledFaces, 0, 0, 0),
)


def released_while_loading(expired=False, openvino=True):
	"""(status, released before the load ended) of a scan that is cancelled, or whose
	keepalive runs out, while the other models are still being loaded"""
	daemon = object.__new__(auth_module.HowdyAuthenticator)
	cancel = threading.Event()
	released = threading.Event()
	before_end = []

	class Camera:
		def __init__(self, config):
			pass

		def release(self):
			released.set()

	def load(changed):
		daemon._model_loaded()
		if expired:
			timeout.time = 0
		else:
			cancel.set()
		# With dlib nothing is to happen, a moment is enough to see that
		before_end.append(released.wait(5 if openvino else 0.3))
		return True

	daemon.__dict__.update(
		_camera_lock=threading.Lock(),
		_load_if_needed=load,
		_has_encodings=lambda username, sizes: True,
		_encoding_size=lambda: 128,
		_parse_args=lambda args, limit: auth_module.Args(auth_popup=False, timeout=1),
		_cleaned_up=True,
		config=None,
		video_capture=None,
		ui_uid=None,
		use_openvino=openvino,
		micromotion_detector=None,
		texture_detector=None,
		similarity_detector=None,
	)
	timeout = auth_module.Timeout(time.monotonic() + 30)
	original = auth_module.VideoCapture
	auth_module.VideoCapture = Camera
	try:
		status = daemon.authenticate("someone", [], cancel, timeout)
	finally:
		auth_module.VideoCapture = original
	return status, before_end[0]


check(
	"cancelled while the models are loaded: the camera is released at once",
	released_while_loading(),
	(auth_module.HowdyStatus.Cancelled, True),
)
check(
	"keepalive runs out during an OpenVINO load: the camera is released at once",
	released_while_loading(expired=True),
	(auth_module.HowdyStatus.KeepAliveTimeout, True),
)
check(
	"keepalive runs out during a dlib load: the camera stays until it is over",
	released_while_loading(expired=True, openvino=False),
	(auth_module.HowdyStatus.KeepAliveTimeout, False),
)


def loaded_side_by_side():
	"""(all models were loaded at the same time, the first one was told, the landmarks
	are used twice) of the OpenVINO models"""
	daemon = object.__new__(auth_module.HowdyAuthenticator)
	# Only passes once all five are being loaded
	together = threading.Barrier(5, timeout=10)
	told = []

	class Model:
		def __init__(self, device):
			together.wait()
			self.landmarks = self

	stand_in = types.SimpleNamespace(
		_get_core=lambda: None,
		FaceDetector=Model,
		FaceEncoder=Model,
		SpoofDetector=Model,
		SpoofDetectorFlir=Model,
		MicroMotionDetector=Model,
	)
	daemon.__dict__.update(
		openvino_device="CPU",
		use_anti_spoof=True,
		use_damo_flir=True,
		use_micromotion_detection=True,
		config=types.SimpleNamespace(getboolean=lambda section, key: True),
		_first_model_loaded=lambda: told.append(True),
	)
	daemon._load_openvino_models(stand_in)
	return (
		daemon.face_encoder is not daemon.face_detector,
		len(told),
		daemon.pose_predictor is daemon.micromotion_detector,
	)


check("the OpenVINO models are loaded side by side", loaded_side_by_side(), (True, 1, True))


print("--- the Python daemon and the sleep of the computer")


async def sleeping():
	interface = new_interface(UIDS)
	interface.requests = {"r1": request()}
	running = interface.requests["r1"]
	read_end, write_end = os.pipe()
	interface.sleep_lock = write_end
	await interface.prepare_for_sleep(":other", True)
	check(
		"a signal of somebody else does nothing",
		(running["cancel"].is_set(), interface.sleeping),
		(False, False),
	)
	await interface.prepare_for_sleep(":root", True)
	check(
		"going to sleep: the scan is cancelled and forgotten",
		(running["cancel"].is_set(), list(interface.requests), interface.sleeping),
		(True, [], True),
	)
	check("and the lock is released", os.read(read_end, 1), b"")
	os.close(read_end)
	jobs = []
	interface.executor = types.SimpleNamespace(submit=jobs.append)
	await interface.prepare_for_sleep(":root", False)
	check("awake: requests are taken again", interface.sleeping, False)
	check(
		"and the models are made anew on the thread of the scans",
		[job.__name__ for job in jobs],
		["_reload_models"],
	)


asyncio.run(sleeping())

# The authenticator makes the OpenVINO context and the models anew: they are dropped, the config
# is applied again
# openvino_face imports dlib when it is loaded, which the CI does not have. A stand-in for the
# import, nothing here calls it, and sys.modules is as before afterwards
try:
	import dlib  # noqa: F401
except ImportError:
	stand_in = types.ModuleType("dlib")
	stand_in.rectangle = object
	with mock.patch.dict(sys.modules, {"dlib": stand_in}):
		importlib.import_module("howdy.openvino_face")
from howdy import openvino_face as reload_face  # noqa: E402

# The daemon finds the module among the loaded ones, the patch above has taken it out again
sys.modules[f"{auth_module.__package__}.openvino_face"] = reload_face


def reloaded(use_openvino, unload_after=-1, preload_until=0.0):
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._models_lock = threading.Lock()
	authenticator.use_openvino = use_openvino
	authenticator.unload_after = unload_after
	authenticator.preload_until = preload_until
	authenticator._unloaded = False
	authenticator._camera_lock = threading.Lock()
	authenticator.face_detector = authenticator.face_encoder = object()
	authenticator.spoof_detector = authenticator.pose_predictor = object()
	authenticator.spoof_detector_flir = authenticator.micromotion_detector = object()
	authenticator._model_options = ("options",)
	authenticator._initialized = True
	events = []
	authenticator._load_if_needed = lambda changed: events.append(("load", changed))
	original = reload_face.reset_core
	reload_face.reset_core = lambda: events.append(("core", None))
	try:
		authenticator.reload_models()
	finally:
		reload_face.reset_core = original
	return (
		events,
		authenticator.face_detector,
		authenticator.spoof_detector,
		authenticator._model_options,
		authenticator._initialized,
	)


check(
	"after a wakeup the context is dropped, then the models are loaded",
	reloaded(True),
	([("core", None), ("load", False)], None, None, None, False),
)
check(
	"with unload_models_after = 0 the context is dropped, nothing is loaded",
	reloaded(True, 0),
	([("core", None)], None, None, None, True),
)
check(
	"with unload_models_after the context is dropped, nothing is loaded",
	reloaded(True, 30),
	([("core", None)], None, None, None, True),
)
for window, until in (("preload_for", time.monotonic() + 60), ("preload_for = -1", float("inf"))):
	check(
		f"within {window} the models are loaded anew after a wakeup",
		reloaded(True, 30, until),
		([("core", None), ("load", False)], None, None, None, False),
	)
check(
	"once preload_for is over they are only dropped",
	reloaded(True, 30, time.monotonic() - 1),
	([("core", None)], None, None, None, True),
)


def failed_load():
	"""What a load that fails leaves behind"""
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._models_lock = threading.Lock()
	authenticator._unloaded = True
	authenticator._initialized = False
	authenticator._config_loaded = b"in use"
	authenticator.face_detector = None
	events = []

	def load(text):
		raise RuntimeError("the device is not there")

	authenticator._load = load
	original = reload_face.reset_core
	reload_face.reset_core = lambda: events.append("core")
	try:
		loaded = authenticator._load_if_needed(False)
	finally:
		reload_face.reset_core = original
	return loaded, events


check(
	"after a failed load the context is dropped, the next one looks for the devices again",
	failed_load(),
	(False, ["core"]),
)


def loaded_again(use_openvino):
	"""What a scan and the next request do with the option"""
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._models_lock = threading.Lock()
	authenticator._camera_lock = threading.Lock()
	authenticator.use_openvino = use_openvino
	authenticator.unload_after = 30
	authenticator._unloaded = False
	authenticator._initialized = True
	authenticator._config_loaded = b"in use"
	authenticator.face_detector = None
	events = []

	def load(text):
		events.append(("load", text))
		authenticator._unloaded = False

	authenticator._load = load
	authenticator._settled_config_text = lambda: events.append("read") or b"changed"
	original = reload_face.reset_core
	reload_face.reset_core = lambda: events.append("core")
	try:
		authenticator.unload_models()
		authenticator.unload_models()
		authenticator._load_if_needed(False)
		authenticator._load_if_needed(False)
		authenticator.unload_models()
		authenticator._load_if_needed(True)
	finally:
		reload_face.reset_core = original
	return events


check(
	"unloaded once, loaded again with the config in use, a changed one is read",
	loaded_again(True),
	["core", ("load", b"in use"), "core", "read", ("load", b"changed")],
)
check(
	"the models of dlib are unloaded too, a context of before is dropped",
	loaded_again(False),
	["core", ("load", b"in use"), "core", "read", ("load", b"changed")],
)


def cancelled_while_loading():
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._camera_lock = threading.Lock()
	cancel = threading.Event()
	authenticator._load_if_needed = lambda changed: cancel.set() or True
	return authenticator.authenticate(
		"nobody", [], cancel, types.SimpleNamespace(process_ended=lambda: False)
	)


check(
	"cancelled while the models are loaded: the camera is not opened",
	cancelled_while_loading(),
	auth_module.HowdyStatus.Cancelled,
)


def expired_while_loading():
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._camera_lock = threading.Lock()
	authenticator._load_if_needed = lambda changed: True
	return authenticator.authenticate(
		"nobody",
		[],
		threading.Event(),
		types.SimpleNamespace(process_ended=lambda: False, time=time.monotonic()),
	)


def polled_after_loading(cancelled=False, ended=False):
	"""The keepalive has run out during the load, a poll that waited is handled then,
	with a cancel that waited too, a program that has ended meanwhile, or neither"""
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._camera_lock = threading.Lock()
	authenticator._load_if_needed = lambda changed: True
	authenticator._encoding_size = lambda: 128
	authenticator._has_encodings = lambda username, sizes: False
	timeout = types.SimpleNamespace(process_ended=lambda: False, time=time.monotonic())
	cancel = threading.Event()

	def handle_waiting():
		timeout.time = time.monotonic() + 30
		if ended:
			timeout.process_ended = lambda: True
		if cancelled:
			cancel.set()

	poll = threading.Timer(0.1, handle_waiting)
	poll.start()
	try:
		return authenticator.authenticate("nobody", [], cancel, timeout)
	finally:
		poll.cancel()


check(
	"a poll that waited for the load still counts",
	polled_after_loading(),
	auth_module.HowdyStatus.NoEnrolledFaces,
)
check(
	"a cancel that waited for the load counts too",
	polled_after_loading(cancelled=True),
	auth_module.HowdyStatus.Cancelled,
)
check(
	"a program that ends during that wait gets no camera",
	polled_after_loading(ended=True),
	auth_module.HowdyStatus.Cancelled,
)
check(
	"nobody asks any more after the load: the camera is not opened",
	expired_while_loading(),
	auth_module.HowdyStatus.KeepAliveTimeout,
)


def previewed_while_unloading():
	"""Whether a request that comes while the models are unloaded sees a changed config"""
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._models_lock = threading.Lock()
	authenticator._unloading = True
	authenticator._initialized = True
	authenticator._config_loaded = b"in use"
	authenticator._config_text = lambda: b"in use"
	authenticator._encoding_size = lambda: 128
	authenticator._has_encodings = lambda username, sizes: True
	authenticator._models_lock.acquire()
	threading.Timer(0.1, authenticator._models_lock.release).start()
	return authenticator.preview("nobody").config_changed


check(
	"a request while the models are unloaded sees no changed config",
	previewed_while_unloading(),
	False,
)


def failed_unload():
	"""What is left when the models can not be dropped"""
	authenticator = object.__new__(auth_module.HowdyAuthenticator)
	authenticator._models_lock = threading.Lock()
	authenticator._camera_lock = threading.Lock()
	authenticator.unload_after = 30
	authenticator._unloaded = False
	authenticator._initialized = True
	authenticator._model_options = "options"

	def drop():
		raise RuntimeError("the context does not let go")

	authenticator._drop_models = drop
	try:
		authenticator.unload_models()
	except RuntimeError:
		pass
	return (
		authenticator._unloading,
		authenticator._initialized,
		authenticator._model_options,
		authenticator._models_lock.locked(),
	)


check(
	"a failed unload: the next request loads anew",
	failed_unload(),
	(False, False, None, False),
)


def unload_timer():
	"""The models go once no scan has used them for unload_models_after"""
	interface = object.__new__(auth_module.AuthenticationInterface)
	interface.unload_timer = None
	interface.active_request = None
	unloaded = []
	interface.authenticator = types.SimpleNamespace(
		unload_after=1, unload_models=lambda: unloaded.append(True)
	)
	interface.executor = types.SimpleNamespace(submit=lambda job: job())
	interface._unload_later()
	time.sleep(0.5)
	# The next scan starts the time anew
	interface._unload_later()
	time.sleep(0.7)
	before = len(unloaded)
	# A job of an older timer that comes late does nothing
	interface._unload_models()
	early = len(unloaded)
	time.sleep(0.8)
	return before, early, len(unloaded)


check("unloaded only after the time since the last scan", unload_timer(), (0, 0, 1))


def unloads_after(delay):
	"""How often the models go after a scan with this delay"""
	interface = object.__new__(auth_module.AuthenticationInterface)
	interface.unload_timer = None
	interface.active_request = None
	unloaded = []
	interface.authenticator = types.SimpleNamespace(
		unload_after=delay, unload_models=lambda: unloaded.append(True)
	)
	interface.executor = types.SimpleNamespace(submit=lambda job: job())
	interface._unload_later()
	time.sleep(0.2)
	return len(unloaded)


check("unload_models_after = 0: unloaded at once", unloads_after(0), 1)
check("unload_models_after = -1: never unloaded", unloads_after(-1), 0)
check(
	"without OpenVINO nothing is dropped",
	reloaded(False)[0],
	[],
)

print("--- management daemon")


async def management():
	own = pwd.getpwuid(DAEMON).pw_name
	calls = []

	async def polkit(**kwargs):
		calls.append(kwargs)

	original = management_module.check_authorization
	management_module.check_authorization = polkit
	try:
		interface = management_module.ManagementInterface(Bus({":1.9": DAEMON}))
		message = types.SimpleNamespace(sender=":1.9", body=[])
		check("the caller is the user", await interface.get_caller(message, 0), own)
		check("the uid is passed on", calls[-1]["caller_uid"], DAEMON)
		check(
			"a user name is used",
			await interface.get_caller(
				types.SimpleNamespace(sender=":1.9", body=["root"]), 0
			),
			"root",
		)

		for name, bus, sender, want in (
			("no sender", Bus(), None, "NotAuthorized"),
			("error of the bus", Bus(error="gone"), ":1.9", "CallerError"),
		):
			try:
				await management_module.ManagementInterface(bus).get_caller(
					types.SimpleNamespace(sender=sender, body=[]), 0
				)
				result = "no error"
			except management_module.NotAuthorized:
				result = "NotAuthorized"
			except CallerError:
				result = "CallerError"
			check(name, result, want)
	finally:
		management_module.check_authorization = original

	# The polkit check of the cli package: only root and the user may manage the models of a user
	for name, caller, target, want in (
		("root manages the models of a user", 0, own, "asks polkit"),
		("a user manages the own models", DAEMON, own, "asks polkit"),
		("a user does not manage the models of root", OTHER, "root", "PermissionError"),
		(
			"a user does not manage the models of another user",
			DAEMON,
			"root",
			"PermissionError" if DAEMON != 0 else "asks polkit",
		),
		("unknown user", 0, "no-such-user-howdy", "ValueError"),
		("a target without a caller", None, own, "ValueError"),
	):
		try:
			await check_authorization(
				bus=PolkitBus(), bus_name=":1.9", caller_uid=caller, target_user=target
			)
			result = "asks polkit"
		except PermissionError:
			result = "PermissionError"
		except ValueError:
			result = "ValueError"
		check(name, result, want)


class PolkitBus:
	async def call(self, msg):
		return types.SimpleNamespace(
			message_type=MessageType.METHOD_RETURN,
			body=[[True, False, {}]],
			signature="(bba{ss})",
		)


asyncio.run(management())

print("--- management daemon, comparing a face")
from dbus_next import Message  # noqa: E402

from howdy import paths_factory  # noqa: E402
from howdy.file_util import compare_face  # noqa: E402

NEAR = {"label": "near", "data": [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]]}
FAR = {"label": "far", "data": [[5.0, 5.0, 5.0, 5.0]]}
OTHER_SIZE = {"label": "other backend", "data": [[1.0, 2.0]]}
MODELS = [NEAR, FAR, OTHER_SIZE]


def best(metric, face):
	try:
		return compare_face(MODELS, metric, face)
	except ValueError as exc:
		return str(exc)


check("the closest encoding wins", best("euclidean", [0.0, 0.9, 0.0, 0.0])[1], "near")
check(
	"and its distance is given",
	round(best("euclidean", [0.0, 0.9, 0.0, 0.0])[0], 9),
	0.1,
)
check("the largest dot product wins", best("dot", [0.0, 0.5, 0.0, 0.0]), (2.5, "far"))
check(
	"the dot product adds all values", best("dot", [1.0, 1.0, 1.0, 1.0]), (20.0, "far")
)
check("models of another size are skipped", best("euclidean", [1.0, 2.0, 3.0]), None)
check("an unknown metric is refused", best("cosine", [1.0]), "Unknown metric cosine")
check("an empty face is refused", best("euclidean", []), "Invalid face encoding")


class Recorder(Bus):
	"""A bus that keeps what the daemon sends"""

	def __init__(self, uids):
		super().__init__(uids)
		self.sent = []

	def send(self, message):
		self.sent.append(message)


async def comparing():
	# Only root compares faces: the models are the ones of root, the caller without a user name is root
	own = "root"
	models_dir = os.path.join(WORK_DIR, "models")
	shutil.rmtree(models_dir, ignore_errors=True)
	os.makedirs(models_dir, mode=0o700)
	os.chmod(models_dir, 0o700)

	polkit_calls = []
	polkit_refuses = False

	async def polkit(**kwargs):
		polkit_calls.append(kwargs["bus_name"])
		if polkit_refuses:
			raise PermissionError("Polkit authorization denied")

	original = management_module.check_authorization
	management_module.check_authorization = polkit

	# :1.9 is root, :1.11 another user, :1.12 the user of the daemon (not root, unless the test runs as root)
	bus = Recorder({":1.9": 0, ":1.11": OTHER, ":1.12": DAEMON})
	interface = management_module.ManagementInterface(bus)

	async def compare(signature, body, sender=":1.9"):
		"""The reply of Compare: its body, or the name of its error"""
		bus.sent.clear()
		call = Message(
			destination="org.example.d", path="/p", interface="org.example.I", member="Compare",
			signature=signature, body=body, sender=sender, serial=1,
		)  # fmt: skip
		await interface.compare(call)
		reply = bus.sent[0]
		if reply.message_type == MessageType.ERROR:
			return reply.error_name
		return reply.body

	try:
		check(
			"a user without models has no match",
			await compare("sad", ["euclidean", [1.0]]),
			[False, 0.0, ""],
		)

		path = paths_factory.user_model_path(own)
		with open(path, "w") as handle:
			json.dump(MODELS, handle)
		os.chmod(path, 0o600)

		found = await compare("sad", ["euclidean", [0.0, 0.9, 0.0, 0.0]])
		check(
			"the face is compared with the own models",
			(found[0], found[2]),
			(True, "near"),
		)
		found = await compare("ssad", [own, "dot", [1.0, 1.0, 1.0, 1.0]])
		check("with the user name", (found[0], found[1], found[2]), (True, 20.0, "far"))
		check(
			"the daemon skips models of another size",
			(await compare("sad", ["euclidean", [1.0, 2.0, 3.0]]))[0],
			False,
		)
		check(
			"an unknown metric is an error",
			await compare("sad", ["cosine", [1.0]]),
			COMPARE_ERROR,
		)
		# Only root is let in, without polkit
		check("polkit is not asked for compare", polkit_calls, [])
		check(
			"root compares for another user",
			await compare("ssad", ["nobody", "euclidean", [1.0]]),
			[False, 0.0, ""],
		)
		check(
			"an unknown user is an error",
			await compare("ssad", ["no-such-user-howdy", "euclidean", [1.0]]),
			COMPARE_ERROR,
		)
		# Nobody else is trusted, also not the user the daemon runs as: the daemon has no mode for the tests
		if DAEMON != 0:
			check(
				"the user of the daemon is refused",
				await compare("sad", ["euclidean", [1.0]], sender=":1.12"),
				NOT_AUTHORIZED_ERROR,
			)
		check(
			"another user is refused",
			await compare("sad", ["euclidean", [1.0]], sender=":1.11"),
			NOT_AUTHORIZED_ERROR,
		)
		check(
			"and with the user name",
			await compare("ssad", [own, "euclidean", [1.0]], sender=":1.11"),
			NOT_AUTHORIZED_ERROR,
		)
		check("and polkit is not asked for it", polkit_calls, [])

		# A refusal of polkit does not matter
		polkit_refuses = True
		check(
			"a refusal by polkit does not matter",
			(await compare("sad", ["euclidean", [0.0, 0.9, 0.0, 0.0]]))[2],
			"near",
		)
		polkit_refuses = False

		check(
			"no sender",
			await compare("sad", ["euclidean", [1.0]], sender=None),
			NOT_AUTHORIZED_ERROR,
		)
		check(
			"KeepAlive is gone",
			hasattr(interface, "keep_alive") or "KeepAlive" in interface.methods,
			False,
		)
	finally:
		management_module.check_authorization = original


COMPARE_ERROR = management_module.COMPARE_ERROR
NOT_AUTHORIZED_ERROR = management_module.NOT_AUTHORIZED_ERROR
asyncio.run(comparing())


async def keyring_secret():
	"""The password of the wallet is sealed through the credential service of systemd and kept next to the models"""
	own = "root"
	models_dir = os.path.join(WORK_DIR, "models")
	shutil.rmtree(models_dir, ignore_errors=True)
	os.makedirs(models_dir, mode=0o700)
	log = os.path.join(WORK_DIR, "credentials.log")
	for leftover in (log, os.path.join(WORK_DIR, "credentials.sock")):
		if os.path.exists(leftover):
			os.unlink(leftover)

	original = management_module.check_authorization

	async def polkit(**kwargs):
		pass

	management_module.check_authorization = polkit
	bus = Recorder({":1.9": 0})
	interface = management_module.ManagementInterface(bus)

	async def call(member, signature, body):
		"""The reply of the method: its body, or the name of its error"""
		bus.sent.clear()
		message = Message(
			destination="org.example.d", path="/p", interface="org.example.I", member=member,
			signature=signature, body=body, sender=":1.9", serial=1,
		)  # fmt: skip
		await interface.methods[member][1](message)
		reply = bus.sent[0]
		if reply.message_type == MessageType.ERROR:
			return reply.error_name
		return reply.body

	async def hand_over(user, fd):
		"""SetSecret with this descriptor as the one of the password"""
		bus.sent.clear()
		message = Message(
			destination="org.example.d", path="/p", interface="org.example.I", member="SetSecret",
			signature="sh", body=[user, 0], unix_fds=[] if fd is None else [fd], sender=":1.9", serial=1,
		)  # fmt: skip
		await interface.methods["SetSecret"][1](message)
		reply = bus.sent[0]
		if reply.message_type == MessageType.ERROR:
			return reply.body[0]
		return reply.body

	async def store(user, password):
		"""SetSecret as a client does it, with the password in a pipe: the body of the reply, or the
		text of the error"""
		read_end, write_end = os.pipe()
		os.write(write_end, password if isinstance(password, bytes) else password.encode())
		os.close(write_end)
		try:
			return await hand_over(user, read_end)
		finally:
			os.close(read_end)

	service = None
	try:
		path = os.path.join(models_dir, f"{own}.keyring")
		check("the methods are there", [m in interface.methods for m in ("SetSecret", "HasSecret", "RemoveSecret")], [True] * 3)
		check("nothing is stored at first", await call("HasSecret", "s", [own]), [False])

		# Without the credential service the password is not stored
		check("no service, no password", "can not be reached" in await store(own, "correct horse"), True)
		check("and no file", os.path.exists(path), False)

		service = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_credentials.py"), os.path.join(WORK_DIR, "credentials.sock"), log])
		for _ in range(100):
			if os.path.exists(os.path.join(WORK_DIR, "credentials.sock")):
				break
			await asyncio.sleep(0.05)

		check("the password is stored", await store(own, "correct horse"), [True])
		check("and is there", await call("HasSecret", "s", [own]), [True])
		check("with the right mode", oct(os.stat(path).st_mode & 0o777), "0o600")
		with open(path) as handle:
			sealed = handle.read()
		check("sealed, not in the clear", "correct horse" in sealed, False)
		with open(log) as handle:
			check("sealed to the TPM under the name of the user", handle.read(), "io.systemd.Credentials.Encrypt howdy-keyring-root tpm2\n")
		check("the call without the user name works", await call("HasSecret", "", []), [True])

		refused = "must not be empty or longer than 512 bytes"
		check("an empty password is refused", refused in await store(own, ""), True)
		check("so is one with a null byte", refused in await store(own, "a\0b"), True)
		check("so is one that is too long", refused in await store(own, "x" * 513), True)
		check("and one that is no UTF-8, without a byte of it in the answer", await store(own, b"a\xff"), "The password is not valid UTF-8")

		check("no descriptor", await hand_over(own, None), "The pipe of the password is missing")
		with open(os.path.abspath(__file__)) as handle:
			check("a file is no pipe", await hand_over(own, handle.fileno()), "The password has to come through a pipe")
		# The caller keeps the end to write to open and puts nothing in: the daemon must not wait for it
		read_end, write_end = os.pipe()
		check("an empty pipe is not waited for", await hand_over(own, read_end), "Failed to read the password")
		os.close(read_end)
		os.close(write_end)

		# Descriptors of a call that nobody takes are closed
		read_end, write_end = os.pipe()
		stray = Message(
			destination="org.example.d", path="/p", interface="org.example.I", member="Other",
			signature="h", body=[0], unix_fds=[read_end], sender=":1.9", serial=1,
		)  # fmt: skip
		check("a call nobody takes is not handled", interface.handle_message(stray), False)
		try:
			os.fstat(read_end)
			still_open = True
		except OSError:
			still_open = False
		check("and its descriptor is closed", still_open, False)
		os.close(write_end)
		check("a refused one leaves the stored one", open(path).read(), sealed)
		check("a name with a slash is refused", "Invalid user name" in await store("../x", "a"), True)

		check("the password is removed", await call("RemoveSecret", "s", [own]), [True])
		check("and the file is gone", os.path.exists(path), False)
		check("removing again is fine", await call("RemoveSecret", "s", [own]), [True])
		check("nothing is stored any more", await call("HasSecret", "s", [own]), [False])
	finally:
		management_module.check_authorization = original
		if service is not None:
			service.terminate()
			service.wait()


asyncio.run(keyring_secret())


def python_cli_keyring():
	"""howdy keyring of the Python cli, against the management daemon and the stand-in for systemd"""
	from howdy.cli import keyring

	models_dir = os.path.join(WORK_DIR, "models")
	shutil.rmtree(models_dir, ignore_errors=True)
	os.makedirs(models_dir, mode=0o700)
	path = os.path.join(models_dir, "root.keyring")
	socket_path = os.path.join(WORK_DIR, "credentials.sock")
	# The one of the service before would be taken for the new one
	if os.path.exists(socket_path):
		os.unlink(socket_path)

	daemon_bus = Recorder({":1.9": 0})
	interface = management_module.ManagementInterface(daemon_bus)

	class DaemonBus:
		"""The bus of the cli: its calls go to the daemon"""

		def __init__(self, **kwargs):
			pass

		async def connect(self):
			return self

		def disconnect(self):
			pass

		async def call(self, message):
			signature, method = interface.methods[message.member]
			if message.signature != "s" + signature:
				raise TypeError(f"{message.member} with the signature {message.signature}")
			message.sender, message.serial = ":1.9", 1
			daemon_bus.sent.clear()
			await method(message)
			return daemon_bus.sent[0]

	async def allowed_here(**kwargs):
		pass

	libc = ctypes.CDLL(None)
	# PR_GET_DUMPABLE at each line that is read
	dumpable = []

	class Input(io.StringIO):
		def readline(self, *args):
			dumpable.append(libc.prctl(3))
			return super().readline(*args)

	def cli(*arguments, typed="", yes=False):
		"""(exit status, what is printed) of `howdy keyring <arguments>`, with the text as the input"""
		builtins.howdy_args = types.SimpleNamespace(user="root", gui=False, plain=True, y=yes, arguments=list(arguments))
		output = io.StringIO()
		stdin, sys.stdin = sys.stdin, Input(typed)
		# PR_SET_DUMPABLE, the call before has switched it off
		libc.prctl(4, 1)
		dumpable.clear()
		try:
			# The questions go to stderr
			with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
				keyring.run()
			code = 0
		except SystemExit as exc:
			code = exc.code
		finally:
			sys.stdin = stdin
		return code, output.getvalue()

	def said(result, text):
		return result[0], text in result[1]

	def stored():
		"""The name and the password in the file of the stand-in"""
		if not os.path.exists(path):
			return None
		with open(path) as handle:
			return json.loads(base64.b64decode(handle.read()))

	originals = (keyring.MessageBus, keyring.check_authorization, management_module.check_authorization)
	keyring.MessageBus = DaemonBus
	keyring.check_authorization = management_module.check_authorization = allowed_here
	service = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_credentials.py"), socket_path, os.path.join(WORK_DIR, "credentials.log")])
	try:
		for _ in range(100):
			if os.path.exists(socket_path):
				break
			time.sleep(0.05)

		check("cli: an action is needed", said(cli(), "howdy keyring set, remove or status"), (1, True))
		check("cli: nothing is stored", said(cli("status"), "No keyring password is stored for root"), (0, True))
		check("cli: an empty password", said(cli("set", typed="\n"), "No password given"), (1, True))
		check("cli: the password is stored", said(cli("set", typed="correct horse\nnot a part of it\n"), "The password is stored"), (0, True))
		check("cli: the first line of the input", stored(), ["howdy-keyring-root", "correct horse"])
		check("cli: the memory is closed to other programs when it is read", dumpable, [0])
		check("cli: and it is said to be there", said(cli("status"), "A keyring password is stored for root"), (0, True))
		check("cli: a stored password: set asks, n is no", said(cli("set", typed="n\nanother\n"), "This will replace the stored keyring password of root"), (1, True))
		check("cli: and a closed input too", said(cli("set"), 'Interpreting as a "NO"'), (1, True))
		check("cli: the old one is kept", stored(), ["howdy-keyring-root", "correct horse"])
		check("cli: with yes it is replaced", said(cli("set", typed="y\nanother\n"), "The password is stored"), (0, True))
		check("cli: by the line behind the answer", stored(), ["howdy-keyring-root", "another"])
		result = cli("set", typed="once more\n", yes=True)
		check("cli: set with -y does not ask", ("This will replace" in result[1], stored()), (False, ["howdy-keyring-root", "once more"]))
		check("cli: the daemon refuses one that is too long", said(cli("set", typed="x" * 513, yes=True), "longer than 512 bytes"), (1, True))
		# As stdin hands it on under the locale C
		result = cli("set", typed="abc\udcfcdef\n", yes=True)
		check("cli: one that is not UTF-8 is refused", said(result, "The input is not valid UTF-8"), (1, True))
		check("cli: and no byte of it is shown", "position" in result[1], False)
		check("cli: remove asks, n is no", said(cli("remove", typed="n\n"), 'Interpreting as a "NO"'), (1, True))
		check("cli: and keeps it", os.path.exists(path), True)
		check("cli: remove with yes", said(cli("remove", typed="y\n"), "The stored keyring password is deleted"), (0, True))
		check("cli: and it is gone", os.path.exists(path), False)
		result = cli("remove")
		check("cli: nothing to remove", said(result, "No keyring password is stored for root"), (0, True))
		check("cli: no question and nothing deleted", ("Do you want" in result[1], "is deleted" in result[1]), (False, False))
		cli("set", typed="again\n")
		check("cli: remove with -y does not ask", "Do you want" in cli("remove", yes=True)[1], False)
		check("cli: and removes", os.path.exists(path), False)

		builtins.howdy_args = types.SimpleNamespace(user="root", gui=True, plain=True, y=True, arguments=[])
		check("windows: nothing is stored", keyring.run_for_gui("status"), False)
		keyring.run_for_gui("set", "for the window")
		check("windows: stored", (keyring.run_for_gui("status"), stored()), (True, ["howdy-keyring-root", "for the window"]))
		keyring.run_for_gui("remove")
		check("windows: removed", keyring.run_for_gui("status"), False)
		try:
			keyring.run_for_gui("set", "x" * 513)
			failure = "none"
		except RuntimeError as exc:
			failure = str(exc)
		check("windows: a failure is raised", "longer than 512 bytes" in failure, True)
	finally:
		keyring.MessageBus, keyring.check_authorization, management_module.check_authorization = originals
		service.terminate()
		service.wait()


python_cli_keyring()


def refused_list():
	"""howdy list for a window, polkit says no: the window has to get the reason"""
	from howdy.cli import list as cli_list

	class Bus:
		def __init__(self, **kwargs):
			pass

		async def connect(self):
			return self

		def disconnect(self):
			pass

	async def denied(**kwargs):
		raise PermissionError("Polkit authorization denied")

	originals = cli_list.MessageBus, cli_list.check_authorization
	cli_list.MessageBus, cli_list.check_authorization = Bus, denied
	builtins.howdy_args = types.SimpleNamespace(user="root", gui=True, plain=True, y=True, arguments=[])
	try:
		cli_list.run(gui=True)
		said = "no failure"
	except SystemExit:
		said = "ended"
	except RuntimeError as exc:
		said = str(exc)
	check("windows: a refused list is raised", said, "Authorization failed: Polkit authorization denied")

	async def allowed(**kwargs):
		pass

	async def fails(bus):
		raise RuntimeError("Failed to list face models")

	original_list = cli_list.list_models
	cli_list.check_authorization, cli_list.list_models = allowed, fails
	try:
		said = cli_list.run(gui=True)
	except RuntimeError as exc:
		said = str(exc)
	finally:
		cli_list.MessageBus, cli_list.check_authorization = originals
		cli_list.list_models = original_list
	check("windows: a failed list is raised, not shown as empty", said, "Failed to list face models")


refused_list()

print("--- the D-Bus policy")
from xml.etree import ElementTree

POLICY = os.path.join(
	SOURCE_DIR, "..", "..", "assets", "bin", "org.boltgolt.howdy.conf.in"
)
with open(POLICY) as handle:
	policy_text = re.sub(
		r"@([a-z_]+)@",
		lambda m: PLACEHOLDERS.get(m.group(1), m.group(0)),
		handle.read(),
	)
policies = ElementTree.fromstring(policy_text).findall("policy")


def members(policy):
	"""The methods of the management interface that a policy lets through"""
	return {
		rule.get("send_member")
		for rule in policy.findall("allow")
		if rule.get("send_destination") == PLACEHOLDERS["management_bus"]
		and rule.get("send_member")
	}


root_policy = next(p for p in policies if p.get("user") == "root")
default_policy = next(p for p in policies if p.get("context") == "default")
check("root may call Compare", "Compare" in members(root_policy), True)
check("a normal user may not call Compare", "Compare" in members(default_policy), False)
check(
	"and there is no KeepAlive any more",
	"KeepAlive" in members(root_policy) | members(default_policy),
	False,
)
check(
	"the other methods stay for everybody",
	{"Add", "List", "Remove", "Rename", "Clear"} <= members(default_policy),
	True,
)

print("--- management daemon, removing and renaming models")


def saved_models(user):
	with open(paths_factory.user_model_path(user)) as handle:
		return json.load(handle)


async def managing():
	own = pwd.getpwuid(DAEMON).pw_name
	models_dir = os.path.join(WORK_DIR, "models")
	shutil.rmtree(models_dir, ignore_errors=True)
	os.makedirs(models_dir, mode=0o700)
	os.chmod(models_dir, 0o700)

	async def polkit(**kwargs):
		pass

	original = management_module.check_authorization
	management_module.check_authorization = polkit

	bus = Recorder({":1.9": DAEMON})
	interface = management_module.ManagementInterface(bus)

	async def call(member, signature, body):
		"""The reply of a method: its body, or the name of its error and its text"""
		bus.sent.clear()
		message = Message(
			destination="org.example.d", path="/p", interface="org.example.I", member=member,
			signature=signature, body=body, sender=":1.9", serial=1,
		)  # fmt: skip
		await getattr(interface, member.lower())(message)
		reply = bus.sent[0]
		if reply.message_type == MessageType.ERROR:
			return reply.error_name, reply.body[0]
		return reply.body

	async def models():
		"""The (id, label) of the models of the user"""
		listed = json.loads((await call("List", "", []))[0])
		return [(model["id"], model["label"]) for model in listed]

	def model(label):
		return json.dumps({"time": 1, "label": label, "data": [[0.1, 0.2]]})

	try:
		for label in ("first", "second", "third"):
			await call("Add", "s", [model(label)])
		check(
			"models get the next ids",
			await models(),
			[(0, "first"), (1, "second"), (2, "third")],
		)

		check(
			"rename",
			await call("Rename", "xsxs", [1, "second", 1, "Living room"]),
			[True],
		)
		check(
			"only the label changes",
			await models(),
			[(0, "first"), (1, "Living room"), (2, "third")],
		)
		check(
			"rename with a user",
			await call("Rename", "sxsxs", [own, 2, "third", 1, "Office"]),
			[True],
		)
		check(
			"rename with a user, the label",
			(await models())[2],
			(2, "Office"),
		)
		check(
			"the encodings are kept",
			saved_models(own)[1]["data"],
			[[0.1, 0.2]],
		)

		error, text = await call("Rename", "xsxs", [9, "x", 1, "y"])
		check("rename unknown id, error", error, management_module.RENAME_ERROR)
		check("rename unknown id, text", text, f"No model with ID 9 exists for {own}")
		error, text = await call("Rename", "xsxs", [1, "Living room", 1, "x" * 300])
		check("rename with a long label, error", error, management_module.RENAME_ERROR)
		check("rename with a long label, text", text, "Model label is too long")
		# The caller saw the models before another one was removed: the ids moved up
		stale = "Model {} has changed since the list was loaded, please reload the list"
		check(
			"rename with an old list",
			await call("Rename", "xsxs", [1, "second", 1, "x"]),
			(management_module.RENAME_ERROR, stale.format(1)),
		)
		check(
			"rename with another time",
			await call("Rename", "xsxs", [1, "Living room", 5, "x"]),
			(management_module.RENAME_ERROR, stale.format(1)),
		)
		check(
			"remove with an old list",
			await call("Remove", "xsx", [0, "wrong", 1]),
			(management_module.REMOVE_ERROR, stale.format(0)),
		)
		check(
			"remove with another time",
			await call("Remove", "xsx", [0, "first", 5]),
			(management_module.REMOVE_ERROR, stale.format(0)),
		)
		for name, label, text in (
			("an empty label", "", "Model label is empty"),
			("a control character", "a\x1bb", "Model label has invalid characters"),
			("a C1 control character", "a\x9bb", "Model label has invalid characters"),
			("a line break", "a\nb", "Model label has invalid characters"),
		):
			check(
				f"rename with {name}",
				await call("Rename", "xsxs", [1, "Living room", 1, label]),
				(management_module.RENAME_ERROR, text),
			)
			check(
				f"add with {name}",
				await call("Add", "s", [model(label)]),
				(management_module.ADD_ERROR, text),
			)
		check(
			"nothing changed by the failures",
			await models(),
			[(0, "first"), (1, "Living room"), (2, "Office")],
		)

		check("remove the first", await call("Remove", "xsx", [0, "first", 1]), [True])
		check(
			"the models behind it move up",
			await models(),
			[(0, "Living room"), (1, "Office")],
		)
		error, text = await call("Remove", "xsx", [5, "x", 1])
		check("remove unknown id, error", error, management_module.REMOVE_ERROR)
		check("remove unknown id, text", text, f"No model with ID 5 exists for {own}")
		check(
			"nothing changed by the failures, remove",
			await models(),
			[(0, "Living room"), (1, "Office")],
		)

		check(
			"remove the last one of the list",
			await call("Remove", "xsx", [1, "Office", 1]),
			[True],
		)
		check("the ones before it stay", await models(), [(0, "Living room")])
		check(
			"remove the last model",
			await call("Remove", "sxsx", [own, 0, "Living room", 1]),
			[True],
		)
		check(
			"the file is gone with the last model",
			os.path.exists(paths_factory.user_model_path(own)),
			False,
		)
		error, text = await call("Rename", "xsxs", [0, "x", 1, "y"])
		check("rename without models, error", error, management_module.RENAME_ERROR)
		check(
			"rename without models, text", text, f"No face model known for user {own}"
		)
		check(
			"a new model starts at 0 again",
			await call("Add", "s", [model("new")]),
			[True],
		)
		check("the id", await models(), [(0, "new")])

		# The same limits as the C++ daemon has
		good = {"time": 1, "label": "x", "data": [[0.1]]}
		for name, change, text in (
			("no time", {"time": None}, "Model has no valid time"),
			(
				"a time that is no number",
				{"time": float("nan")},
				"Model has no valid time",
			),
			("a time of 1e300", {"time": 1e300}, "Model has no valid time"),
			("a time of 2^63", {"time": 2**63}, "Model has no valid time"),
			("no data", {"data": None}, "Model has no valid data"),
			("text as encoding", {"data": [["a"]]}, "Model has no valid data"),
			("an encoding too long", {"data": [[1] * 513]}, "Model has no valid data"),
			(
				"too many encodings",
				{"data": [[1]] * 65},
				"Model has too many encodings",
			),
		):
			check(
				f"add with {name}",
				await call("Add", "s", [json.dumps({**good, **change})]),
				(management_module.ADD_ERROR, text),
			)
		await call("Add", "s", [json.dumps({**good, "extra": "unlimited"})])
		with open(paths_factory.user_model_path(own)) as handle:
			stored = json.load(handle)
		check(
			"other fields of a model are not stored",
			sorted(stored[-1]),
			["data", "id", "label", "time"],
		)
		for _ in range(70):
			last = await call("Add", "s", [json.dumps(good)])
		check(
			"too many models",
			last,
			(
				management_module.ADD_ERROR,
				"Too many face models, please remove one first",
			),
		)
		check("no more are stored", len(await models()), 64)
	finally:
		management_module.check_authorization = original


asyncio.run(managing())

print("--- the timeout a caller can ask for")


def asked_timeout(configured, value, limit):
	daemon = types.SimpleNamespace(auth_popup=False, timeout=configured)
	parse = auth_module.HowdyAuthenticator._parse_args
	return parse(daemon, [f"timeout={value}"], limit).timeout


check("a privileged caller: as asked", asked_timeout(4, 600, False), 600)
check("a privileged caller: no limit", asked_timeout(4, -1, False), sys.maxsize)
check("without privileges: at most 60s", asked_timeout(4, 600, True), 60)
check("without privileges: no limit is 60s", asked_timeout(4, -1, True), 60)
check("without privileges: shorter is fine", asked_timeout(4, 10, True), 10)
check("without privileges: the config allows more", asked_timeout(120, -1, True), 120)
check("without privileges: no limit in the config", asked_timeout(-1, 600, True), 600)

print("--- a rubber stamp that can not run")
from howdy import rubberstamps  # noqa: E402

rules = read_config(text="")
rules.read_dict({"rubberstamps": {"stamp_rules": "nod 1s failsafe"}})
# Without a camera the stamp fails with an error
broken = dict.fromkeys(("video_capture", "face_detector", "pose_predictor", "clahe"))
check(
	"it does not let the authentication pass",
	rubberstamps.execute(rules, lambda **kwargs: None, broken),
	False,
)
for name, rule in (
	("a rule that can not be read", "nod faildeadly"),
	("a stamp that is not installed", "nodd 5s faildeadly"),
):
	rules.read_dict({"rubberstamps": {"stamp_rules": rule}})
	check(
		f"{name} denies",
		rubberstamps.execute(rules, lambda **kwargs: None, broken),
		False,
	)

# All rules are read first, no stamp runs when a later line denies anyway
from howdy.rubberstamps.nod import nod  # noqa: E402

ran = []
original_run = nod.run
nod.run = lambda self: ran.append(self.options["min_distance"]) or True
for name, stamp_rules, expected in (
	("two valid rules pass", "nod 1s failsafe\nnod 1s failsafe min_distance=9", [6, 9]),
	("a later stamp that is not installed", "nod 1s failsafe\nnodd 1s failsafe", []),
	("an argument without =", "nod 1s failsafe min_distance", []),
	("an option the stamp does not have", "nod 1s failsafe min_directons=4", []),
	("the timeout as an argument", "nod 1s failsafe timeout=5", []),
	("a comment behind a rule", "nod 1s failsafe # nod", []),
	("a value that is no number", "nod 1s failsafe min_distance=far", []),
	("a timeout that is no number", "nod s failsafe", []),
	("a timeout with a unit that is not known", "nod 1x faildeadly", []),
):
	rules.read_dict({"rubberstamps": {"stamp_rules": stamp_rules}})
	ran.clear()
	passed = rubberstamps.execute(rules, lambda **kwargs: None, broken)
	check(name, (passed, ran), (bool(expected), expected))
rules.read_dict({"rubberstamps": {"stamp_rules": "nod 1s failsafe"}})
nod.run = lambda self: None
check(
	"a stamp without a result denies",
	rubberstamps.execute(rules, lambda **kwargs: None, broken),
	False,
)
nod.run = lambda self: self.options["failsafe"]
for mode, passed in (("failsafe", True), ("faildeadly", False), ("FailDeadly", False)):
	rules.read_dict({"rubberstamps": {"stamp_rules": "nod 1s " + mode}})
	check(
		"the mode " + mode,
		rubberstamps.execute(rules, lambda **kwargs: None, broken),
		passed,
	)
nod.run = original_run

check(
	"the units of a timeout",
	[rubberstamps.parse_timeout(t) for t in ("5", "5s", "2m", "1min", "1h", "1x", "m")],
	[5.0, 5.0, 120.0, 60.0, 3600.0, None, None],
)

print("--- the nod stamp with the eyes in the order of OpenVINO")


def still_face():
	"""A face that only trembles by less than a pixel. The corners of the eye on the
	left of the picture come first, dlib numbers them the other way around."""
	step = itertools.count()

	def predict(frame, face):
		shift = 0.3 * (next(step) % 2)
		xs = (140 + shift, 120 + shift, 180 + shift, 200 + shift, 160 + shift)
		return types.SimpleNamespace(
			part=lambda i: types.SimpleNamespace(x=xs[i], y=100 + shift)
		)

	return predict


stamp = nod()
stamp.options = {}
stamp.verbose = False
stamp.declare_config()
stamp.options.update(timeout=0.3, failsafe=True)
stamp._send_to_ui = lambda **kwargs: None
stamp.video_capture = types.SimpleNamespace(read_frame=lambda: (None, None))
stamp.clahe = types.SimpleNamespace(apply=lambda frame: frame)
stamp.face_detector = lambda frame, upsample: ["face"]
stamp.pose_predictor = still_face()
stamp.config = read_config(text="")
stamp.opencv = {}
started = time.monotonic()
check(
	"it is not taken for a nod",
	(stamp.run(), time.monotonic() - started >= 0.3),
	(False, True),
)


# The stamp turns its frames like the one the face was recognised in, with the CNN
# detector of dlib, which wraps its rectangles and finds turned faces as well
def nodding_face():
	step = itertools.count()

	def predict(frame, face):
		assert face == "face", face
		nose = 100 + 20 * (next(step) % 2)
		xs = (200, 180, 120, 140, 160)
		return types.SimpleNamespace(
			part=lambda i: types.SimpleNamespace(x=xs[i], y=nose)
		)

	return predict


def blinking_camera():
	"""An IR emitter that lights every second frame. A mark shows how a frame was
	turned."""
	step = itertools.count()

	def read_frame():
		frame = np.zeros((2, 4), np.uint8)
		if next(step) % 2 == 0:
			frame[0, 0] = 255
		return None, frame

	return types.SimpleNamespace(read_frame=read_frame)


for rotation, name, shape, mark in (
	(0, "not turned", (2, 4), (0, 0)),
	(3, "counterclockwise", (4, 2), (3, 0)),
	(4, "clockwise", (4, 2), (0, 1)),
):
	stamp.options.update(timeout=2, failsafe=True)
	stamp.opencv = dict(stamp.opencv, rotation=rotation)
	stamp.video_capture = blinking_camera()
	stamp.face_detector = lambda frame, upsample, shape=shape, mark=mark: (
		[types.SimpleNamespace(rect="face")]
		if frame.shape == shape and frame[mark] == 255
		else []
	)
	stamp.pose_predictor = nodding_face()
	stamp.sleep = lambda seconds: None
	check(f"blinking IR, the frames {name}: a nod is seen", stamp.run(), True)

print("--- rubber stamps that are enabled without rules")
check(
	"none runs",
	rubberstamps.execute(
		read_config(text="[rubberstamps]\nenabled = true\n"),
		lambda **kwargs: None,
		dict.fromkeys(("video_capture", "face_detector", "pose_predictor", "clahe")),
	),
	True,
)

print("--- the default config behind the config file")
config = read_config(text="[face_authentication]\ncertainty = 90\n")
check(
	"the file goes first, the rest is the one of the default config",
	(
		config.getfloat("face_authentication", "certainty"),
		config.getfloat("face_authentication", "texture_threshold"),
		config.get("video", "device_path"),
	),
	(90.0, 22.5, "none"),
)
check(
	"the frame rate is only set by the file",
	(
		config.has_option("video", "device_fps"),
		read_config(text="[video]\ndevice_fps = 15\n").getint("video", "device_fps"),
	),
	(False, 15),
)
check(
	"a file that is not there: the default config",
	read_config(f"{WORK_DIR}/no-such-config").getint("snapshots", "max_snapshots"),
	100,
)
from howdy.config_file import get_non_empty, get_optional_int  # noqa: E402

config = read_config(text="[video]\nopenvino_device =\n")
check(
	"an empty value: the default one",
	get_non_empty(config, "video", "openvino_device"),
	"GPU",
)
# The values of the C++ reader (INIReader), one that can not be read is the default one
config = read_config(
	text="[video]\nmax_height = 75%\nframe_width = 5abc\nframe_height = 010\n"
	"exposure =\nraw_black_level = abc\nforce_mjpeg = perhaps\ndevice_fps = x\n"
	"dark_threshold = .5\ndevice_path = /dev/%d\n"
	"[face_authentication]\ncertainty =\nuse_anti_spoof = y\nuse_cnn = ON\n"
)
check(
	"numbers are read like the C++ programs read them",
	[
		config.getfloat("video", "max_height"),
		config.getint("video", "frame_width"),
		config.getint("video", "frame_height"),
		config.getfloat("video", "dark_threshold"),
	],
	[75.0, 5, 8, 0.5],
)
check(
	"a number or a switch that can not be read: the default one",
	[
		config.getint("video", "exposure"),
		config.getint("video", "raw_black_level"),
		config.getboolean("video", "force_mjpeg"),
		config.getint("video", "device_fps", fallback=0),
		config.getfloat("face_authentication", "certainty"),
		config.getboolean("face_authentication", "use_anti_spoof"),
		config.getboolean("face_authentication", "use_cnn"),
	],
	[-1, 0, False, -1, 75.0, True, True],
)
check("a percent sign is a character", config.get("video", "device_path"), "/dev/%d")
# As INIReader reads them, see config_test.cc
config = read_config(
	text="[core]\ndisabled = false\ndisabled = true ; for now\nblacklist = alice\n"
	"blacklist = bob\n[RubberStamps]\nenabled = true ; with the nod\n"
	"stamp_rules =\n\tnod 5s failsafe ; nod\nstamp_rules = hotkey 5s failsafe\n"
	"[Video]\nframe_width = 100\nframe_width = 0x20\ndevice_path = /dev/video2 ; ir\n"
)
check(
	"a comment behind a value and capitals in a section",
	(
		config.getboolean("rubberstamps", "enabled"),
		config.get("video", "device_path"),
	),
	(True, "/dev/video2"),
)
check(
	"twice: the last one counts",
	(config.getboolean("core", "disabled"), config.getint("video", "frame_width")),
	(True, 32),
)
check(
	"a list takes all of its lines",
	[
		config.get("core", "blacklist").split(),
		config.get("rubberstamps", "stamp_rules").split("\n"),
	],
	[["alice", "bob"], ["", "nod 5s failsafe", "hotkey 5s failsafe"]],
)
config = read_config(
	text="[rubberstamps]\nenabled = true\nenabled =\n"
	"[video]\ndevice_path = /dev/video2\ndevice_path =\n"
)
check(
	"twice, the last one empty: as in C++",
	(
		config.getboolean("rubberstamps", "enabled"),
		config.get("video", "device_path"),
	),
	(False, ""),
)
from howdy.config_file import option_lines  # noqa: E402

lines = [
	"[Core]\n",
	"  Disabled=true\n",
	"blacklist = a\n",
	"  disabled = in the list\n",
	"# disabled = no\n",
	"disabled : false\n",
	"[video]\n",
	"disabled = true\n",
]
check(
	"howdy set finds the lines that are read",
	(
		list(option_lines(lines, "CORE", "disabled")),
		len(list(option_lines(lines, "", "disabled"))),
	),
	([(1, "core"), (5, "core")], 3),
)
check(
	"brightness is read like the C++ programs read it",
	[
		get_optional_int(
			read_config(text=f"[video]\nbrightness = {value}\n"), "video", "brightness"
		)
		for value in ("", "50", "0", "-5", "0x20", "010", "auto", "50%", "09", "9" * 20)
	],
	[None, 50, 0, -5, 32, 8, None, None, None, None],
)

# Every option that is read has to be in the default config, else it is empty or off
# without anybody noticing, and howdy set does not find it
read = re.compile(r'\b(?:get\w*)\(\s*(?:"(\w+)"|(fa)),\s*"(\w+)"')
howdy_dir = os.path.abspath(os.path.join(SOURCE_DIR, "..", ".."))
sources = [
	os.path.join(howdy_dir, "src"),
	os.path.join(howdy_dir, "..", "howdy-gtk", "src"),
]
options = set()
for top in sources:
	for folder, _, names in os.walk(top):
		for name in names:
			if name.endswith((".cc", ".hh", ".py")):
				with open(os.path.join(folder, name)) as handle:
					for match in read.finditer(handle.read()):
						section = match[1] or "face_authentication"
						options.add((section, match[3]))
defaults = read_config(text="")
check("the options of the code are found", len(options) > 50, True)
check(
	"each of them is in the default config",
	sorted(
		option
		for option in options
		if not defaults.has_option(*option) and option != ("video", "device_fps")
	),
	[],
)

print("--- durations of the config")


def seconds(text):
	try:
		return auth_module.str_to_seconds(text)
	except ValueError:
		return "refused"


check(
	"the documented units",
	[seconds(t) for t in ("-1", "30", "4s", "2 m", "30 min", "1H", "7 days")],
	[-1, 30, 4, 120, 1800, 3600, 604800],
)
check(
	"others are not read as seconds",
	[seconds(t) for t in ("2w", "7 d x", "1.5h", "", "d")],
	["refused"] * 5,
)

print("--- the daemon loads a changed config")
daemon = object.__new__(auth_module.HowdyAuthenticator)
loaded = []
daemon.__dict__.update(
	_models_lock=threading.Lock(),
	_model_options=None,
	_config_loaded=None,
	_initialized=False,
	_prune_snapshots=lambda: None,
	_initialize_models=lambda: loaded.append(daemon.use_cnn),
	_initialize_checks=lambda: None,
)


daemon._load(b"[face_authentication]\n", at_start=True)
check("models that are kept are loaded at the start", len(loaded), 1)
loaded.clear()
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False)
daemon._load(b"[face_authentication]\nunload_models_after = 30s\n", at_start=True)
check("others are not loaded at the start", (loaded, daemon._unloaded), ([], True))
check("the first request loads the models", (daemon._load_if_needed(False), len(loaded), daemon._unloaded), (True, 1, False))
loaded.clear()
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False)
daemon._load(b"[face_authentication]\nunload_models_after = 30s\npreload_models = always\n", at_start=True)
check("with preload_models they are loaded at the start too", (len(loaded), daemon._unloaded), (1, False))
loaded.clear()


daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False, _first_start=True)
daemon._load(b"[face_authentication]\nunload_models_after = 30s\n", at_start=True)
check("the first start since the boot loads them without preload_models", (len(loaded), daemon._unloaded), (1, False))
loaded.clear()
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False)
daemon._load(b"[face_authentication]\nunload_models_after = 30s\npreload_models = Never\n", at_start=True)
check("with preload_models = never not even the first start loads them", (loaded, daemon._unloaded), ([], True))
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False, preload_until=0.0)
before = time.monotonic()
daemon._load(b"[face_authentication]\nunload_models_after = 30s\npreload_for = 10min\n", at_start=True)
check("preload_for says until when they are kept", 599 < daemon.preload_until - before < 602, True)
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False, preload_until=0.0)
daemon._load(b"[face_authentication]\nunload_models_after = 30s\npreload_models = always\npreload_for = -1\n", at_start=True)
check("preload_for = -1 keeps them until the first authentication", daemon.preload_until, float("inf"))
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False, preload_until=0.0)
daemon._load(b"[face_authentication]\nunload_models_after = 30s\npreload_models = always\npreload_for = -10min\n", at_start=True)
check("another negative preload_for counts as none", (daemon.preload_for, daemon.preload_until), (None, 0.0))
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False, preload_until=0.0)
daemon._load(b"[face_authentication]\nunload_models_after = 30s\npreload_models = always\npreload_for = 10 mn\n", at_start=True)
check("so does one that can not be read, the daemon starts", (daemon.preload_for, daemon.preload_until), (None, 0.0))
loaded.clear()
del daemon._first_start

with tempfile.TemporaryDirectory() as runtime_directory:
	with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": runtime_directory}):
		check(
			"only one start since the boot is the first one",
			[auth_module.first_start_since_boot() for _ in range(2)],
			[True, False],
		)
	with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": f"{runtime_directory}/gone"}):
		check("without a place to note it no start is the first one", auth_module.first_start_since_boot(), False)


def failing_preload(config):
	"""What is left of a start whose models can not be loaded"""

	def fail():
		# As _initialize_models() does for a model that can not be loaded
		sys.exit(1)

	load = daemon._initialize_models
	daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False, _unloaded=False)
	daemon.face_detector = None
	daemon._initialize_models = fail
	try:
		daemon._load(config, at_start=True)
	except SystemExit:
		return "raised"
	finally:
		daemon._initialize_models = load
	return daemon._initialized, daemon._unloaded


check(
	"a failed preload leaves the models to the first request",
	failing_preload(b"[face_authentication]\nunload_models_after = 30s\npreload_models = always\n"),
	(True, True),
)
check("models that are kept have to load at the start", failing_preload(b"[face_authentication]\n"), "raised")


def unloads_after_start(**kept):
	"""How often the models go after the start of the daemon, without any request"""
	unloaded = []
	stand_in = types.SimpleNamespace(unload_after=0, unload_models=lambda: unloaded.append(True), **kept)
	with mock.patch.object(auth_module, "HowdyAuthenticator", lambda ui: stand_in):
		interface = auth_module.AuthenticationInterface(None, None)
	time.sleep(0.3)
	interface.executor.shutdown()
	return len(unloaded)


check("preloaded models are unloaded without a request", unloads_after_start(), 1)
check("not while they are kept until the first authentication", unloads_after_start(preload_until=float("inf")), 0)


def first_unload(at_start, **kept):
	"""In how many seconds the models are to be unloaded, with unload_models_after = 30s"""
	interface = object.__new__(auth_module.AuthenticationInterface)
	interface.__dict__.update(
		unload_timer=None,
		authenticator=types.SimpleNamespace(unload_after=30, **kept),
		executor=types.SimpleNamespace(submit=None),
		_unload_models=None,
	)
	interface._unload_later(at_start=at_start)
	interface.unload_timer.cancel()
	return round(interface.unload_at - time.monotonic())


check("a shorter preload_for counts at the start", first_unload(True, preload_until=time.monotonic() + 5), 5)
check("after a scan within it unload_models_after counts", first_unload(False, preload_until=time.monotonic() + 5), 30)
check("a longer one is not ended by a scan", first_unload(False, preload_until=time.monotonic() + 90), 90)
check("without preload_for it is unload_models_after", first_unload(True, preload_until=0.0), 30)
daemon.__dict__.update(_model_options=None, _config_loaded=None, _initialized=False)


def request():
	"""What a request does with the config"""
	return daemon._load_if_needed(daemon.preview("nobody-here").config_changed)


def write_config(text):
	path = auth_module.paths_factory.config_file_path()
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "w") as handle:
		handle.write("[face_authentication]\n" + text)


write_config("certainty = 75\n")
check("the first load", (request(), loaded), (True, [False]))
before = daemon.certainty
write_config("certainty = 99\n")
check(
	"another certainty, the same models",
	(request(), daemon.certainty != before, loaded),
	(True, True, [False]),
)
write_config("use_cnn = true\n")
check(
	"another detector, new models",
	(request(), loaded),
	(True, [False, True]),
)
check(
	"an unchanged file is not loaded again",
	(request(), loaded),
	(True, [False, True]),
)
write_config("timeout = 2w\n")
check("a value that can't be read", request(), False)
check("and the next time", request(), False)
check(
	"a user without a model is told so all the same",
	daemon.preview("nobody-here").has_face_model,
	False,
)
write_config("use_cnn = true\n")
check(
	"the repaired config",
	(request(), loaded),
	(True, [False, True, True]),
)
write_config("use_cnn = true\ntimeout =\nstart_cooldown =\n")
check(
	"empty durations: the default ones",
	(request(), daemon.timeout, daemon.start_cooldown),
	(True, 4, 2),
)
# While an editor writes the file in place it is empty for a moment
open(auth_module.paths_factory.config_file_path(), "w").close()
check(
	"an empty config keeps the settings",
	(request(), daemon.use_cnn, loaded),
	(True, True, [False, True, True]),
)
daemon._initialized = False
check("without settings it is not enough", request(), False)

print("--- howdy set replaces a value on several lines")
CONFIG = os.path.join(WORK_DIR, "etc", "config.ini")
os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
with open(CONFIG, "w") as handle:
	handle.write(
		"[rubberstamps]\nstamp_rules =\n\tnod 5s failsafe\n\n# a comment\n"
		"\tnod 6s failsafe\n\n[debug]\nend_report = false\n"
	)
original_geteuid, os.geteuid = os.geteuid, lambda: 0
builtins.howdy_args = types.SimpleNamespace(
	arguments=["stamp_rules", "hotkey 10s faildeadly"]
)
try:
	importlib.import_module("howdy.cli.set")
finally:
	os.geteuid = original_geteuid
with open(CONFIG) as handle:
	check(
		"the old rules are gone",
		handle.read(),
		"[rubberstamps]\nstamp_rules = hotkey 10s faildeadly\n\n# a comment\n\n[debug]\n"
		"end_report = false\n",
	)

print("--- howdy set takes one value")
with open(CONFIG, "w") as handle:
	handle.write("[core]\nblacklist =\n")
sys.modules.pop("howdy.cli.set", None)
original_geteuid, os.geteuid = os.geteuid, lambda: 0
builtins.howdy_args = types.SimpleNamespace(arguments=["blacklist", "alice,", "bob"])
try:
	importlib.import_module("howdy.cli.set")
	code = 0
except SystemExit as exc:
	code = exc.code
finally:
	os.geteuid = original_geteuid
with open(CONFIG) as handle:
	check(
		"a value that is not in quotes is refused",
		(code, handle.read()),
		(1, "[core]\nblacklist =\n"),
	)

print("--- howdy set and values over several lines")


def set_on(text, *arguments):
	"""(exit code, the config file afterwards) of howdy set"""
	with open(CONFIG, "w") as handle:
		handle.write(text)
	sys.modules.pop("howdy.cli.set", None)
	original_geteuid, os.geteuid = os.geteuid, lambda: 0
	builtins.howdy_args = types.SimpleNamespace(arguments=list(arguments))
	try:
		importlib.import_module("howdy.cli.set")
		code = 0
	except SystemExit as exc:
		code = exc.code
	finally:
		os.geteuid = original_geteuid
	with open(CONFIG) as handle:
		return code, handle.read()


LISTED = "[core]\nquiet = false\nblacklist =\n"
for name, value in (
	("quiet", "true\n\tindented"),
	("quiet", "true\rdisabled = true"),
	("blacklist", "alice\ndisabled = true"),
	("blacklist", "\n\talice\n[core]"),
	("blacklist", "alice\rdisabled = true"),
):
	check(f"refused: {name} {value!r}", set_on(LISTED, name, value), (1, LISTED))
check(
	"a list over indented lines",
	set_on(LISTED, "blacklist", "\n\talice\n\n\tbob"),
	(0, "[core]\nquiet = false\nblacklist = \n\talice\n\n\tbob\n"),
)

print("--- several people in the picture (Python daemon)")


class Face:
	"""The rectangle of a face, as the daemon uses it, in one of several places"""

	def __init__(self, person, place=None, step=0):
		self.person = person
		self.place = person if place is None else place
		self.step = step

	def center(self):
		return self.place

	def contains(self, point):
		return point == self.place


class Movement(anti_spoof_core.AbstractMicroMotionDetector):
	"""The movement of the nose, which is further to the right in another place"""

	def __call__(self, face):
		x = 100 * face.place + face.step
		eyes = [(x - 20, 50), (x - 10, 50), (x + 10, 50), (x + 20, 50)]
		return self._calculate_displacement(np.array([*eyes, (x, 70)], np.float32))


def authentication(people, faces, **settings):
	"""What the Python daemon answers a user who has the models of these people, when
	faces(frame number) are in the picture. The encodings of the two people are far
	from each other."""
	vectors = {0: np.eye(128)[0], 1: np.eye(128)[1]}
	path = management_module.paths_factory.user_model_path("crowd")
	os.makedirs(os.path.dirname(path), exist_ok=True)
	os.chmod(os.path.dirname(path), 0o700)
	data = [list(vectors[person] * 0.9) for person in people]
	with open(path, "w") as handle:
		json.dump([{"id": 0, "time": 0, "label": "a", "data": data}], handle)
	os.chmod(path, 0o600)

	daemon = object.__new__(auth_module.HowdyAuthenticator)
	picture = np.random.default_rng(1).integers(60, 200, (240, 320), np.uint8)
	frames = itertools.count()
	daemon.__dict__.update(
		config=read_config(text=""),
		video_capture=types.SimpleNamespace(
			internal=types.SimpleNamespace(get=lambda _: 240),
			read_frame=lambda: (np.dstack([picture] * 3), picture.copy()),
		),
		ui_uid=None,
		use_openvino=False,
		use_cnn=False,
		face_detector=lambda frame, upsample: faces(next(frames)),
		pose_predictor=lambda frame, face: face,
		face_encoder=types.SimpleNamespace(
			compute_face_descriptor=lambda frame, face, jitters: vectors[face.person]
		),
		similarity_detector=None,
		identical_threshold=0.9975,
		sudden_change_threshold=0.9,
		certainty=0.5,
		confirmations=2,
		micromotion_detector=None,
		micromotion_detection_buffer_size=8,
		micromotion_threshold=0.03,
		texture_detector=None,
		texture_detection_buffer_size=5,
		spoof_detector=None,
		spoof_detector_flir=None,
		save_failed=False,
		save_successful=False,
		dark_threshold=60,
		rotate=0,
	)
	daemon.__dict__.update(settings)
	return daemon._authenticate(
		"crowd",
		auth_module.Args(auth_popup=False, timeout=0.5),
		threading.Event(),
		auth_module.Timeout(time.monotonic() + 5),
	)


for person in (0, 1):
	similarity = anti_spoof_core.SimilarityDetector()
	similarity.init(8)
	check(
		f"person {person} of two logs in",
		authentication(
			[person], lambda n: [Face(0), Face(1)], similarity_detector=similarity
		),
		auth_module.HowdyStatus.Success,
	)


def with_movement(faces):
	movement = Movement()
	movement.init(8)
	return authentication([0], faces, micromotion_detector=movement)


check(
	"a face that moves is let in",
	with_movement(lambda n: [Face(0, step=3 * (n % 4))]),
	auth_module.HowdyStatus.Success,
)


def turned(step):
	"""rotate = 1: the face is somewhere else in each of the three ways a frame is
	turned, step(n) says how it moves"""

	def faces(call):
		frame = call + 1
		return [Face(0, place=frame % 3, step=step(call))]

	movement = Movement()
	movement.init(8)
	return authentication([0], faces, micromotion_detector=movement, rotate=1)


check(
	"rotate = 1: a face that moves is let in",
	turned(lambda n: 3 * ((n // 3) % 4)),
	auth_module.HowdyStatus.Success,
)
check(
	"rotate = 1: a still face is not, wherever the turned frames show it",
	turned(lambda n: 0),
	auth_module.HowdyStatus.Timeout,
)
# Two still pictures of the user that take turns, five frames each
check(
	"two still pictures in two places are no movement",
	with_movement(lambda n: [Face(0, place=(n // 5) % 2)]),
	auth_module.HowdyStatus.Timeout,
)


class Outside(anti_spoof_core.TextureDetector):
	"""A face outside of the picture has no texture"""

	def __call__(self, frame, face):
		return None


try:
	result = authentication(
		[0],
		lambda n: [Face(0)],
		texture_detector=Outside(),
		texture_threshold=22.5,
	)
except TypeError:
	result = "TypeError"
check(
	"a face without a texture is not taken",
	result,
	auth_module.HowdyStatus.Timeout,
)

print("--- an error of the face recognition")


def failed_authentication(used):
	"""(status, whether the settings stay loaded, the models) of an authentication that
	fails with an error, used says whether it has come to the face recognition"""
	daemon = object.__new__(auth_module.HowdyAuthenticator)

	def fail(*args):
		daemon._models_used = used
		raise RuntimeError("the device is lost")

	daemon.__dict__.update(
		_camera_lock=threading.Lock(),
		_models_lock=threading.Lock(),
		_initialized=True,
		_model_options="loaded",
		_load_if_needed=lambda changed: True,
		_has_encodings=lambda username, sizes: True,
		_encoding_size=lambda: 128,
		_parse_args=lambda args, limit: auth_module.Args(auth_popup=False, timeout=1),
		_authenticate=fail,
		config=None,
		video_capture=None,
		ui_uid=None,
		micromotion_detector=None,
		texture_detector=None,
		similarity_detector=None,
	)
	original = auth_module.VideoCapture
	auth_module.VideoCapture = lambda config: types.SimpleNamespace(
		release=lambda: None
	)
	try:
		status = daemon.authenticate(
			"someone", [], threading.Event(), auth_module.Timeout(time.monotonic() + 60)
		)
	finally:
		auth_module.VideoCapture = original
	return status, daemon._initialized, daemon._model_options


def ended_before_the_camera():
	"""(status, whether the camera was opened) for a client whose process is gone"""
	daemon = object.__new__(auth_module.HowdyAuthenticator)
	daemon.__dict__.update(_camera_lock=threading.Lock())
	timeout = auth_module.Timeout(0)
	timeout.process_ended = lambda: True
	opened = []
	original = auth_module.VideoCapture
	auth_module.VideoCapture = opened.append
	try:
		status = daemon.authenticate("someone", [], threading.Event(), timeout)
	finally:
		auth_module.VideoCapture = original
	return status, bool(opened)


check(
	"the client's process has ended: the camera stays closed",
	ended_before_the_camera(),
	(auth_module.HowdyStatus.Cancelled, False),
)

check(
	"the models are loaded anew",
	failed_authentication(True),
	(auth_module.HowdyStatus.Error, False, None),
)
check(
	"not after an error before it",
	failed_authentication(False),
	(auth_module.HowdyStatus.Error, True, "loaded"),
)

print("--- the CNN detector of dlib in a process of its own")
CNN_MODEL = os.path.join(
	os.environ.get("DLIB_DATA_DIR", "/usr/local/share/howdy/dlib-models"),
	"mmod_human_face_detector.dat",
)
try:
	import dlib as real_dlib
except ImportError:
	real_dlib = None


def longest_pause(call):
	"""The longest time another thread of Python is held up while call runs, and the
	time the call takes, in seconds"""
	ticks = []
	done = threading.Event()

	def tick():
		while not done.wait(0.005):
			ticks.append(time.monotonic())

	ticker = threading.Thread(target=tick)
	ticker.start()
	time.sleep(0.05)
	start = time.monotonic()
	call()
	end = time.monotonic()
	done.set()
	ticker.join()
	inside = [start] + [at for at in ticks if start < at < end] + [end]
	return max(b - a for a, b in zip(inside, inside[1:])), end - start


if real_dlib is None or not os.path.isfile(CNN_MODEL):
	print("SKIP  dlib or its CNN model is not there")
else:
	import cv2

	from howdy import cnn_process

	detector = cnn_process.CnnDetector(CNN_MODEL)
	direct = real_dlib.cnn_face_detection_model_v1(CNN_MODEL)
	frame = np.random.default_rng(1).integers(0, 255, (240, 320), np.uint8)
	pictures = os.environ.get("HOWDY_TEST_IMAGE_DIR")
	if pictures:
		picture = cv2.imread(os.path.join(pictures, "2008_002079.jpg"), 0)
		if picture is not None:
			frame = cv2.resize(picture, None, fx=0.5, fy=0.5)

	def found(detect, image):
		return [
			(f.rect.left(), f.rect.top(), f.rect.right(), f.rect.bottom())
			for f in detect(image, 1)
		]

	check(
		"the same faces as in this process",
		found(detector, frame),
		found(direct, frame),
	)
	color = np.dstack([frame] * 3)
	check("and in a color image", found(detector, color), found(direct, color))
	pause, took = longest_pause(lambda: detector(frame, 1))
	check("other threads go on meanwhile", pause < max(took / 2, 0.1), True)
	detector.process.kill()
	detector.process.wait()
	check(
		"a process that has died is replaced",
		found(detector, frame),
		found(direct, frame),
	)
	process = detector.process
	detector.close()
	check("closed: the process has ended", process.returncode, 0)
	try:
		cnn_process.CnnDetector(CNN_MODEL + ".missing")
		outcome = "no error"
	except RuntimeError:
		outcome = "an error"
	check("a model that can not be loaded", outcome, "an error")

# Without a picture with a face both find nothing above: what goes to the process and comes
# back is checked with a dlib in it that tells what it got
FAKE_DLIB = """
import os, runpy, sys, types

script, marker = sys.argv[1:3]
sys.argv = [script, sys.argv[3]]


class Rect:
	def __init__(self, *corners):
		self.corners = corners

	def left(self):
		return self.corners[0]

	def top(self):
		return self.corners[1]

	def right(self):
		return self.corners[2]

	def bottom(self):
		return self.corners[3]


def detector(image, upsample):
	# Ends once in the middle of a frame, as long as the marker is there
	if os.path.exists(marker):
		if os.path.getsize(marker) == 0:
			os.remove(marker)
		os._exit(1)
	first = Rect(image.shape[1], image.shape[0], int(image.sum()), upsample)
	return [
		types.SimpleNamespace(rect=first, confidence=0.5),
		types.SimpleNamespace(rect=Rect(-4, -3, -2, image.ndim), confidence=1.5),
	]


sys.modules["dlib"] = types.SimpleNamespace(
	cnn_face_detection_model_v1=lambda model: detector
)
runpy.run_path(script, run_name="__main__")
"""


# This process gets a stand-in too, so that it runs without dlib (as in the CI)
class Rectangle:
	def __init__(self, left, top, right, bottom):
		self.corners = left, top, right, bottom

	def left(self):
		return self.corners[0]

	def top(self):
		return self.corners[1]

	def right(self):
		return self.corners[2]

	def bottom(self):
		return self.corners[3]


print("--- what goes to the process of the CNN detector and comes back")
from howdy import cnn_process  # noqa: E402

MARKER = os.path.join(WORK_DIR, "detector-ends")
popen = subprocess.Popen


def with_fake_dlib(command, **options):
	python, isolated, script, model = command
	return popen([python, isolated, "-c", FAKE_DLIB, script, MARKER, model], **options)


def answers(image, upsample):
	return [
		(
			f.rect.left(),
			f.rect.top(),
			f.rect.right(),
			f.rect.bottom(),
			f.confidence,
		)
		for f in detector(image, upsample)
	]


def outcome():
	try:
		return answers(gray, 1)
	except RuntimeError:
		return "an error"


gray = np.arange(12, dtype=np.uint8).reshape(3, 4)
expected = [(4, 3, 66, 1, 0.5), (-4, -3, -2, 2, 1.5)]
installed_dlib = sys.modules.get("dlib")
sys.modules["dlib"] = types.SimpleNamespace(rectangle=Rectangle)
cnn_process.subprocess.Popen = with_fake_dlib
try:
	detector = cnn_process.CnnDetector("model")
	check("a gray image and the faces", answers(gray, 1), expected)
	check(
		"a color image that is a view",
		answers(np.dstack([gray] * 3)[:, ::-1], 2),
		[(4, 3, 198, 2, 0.5), (-4, -3, -2, 3, 1.5)],
	)
	with open(MARKER, "w"):
		pass
	check("ends during a frame: a new one gets it", outcome(), expected)
	# With something in it the marker stays, every process ends
	with open(MARKER, "w") as marker_file:
		marker_file.write("always")
	check("ends every time: an error", outcome(), "an error")
	os.remove(MARKER)
	check("and the next frame is looked at again", outcome(), expected)
	detector.close()
finally:
	cnn_process.subprocess.Popen = popen
	del sys.modules["dlib"]
	if installed_dlib is not None:
		sys.modules["dlib"] = installed_dlib

print("--- howdy add with the CNN detector of dlib")

from howdy import enroll_capture  # noqa: E402


class Window:
	"""The main loop of GLib, which only calls what updates the window"""

	update = None

	def run(self):
		while Window.update():
			time.sleep(0.005)

	def quit(self):
		pass


def add_timeout(milliseconds, update):
	Window.update = update


gi = mock.MagicMock()
gi.repository.GLib.MainLoop = Window
gi.repository.GLib.timeout_add = add_timeout
gi.repository.GLib.SOURCE_REMOVE = False
gi.repository.GLib.SOURCE_CONTINUE = True
rectangle = types.SimpleNamespace(
	left=lambda: 10, right=lambda: 90, top=lambda: 10, bottom=lambda: 90
)
picture = np.random.default_rng(1).integers(60, 200, (240, 320), np.uint8)
with mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": gi.repository}):
	try:
		result = enroll_capture.capture_guided_samples(
			say=lambda line: None,
			use_cnn=True,
			use_openvino=False,
			face_encoder=types.SimpleNamespace(
				compute_face_descriptor=lambda frame, shape, jitters: [0.5, 0.25]
			),
			# The CNN detector wraps the rectangle
			face_detector=lambda frame, upsample: [
				types.SimpleNamespace(rect=rectangle)
			],
			video_capture=types.SimpleNamespace(
				read_frame=lambda: (np.dstack([picture] * 3), picture.copy())
			),
			pose_predictor=lambda frame, face: face,
			dark_threshold=60,
			dialog=mock.MagicMock(),
			settle_seconds=0,
			hint_seconds=0,
			init_wait_seconds=0,
			end_wait_seconds=0,
			# The same frame again and again
			identical_threshold=2,
		)
	except Exception as exc:
		result = repr(exc)
check("a model is recorded", result, [[0.5, 0.25]] * 13)

print("--- howdy add keeps the samples of a step alike")
BASE, FIRST, SECOND = [1, 0, 0], [1, 0.2, 0], [1, 0.2, 0.2]
# One like nothing else, and one like the start but not like FIRST
OTHER, ODD = [0, 0, 1], [1, -0.4, 0]
# Less like the start than sudden_change_threshold
TURNED, TURNED_MORE = [1, 0.65, 0], [1, 0.65, 0.2]


def one_step(
	frames,
	detector=lambda frame, upsample: [rectangle],
	read=lambda: picture,
	**thresholds,
):
	"""The samples of a model with one step, and what was said, if the encoder sees
	these faces one after the other"""
	seen = iter(frames)
	said = []
	with mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": gi.repository}):
		try:
			samples = enroll_capture.capture_guided_samples(
				say=said.append,
				use_cnn=False,
				use_openvino=True,
				face_encoder=types.SimpleNamespace(
					encode=lambda frame, face: np.array(next(seen))
				),
				face_detector=detector,
				video_capture=types.SimpleNamespace(
					read_frame=lambda: (lambda gray: (np.dstack([gray] * 3), gray))(
						read().copy()
					)
				),
				pose_predictor=lambda frame, face: face,
				dark_threshold=60,
				dialog=mock.MagicMock(),
				steps=["a step"],
				settle_seconds=0,
				hint_seconds=0,
				init_wait_seconds=0,
				end_wait_seconds=0,
				**thresholds,
			)
		except Exception as exc:
			return repr(exc), said
	return samples, said


# The frontal sample, then what the step sees: a first sample, the same again, an
# unlike one and a second sample
result, said = one_step([BASE, FIRST, FIRST, OTHER, SECOND])
check("neither the same again nor an unlike one", result, [BASE, FIRST, SECOND])
check("a step that takes long says to move", any("Move" in s for s in said), True)
check(
	"a turned head is taken",
	one_step([BASE, TURNED, TURNED_MORE])[0],
	[BASE, TURNED, TURNED_MORE],
)
said = one_step([BASE, FIRST] + [OTHER] * 4 + [SECOND])[1]
check("frames that are too different say so", any("less" in s for s in said), True)
# The face is there for the frontal sample, then gone for a few frames
looks = iter([1, 0, 0, 0])
said = one_step(
	[BASE, FIRST, SECOND],
	detector=lambda frame, upsample: [rectangle] * next(looks, 1),
)[1]
check("frames without a face say so", any("in view" in s for s in said), True)
# Bright for the frontal sample, then a few frames that are black or too dark (a quarter
# of the picture is lit)
dim = np.zeros_like(picture)
dim[:, :80] = picture[:, :80]
for what, frame, hint in (
	("dark frames", dim, "Too dark"),
	("black frames", np.zeros_like(picture), "IR emitter"),
):
	lit = iter([True, False, False, False])
	said = one_step(
		[BASE, FIRST, SECOND],
		read=lambda: picture if next(lit, True) else frame,
	)[1]
	check(f"{what} say so", [any(h in s for s in said) for h in (hint,)], [True])
check(
	"a request to stop cancels the capture",
	one_step([BASE, FIRST, SECOND], stop_requested=lambda: True)[0].partition("(")[0],
	"EnrollCancelled",
)
check(
	"a duplicate of an earlier step is a sample",
	one_step([BASE, BASE, SECOND])[0],
	[BASE, BASE, SECOND],
)
# The first sample of the step is the odd one: five that disagree replace it
check(
	"a wrong first sample of a step is dropped",
	one_step([BASE, ODD] + [FIRST] * 6 + [SECOND])[0],
	[BASE, FIRST, SECOND],
)
check(
	"thresholds that would block the enrollment are not taken that far",
	one_step(
		[BASE, FIRST, SECOND], identical_threshold=0.5, sudden_change_threshold=0.999
	)[0],
	[BASE, FIRST, SECOND],
)

print("--- a rubber stamp looks after the popup and the one who waits")

from howdy import howdy_popup_interface as popup_module  # noqa: E402

alive = []
stamp = rubberstamps.RubberStamp()
stamp.keep_alive = lambda: alive.append(True)
stamp.sleep(0.35)
check("it keeps the popup alive while it sleeps", len(alive) >= 4, True)


def stops(**attributes):
	"""Whether a sleep of 5 seconds ends early with these attributes of the stamp"""
	instance = rubberstamps.RubberStamp()
	for name, value in attributes.items():
		setattr(instance, name, value)
	started = time.monotonic()
	try:
		instance.sleep(5)
	except rubberstamps.StampCancelled:
		return time.monotonic() - started < 1
	return False


check("it stops when nobody waits any more", stops(abandoned=lambda: True), True)
gone_at = time.monotonic() + 0.2
check(
	"also in the middle of a sleep",
	stops(abandoned=lambda: time.monotonic() > gone_at, cancel_event=threading.Event()),
	True,
)

popup = popup_module.UIInterface()
sent = []
popup.UpdateMessage = lambda uid, message: sent.append(message)
popup.keep_alive(1)
check("no sign of life without a popup", sent, [])
# Without a bus the signal goes nowhere, what the popup shows is remembered
popup.Show(1, "hello")
popup.keep_alive(1)
check("none right after a signal", sent, [])
time.sleep(popup_module.POPUP_KEEPALIVE + 0.05)
popup.keep_alive(1)
popup.keep_alive(1)
check("after a pause the text once more", sent, ["hello"])
popup.update_message(1, "nod")
time.sleep(popup_module.POPUP_KEEPALIVE + 0.05)
popup.keep_alive(1)
check("with the text it shows now", sent, ["hello", "nod", "nod"])
popup.Close(1)
time.sleep(popup_module.POPUP_KEEPALIVE + 0.05)
popup.keep_alive(1)
check("none after the popup was closed", len(sent), 3)

print("--- the still picture is not seen in a single comparison")
from howdy.anti_spoof_core import SimilarityDetector  # noqa: E402


def stale(buffer_size, frames):
	detector = SimilarityDetector()
	detector.init(buffer_size)
	return [detector([1.0, 2.0, 3.0])[1] for _ in range(frames)]


check("two comparisons are needed", stale(8, 4), [False, False, True, True])
check("a window of one comparison needs that one", stale(2, 3), [False, True, True])

print("--- the Python cli started with sudo")


def cli_version(**environment):
	"""What `howdy version` says to root, with these variables set"""
	env = {
		k: v
		for k, v in os.environ.items()
		if k not in ("SUDO_USER", "DOAS_USER", "PKEXEC_UID")
	}
	env.update(LOGNAME="root", USER="root", **environment)
	code = (
		"import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
		"runpy.run_module('howdy.cli', run_name='__main__')"
	)
	return subprocess.run(
		[
			sys.executable,
			"-I",
			"-c",
			code,
			os.path.join(WORK_DIR, "pyhowdy"),
			"version",
		],
		env=env,
		capture_output=True,
		text=True,
	).stdout.strip()


check("root alone is refused", "as root" in cli_version(), True)
check("sudo acts for its user", cli_version(SUDO_USER="nobody"), "Howdy test")
check("doas too", cli_version(DOAS_USER="nobody"), "Howdy test")
check("sudo of root is still root", "as root" in cli_version(SUDO_USER="root"), True)

print("--- the models can not be listed")


async def no_list(bus):
	raise RuntimeError("Face model file is invalid")


async def allowed(**kwargs):
	pass


class ListBus:
	def __init__(self, **kwargs):
		pass

	async def connect(self):
		return self

	def disconnect(self):
		pass


for name in ("remove", "rename"):
	command = importlib.import_module(f"howdy.cli.{name}")
	command.list_models = no_list
	command.check_authorization = allowed
	command.MessageBus = ListBus
	builtins.howdy_args = types.SimpleNamespace(
		user="nobody", arguments=["0", "name"], gui=False, y=True
	)
	output = io.StringIO()
	try:
		with contextlib.redirect_stdout(output):
			command.run()
		result = "done"
	except SystemExit as exc:
		result = (exc.code, output.getvalue().strip())
	except Exception as exc:
		result = type(exc).__name__
	check(
		f"{name} says why",
		result,
		(1, "Failed to retrieve face models: Face model file is invalid"),
	)

print("--- ffmpeg that does not deliver")


class FfmpegStream:
	"""What the reader uses of the package ffmpeg-python, which is not needed for this"""

	def input(self, *args, **kwargs):
		return self

	def output(self, *args, **kwargs):
		self.output_options = kwargs
		return self

	def compile(self):
		return ["ffmpeg"]


# Neither is pyv4l2, both programs are stand-ins
sys.modules["ffmpeg"] = FfmpegStream()
sys.modules["pyv4l2"] = types.ModuleType("pyv4l2")
sys.modules["pyv4l2.frame"] = types.SimpleNamespace(Frame=None)
from howdy.recorders import ffmpeg_reader, pyv4l2_reader  # noqa: E402
from howdy.recorders.video_capture import NoDeviceException  # noqa: E402


def no_device(call):
	"""What the call says when it gives the camera up, else what it did"""
	try:
		return call()
	except NoDeviceException:
		return "no device"
	except Exception as exc:
		return type(exc).__name__


def stand_in(script):
	directory = os.path.join(WORK_DIR, "stand-in")
	os.makedirs(directory, exist_ok=True)
	for name in ("ffmpeg", "ffprobe"):
		path = os.path.join(directory, name)
		with open(path, "w") as handle:
			handle.write("#!/bin/sh\n" + script + "\n")
		os.chmod(path, 0o755)
	os.environ["PATH"] = directory + ":" + original_path


def reader(size=0):
	result = ffmpeg_reader.ffmpeg_reader("/dev/null", "v4l2")
	result.width = result.height = size
	return result


def by_ioctl(device="/dev/null"):
	"""The ioctl fails on a device that is no camera"""
	return pyv4l2_reader.pyv4l2_reader(device, "v4l2")


original_path = os.environ["PATH"]
ffmpeg_reader.PROCESS_TIMEOUT = 1
stand_in("exec sleep 30")
check("no resolution in time", no_device(reader().probe), "no device")
check("no frames in time", no_device(lambda: reader(2).record(1)), "no device")
check("pyv4l2: no resolution in time", no_device(by_ioctl), "no device")
stand_in("exit 1")
check("no resolution", no_device(reader().probe), "no device")
check("ffmpeg fails", no_device(lambda: reader(2).record(1)), "no device")
check("pyv4l2: no resolution", no_device(by_ioctl), "no device")
check(
	"pyv4l2: no device at all",
	no_device(lambda: by_ioctl("/nonexistent")),
	"no device",
)
stand_in("exit 0")
check("no frame at all", no_device(lambda: reader(2).record(1)), "no device")
stand_in("echo 640x480")
check("pyv4l2: the resolution of ffprobe", by_ioctl().width, 640)


def pyv4l2_frame(size):
	"""A frame of a 640x480 camera that delivers this many bytes"""
	pyv4l2_reader.Frame = lambda _: types.SimpleNamespace(get_frame=lambda: bytes(size))
	camera = by_ioctl()
	# What the config asks for does not change what the device delivers
	camera.width = 320
	ok, frame = camera.read()
	return ok, frame.shape


check(
	"pyv4l2: a frame of the size of the camera",
	pyv4l2_frame(640 * 480),
	(1, (480, 640, 3)),
)
check(
	"pyv4l2: a frame of another size",
	no_device(lambda: pyv4l2_frame(100)),
	"no device",
)
os.environ["PATH"] = original_path

# Three frames of 2x2 pixels, ten are asked for
stand_in("head -c 36 /dev/zero")
short = reader(2)
check(
	"ffmpeg: the frames that came",
	[no_device(lambda: short.read()[0]) for _ in range(4)],
	[1, 1, 1, "no device"],
)
check(
	"ffmpeg scales to the size the frames are cut by",
	sys.modules["ffmpeg"].output_options.get("vf"),
	"scale=2:2",
)


def filled(width, height):
	"""The size of a reader after the one of a 640x480 camera was filled in"""
	result = ffmpeg_reader.ffmpeg_reader("/dev/null", "v4l2")
	result.width, result.height = width, height
	result.fill_size(640, 480)
	return result.width, result.height


check("no size set: the one of the camera", filled(0, 0), (640, 480))
check("only the width: the shape is kept", filled(320, 0), (320, 240))
check("only the height: the shape is kept", filled(0, 240), (320, 240))
check("both set: as they are", filled(100, 100), (100, 100))
os.environ["PATH"] = os.path.join(WORK_DIR, "nothing-installed")
for name, call in (("probe", reader().probe), ("record", lambda: reader(2).record(1))):
	try:
		call()
		said = "no error"
	except FileNotFoundError as exc:
		said = exc.filename
	check(f"{name}: a missing ffmpeg is named", said, "ffmpeg")
os.environ["PATH"] = original_path

# Both passwords at once at a terminal, as the autotype of a password manager types them
TYPED = """
import sys
sys.path.insert(0, sys.argv[1])
from howdy.cli import keyring

with keyring.hidden_input():
	first = keyring.read_password("Password: ")
	second = keyring.read_password("Repeat the password: ")
print("read", first == second == "at once")
"""


def typed_at_once():
	pid, terminal = pty.fork()
	if pid == 0:
		package = os.path.join(WORK_DIR, "pyhowdy")
		os.execv(sys.executable, [sys.executable, "-c", TYPED, package])
	shown = b""
	typed = False
	while select.select([terminal], [], [], 20)[0]:
		try:
			data = os.read(terminal, 4096)
		except OSError:
			break
		if not data:
			break
		shown += data
		if not typed and b"Password: " in shown:
			os.write(terminal, b"at once\nat once\n")
			typed = True
	else:
		os.kill(pid, signal.SIGKILL)
	os.waitpid(pid, 0)
	os.close(terminal)
	return b"read True" in shown, b"at once" in shown


check("two passwords in one go: read, and neither shown", typed_at_once(), (True, False))

# A signal at the question for the password, the output goes into a file. The shell lives on
# and shows the modes of the terminal afterwards
ASKED = """
import os, sys
sys.path.insert(0, sys.argv[1])
from howdy.cli import keyring

with open(sys.argv[2], "w") as handle:
	handle.write(str(os.getpid()))
with keyring.hidden_input():
	keyring.read_password("Password: ")
"""


def ended_at_the_question(number):
	pid_file = os.path.join(WORK_DIR, "asked.pid")
	if os.path.exists(pid_file):
		os.remove(pid_file)
	package = os.path.join(WORK_DIR, "pyhowdy")
	pid, terminal = pty.fork()
	if pid == 0:
		script = 'trap : QUIT TERM HUP; "$@" > /dev/null; stty -a'
		command = [sys.executable, "-c", ASKED, package, pid_file]
		os.execv("/bin/sh", ["sh", "-c", script, "sh", *command])
	shown = b""
	sent = False
	while select.select([terminal], [], [], 20)[0]:
		try:
			data = os.read(terminal, 4096)
		except OSError:
			break
		if not data:
			break
		shown += data
		if not sent and b"Password: " in shown:
			with open(pid_file) as handle:
				os.kill(int(handle.read()), number)
			sent = True
	else:
		os.kill(pid, signal.SIGKILL)
	os.waitpid(pid, 0)
	os.close(terminal)
	modes = shown.split()
	return sent, b"echo" in modes, b"-echo" in modes


for number in (signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
	check(
		f"{number.name} at the password: asked on stderr, the echo is back",
		ended_at_the_question(number),
		(True, True, False),
	)

# A reader that hangs in a program, and is then ended without a chance to clean up
READING = """
import sys
sys.path.insert(0, sys.argv[1])


class Stream:
	def input(self, *args, **kwargs):
		return self

	output = input

	def compile(self):
		return ["ffmpeg"]


sys.modules["ffmpeg"] = Stream()
from howdy.recorders import ffmpeg_reader

reader = ffmpeg_reader.ffmpeg_reader("/dev/null", "v4l2")
reader.width = reader.height = 2
{"probe": reader.probe, "record": lambda: reader.record(1),
	"ffprobe": lambda: ffmpeg_reader.ffprobe_size("/dev/null")}[sys.argv[2]]()
"""


def outlives_its_reader(path):
	pid_file = os.path.join(WORK_DIR, "stand-in.pid")
	if os.path.exists(pid_file):
		os.remove(pid_file)
	stand_in(f'echo $$ > "{pid_file}"; exec sleep 30')
	child = subprocess.Popen(
		[sys.executable, "-c", READING, os.path.join(WORK_DIR, "pyhowdy"), path]
	)
	for _ in range(100):
		if os.path.exists(pid_file) and open(pid_file).read().endswith("\n"):
			break
		time.sleep(0.1)
	if not os.path.exists(pid_file):
		child.kill()
		child.wait()
		return "not started"
	program = int(open(pid_file).read())
	child.kill()
	child.wait()
	time.sleep(0.5)
	try:
		# A zombie nobody has collected yet has ended as well
		with open(f"/proc/{program}/stat") as handle:
			running = handle.read().rsplit(")", 1)[1].split()[0] != "Z"
	except FileNotFoundError:
		running = False
	if running:
		os.kill(program, signal.SIGKILL)
	return running


for path in ("probe", "record", "ffprobe"):
	check(f"{path}: its program ends with the reader", outlives_its_reader(path), False)
os.environ["PATH"] = original_path

print("--- the cache directory of OpenVINO")
# Neither openvino nor dlib is needed for this
original_dlib = sys.modules.get("dlib")
sys.modules["dlib"] = types.ModuleType("dlib")
sys.modules["openvino"] = types.SimpleNamespace(
	Core=lambda: types.SimpleNamespace(set_property=lambda _: None)
)
from howdy import openvino_face  # noqa: E402

cache = os.path.join(WORK_DIR, "ov-home", "openvino")
shutil.rmtree(os.path.dirname(cache), ignore_errors=True)
openvino_face._cache_dir = lambda: cache
os.environ.pop("ZE_ENABLE_ALT_DRIVERS", None)
# The paths of the sources are not filled in, so the driver would be written into the source tree
real_npu_driver_path = paths_factory.npu_driver_path
linked_driver = os.path.join(WORK_DIR, "ov-home", "npu", "libze_intel_npu.so")
paths_factory.npu_driver_path = lambda: linked_driver
previous_umask = os.umask(0o022)
openvino_face._get_core()
os.umask(previous_umask)
check(
	"no driver of the NPU linked: none is named",
	os.environ.get("ZE_ENABLE_ALT_DRIVERS"),
	None,
)
for name in ("", "cl_cache", "intel_ocl"):
	check(
		f"only for its owner: openvino/{name}",
		oct(os.stat(os.path.join(cache, name)).st_mode & 0o777),
		oct(0o700),
	)
npu_driver = paths_factory.npu_driver_path()
os.makedirs(os.path.dirname(npu_driver), exist_ok=True)
open(npu_driver, "w").close()
for before, expected in ((None, npu_driver), ("other.so", "other.so")):
	os.environ.pop("ZE_ENABLE_ALT_DRIVERS", None)
	if before:
		os.environ["ZE_ENABLE_ALT_DRIVERS"] = before
	openvino_face.reset_core()
	openvino_face._get_core()
	check(
		f"the linked driver of the NPU is named, {before!r} was set",
		os.environ.get("ZE_ENABLE_ALT_DRIVERS"),
		expected,
	)
os.remove(npu_driver)
paths_factory.npu_driver_path = real_npu_driver_path
os.environ.pop("ZE_ENABLE_ALT_DRIVERS", None)
openvino_face.reset_core()
del sys.modules["openvino"], sys.modules["dlib"]
if original_dlib is not None:
	sys.modules["dlib"] = original_dlib

print("--- the certainty on a snapshot")
from howdy import snapshot  # noqa: E402
from howdy.recorders import video_capture as capture_module  # noqa: E402

snapshot_config = os.path.join(WORK_DIR, "snapshot.ini")
with open(snapshot_config, "w") as handle:
	handle.write("[face_authentication]\ncertainty = 88\n[video]\n")
written = []
originals = (
	capture_module.VideoCapture,
	snapshot.generate,
	paths_factory.config_file_path,
)
capture_module.VideoCapture = lambda _: types.SimpleNamespace(
	read_frame=lambda: (None, None), release=lambda: None
)
snapshot.generate = lambda frames, lines: written.extend(lines) or "file"
paths_factory.config_file_path = lambda: snapshot_config
# The command asks for root before anything else
real_geteuid, os.geteuid = os.geteuid, lambda: 0
from howdy.cli import snap  # noqa: E402,F401

os.geteuid = real_geteuid

capture_module.VideoCapture, snapshot.generate, paths_factory.config_file_path = (
	originals
)
check("it is the one of the config", written[-1].endswith("88.0"), True)

print("--- howdy add and clear reach the management daemon")
import builtins  # noqa: E402

from howdy import openvino_face  # noqa: E402
from howdy.cli import add, clear, remove  # noqa: E402
from howdy import termination as termination_module  # noqa: E402

add_config = os.path.join(WORK_DIR, "add.ini")
with open(add_config, "w") as handle:
	handle.write("[face_authentication]\nuse_openvino = true\n[video]\n")
sent = []
cleared = []


class ManagementBus:
	"""A management daemon that has no model yet and keeps what is added"""

	def __init__(self, **kwargs):
		pass

	async def connect(self):
		return self

	async def call(self, message):
		if message.member == "Add":
			sent.append(json.loads(message.body[-1]))
		if message.member == "Clear":
			cleared.append(message.body)
		body = ["[]"] if message.member == "List" else [True]
		return types.SimpleNamespace(message_type=None, body=body)

	def disconnect(self):
		pass


async def authorized(**kwargs):
	pass


# Only the saving is tested: no camera, no models
patched = (
	(add, "MessageBus", ManagementBus),
	(add, "check_authorization", authorized),
	(add, "VideoCapture", lambda _: types.SimpleNamespace(release=lambda: None)),
	(add.enroll_capture, "capture_guided_samples", lambda **kwargs: [[0.5, 0.25]]),
	(add.paths_factory, "config_file_path", lambda: add_config),
	(openvino_face, "FaceDetector", lambda **kwargs: None),
	(openvino_face, "FaceEncoder", lambda **kwargs: None),
	(clear, "MessageBus", ManagementBus),
	(clear, "check_authorization", authorized),
)
originals = [(owner, name, getattr(owner, name)) for owner, name, _ in patched]
for owner, name, value in patched:
	setattr(owner, name, value)
builtins.howdy_args = types.SimpleNamespace(
	user="someone", gui=False, plain=True, y=True, arguments=["laptop"]
)


def exit_code(command):
	try:
		command()
	except SystemExit as exc:
		return exc.code
	return 0


before = int(time.time())
add_code = exit_code(add.run)
clear_code = exit_code(clear.run)
for owner, name, value in originals:
	setattr(owner, name, value)
check("howdy add ends well", add_code, 0)
check(
	"the model arrives",
	[(model["label"], model["data"]) for model in sent],
	[("laptop", [[0.5, 0.25]])],
)
check(
	"with the date of today",
	[before <= model["time"] <= int(time.time()) for model in sent],
	[True],
)
check(
	"the management daemon takes it",
	[management_module.validate_new_model(model) for model in sent],
	sent,
)
check("howdy clear ends well", clear_code, 0)
check("the models of the user are cleared", cleared, [["someone"]])

pumped = []


async def asks_for_a_password(**kwargs):
	# Until the window has been served a few times, as polkit waits for the one who types
	while len(pumped) < 3:
		await asyncio.sleep(0.01)


async def never_answered(**kwargs):
	await asyncio.sleep(30)


for owner, attribute, value in patched:
	setattr(owner, attribute, value)
builtins.howdy_args.gui = True
for name, polkit, pump, want in (
	("the window is served", asks_for_a_password, lambda event: None, ("saved", 1)),
	("Cancel ends the wait", never_answered, lambda event: event.set(), ("cancelled", 0)),
):
	add.check_authorization = polkit
	event = threading.Event()
	pumped.clear()
	sent.clear()
	with mock.patch.object(
		add.enroll_helper,
		"pump_gtk",
		lambda pump=pump, event=event: (pumped.append(True), pump(event)),
	):
		try:
			# A hang would be the failure
			asyncio.run(asyncio.wait_for(add._run(cancelled=event), 10))
			result = "saved"
		except add.enroll_helper.EnrollCancelled:
			result = "cancelled"
		except Exception as exc:
			result = repr(exc)
	check(f"howdy add in a window, polkit asks: {name}", (result, len(sent)), want)


class SlowManagementBus(ManagementBus):
	"""A management daemon that answers one request only after the window was served"""

	slow = None
	# While that request is waiting for its answer
	waiting = False

	async def call(self, message):
		if message.member == self.slow:
			SlowManagementBus.waiting = True
			start = len(pumped)
			while len(pumped) < start + 3:
				await asyncio.sleep(0.01)
			SlowManagementBus.waiting = False
		return await super().call(message)


add.check_authorization = authorized
add.MessageBus = SlowManagementBus
for name, member, cancel, want in (
	("the window is served while the models are listed", "List", False, ("saved", 1)),
	("Cancel ends the wait for the list", "List", True, ("cancelled", 0)),
	("the window is served while the model is saved", "Add", False, ("saved", 1)),
	("Cancel does not lose the samples", "Add", True, ("saved", 1)),
):
	SlowManagementBus.slow = member
	SlowManagementBus.waiting = False
	event = threading.Event()
	pumped.clear()
	sent.clear()

	dialog = mock.MagicMock()

	def pump(cancel=cancel, event=event):
		pumped.append(True)
		if cancel and SlowManagementBus.waiting:
			event.set()

	with mock.patch.object(add.enroll_helper, "pump_gtk", pump):
		try:
			asyncio.run(asyncio.wait_for(add._run(dialog=dialog, cancelled=event), 10))
			result = "saved"
		except add.enroll_helper.EnrollCancelled:
			result = "cancelled"
		except Exception as exc:
			result = repr(exc)
	check(f"howdy add in a window: {name}", (result, len(sent)), want)
	check(
		f"howdy add in a window: {name}: its buttons are grey once it saves",
		dialog.get_content_area.return_value.set_sensitive.call_args_list,
		[mock.call(False)] * want[1],
	)

asked = []


async def asked_polkit(**kwargs):
	asked.append(True)


add.check_authorization = asked_polkit
builtins.howdy_args.user = "root"
sent.clear()
try:
	asyncio.run(add._run(cancelled=threading.Event()))
	result = "saved"
except Exception as exc:
	result = str(exc).startswith("Howdy adds no face model for root")
check(
	"howdy add in a window as root: refused before polkit is asked",
	(result, asked, sent),
	(True, [], []),
)
builtins.howdy_args.user = "someone"
builtins.howdy_args.gui = False
for owner, attribute, value in originals:
	setattr(owner, attribute, value)

released = []


def cancelled(**kwargs):
	raise add.enroll_helper.EnrollCancelled()


def still_reading(**kwargs):
	kwargs["video_capture"].still_reading = True
	raise add.enroll_helper.EnrollCancelled()


def terminated(**kwargs):
	os.kill(os.getpid(), signal.SIGTERM)
	if kwargs["stop_requested"]():
		raise add.enroll_helper.EnrollCancelled()
	return []


for name, capture, want in (
	("a cancel", cancelled, (3, [True])),
	("SIGTERM", terminated, (3, [True])),
	("a cancel while the camera does not answer", still_reading, (3, [])),
):
	for owner, attribute, value in patched:
		setattr(owner, attribute, value)
	add.VideoCapture = lambda _: types.SimpleNamespace(
		release=lambda: released.append(True)
	)
	add.enroll_capture.capture_guided_samples = capture
	released.clear()
	code = exit_code(add.run)
	for owner, attribute, value in originals:
		setattr(owner, attribute, value)
	check(f"howdy add, {name}: exit status and release", (code, released), want)


# The opening of the camera does not return before the process is told to end
opened = threading.Event()
ended = []


def hanging_camera(config):
	os.kill(os.getpid(), signal.SIGTERM)
	opened.wait(10)
	return types.SimpleNamespace(release=lambda: None)


def end_of_process(code):
	ended.append(code)
	opened.set()


for owner, attribute, value in patched:
	setattr(owner, attribute, value)
add.VideoCapture = hanging_camera
add.enroll_capture.capture_guided_samples = cancelled
handlers = [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)]
with (
	mock.patch.object(termination_module, "TERMINATION_DEADLINE", 0.1),
	mock.patch.object(os, "_exit", end_of_process),
):
	exit_code(add.run)
for owner, attribute, value in originals:
	setattr(owner, attribute, value)
check("a camera that hangs: SIGTERM ends howdy add in time", ended, [3])
check(
	"and the handlers are the old ones again",
	[signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)],
	handlers,
)


def signalled_after_the_samples(number):
	def capture(**kwargs):
		os.kill(os.getpid(), number)
		return [[0.5, 0.25]]

	return capture


for name, number, want in (
	("Ctrl+C after the last sample saves nothing", signal.SIGINT, (3, 0)),
	("SIGTERM then keeps the model, as Cancel does", signal.SIGTERM, (0, 1)),
	("a closed terminal saves nothing", signal.SIGHUP, (3, 0)),
):
	for owner, attribute, value in patched:
		setattr(owner, attribute, value)
	add.enroll_capture.capture_guided_samples = signalled_after_the_samples(number)
	sent.clear()
	code = exit_code(add.run)
	for owner, attribute, value in originals:
		setattr(owner, attribute, value)
	check(name, (code, len(sent)), want)

# The main thread hangs for good in a call that is no Python: it locks a mutex twice
HANGING = """
import ctypes, sys
sys.path.insert(0, sys.argv[1])
from howdy import termination
termination.TERMINATION_DEADLINE = float(sys.argv[2])
termination.DeferredTermination()
print("ready", flush=True)
libc = ctypes.CDLL(None)
mutex = ctypes.create_string_buffer(64)
libc.pthread_mutex_lock(mutex)
libc.pthread_mutex_lock(mutex)
"""
for name, deadline, signals in (
	("a hang in the camera: the process ends after Ctrl+C", 0.5, 1),
	("and at once with a second one", 60, 2),
):
	child = subprocess.Popen(
		[
			sys.executable,
			"-c",
			HANGING,
			os.path.join(WORK_DIR, "pyhowdy"),
			str(deadline),
		],
		stdout=subprocess.PIPE,
	)
	child.stdout.readline()
	time.sleep(0.3)
	for _ in range(signals):
		child.send_signal(signal.SIGINT)
		time.sleep(0.3)
	try:
		code = child.wait(10)
	except subprocess.TimeoutExpired:
		child.kill()
		code = "running"
	check(name, code, 3)


print("--- what takes long in the window GUI can be cancelled")
helper = add.enroll_helper


def cancellable(work, cancelled, pump=lambda: None):
	discarded = []
	try:
		result = helper.run_cancellable(work, cancelled, pump, discarded.append)
	except BaseException as exc:
		result = type(exc).__name__
	return result, discarded


check(
	"the result of the work is returned",
	cancellable(lambda: 5, threading.Event()),
	(5, []),
)


def failing():
	sys.exit(1)


check(
	"what it raises reaches the caller",
	cancellable(failing, threading.Event()),
	("SystemExit", []),
)

click, finish, made = threading.Event(), threading.Event(), threading.Event()


def slow():
	finish.wait(10)
	return "camera"


discarded = []
try:
	helper.run_cancellable(
		slow, click, click.set, lambda value: (discarded.append(value), made.set())
	)
	result = "returned"
except helper.EnrollCancelled:
	result = "cancelled"
check("Cancel does not wait for the work", (result, discarded), ("cancelled", []))
finish.set()
made.wait(10)
check("what it makes later is discarded", discarded, ["camera"])

done_first = threading.Event()
check(
	"a click as the work ends discards the result",
	cancellable(
		lambda: "camera", done_first, lambda: (time.sleep(0.2), done_first.set())
	),
	("EnrollCancelled", ["camera"]),
)

started = []
done_first.set()
camera_log = []


class LoggedCamera:
	def __init__(self, config):
		camera_log.append("opened")
		if config is not None:
			config.set()

	def release(self):
		camera_log.append("released")


def opening(config, cancelled):
	try:
		add.open_camera(config, cancelled)
		return "kept"
	except helper.EnrollCancelled:
		return "cancelled"


original_capture = add.VideoCapture
add.VideoCapture = LoggedCamera
try:
	click = threading.Event()
	check(
		"cancelled while the camera opens: closed again",
		(opening(click, click), camera_log),
		("cancelled", ["opened", "released"]),
	)
	camera_log.clear()
	check(
		"cancelled before: not opened",
		(opening(None, click), camera_log),
		("cancelled", []),
	)
	check("without a cancel it is kept", opening(None, None), "kept")
	camera_log.clear()
	wait, add.CAMERA_OPEN_WAIT = add.CAMERA_OPEN_WAIT, 0.05
	with add._camera_opening:
		try:
			add.open_camera(None)
			result = "opened"
		except add.NoDeviceException:
			result = "refused"
	add.CAMERA_OPEN_WAIT = wait
	check(
		"an opening that hangs: the next one gives up",
		(result, camera_log),
		("refused", []),
	)
finally:
	add.VideoCapture = original_capture

check(
	"nothing starts after Cancel",
	(cancellable(lambda: started.append(True), done_first)[0], started),
	("EnrollCancelled", []),
)


def closed_input(prompt=""):
	raise EOFError


async def one_model(bus):
	return [{"id": 0, "label": "laptop", "time": 1}]


builtins.howdy_args = types.SimpleNamespace(
	user="someone", gui=False, plain=True, y=False, arguments=["0"]
)
for name, command, module in (("clear", clear, clear), ("remove", remove, remove)):
	for owner, attribute, value in (
		(module, "MessageBus", ManagementBus),
		(module, "check_authorization", authorized),
		(builtins, "input", closed_input),
		*(((module, "list_models", one_model),) if name == "remove" else ()),
	):
		originals.append((owner, attribute, getattr(owner, attribute)))
		setattr(owner, attribute, value)
	cleared.clear()
	code = exit_code(command.run)
	for owner, attribute, value in reversed(originals):
		setattr(owner, attribute, value)
	check(f"howdy {name} with a closed input: a no", (code, cleared), (1, []))

print("--- howdy disable says only what it has done")
import runpy  # noqa: E402

disable_config = os.path.join(WORK_DIR, "disable.ini")


def disable(content):
	"""(exit status, the config afterwards) of `howdy disable 1`"""
	with open(disable_config, "w") as handle:
		handle.write(content)
	builtins.howdy_args = types.SimpleNamespace(arguments=["1"])
	originals = os.geteuid, paths_factory.config_file_path
	os.geteuid = lambda: 0
	paths_factory.config_file_path = lambda: disable_config
	try:
		with contextlib.redirect_stdout(io.StringIO()):
			runpy.run_module("howdy.cli.disable")
		code = 0
	except SystemExit as exc:
		code = exc.code
	finally:
		os.geteuid, paths_factory.config_file_path = originals
	with open(disable_config) as handle:
		return code, handle.read()


for name, content, want in (
	(
		"the option is changed",
		"[core]\ndisabled = false\n",
		(0, "[core]\ndisabled = true\n"),
	),
	(
		"written another way",
		"[Core]\nDisabled=False ; for now\n",
		(0, "[Core]\ndisabled = true ; for now\n"),
	),
	("no such option: an error", "[core]\n", (1, "[core]\n")),
	(
		"a comment says the same: it stays",
		"[core]\n# disabled = false\ndisabled = false\n",
		(0, "[core]\n# disabled = false\ndisabled = true\n"),
	),
	(
		"in another section: an error",
		"[core]\n[video]\ndisabled = false\n",
		(1, "[core]\n[video]\ndisabled = false\n"),
	),
):
	check(name, disable(content), want)


def set_option(content, name, value):
	"""The config after `howdy set`"""
	with open(disable_config, "w") as handle:
		handle.write(content)
	builtins.howdy_args = types.SimpleNamespace(arguments=[name, value])
	originals = os.geteuid, paths_factory.config_file_path
	os.geteuid = lambda: 0
	paths_factory.config_file_path = lambda: disable_config
	try:
		with contextlib.redirect_stdout(io.StringIO()):
			runpy.run_module("howdy.cli.set")
	finally:
		os.geteuid, paths_factory.config_file_path = originals
	with open(disable_config) as handle:
		return handle.read()


check(
	"set: a list on several lines is there once afterwards",
	set_option(
		"[rubberstamps]\nstamp_rules = nod 5s failsafe\nenabled = true\n"
		"stamp_rules =\n\tnod 6s failsafe\n",
		"stamp_rules",
		"hotkey 5s failsafe",
	),
	"[rubberstamps]\nstamp_rules = hotkey 5s failsafe\nenabled = true\n",
)
check(
	"set: every line of another option gets the value",
	set_option("[core]\nquiet = true\nquiet = true\n", "quiet", "false"),
	"[core]\nquiet = false\nquiet = false\n",
)


def elevation(environment):
	"""The env arguments `howdy config` elevates with"""

	class Started(Exception):
		pass

	def execlp(program, *args):
		raise Started(args[args.index("env") + 1 : args.index("sudo")])

	builtins.howdy_args = types.SimpleNamespace(arguments=[])
	originals = os.getuid, os.execlp, dict(os.environ)
	os.getuid, os.execlp = lambda: 1000, execlp
	os.environ.clear()
	os.environ.update(environment)
	try:
		runpy.run_module("howdy.cli.config")
	except Started as started:
		return list(started.args[0])
	finally:
		os.getuid, os.execlp = originals[:2]
		os.environ.clear()
		os.environ.update(originals[2])


check("config: without a graphical session", elevation({}), [])
check(
	"config: only what is set is passed on",
	elevation({"DISPLAY": ":0"}),
	["DISPLAY=:0"],
)

print("--- the user a window acts for")
from howdy import caller as caller_module  # noqa: E402

own = pwd.getpwuid(os.getuid()).pw_name
nobody = str(pwd.getpwnam("nobody").pw_uid)


def window_user(euid, environment):
	originals = os.geteuid, dict(os.environ)
	os.geteuid = lambda: euid
	os.environ.clear()
	os.environ.update(environment)
	try:
		return caller_module.session_user()
	finally:
		os.geteuid = originals[0]
		os.environ.clear()
		os.environ.update(originals[1])


check(
	"as root: who asked for it",
	[
		window_user(0, {"SUDO_USER": "alice", "PKEXEC_UID": nobody}),
		window_user(0, {"DOAS_USER": "bob"}),
		window_user(0, {"PKEXEC_UID": nobody}),
		window_user(0, {"PKEXEC_UID": "x"}),
		window_user(0, {}),
	],
	["alice", "bob", "nobody", own, own],
)
check("not root: the own one", window_user(1000, {"SUDO_USER": "alice"}), own)

print("--- the howdy program of the Python cli")
# A signal for it has to reach Python: the setup wizard ends `howdy add` with one
with open(os.path.join(SOURCE_DIR, "..", "..", "assets", "bin", "howdy.in")) as handle:
	launcher = handle.read()
stand_in_python = os.path.join(WORK_DIR, "launcher-python")
with open(stand_in_python, "w") as handle:
	handle.write('#!/bin/sh\necho "$$"\n')
os.chmod(stand_in_python, 0o755)
launcher_path = os.path.join(WORK_DIR, "launcher-howdy")
with open(launcher_path, "w") as handle:
	handle.write(launcher.replace("@python_path@", stand_in_python))
os.chmod(launcher_path, 0o755)
with subprocess.Popen([launcher_path], stdout=subprocess.PIPE) as process:
	output = process.stdout.read()
check("Python is the process that was started", int(output), process.pid)

# howdy gui starts the window, which is a program of its own
started = []
originals = os.execvp, sys.argv
os.execvp = lambda program, arguments: started.append((program, arguments))
sys.argv = ["howdy", "gui", "--force-onboarding"]
try:
	runpy.run_module("howdy.cli.__main__", run_name="__main__")
finally:
	os.execvp, sys.argv = originals
check(
	"howdy gui starts howdy-gtk",
	started,
	[("howdy-gtk", ["howdy-gtk", "--force-onboarding"])],
)

# The signals of the popup are sent by the thread of the event loop
from howdy.howdy_popup_interface import ThreadsafeUI  # noqa: E402


async def signals_of_a_thread():
	loop = asyncio.get_running_loop()
	calls = []
	stand_in = types.SimpleNamespace(
		**{
			name: lambda *args, name=name: calls.append(
				(name, threading.current_thread() is threading.main_thread())
			)
			for name in (
				"Show",
				"update_message",
				"update_subtext",
				"keep_alive",
				"Close",
			)
		}
	)
	ui = ThreadsafeUI(stand_in, loop)

	def authentication():
		ui.Show(1, "a")
		ui.update_message(1, "b")
		ui.update_subtext(1, "c")
		ui.keep_alive(1)
		ui.Close(1)

	await loop.run_in_executor(None, authentication)
	await asyncio.sleep(0)
	return calls


check(
	"the popup signals are sent by the event loop, in order",
	asyncio.run(signals_of_a_thread()),
	[
		(name, True)
		for name in ("Show", "update_message", "update_subtext", "keep_alive", "Close")
	],
)

print("--- the camera that is opened when the path does not work")


def opened_cameras(path, node):
	"""What cv2.VideoCapture is asked to open for a path that leads to the node"""
	opened = []

	class Camera:
		def __init__(self, source, *args):
			opened.append(source)

		def isOpened(self):
			return False

		def set(self, *args):
			return True

		def get(self, *args):
			return 0

		def grab(self):
			return True

		def release(self):
			pass

	config = read_config(text="")
	config.read_dict({"video": {"device_path": path}})
	original = capture_module.cv2.VideoCapture, capture_module.os.path.realpath
	capture_module.cv2.VideoCapture = Camera
	capture_module.os.path.realpath = lambda _: node
	try:
		capture = object.__new__(capture_module.VideoCapture)
		capture.config = config
		capture._create_reader()
	finally:
		capture_module.cv2.VideoCapture, capture_module.os.path.realpath = original
	return opened[1:]


check("a video node: its index", opened_cameras("/dev/video2", "/dev/video2"), [2])
check(
	"a link to a video node: the index of the node",
	opened_cameras("/dev/v4l/by-path/x-video-index0", "/dev/video2"),
	[2],
)
check(
	"another path with a number: no other camera",
	opened_cameras("/tmp/video-index0", "/tmp/video-index0"),
	[],
)

print("--- retention of the snapshots")
from howdy import paths_factory, snapshot  # noqa: E402

DAY = 86400
DIRECTORY = str(paths_factory.snapshots_dir_path())


def make_file(name, age):
	path = os.path.join(DIRECTORY, name)
	with open(path, "w") as handle:
		handle.write("x")
	moment = time.time() - age
	os.utime(path, (moment, moment))


def fill():
	shutil.rmtree(DIRECTORY, ignore_errors=True)
	os.makedirs(DIRECTORY)
	for name, age in (
		("a-10d.jpg", 10 * DAY),
		("b-8d.jpg", 8 * DAY),
		("c-6d.jpg", 6 * DAY),
		("d-3d.jpg", 3 * DAY),
		("e-1d.jpg", 1 * DAY),
		("f-1h.jpg", 3600),
		("notes-20d.txt", 20 * DAY),
	):
		make_file(name, age)
	os.mkdir(os.path.join(DIRECTORY, "dir-20d.jpg"))


OTHERS = {"notes-20d.txt", "dir-20d.jpg"}


def names():
	return set(os.listdir(DIRECTORY))


shutil.rmtree(DIRECTORY, ignore_errors=True)
check("no snapshot directory", snapshot.prune(7 * DAY, 3), 0)

fill()
check("no limit deletes nothing", snapshot.prune(0, 0), 0)
check("no limit keeps all files", len(names()), 8)

check("max age 7d deletes two", snapshot.prune(7 * DAY, 0), 2)
check(
	"max age keeps the younger ones and what is no snapshot",
	names(),
	OTHERS | {"c-6d.jpg", "d-3d.jpg", "e-1d.jpg", "f-1h.jpg"},
)

fill()
check("max 3 snapshots deletes three", snapshot.prune(0, 3), 3)
check("the newest are kept", names(), OTHERS | {"d-3d.jpg", "e-1d.jpg", "f-1h.jpg"})
check("nothing more to delete", snapshot.prune(0, 3), 0)

fill()
check("age and count together", snapshot.prune(2 * DAY, 5), 4)
check("only the newest two are left", names(), OTHERS | {"e-1d.jpg", "f-1h.jpg"})

# A link is not followed and not deleted, its target is not touched
fill()
target = os.path.join(WORK_DIR, "outside.jpg")
with open(target, "w") as handle:
	handle.write("x")
os.utime(target, (time.time() - 30 * DAY,) * 2)
os.symlink(target, os.path.join(DIRECTORY, "link-30d.jpg"))
snapshot.prune(7 * DAY, 0)
check(
	"the link is left alone",
	os.path.islink(os.path.join(DIRECTORY, "link-30d.jpg")),
	True,
)
check("its target is left alone", os.path.exists(target), True)

# The directory itself being a link is refused
shutil.rmtree(DIRECTORY)
elsewhere = os.path.join(WORK_DIR, "elsewhere")
shutil.rmtree(elsewhere, ignore_errors=True)
os.makedirs(elsewhere)
make_file_path = os.path.join(elsewhere, "old.jpg")
with open(make_file_path, "w") as handle:
	handle.write("x")
os.utime(make_file_path, (time.time() - 30 * DAY,) * 2)
os.symlink(elsewhere, DIRECTORY)
try:
	snapshot.prune(7 * DAY, 0)
	refused = False
except OSError:
	refused = True
check("a linked directory is refused", refused, True)
check("and nothing in it is deleted", os.path.exists(make_file_path), True)
os.unlink(DIRECTORY)

print("--- which model files are used")
import stat  # noqa: E402

from howdy.file_util import read_trusted_file  # noqa: E402

ROOT = os.path.join(WORK_DIR, "trusted")
shutil.rmtree(ROOT, ignore_errors=True)
os.makedirs(ROOT)
os.chmod(ROOT, 0o755)


def write(path, mode):
	with open(path, "w") as handle:
		handle.write("content")
	os.chmod(path, mode)


def read(path):
	"""The content, 'missing', or 'refused: ' and the reason"""
	try:
		return read_trusted_file(path)
	except FileNotFoundError:
		return "missing"
	except PermissionError as exc:
		return "refused: " + str(exc).split(": ", 1)[1]


NOT_WRITABLE = "it must belong to root and must not be writable by others"
DIRECTORY_NOT_WRITABLE = (
	"its directory must belong to root and must not be writable by others"
)

check("missing file", read(os.path.join(ROOT, "none.dat")), "missing")
check("missing directory", read(os.path.join(ROOT, "none", "none.dat")), "missing")

write(os.path.join(ROOT, "a.dat"), 0o600)
check("file of the owner", read(os.path.join(ROOT, "a.dat")), "content")
write(os.path.join(ROOT, "b.dat"), 0o644)
check("readable by others is fine", read(os.path.join(ROOT, "b.dat")), "content")
write(os.path.join(ROOT, "c.dat"), 0o660)
check(
	"writable by the group",
	read(os.path.join(ROOT, "c.dat")),
	"refused: " + NOT_WRITABLE,
)
write(os.path.join(ROOT, "d.dat"), 0o602)
check(
	"writable by others", read(os.path.join(ROOT, "d.dat")), "refused: " + NOT_WRITABLE
)

os.symlink(os.path.join(ROOT, "a.dat"), os.path.join(ROOT, "link.dat"))
check(
	"link to a good file", read(os.path.join(ROOT, "link.dat")), "refused: it is a link"
)
os.mkdir(os.path.join(ROOT, "dir.dat"))
check(
	"directory",
	read(os.path.join(ROOT, "dir.dat")),
	"refused: it is not a regular file",
)

os.makedirs(os.path.join(ROOT, "open"))
write(os.path.join(ROOT, "open", "a.dat"), 0o600)
for mode, name, want in (
	(0o777, "directory writable by others", "refused: " + DIRECTORY_NOT_WRITABLE),
	(0o775, "directory writable by the group", "refused: " + DIRECTORY_NOT_WRITABLE),
	(0o711, "directory that can only be searched", "content"),
):
	os.chmod(os.path.join(ROOT, "open"), mode)
	check(name, read(os.path.join(ROOT, "open", "a.dat")), want)

# A directory that is a link is followed, the one it points to is checked
os.symlink(os.path.join(ROOT, "open"), os.path.join(ROOT, "linked"))
check("linked directory", read(os.path.join(ROOT, "linked", "a.dat")), "content")
os.chmod(os.path.join(ROOT, "open"), 0o777)
check(
	"linked directory that is writable by others",
	read(os.path.join(ROOT, "linked", "a.dat")),
	"refused: " + DIRECTORY_NOT_WRITABLE,
)

# Root owns it, the user of the test is not root
check("file of root", not read("/etc/hostname").startswith("refused"), True)
check(
	"the mode of a file is what the test set",
	stat.S_IMODE(os.stat(os.path.join(ROOT, "c.dat")).st_mode),
	0o660,
)

print("--- encryption of the face models")
try:
	import cryptography  # noqa: F401
except ImportError:
	print("SKIP  the Python package 'cryptography' is not installed")
else:
	from howdy.file_util import (
		decrypt_model_file,
		encrypt_all_models,
		encrypt_model_file,
		is_encrypted_model_file,
		read_model_file,
		verify_models_key,
		write_model_file,
	)

	KEY = b"k" * 32
	PLAIN = b'[{"id":0}]'
	# Made by the C++ implementation (model_crypto.cc) for the user alice, so the
	# two implementations keep to the same format
	CPP_FILE = bytes.fromhex(
		"4857444d0125fa9a8ef95061bc5adc8552fab1619d3804bc6140675dbafb19344ebcc151889bc50a6ec591"
	)

	def refused(call):
		try:
			call()
		except (ValueError, RuntimeError) as exc:
			return str(exc)
		return None

	check(
		"a file of the C++ daemon is decrypted",
		decrypt_model_file(KEY, "alice", CPP_FILE),
		PLAIN,
	)
	sealed = encrypt_model_file(KEY, "alice", PLAIN)
	check(
		"a file is recognized",
		(is_encrypted_model_file(sealed), is_encrypted_model_file(PLAIN)),
		(True, False),
	)
	# Long enough that the random bytes of the nonce and the ciphertext do not hit it
	check("no plain text in the file", b'"id":0' in sealed, False)
	check("it is decrypted again", decrypt_model_file(KEY, "alice", sealed), PLAIN)
	check(
		"the nonce is new each time",
		encrypt_model_file(KEY, "alice", PLAIN) != sealed,
		True,
	)
	check(
		"another user is refused",
		refused(lambda: decrypt_model_file(KEY, "bob", sealed)) is not None,
		True,
	)
	check(
		"another key is refused",
		refused(lambda: decrypt_model_file(b"x" * 32, "alice", sealed)) is not None,
		True,
	)
	changed = bytearray(sealed)
	changed[-20] ^= 1
	check(
		"a changed file is refused",
		refused(lambda: decrypt_model_file(KEY, "alice", bytes(changed))) is not None,
		True,
	)
	check(
		"a truncated file is refused",
		refused(lambda: decrypt_model_file(KEY, "alice", sealed[:-1])) is not None,
		True,
	)
	check(
		"an unknown version is refused",
		"version"
		in (
			refused(
				lambda: decrypt_model_file(
					KEY, "alice", sealed[:4] + b"\x02" + sealed[5:]
				)
			)
			or ""
		),
		True,
	)

	# The files and the key credential, as a service gets them
	CRYPTO = os.path.join(WORK_DIR, "crypto")
	shutil.rmtree(CRYPTO, ignore_errors=True)
	for sub in ("", "models", "creds"):
		os.makedirs(os.path.join(CRYPTO, sub), exist_ok=True)
		os.chmod(os.path.join(CRYPTO, sub), 0o700)
	MODELS = os.path.join(CRYPTO, "models")

	def put(path, content):
		with open(path, "wb") as handle:
			handle.write(content)
		os.chmod(path, 0o600)

	def set_key(key):
		path = os.path.join(CRYPTO, "creds", "models-key")
		if os.path.exists(path):
			os.chmod(path, 0o600)
		put(path, key)
		os.environ["CREDENTIALS_DIRECTORY"] = os.path.join(CRYPTO, "creds")

	os.environ.pop("CREDENTIALS_DIRECTORY", None)
	put(os.path.join(MODELS, "carol.dat"), PLAIN)
	put(os.path.join(MODELS, "dave.dat"), b"not json")
	check(
		"without a key a plain file is read",
		read_model_file(os.path.join(MODELS, "carol.dat"), "carol"),
		PLAIN.decode(),
	)
	write_model_file(os.path.join(MODELS, "erin.dat"), "erin", PLAIN.decode())
	with open(os.path.join(MODELS, "erin.dat"), "rb") as handle:
		check("without a key the file stays plain", handle.read(), PLAIN)
	check(
		"without a key nothing is encrypted",
		"credential" in (refused(lambda: encrypt_all_models(MODELS)) or ""),
		True,
	)

	set_key(KEY)
	check(
		"with a key a plain file is refused",
		"not encrypted"
		in (
			refused(lambda: read_model_file(os.path.join(MODELS, "carol.dat"), "carol"))
			or ""
		),
		True,
	)
	encrypted, already, failures = encrypt_all_models(MODELS)
	check("the plain files are encrypted", (encrypted, already), (2, 0))
	check(
		"an invalid file is reported", [f.split(":")[0] for f in failures], ["dave.dat"]
	)
	with open(os.path.join(MODELS, "dave.dat"), "rb") as handle:
		check("and it is unchanged", handle.read(), b"not json")
	with open(os.path.join(MODELS, "carol.dat"), "rb") as handle:
		check(
			"the file on the disk is encrypted",
			is_encrypted_model_file(handle.read()),
			True,
		)
	check(
		"it is read as before",
		read_model_file(os.path.join(MODELS, "carol.dat"), "carol"),
		PLAIN.decode(),
	)
	check("a second run changes nothing", encrypt_all_models(MODELS)[:2], (0, 2))
	write_model_file(os.path.join(MODELS, "carol.dat"), "carol", PLAIN.decode())
	with open(os.path.join(MODELS, "carol.dat"), "rb") as handle:
		check(
			"with a key a file is written encrypted",
			is_encrypted_model_file(handle.read()),
			True,
		)
	shutil.copy(os.path.join(MODELS, "carol.dat"), os.path.join(MODELS, "frank.dat"))
	check(
		"the file of another user is refused",
		refused(lambda: read_model_file(os.path.join(MODELS, "frank.dat"), "frank"))
		is not None,
		True,
	)
	# frank.dat is the file of carol, it does not decrypt for another name
	matching, failures = verify_models_key(MODELS, KEY)
	check(
		"the right key decrypts the files",
		(matching, [f.split(":")[0] for f in failures]),
		(2, ["frank.dat"]),
	)
	matching, failures = verify_models_key(MODELS, b"x" * 32)
	check("another key is reported for each file", (matching, len(failures)), (0, 3))
	set_key(b"short")
	check(
		"a key of a wrong size is refused",
		"32 bytes"
		in (
			refused(lambda: read_model_file(os.path.join(MODELS, "carol.dat"), "carol"))
			or ""
		),
		True,
	)
	os.environ.pop("CREDENTIALS_DIRECTORY", None)
	check(
		"without the key an encrypted file is refused",
		"credential"
		in (
			refused(lambda: read_model_file(os.path.join(MODELS, "carol.dat"), "carol"))
			or ""
		),
		True,
	)


sys.exit(1 if failed else 0)
