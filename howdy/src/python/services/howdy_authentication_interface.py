import os
import gc
import ctypes
import contextlib
import re
import cv2
import pwd
import sys
import json
import time
import uuid
import select
import asyncio
import syslog
import threading
import traceback
import contextvars

from datetime import datetime, UTC

import numpy as np

from enum import StrEnum
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

from dbus_next import DBusError, Message, MessageType
from dbus_next.service import ServiceInterface, method

from .i18n import S  # type: ignore
from .config_file import read_config, get_non_empty  # type: ignore
from . import paths_factory  # type: ignore
from . import snapshot  # type: ignore
from .caller import (  # type: ignore
	CallerError,
	is_privileged,
	may_access,
	query_caller_pid,
	query_caller_uid,
)
from .file_util import read_model_file  # type: ignore
from .enroll_capture import flatten_models  # type: ignore
from .rotation import applied_rotation, rotate_frame  # type: ignore
from .recorders.video_capture import VideoCapture, NoDeviceException  # type: ignore


AUTHENTICATION_INTERFACE = "@authentication_interface@"

# How long the computer is held back at most for the end of a scan: logind lets a delay
# lock hold back the sleep for 5 seconds
SLEEP_WAIT = 3
LOGIN_BUS = "org.freedesktop.login1"
LOGIN_PATH = "/org/freedesktop/login1"
LOGIN_INTERFACE = "org.freedesktop.login1.Manager"

# How long a poll of the client is waited for when the keepalive has run out while
# the models were loaded
LOAD_KEEPALIVE_GRACE = 0.5

# How often it is looked whether the request that waits for a load is still wanted
CAMERA_WATCH_STEP = 0.05

# The longest timeout a caller without privileges can ask for, if the config does not
# allow more
UNPRIVILEGED_MAX_TIMEOUT = 60


@dataclass
class Args:
	auth_popup: bool
	timeout: float


class HowdyStatus(StrEnum):
	Running = "RUNNING"
	Success = "SUCCESS"
	NoMatch = "NO_MATCH"
	NoEnrolledFaces = "NO_ENROLLED_FACE"
	Timeout = "TIMEOUT"
	TooDark = "TOO_DARK"
	Cancelled = "CANCELLED"
	Cancelling = "CANCELLING"
	Error = "ERROR"
	NotInitialized = "NOT_INITIALIZED"
	NoDevice = "NO_DEVICE"
	KeepAliveTimeout = "KEEPALIVE_TIMEOUT"


# The units of a duration that the config file documents, in seconds
TIME_UNITS = {
	**dict.fromkeys(("", "s", "sec", "secs", "second", "seconds"), 1),
	**dict.fromkeys(("m", "min", "mins", "minute", "minutes"), 60),
	**dict.fromkeys(("h", "hour", "hours"), 3600),
	**dict.fromkeys(("d", "day", "days"), 86400),
}


def str_to_seconds(timestring):
	"""The seconds of a duration like 4, 4s, 2 m or 1 day. A ValueError for anything
	else: a unit that is not known must not be read as seconds."""
	if not isinstance(timestring, str):
		return timestring

	match = re.fullmatch(r"(-?[0-9]+)\s*([a-z]*)", timestring, re.IGNORECASE)
	if not match or match.group(2).lower() not in TIME_UNITS:
		raise ValueError(f"Invalid duration: '{timestring}'")
	return int(match.group(1)) * TIME_UNITS[match.group(2).lower()]


def str_to_bool(boolstring):
	return boolstring.lower() in ["true", "yes", "on", "y", "1"]


def probability_to_certainty(probability):
	p = max(0.0, min(100.0, float(probability)))
	if p <= 50:
		return 1.0 - p / 100.0
	return 0.5 * ((100.0 - p) / 50.0) ** 0.569323


# The sizes of the stored encodings
DLIB_ENCODING_SIZE = 128
OPENVINO_ENCODING_SIZE = 256

# How long the config file must stay the same before it is loaded, in seconds, and how
# often that is waited for
CONFIG_SETTLE_TIME = 0.05
CONFIG_ATTEMPTS = 10


class Preview(NamedTuple):
	has_face_model: bool
	config_changed: bool


def first_start_since_boot():
	"""systemd keeps the directory of the unit over a restart and removes it at the next
	boot: without the file in it this is the first start since then. The file is made
	before the models are loaded, a start that does not get through that is not repeated
	with them"""
	directory = os.environ.get("RUNTIME_DIRECTORY")
	if not directory:
		return False
	try:
		with open(os.path.join(directory, "started"), "x"):
			return True
	# It is there already, or can not be made: then every restart would be a first start
	except OSError:
		return False


class HowdyAuthenticator:
	# Set while unload_models() holds _models_lock
	_unloading = False

	# The first start of the daemon since the boot, preload_models = boot loads the models at it
	_first_start = False
	# Set by preload_for, a time.monotonic(): models loaded at the start are unloaded then if
	# no scan has used them, and not before with one. inf: not before a scan, 0: not set
	preload_until = 0.0

	def __init__(self, auth_ui):
		self._camera_lock = threading.Lock()
		self._initialized = False
		self._cleaned_up = False

		self.auth_ui = auth_ui
		self.ui_uid = None
		self.video_capture = None

		self.face_encoder = None
		self.face_detector = None
		self.pose_predictor = None
		self.spoof_detector = None
		self.spoof_detector_flir = None
		self.micromotion_detector = None
		self.texture_detector = None
		self.similarity_detector = None

		# Held while the config and the models are replaced, and by preview(),
		# which runs on another thread
		self._models_lock = threading.Lock()
		self._config_loaded = None
		self._model_options = None
		# The models are not loaded yet or were dropped to save memory: the settings
		# are in use all the same
		self._unloaded = False
		# Read before it is parsed, so that a change in between is seen at the next
		# request
		self._first_start = first_start_since_boot()
		self._load(self._config_text(), at_start=True)

	@staticmethod
	def _config_text():
		"""None if the config file can not be read"""
		try:
			with open(paths_factory.config_file_path(), "rb") as config_file:
				return config_file.read()
		except OSError:
			return None

	def _settled_config_text(self):
		"""The content of the config file once it is there as a whole: an editor that
		writes it in place leaves it empty or half written for a moment. None if it
		does not become so."""
		for _ in range(CONFIG_ATTEMPTS):
			before = self._config_text()
			time.sleep(CONFIG_SETTLE_TIME)
			if before and before == self._config_text():
				return before
		return None

	def _load(self, text, at_start=False):
		"""Apply the config, the models are only loaded if their options changed.
		At the start of the daemon they are only loaded if they are kept loaded."""
		self._initialized = False
		self._read_config(text)
		# Old snapshots go away even if no new ones are saved any more
		self._prune_snapshots()

		options = (
			self.use_openvino,
			self.use_cnn,
			self.openvino_device,
			self.use_anti_spoof,
			self.use_damo_flir,
			self.use_micromotion_detection,
			# The nod rubber stamp needs the landmarks
			self.config.getboolean("rubberstamps", "enabled"),
		)
		# Models that are not kept loaded anyway are left to the first authentication
		if (
			at_start
			and self.unload_after >= 0
			and self.preload_models != "always"
			and not (self._first_start and self.preload_models != "never")
		):
			self._unloaded = True
		elif options != self._model_options:
			self._model_options = None
			try:
				self._initialize_models()
			# A model that can not be loaded ends with sys.exit()
			except (Exception, SystemExit):
				# Only a preload does without the models, what is kept loaded has to
				# be there
				if not at_start or self.unload_after < 0:
					raise
				syslog.syslog(
					syslog.LOG_WARNING,
					"Preloading the models failed, the first authentication tries again",
				)
				syslog.syslog(syslog.LOG_WARNING, traceback.format_exc())
				self._drop_models()
				self._unloaded = True
			else:
				self._model_options = options
				self._unloaded = False
				if at_start and self.preload_for is not None:
					self.preload_until = (
						float("inf")
						if self.preload_for < 0
						else time.monotonic() + self.preload_for
					)
		self._initialize_checks()

		self._config_loaded = text
		self._initialized = True

	def _load_if_needed(self, changed):
		"""Load the config file if it was changed or the last try failed, False if it
		fails now"""
		if self._initialized and not self._unloaded and not changed:
			return True
		with self._models_lock:
			# Not loaded yet or dropped to save memory: they are loaded with the
			# settings in use, the file is not read for that
			text = None
			if changed or not self._unloaded:
				text = self._settled_config_text()
				if text is None:
					syslog.syslog(
						syslog.LOG_WARNING,
						"The config file is empty, can not be read or is still being written",
					)
					# The settings in use stay, without models there are none
					if not self._unloaded:
						return self._initialized

			if text is not None:
				syslog.syslog(
					syslog.LOG_INFO,
					"Loading the changed config"
					if changed
					else "Loading the config and the models anew",
				)
			try:
				self._load(self._config_loaded if text is None else text)
			# The models end the process if they can't be loaded at its start
			except (Exception, SystemExit):
				syslog.syslog(
					syslog.LOG_ERR,
					"Could not load the models"
					if text is None
					else "Could not load the changed config",
				)
				syslog.syslog(syslog.LOG_ERR, traceback.format_exc())
				# Nothing is authenticated with half of it, the next request tries again. With
				# OpenVINO the context goes too: it only knows the devices that were there when
				# it was made, not one whose driver was loaded since
				self._drop_models()
				self._unloaded = False
				return False
			return True

	def preview(self, username):
		"""What is known about a request before it starts: whether the user has a face
		model, otherwise there is nothing to look for, and whether the config file was
		changed, the authentication has to load it then. It is the one place where the
		file is compared. With a config that is not loaded yet a model of either
		detector counts, authenticate() looks again."""
		locked = self._models_lock.acquire(blocking=False)
		# Unloading is short and changes nothing of the config: waited for, not taken
		# for a change of it
		if not locked:
			# Without _unloading an unload may have ended between the two looks
			locked = self._models_lock.acquire(blocking=self._unloading)
		try:
			# While it is loaded right now, the authentication looks again
			changed = True
			if locked:
				text = self._config_text()
				changed = text is not None and text != self._config_loaded
			if locked and not changed and self._initialized:
				sizes = [self._encoding_size()]
			else:
				sizes = [DLIB_ENCODING_SIZE, OPENVINO_ENCODING_SIZE]
			return Preview(self._has_encodings(username, sizes), changed)
		finally:
			if locked:
				self._models_lock.release()

	def _encoding_size(self):
		return OPENVINO_ENCODING_SIZE if self.use_openvino else DLIB_ENCODING_SIZE

	@staticmethod
	def _has_encodings(username, sizes):
		"""Whether the user has a model with encodings of one of these sizes. True if
		that can not be said, the authentication then reports what is wrong."""
		try:
			models = json.loads(
				read_model_file(paths_factory.user_model_path(username), username)
			)
			return any(len(flatten_models(models, size)[0]) > 0 for size in sizes)
		except FileNotFoundError:
			return False
		except Exception:
			return True

	def _read_config(self, text=None):
		self.config = read_config(text=None if text is None else text.decode())

		# Get all config values needed
		self.use_cnn = self.config.getboolean("face_authentication", "use_cnn")
		self.use_openvino = self.config.getboolean(
			"face_authentication", "use_openvino"
		)
		# In seconds after a scan, -1 for never
		unload_after = str_to_seconds(
			get_non_empty(self.config, "face_authentication", "unload_models_after")
		)
		# A year is as good as never, far more would overflow the timer
		self.unload_after = max(-1, min(unload_after, 365 * 24 * 3600))
		self.preload_models = self.config.get(
			"face_authentication", "preload_models", fallback="boot"
		).lower()
		preload_for = self.config.get(
			"face_authentication", "preload_for", fallback=""
		)
		# -1 alone is until the first authentication, another negative time is a mistake
		# and counts as none
		# A time that can not be read is one too: the option is only about the preload, it
		# does not stop the daemon
		try:
			seconds = str_to_seconds(preload_for) if preload_for else -2
		except ValueError as exc:
			syslog.syslog(syslog.LOG_WARNING, f"preload_for is ignored: {exc}")
			seconds = -2
		self.preload_for = min(seconds, 365 * 24 * 3600) if seconds >= -1 else None
		self.timeout = str_to_seconds(
			get_non_empty(self.config, "face_authentication", "timeout")
		)
		# How long a caller without privileges has to wait after its authentication
		# before it can start the next one, so it can not keep the camera busy
		self.start_cooldown = max(
			0,
			str_to_seconds(
				get_non_empty(self.config, "face_authentication", "start_cooldown")
			),
		)
		certainty = self.config.getfloat("face_authentication", "certainty")
		# The setup of an older version has written values of another scale (2.2 to 4.2)
		if certainty < 50:
			syslog.syslog(
				syslog.LOG_WARNING,
				f"The certainty of {certainty} in [face_authentication] is very low, faces "
				"of other people may be accepted. It is a percentage, the default is 75",
			)
		self.certainty = round(probability_to_certainty(certainty), 5)
		# Invert certainty if we use openvino as for openvino 1 equals full match, while for dlib 0 equals full match
		if self.use_openvino:
			self.certainty = 1 - self.certainty
		self.confirmations = max(
			1, self.config.getint("face_authentication", "confirmations")
		)

		self.save_failed = self.config.getboolean("snapshots", "save_failed")
		self.save_successful = self.config.getboolean("snapshots", "save_successful")
		# How long and how many snapshots are kept, zero means no limit
		try:
			self.snapshot_max_age = max(
				0,
				str_to_seconds(self.config.get("snapshots", "retention")),
			)
		except ValueError as exc:
			# Nothing is deleted for its age on a guess
			syslog.syslog(
				syslog.LOG_WARNING,
				f"No snapshot is deleted for its age, retention can not be read: {exc}",
			)
			self.snapshot_max_age = 0
		self.snapshot_max_count = max(
			0, self.config.getint("snapshots", "max_snapshots")
		)

		self.use_anti_spoof = self.config.getboolean(
			"face_authentication", "use_anti_spoof"
		)
		self.anti_spoof_threshold = 1 - (
			self.config.getfloat("face_authentication", "anti_spoof_threshold") / 100
		)
		self.use_damo_flir = self.config.getboolean(
			"face_authentication", "use_damo_flir"
		)
		self.damo_flir_threshold = (
			self.config.getfloat("face_authentication", "damo_flir_threshold") / 100
		)

		self.use_micromotion_detection = self.config.getboolean(
			"face_authentication", "micromotion_detection"
		)
		self.micromotion_detection_buffer_size = self.config.getint(
			"face_authentication", "micromotion_detection_buffer_size"
		)
		self.micromotion_threshold = self.config.getfloat(
			"face_authentication", "micromotion_threshold"
		)

		self.use_texture_detection = self.config.getboolean(
			"face_authentication", "texture_detection"
		)
		self.texture_detection_buffer_size = self.config.getint(
			"face_authentication", "texture_detection_buffer_size"
		)
		self.texture_threshold = self.config.getfloat(
			"face_authentication", "texture_threshold"
		)

		self.use_similarity_detection = self.config.getboolean(
			"face_authentication", "similarity_detection"
		)
		self.similarity_detection_buffer_size = self.config.getint(
			"face_authentication", "similarity_detection_buffer_size"
		)
		self.identical_threshold = (
			self.config.getfloat("face_authentication", "identical_threshold") / 100
		)
		self.sudden_change_threshold = (
			self.config.getfloat("face_authentication", "sudden_change_threshold") / 100
		)

		self.auth_popup = self.config.getboolean(
			"face_authentication", "show_auth_popup"
		)
		self.dark_threshold = self.config.getfloat("video", "dark_threshold")
		self.rotate = self.config.getint("video", "rotate")
		self.openvino_device = (
			get_non_empty(self.config, "video", "openvino_device").upper().strip('"')
		)

	def _parse_args(self, args, limit_timeout=False):
		"""The only settings of a request are show-auth-popup and timeout,
		everything else comes from the config file"""
		result = Args(auth_popup=self.auth_popup, timeout=self.timeout)
		for arg in args:
			if arg == "show-auth-popup":
				result.auth_popup = True
			elif arg.startswith("timeout="):
				result.timeout = str_to_seconds(arg[8:])
			elif arg.startswith("show-auth-popup="):
				result.auth_popup = str_to_bool(arg[16:])
			else:
				syslog.syslog(
					syslog.LOG_WARNING, f"Ignoring the unknown argument '{arg}'"
				)
		# A caller without privileges can not keep the camera for longer than the config
		# says (or a minute): others get Busy meanwhile
		if limit_timeout and self.timeout >= 1:
			longest = max(self.timeout, UNPRIVILEGED_MAX_TIMEOUT)
			if result.timeout < 1 or result.timeout > longest:
				syslog.syslog(
					syslog.LOG_WARNING,
					f"The requested timeout is too long for this caller, using {longest}s",
				)
				result.timeout = longest

		# If timeout is below 1, we set it to sys.maxsize which is basically infinite
		if result.timeout < 1:
			result.timeout = sys.maxsize
		return result

	def _initialize_models(self):
		# The old ones go first, and none stays of a check that is turned off now
		close_detector = getattr(self.face_detector, "close", None)
		if close_detector is not None:
			close_detector()
		self.face_encoder = None
		self.face_detector = None
		self.pose_predictor = None
		self.spoof_detector = None
		self.spoof_detector_flir = None
		self.micromotion_detector = None

		# fmt: off
		# Start face detector, encoder and predictor
		if self.use_openvino:
			try:
				from . import openvino_face # type: ignore

				try:
					self._load_openvino_models(openvino_face)
				except openvino_face.OpenVINOException as exc:
					syslog.syslog(syslog.LOG_ERR, f"OpenVINO init failed: '{exc.message}'")
					syslog.syslog(syslog.LOG_ERR, S("OpenVINO data files have not been downloaded, please run the following commands:"))
					syslog.syslog(syslog.LOG_ERR, f"\tcd {paths_factory.openvino_data_dir_path()}")
					syslog.syslog(syslog.LOG_ERR, "\tsudo ./install.sh")
					sys.exit(1)
			except Exception:
				syslog.syslog(syslog.LOG_ERR, "OpenVINO init failed")
				syslog.syslog(syslog.LOG_ERR, traceback.format_exc())
				sys.exit(1)
		else:
			import dlib

			def error_message():
				syslog.syslog(syslog.LOG_ERR, S("DLIB data files have not been downloaded, please run the following commands:"))
				syslog.syslog(syslog.LOG_ERR, f"\tcd {paths_factory.dlib_data_dir_path()}")
				syslog.syslog(syslog.LOG_ERR, "\tsudo ./install.sh")
				sys.exit(1)

			if self.use_cnn:
				if not os.path.isfile(
					paths_factory.mmod_human_face_detector_path()
				):
					syslog.syslog(syslog.LOG_ERR, "DLib Face-Detector model does not exist")
					error_message()
				# In a process of its own: here it would stall every other thread
				from . import cnn_process # type: ignore

				self.face_detector = cnn_process.CnnDetector(
					paths_factory.mmod_human_face_detector_path()
				)
			else:
				self.face_detector = dlib.get_frontal_face_detector()
			self._model_loaded()

			if not os.path.isfile(
				paths_factory.shape_predictor_5_face_landmarks_path()
			):
				syslog.syslog(syslog.LOG_ERR, "DLib Landmark-Model model does not exist")
				error_message()
			self.pose_predictor = dlib.shape_predictor(
				paths_factory.shape_predictor_5_face_landmarks_path()
			)

			if not os.path.isfile(
				paths_factory.dlib_face_recognition_resnet_model_v1_path()
			):
				syslog.syslog(syslog.LOG_ERR, "DLib Face-Encoder model does not exist")
				error_message()
			self.face_encoder = dlib.face_recognition_model_v1(
				paths_factory.dlib_face_recognition_resnet_model_v1_path()
			)

			if self.use_micromotion_detection:
				from . import dlib_face # type: ignore
				self.micromotion_detector = dlib_face.MicroMotionDetector()
		# fmt: on

	def _load_openvino_models(self, openvino_face):
		"""Load the models side by side: reading and compiling each one takes its time,
		and they do not depend on each other. A model that fails is the error of the
		whole, the others are waited for all the same."""
		# The context is made here, the threads must not each make their own
		openvino_face._get_core()
		# The nod rubber stamp needs the landmarks, also without micromotion detection
		nod = self.config.getboolean("rubberstamps", "enabled")
		wanted = {
			"face_detector": openvino_face.FaceDetector,
			"face_encoder": openvino_face.FaceEncoder,
			"spoof_detector": openvino_face.SpoofDetector if self.use_anti_spoof else None,
			"spoof_detector_flir": openvino_face.SpoofDetectorFlir if self.use_damo_flir else None,
			"landmarks": openvino_face.MicroMotionDetector
			if self.use_micromotion_detection or nod
			else None,
		}
		with ThreadPoolExecutor(len(wanted), thread_name_prefix="howdy-load") as pool:
			loads = {
				name: pool.submit(model, device=self.openvino_device)
				for name, model in wanted.items()
				if model is not None
			}
			models = {"face_detector": loads.pop("face_detector").result()}
			self._model_loaded()
			models.update((name, load.result()) for name, load in loads.items())

		landmarks = models.pop("landmarks", None)
		for name, model in models.items():
			setattr(self, name, model)
		if self.use_micromotion_detection:
			self.micromotion_detector = landmarks
		if nod:
			self.pose_predictor = landmarks.landmarks

	def _model_loaded(self):
		"""The first model is there: a scan that waits for the load opens its camera"""
		if self._first_model_loaded is not None:
			self._first_model_loaded()

	def _initialize_checks(self):
		"""The checks without a model"""
		self.texture_detector = None
		self.similarity_detector = None
		# fmt: off
		if self.use_texture_detection or self.use_similarity_detection:
			from . import anti_spoof_core # type: ignore
			if self.use_texture_detection:
				self.texture_detector = anti_spoof_core.TextureDetector()
			if self.use_similarity_detection:
				self.similarity_detector = anti_spoof_core.SimilarityDetector()
		# fmt: on

	# Set by authenticate() for its load, called once the first model is there
	_first_model_loaded = None

	def authenticate(self, username, args, cancel_event, timeout, config_changed=False):
		# Returns Success, NoMatch, Timeout, NoDevice, Cancelled or Error.

		# Only one instance can use the camera at the same time.
		with self._camera_lock:
			if cancel_event.is_set() or timeout.process_ended():
				return HowdyStatus.Cancelled
			camera = None
			parsed = None
			scanning = False
			# Nothing of this request has come to the face recognition yet
			self._models_used = False

			def start_camera():
				"""Show the popup and open the camera on a thread of its own, once"""
				nonlocal camera, parsed
				if camera is not None:
					return
				self._cleaned_up = False
				parsed = self._parse_args(args, timeout.limit)
				if parsed.auth_popup:
					try:
						self.ui_uid = pwd.getpwnam(username).pw_uid
						# self.auth_ui.Show(self.ui_uid, S("Starting up..."))
						self.auth_ui.Show(self.ui_uid, S("Face authentication..."))
					except Exception:
						self.ui_uid = None
						syslog.syslog(
							syslog.LOG_ERR,
							"Howdy authentication popup could not be created",
						)
						syslog.syslog(syslog.LOG_ERR, traceback.format_exc())
				pool = ThreadPoolExecutor(1, thread_name_prefix="howdy-camera")
				camera = pool.submit(VideoCapture, self.config)
				pool.shutdown(wait=False)

			load_done = threading.Event()
			load_watch = None

			def unwanted():
				"""Whether nobody wants the result of the load any more"""
				# dlib stalls every other thread while it loads: a poll of the client may
				# still wait to be handled, the keepalive says nothing then
				return (
					cancel_event.is_set()
					or timeout.process_ended()
					or (self.use_openvino and timeout.time <= time.monotonic())
				)

			def release_unwanted():
				"""Release the camera that was opened during the load once nobody wants the
				result any more. Nothing else uses it or the popup while this runs"""
				nonlocal camera
				while not load_done.wait(CAMERA_WATCH_STEP):
					# Not while it is still being opened, one that failed is logged later
					if not unwanted() or not camera.done() or camera.exception():
						continue
					try:
						camera.result().release()
						syslog.syslog(syslog.LOG_INFO, "The camera is released")
					except Exception:
						syslog.syslog(syslog.LOG_WARNING, "Releasing the camera failed")
						syslog.syslog(syslog.LOG_WARNING, traceback.format_exc())
					if self.ui_uid is not None:
						self.auth_ui.Close(self.ui_uid)
						self.ui_uid = None
					camera = None
					return

			def first_model_loaded():
				nonlocal load_watch
				try:
					if (
						not unwanted()
						and self._has_encodings(username, [self._encoding_size()])
					):
						start_camera()
						load_watch = threading.Thread(
							target=release_unwanted,
							name="howdy-load-watch",
							daemon=True,
						)
						load_watch.start()
				except Exception:
					# The scan tries again after the load
					syslog.syslog(
						syslog.LOG_WARNING, "Opening the camera during the load failed"
					)
					syslog.syslog(syslog.LOG_WARNING, traceback.format_exc())

			try:
				# Whatever changed the config, howdy set or an editor, it counts from now on.
				# A load takes its time and the camera does too: it is opened as soon as the
				# first model is there, which says that the models can be loaded at all
				self._first_model_loaded = first_model_loaded
				try:
					loaded = self._load_if_needed(config_changed)
				finally:
					self._first_model_loaded = None
					load_done.set()
					if load_watch is not None:
						load_watch.join()
				if not loaded:
					return HowdyStatus.NotInitialized
				# Loading takes its time: nobody may want the result any more
				if cancel_event.is_set() or timeout.process_ended():
					return HowdyStatus.Cancelled
				if timeout.time <= time.monotonic():
					# dlib stalls every other thread while it loads: a poll of the client
					# may still wait to be handled
					if cancel_event.wait(LOAD_KEEPALIVE_GRACE) or timeout.process_ended():
						return HowdyStatus.Cancelled
					if timeout.time <= time.monotonic():
						return HowdyStatus.KeepAliveTimeout
				# Nothing to look for, neither the popup nor the camera are needed.
				# preview() could not say that for a config that was not loaded yet
				if not self._has_encodings(username, [self._encoding_size()]):
					return HowdyStatus.NoEnrolledFaces

				scanning = True
				self._cleaned_up = False

				if self.similarity_detector is not None:
					self.similarity_detector.init(self.similarity_detection_buffer_size)

				start_camera()
				args = parsed
				try:
					self.video_capture = camera.result()
				except NoDeviceException as exc:
					syslog.syslog(syslog.LOG_ERR, exc.message)
					return HowdyStatus.NoDevice
				timeout.camera_open = True
				# preload_for = -1: that was the authentication the models were kept for
				if self.preload_until == float("inf"):
					self.preload_until = 0.0

				return self._authenticate(username, args, cancel_event, timeout)
			except Exception:
				syslog.syslog(
					syslog.LOG_ERR, "Howdy authentication failed with exception"
				)
				syslog.syslog(syslog.LOG_ERR, traceback.format_exc())
				self._discard_failed_models()
				return HowdyStatus.Error
			finally:
				# Opened while the models were loaded and the scan did not come to it
				if camera is not None and self.video_capture is None:
					failed = camera.exception()
					if failed is None:
						self.video_capture = camera.result()
						self._cleaned_up = False
					# The scan has said so itself
					elif not scanning:
						syslog.syslog(
							syslog.LOG_WARNING, f"Opening the camera failed: {failed}"
						)

				# Release the camera and terminate the auth UI if still running
				# A request that ended before the scan and without the camera has nothing to release
				if (scanning or camera is not None) and not self._cleaned_up:
					self._cleaned_up = True

					if self.micromotion_detector is not None:
						self.micromotion_detector.reset()

					if self.texture_detector is not None:
						self.texture_detector.reset()

					if self.similarity_detector is not None:
						self.similarity_detector.reset()

					# Release the camera if we opened one (safe if missing/already released)
					if self.video_capture is not None:
						try:
							self.video_capture.release()
						except Exception:
							pass
						finally:
							self.video_capture = None

					# Exit the auth ui process if there is one
					if self.ui_uid is not None:
						self.auth_ui.Close(self.ui_uid)
						self.ui_uid = None

	def unload_models(self):
		"""Unless unload_models_after is -1 the models (and the OpenVINO context) are
		dropped, the next authentication loads them again."""
		if self.unload_after < 0 or self._unloaded:
			return
		# Not under a scan
		with self._camera_lock:
			# Before the lock: preview() must not find it taken without the flag
			self._unloading = True
			try:
				with self._models_lock:
					try:
						self._drop_models()
					except Exception:
						# Half of them may be gone, the next request reads the config file
						self._initialized = False
						self._model_options = None
						raise
					# After a load that has failed there are none, the next request reads
					# the config file then
					self._unloaded = self._initialized
					gc.collect()
					# What was freed goes back to the system, otherwise the process keeps
					# most of it
					with contextlib.suppress(OSError, AttributeError):
						ctypes.CDLL(None).malloc_trim(0)
					if self._unloaded:
						syslog.syslog(syslog.LOG_INFO, "The models are unloaded")
			finally:
				self._unloading = False

	def _drop_models(self):
		"""The models (and the OpenVINO context) go, _models_lock has to be held"""
		close_detector = getattr(self.face_detector, "close", None)
		if close_detector is not None:
			close_detector()
		self.face_encoder = None
		self.face_detector = None
		self.pose_predictor = None
		self.spoof_detector = None
		self.spoof_detector_flir = None
		self.micromotion_detector = None
		# Also after a change to dlib, the context of before would stay
		openvino_face = sys.modules.get(f"{__package__}.openvino_face")
		if openvino_face is not None:
			# Only now: no model is alive any more
			openvino_face.reset_core()
		self._model_options = None

	def reload_models(self):
		"""The computer has woken up: what was loaded onto a device (a GPU) may be gone, so the
		OpenVINO context and the models are made anew, now and not only when the next
		request needs them"""
		if not getattr(self, "use_openvino", False):
			return
		# Nothing to make anew, the next authentication does
		# Unless the models of the start are still to be kept
		if self.unload_after >= 0 and time.monotonic() >= self.preload_until:
			self.unload_models()
			return
		with self._models_lock:
			syslog.syslog(
				syslog.LOG_INFO,
				"The computer has woken up, the OpenVINO context and the models are loaded anew",
			)
			self._drop_models()
			self._initialized = False
		# Without models the last try has failed, so this loads them. If it fails the next
		# request tries again
		if self._load_if_needed(False):
			syslog.syslog(syslog.LOG_INFO, "The models are ready again")
		else:
			syslog.syslog(
				syslog.LOG_WARNING,
				"The models could not be loaded anew, the next request tries again",
			)

	def _discard_failed_models(self):
		"""After an error of the face recognition the next authentication loads the
		models anew. A GPU can lose what was loaded onto it, while the computer sleeps for
		example, and the daemon goes on running then"""
		if not self._models_used:
			return
		syslog.syslog(
			syslog.LOG_WARNING,
			"The models are loaded anew for the next authentication",
		)
		with self._models_lock:
			self._model_options = None
			self._initialized = False

	def _keep_popup_alive(self):
		if self.ui_uid is not None:
			try:
				self.auth_ui.keep_alive(self.ui_uid)
			except Exception:
				pass

	def _prune_snapshots(self):
		try:
			snapshot.prune(self.snapshot_max_age, self.snapshot_max_count)
		except Exception as exc:
			syslog.syslog(
				syslog.LOG_WARNING, f"Could not delete the old snapshots: {exc}"
			)

	def _make_snapshot(self, snapframes, kind, scan_time, frames, lowest_certainty):
		"""Save the first frames of the scan with some metadata, see [snapshots] in
		config.ini. A snapshot that can't be saved must never change the result of
		the authentication."""
		try:
			snapshot.generate(
				snapframes,
				[
					kind + S(" LOGIN"),
					S("Date: ") + datetime.now(UTC).strftime("%Y/%m/%d %H:%M:%S UTC"),
					S("Scan time: ") + str(round(scan_time, 2)) + "s",
					S("Frames: ")
					+ str(frames)
					+ " ("
					+ str(round(frames / max(scan_time, 1e-9), 2))
					+ "FPS)",
					S("Hostname: ") + os.uname().nodename,
					S("Best certainty value: ") + str(round(lowest_certainty * 10, 1)),
				],
			)
			snapshot.prune(self.snapshot_max_age, self.snapshot_max_count)
		except Exception as exc:
			syslog.syslog(syslog.LOG_ERR, f"Could not save the snapshot: {exc}")

	def _authenticate(self, username, args, cancel_event, timeout):
		def send_to_ui(message=None, subtext=None, frame_counter=False):
			# Send message to the auth ui

			# Only execute if the uid is defined (which means the popup was called)
			if self.ui_uid is not None:
				# Try to send the message to the auth ui, but it's okay if that fails
				try:
					if message is not None:
						self.auth_ui.update_message(self.ui_uid, message)
					if subtext is not None:
						self.auth_ui.update_subtext(self.ui_uid, subtext)
					if frame_counter:
						# Form a string to let the user know we're real busy
						subtext = f"Scanned {valid_frames - dark_tries} frames"
						if dark_tries > 1:
							subtext += f" (skipped {dark_tries} dark frames)"
						# Show it in the ui as subtext
						self.auth_ui.update_subtext(self.ui_uid, subtext)
				except Exception:
					pass

		# The model file contents
		models = []
		# Encoded face models
		encodings = []
		# Amount of ignored 100% black frames
		black_tries = 0
		# Amount of ignored dark frames
		dark_tries = 0
		dark_running_total = 0
		# Total amount of frames captured
		frames = 0
		valid_frames = 0
		# Frames whose best match already fell inside the threshold. One frame under
		# the bar is a weak signal: a scan produces dozens of independent looks, so
		# the frame that decides authentication is the *minimum* of many draws, and a
		# single blurred or oddly lit outlier can carry a stranger through. Demanding
		# several agreeing frames removes that outlier without moving the threshold.
		confirmations_seen = 0
		# The first frames of the scan for the snapshot, if enabled
		snapframes = []
		# The lowest certainty value (distance) of all frames, for the snapshot
		lowest_certainty = 10
		# What the checks measure over several frames, for each way the frames are
		# turned (a face has another place and shape in a turned frame): the face
		# and the buffers of the movement and the texture
		tracked = {}

		# send_to_ui(message=S("Starting up..."))

		# Try to load the face model from the models folder
		try:
			# The models decide who is let in, so only a file that nobody else can change is used
			models = json.loads(
				read_model_file(paths_factory.user_model_path(username), username)
			)
			encoding_size = 256 if self.use_openvino else 128
			encodings, _ = flatten_models(models, encoding_size)
		except FileNotFoundError:
			return HowdyStatus.NoEnrolledFaces

		# Check if the file contains a model
		if len(encodings) < 1:
			return HowdyStatus.NoEnrolledFaces

		if self.use_openvino:
			encodings = np.array(encodings)

		# Fetch the max frame height
		max_height = self.config.getfloat("video", "max_height")

		# Get the height of the image (which would be the width if screen is portrait oriented)
		height = self.video_capture.internal.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1
		if self.rotate >= 2:
			height = self.video_capture.internal.get(cv2.CAP_PROP_FRAME_WIDTH) or 1
		# Calculate the amount the image has to shrink
		scaling_factor = (max_height / height) or 1

		# Initiate histogram equalization
		clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))

		# Let the ui know that we're ready
		# send_to_ui(message=S("Identifying you..."))
		# send_to_ui(message=S("Face authentication..."))

		# Start the read loop
		start_time = time.monotonic()
		while timeout.time > time.monotonic():
			if timeout.process_ended():
				syslog.syslog(
					syslog.LOG_INFO,
					"Process gone: the program that has asked for the authentication has ended, the scan is cancelled",
				)
				return HowdyStatus.Cancelled
			if cancel_event.is_set():
				return HowdyStatus.Cancelled

			# Increment the frame count every loop
			frames += 1

			send_to_ui(frame_counter=True)
			# Also when the text stays the same, with black frames for example
			self._keep_popup_alive()

			# Stop if we've exceeded the time limit
			if time.monotonic() - start_time > args.timeout:
				# Create a timeout snapshot if enabled
				if self.save_failed:
					self._make_snapshot(
						snapframes,
						S("FAILED"),
						time.monotonic() - start_time,
						frames,
						lowest_certainty,
					)

				if dark_tries == valid_frames:
					syslog.syslog(
						syslog.LOG_ERR,
						S(
							"All frames were too dark, please check dark_threshold in config\nAverage darkness: {}, Threshold: {}"
						).format(
							dark_running_total / max(1, valid_frames),
							self.dark_threshold,
						),
					)
					return HowdyStatus.TooDark
				else:
					return HowdyStatus.Timeout

			# Grab a single frame of video
			try:
				frame, gsframe = self.video_capture.read_frame()
			except NoDeviceException as exc:
				syslog.syslog(syslog.LOG_ERR, exc.message)
				return HowdyStatus.Error

			# If snapshots have been turned on, start capturing frames for the snapshot
			if (self.save_failed or self.save_successful) and len(snapframes) < 3:
				snapframes.append(frame.copy())

			gsframe = clahe.apply(gsframe)

			# Create a histogram of the image with 8 values
			hist = cv2.calcHist([gsframe], [0], None, [8], [0, 256])
			# All values combined for percentage calculation
			hist_total = np.sum(hist)

			# Calculate frame darkness
			darkness = hist[0] / hist_total * 100

			# If the image is fully black due to a bad camera read,
			# skip to the next frame
			if (hist_total == 0) or (darkness == 100):
				black_tries += 1
				continue

			dark_running_total += darkness
			valid_frames += 1

			# If the image exceeds darkness threshold due to subject distance,
			# skip to the next frame
			if darkness > self.dark_threshold:
				dark_tries += 1
				continue

			# If the height is too high
			if scaling_factor != 1:
				# Apply that factor to the frame
				frame = cv2.resize(
					frame,
					None,
					fx=scaling_factor,
					fy=scaling_factor,
					interpolation=cv2.INTER_AREA,
				)
				gsframe = cv2.resize(
					gsframe,
					None,
					fx=scaling_factor,
					fy=scaling_factor,
					interpolation=cv2.INTER_AREA,
				)

			# Check portrait in addition to landscape (1), portrait only (2) or
			# turn the frame by a fixed amount (3, 4)
			frame = rotate_frame(frame, self.rotate, frames)
			gsframe = rotate_frame(gsframe, self.rotate, frames)

			self._models_used = True
			if (
				self.spoof_detector is not None
				and self.spoof_detector(frame) > self.anti_spoof_threshold
			):
				continue

			# Get all faces from that frame as encodings
			# Upsamples 1 time
			face_locations = self.face_detector(gsframe, 1)

			if len(face_locations) == 0:
				continue
			if self.use_cnn and not self.use_openvino:
				face_locations = [fl.rect for fl in face_locations]

			def describe(face, frame=frame):
				"""The encoding and, with dlib, the landmarks of a face, how close it
				is to the closest model and the similarity to the most similar one with
				OpenVINO. None without an encoding."""
				if self.use_openvino:
					encoding = self.face_encoder.encode(frame, face)
					if encoding is None:
						return None
					return encoding, None, np.dot(encodings, encoding).max()
				landmarks = self.pose_predictor(frame, face)
				encoding = np.array(
					self.face_encoder.compute_face_descriptor(frame, landmarks, 1)
				)
				return (
					encoding,
					landmarks,
					np.linalg.norm(encodings - encoding, axis=1).min(),
				)

			# One face per frame, the one that is most like the models: the liveness
			# checks compare a frame with the ones before, which only says something
			# about one and the same person
			fl = face_locations[0]
			# Only computed here if there is a choice to make, the checks may reject
			# the face before
			description = None
			if len(face_locations) > 1:
				candidates = [(face, describe(face)) for face in face_locations]
				candidates = [c for c in candidates if c[1] is not None]
				if not candidates:
					continue
				pick = max if self.use_openvino else min
				fl, description = pick(candidates, key=lambda c: c[1][2])

			rotation = applied_rotation(self.rotate, frames)
			before = tracked.get(rotation)
			checks = (
				(self.micromotion_detector, self.micromotion_detection_buffer_size),
				(self.texture_detector, self.texture_detection_buffer_size),
			)
			# Another place is another face, like a second picture next to the first
			# one: the jump is no movement, and what was measured is not about this one
			if before is None or not before[0].contains(fl.center()):
				for detector, size in checks:
					if detector is not None:
						detector.init(size)
				buffers = [d.buffer if d is not None else None for d, _ in checks]
			else:
				buffers = before[1]
				for (detector, _), buffer in zip(checks, buffers):
					if detector is not None:
						detector.buffer = buffer
			tracked[rotation] = (fl, buffers)

			if (
				self.spoof_detector_flir is not None
				and self.spoof_detector_flir(frame, fl) < self.damo_flir_threshold
			):
				continue

			if self.texture_detector is not None:
				# No value means the face is outside of the frame, reject it
				texture = self.texture_detector(gsframe, fl)
				if texture is None or texture < self.texture_threshold:
					continue

			if self.micromotion_detector is not None:
				if self.use_openvino:
					movement = self.micromotion_detector(frame, fl)
				else:
					shape = (
						self.pose_predictor(frame, fl)
						if description is None
						else description[1]
					)
					movement = self.micromotion_detector(shape)
				if movement < self.micromotion_threshold:
					continue

			if description is None:
				description = describe(fl)
				if description is None:
					continue
			face_encoding, _, best = description

			if self.use_openvino:
				# OpenVINO matches are a similarity, the lowest certainty is a distance
				lowest_certainty = min(lowest_certainty, 1 - best)
				accept = self.certainty < best < 1
			else:
				# Update certainty if we have a new low
				lowest_certainty = min(lowest_certainty, best)
				accept = 0 < best < self.certainty

			if self.similarity_detector is not None:
				similarity, stale = self.similarity_detector(
					face_encoding, self.identical_threshold
				)
				if stale or similarity < self.sudden_change_threshold:
					continue

			# Check if a match that's confident enough
			if accept:
				confirmations_seen += 1
				if confirmations_seen < self.confirmations:
					# Keep scanning until enough separate frames agree
					continue

				# Resend the frame info once more before we terminate
				send_to_ui(frame_counter=True)

				# Make snapshot if enabled
				if self.save_successful:
					self._make_snapshot(
						snapframes,
						S("SUCCESSFUL"),
						time.monotonic() - start_time,
						frames,
						lowest_certainty,
					)

				# Run the rubberstamps if enabled, they can still deny the authentication
				if self.config.getboolean("rubberstamps", "enabled"):
					from . import rubberstamps  # type: ignore

					send_to_ui(subtext="")
					try:
						stamps_passed = rubberstamps.execute(
							self.config,
							lambda message=None, subtext=None: send_to_ui(
								message=message, subtext=subtext
							),
							{
								"video_capture": self.video_capture,
								"face_detector": self.face_detector,
								"pose_predictor": self.pose_predictor,
								"clahe": clahe,
								"scaling_factor": scaling_factor,
								"rotation": applied_rotation(self.rotate, frames),
							},
							cancel_event,
							keep_alive=self._keep_popup_alive,
							# The client has gone, nobody waits for the result
							abandoned=lambda: (
								timeout.time <= time.monotonic()
								or timeout.process_ended()
							),
						)
					except rubberstamps.StampCancelled:
						if cancel_event.is_set() or timeout.process_ended():
							return HowdyStatus.Cancelled
						return HowdyStatus.KeepAliveTimeout

					if not stamps_passed:
						return HowdyStatus.NoMatch

				# End peacefully
				return HowdyStatus.Success
		return HowdyStatus.KeepAliveTimeout


class Timeout:
	def __init__(self, timeout, limit=False):
		self.time = timeout
		# The caller has no privileges, the timeout it asks for is limited
		self.limit = limit
		# A pidfd of the program that has asked, if the request is followed ("track-client")
		self.pidfd = None
		# Its connection to the bus is gone (only for the log, the request is cancelled then)
		self.connection_lost = False
		# Set by the scan once the models are loaded and the camera is open. Until then
		# GetResult says LOADING, the client asks the user to look into the camera only after that
		self.camera_open = False

	def process_ended(self):
		"""The program that has asked has ended. Also when its connection to the bus is
		still open, a process it has forked can hold it"""
		if self.pidfd is None:
			return False
		# poll(), select() only takes descriptors below 1024
		poller = select.poll()
		poller.register(self.pidfd, select.POLLIN)
		return bool(poller.poll(0))

	def close(self):
		if self.pidfd is not None:
			os.close(self.pidfd)
			self.pidfd = None


# The sender of the method call that is handled. dbus-next does not tell the
# methods who calls, remember_sender() (a message handler of the bus) keeps it.
current_sender = contextvars.ContextVar("current_sender", default=None)


def remember_sender(msg):
	if msg.message_type == MessageType.METHOD_CALL:
		current_sender.set(msg.sender)
	return None


class AuthenticationInterface(ServiceInterface):
	def __init__(self, ui_service, bus):
		super().__init__(AUTHENTICATION_INTERFACE)

		self.bus = bus

		self.authenticator = HowdyAuthenticator(ui_service)
		self.executor = ThreadPoolExecutor(
			max_workers=1,
			thread_name_prefix="howdy-auth",
		)
		self.unload_timer = None
		self.unload_at = 0.0

		self.lock = threading.Lock()
		self.requests = {}
		self.active_request = None
		# Models preloaded at the start go after preload_for, without it like those of a
		# scan. Without any there is nothing to unload
		self._unload_later(at_start=True)
		self.cooldown_until = {}
		self.busy_callers = set()
		# Between the computer going to sleep and being awake again
		self.sleeping = False
		# The delay lock of logind, see watch_sleep()
		self.sleep_lock = None
		self.sleep_tasks = set()

	async def caller_uid(self):
		"""The uid of the caller, identified by the bus and not by what it claims"""
		try:
			return await query_caller_uid(self.bus, current_sender.get())
		except CallerError as exc:
			raise DBusError("org.howdy.Authentication.NotAuthorized", str(exc)) from exc

	@method()
	async def StartAuthentication(self, username: "s", args: "as") -> "s":  # type: ignore
		try:
			target_uid = pwd.getpwnam(username).pw_uid
		except KeyError:
			raise DBusError(
				"org.howdy.Authentication.InvalidUser",
				"Unknown user",
			)

		sender = current_sender.get()
		# Asked for by the PAM module: it keeps its connection while it waits for the result
		track_client = "track-client" in args
		args = [arg for arg in args if arg != "track-client"]

		caller_uid = await self.caller_uid()
		trusted = is_privileged(caller_uid, True)
		if not trusted and target_uid != caller_uid:
			raise DBusError(
				"org.howdy.Authentication.NotAuthorized",
				"Only the own user can be authenticated",
			)

		# Skip repeated model reads for callers already rejected during an active
		# authentication, and for callers in cooldown.
		with self.lock:
			if (
				not trusted
				and self.active_request is not None
				and caller_uid in self.busy_callers
			):
				raise DBusError(
					"org.howdy.Authentication.Busy",
					"An authentication is already running",
				)
			if not trusted and time.monotonic() < self.cooldown_until.get(
				caller_uid, 0
			):
				raise DBusError(
					"org.howdy.Authentication.Busy",
					"Too many authentications, try again in a moment",
				)

		# A user without a face model is answered at once, without the camera and
		# whatever else is running. The client must not tell it from a scan that is
		# about to start, it would ask the user to look into the camera.
		preview = self.authenticator.preview(username)
		has_model = preview.has_face_model

		with self.lock:
			# No camera is opened on the way to sleep, the client asks again
			if has_model and self.sleeping:
				raise DBusError(
					"org.howdy.Authentication.Sleeping",
					"The computer goes to sleep",
				)
			if has_model and self.active_request is not None:
				if not trusted:
					self.busy_callers.add(caller_uid)
				raise DBusError(
					"org.howdy.Authentication.Busy",
					"An authentication is already running",
				)
			if not trusted and time.monotonic() < self.cooldown_until.get(
				caller_uid, 0
			):
				raise DBusError(
					"org.howdy.Authentication.Busy",
					"Too many authentications, try again in a moment",
				)

			timeout = Timeout(time.monotonic() + 2, limit=not trusted)
			request_id = str(uuid.uuid4())
			cancel_event = threading.Event()

			if not has_model:
				self.requests[request_id] = {
					"owner": caller_uid,
					"status": HowdyStatus.NoEnrolledFaces,
					"cancel": cancel_event,
					"timeout": timeout,
				}
				# Nobody can use this to keep asking, either
				if not trusted and self.authenticator.start_cooldown > 0:
					self.cooldown_until[caller_uid] = (
						time.monotonic() + self.authenticator.start_cooldown
					)
				self._clear_later(request_id)
				return request_id

			self.requests[request_id] = {
				"owner": caller_uid,
				"status": HowdyStatus.Running,
				"cancel": cancel_event,
				"timeout": timeout,
			}
			self.busy_callers.clear()
			self.active_request = request_id

		if track_client:
			await self.follow_client(request_id, sender, timeout)

		def run_authentication():
			try:
				result = self.authenticator.authenticate(
					username, args, cancel_event, timeout, preview.config_changed
				)
			except Exception:
				syslog.syslog(syslog.LOG_ERR, "Authentication worker failed")
				syslog.syslog(syslog.LOG_ERR, traceback.format_exc())
				result = HowdyStatus.Error

			# How it ended, and what has become of the client
			syslog.syslog(
				syslog.LOG_INFO,
				f"Authentication {request_id[:8]} ended: {result}"
				+ (", cancelled" if cancel_event.is_set() else "")
				+ (", bus gone" if timeout.connection_lost else "")
				+ (", process gone" if timeout.process_ended() else ""),
			)
			timeout.close()

			with self.lock:
				request = self.requests.get(request_id)

				if request is not None:
					# Cancellation takes precedence over a late result.
					if cancel_event.is_set():
						request["status"] = HowdyStatus.Cancelled
					elif isinstance(result, HowdyStatus):
						request["status"] = result
					else:
						request["status"] = HowdyStatus.Error

				if not trusted and self.authenticator.start_cooldown > 0:
					now = time.monotonic()
					self.cooldown_until[caller_uid] = (
						now + self.authenticator.start_cooldown
					)
					self.cooldown_until = {
						uid: until
						for uid, until in self.cooldown_until.items()
						if until > now
					}

				if self.active_request == request_id:
					self.active_request = None
					self.busy_callers.clear()

			self._clear_later(request_id)
			# From the last scan on
			self._unload_later()

		self.executor.submit(run_authentication)
		return request_id

	async def _bus_daemon(self, member, signature, body):
		return await self.bus.call(
			Message(
				destination="org.freedesktop.DBus",
				path="/org/freedesktop/DBus",
				interface="org.freedesktop.DBus",
				member=member,
				signature=signature,
				body=body,
			)
		)

	async def watch_disconnects(self):
		"""Have the bus tell about every connection that goes away, see on_message()"""
		reply = await self._bus_daemon(
			"AddMatch",
			"s",
			[
				"type='signal',sender='org.freedesktop.DBus',"
				"interface='org.freedesktop.DBus',member='NameOwnerChanged',arg2=''"
			],
		)
		if reply.message_type == MessageType.ERROR:
			syslog.syslog(
				syslog.LOG_WARNING,
				f"Closed connections of clients can not be seen: {reply.body[0]}",
			)

	async def watch_sleep(self):
		"""Hold a delay lock of logind, so that the computer waits for the end of a
		running scan before it goes to sleep: a camera that is open then can stay on after
		the wakeup. Without logind the signal is followed all the same, see on_message()"""
		try:
			reply = await self._bus_daemon(
				"AddMatch",
				"s",
				[
					f"type='signal',sender='{LOGIN_BUS}',path='{LOGIN_PATH}',"
					f"interface='{LOGIN_INTERFACE}',member='PrepareForSleep'"
				],
			)
			if reply.message_type == MessageType.ERROR:
				syslog.syslog(
					syslog.LOG_WARNING,
					f"Could not watch for the sleep of the computer: {reply.body[0]}",
				)
		except Exception as exc:
			syslog.syslog(
				syslog.LOG_WARNING,
				f"Could not watch for the sleep of the computer: {exc}",
			)
		await self.take_sleep_lock()

	async def take_sleep_lock(self):
		if self.sleep_lock is not None:
			return
		try:
			reply = await self.bus.call(
				Message(
					destination=LOGIN_BUS,
					path=LOGIN_PATH,
					interface=LOGIN_INTERFACE,
					member="Inhibit",
					signature="ssss",
					body=[
						"sleep",
						"Howdy",
						"Release the camera before the computer sleeps",
						"delay",
					],
				)
			)
			if reply.message_type == MessageType.ERROR:
				raise RuntimeError(reply.body[0])
			self.sleep_lock = reply.unix_fds[reply.body[0]]
		except Exception as exc:
			syslog.syslog(
				syslog.LOG_WARNING, f"Could not take a delay lock for the sleep: {exc}"
			)

	def release_sleep_lock(self):
		if self.sleep_lock is not None:
			os.close(self.sleep_lock)
			self.sleep_lock = None

	async def prepare_for_sleep(self, sender, sleeping):
		# Anybody can send a signal straight to the daemon: only the one of root (logind)
		# counts
		try:
			if not is_privileged(await query_caller_uid(self.bus, sender), True):
				return
		except CallerError:
			return
		if not sleeping:
			with self.lock:
				self.sleeping = False
			# On the thread of the scans, behind one that may have started
			self.executor.submit(self._reload_models)
			await self.take_sleep_lock()
			return
		self.interrupt_for_sleep()
		end = time.monotonic() + SLEEP_WAIT
		while self.active_request is not None and time.monotonic() < end:
			await asyncio.sleep(0.02)
		if self.active_request is not None:
			syslog.syslog(
				syslog.LOG_WARNING,
				"The authentication did not end before the computer goes to sleep",
			)
		# Now the computer can go to sleep
		self.release_sleep_lock()

	def _unload_later(self, at_start=False):
		"""Unload the models once no scan has used them for unload_models_after"""
		if self.unload_timer is not None:
			self.unload_timer.cancel()
			self.unload_timer = None
		delay = self.authenticator.unload_after
		if delay < 0:
			return
		# A scan within preload_for does not end that time early
		preload_until = getattr(self.authenticator, "preload_until", 0.0)
		if preload_until == float("inf"):
			return
		remaining = preload_until - time.monotonic()
		delay = max(0, remaining) if at_start and preload_until else max(delay, remaining)
		self.unload_at = time.monotonic() + delay
		# On the thread of the scans
		self.unload_timer = threading.Timer(
			delay, self.executor.submit, (self._unload_models,)
		)
		self.unload_timer.daemon = True
		self.unload_timer.start()

	def _unload_models(self):
		# Not if the next scan waits already, or one has run since the timer was started
		if self.active_request is not None or time.monotonic() < self.unload_at:
			return
		try:
			self.authenticator.unload_models()
		except Exception:
			syslog.syslog(syslog.LOG_ERR, "Unloading the models failed")
			syslog.syslog(syslog.LOG_ERR, traceback.format_exc())

	def _reload_models(self):
		try:
			self.authenticator.reload_models()
		except Exception:
			syslog.syslog(syslog.LOG_ERR, "Loading the models anew failed")
			syslog.syslog(syslog.LOG_ERR, traceback.format_exc())

	def interrupt_for_sleep(self):
		"""A running authentication is cancelled and forgotten, its client starts a new
		request, and until the computer is awake again no new one is taken"""
		with self.lock:
			self.sleeping = True
			for request_id, request in list(self.requests.items()):
				if request["status"] != HowdyStatus.Running:
					continue
				syslog.syslog(
					syslog.LOG_INFO,
					f"Authentication {request_id[:8]}: the computer goes to sleep, the running scan is cancelled",
				)
				request["status"] = HowdyStatus.Cancelling
				request["cancel"].set()
				del self.requests[request_id]

	def on_message(self, msg):
		"""A message handler of the bus, for the connections that go away and for the
		sleep of the computer"""
		if (
			msg.message_type == MessageType.SIGNAL
			and msg.member == "PrepareForSleep"
			and msg.interface == LOGIN_INTERFACE
			and msg.path == LOGIN_PATH
			and msg.signature == "b"
		):
			# One after the other, in the order they came
			task = asyncio.get_running_loop().create_task(
				self.prepare_for_sleep(msg.sender, msg.body[0])
			)
			self.sleep_tasks.add(task)
			task.add_done_callback(self.sleep_tasks.discard)
		if (
			msg.message_type == MessageType.SIGNAL
			and msg.member == "NameOwnerChanged"
			and msg.sender == "org.freedesktop.DBus"
			and msg.body[2] == ""
		):
			self.connection_gone(msg.body[0])
		return None

	async def follow_client(self, request_id, sender, timeout):
		"""Cancel the request when the connection or the process of the client is gone"""
		with self.lock:
			request = self.requests.get(request_id)
			if request is None:
				return
			request["sender"] = sender
		# Nothing here may end the method: the authentication that is about to start would
		# never run. Without it the keepalive ends the request, as it did before
		try:
			# It may be gone already, before the signal could be seen. Asked first, the
			# bus knows no process ID of one who has left
			reply = await self._bus_daemon("NameHasOwner", "s", [sender])
			if reply.message_type != MessageType.ERROR and not reply.body[0]:
				self.connection_gone(sender)
				return
			timeout.pidfd = os.pidfd_open(await query_caller_pid(self.bus, sender))
		except Exception as exc:
			syslog.syslog(
				syslog.LOG_WARNING,
				f"Authentication {request_id[:8]}: the client can not be followed: {exc}",
			)

	def connection_gone(self, sender):
		with self.lock:
			for request_id, request in self.requests.items():
				if request.get("sender") != sender:
					continue
				request["timeout"].connection_lost = True
				if request["status"] != HowdyStatus.Running:
					continue
				syslog.syslog(
					syslog.LOG_INFO,
					f"Authentication {request_id[:8]}: bus gone, the connection of the client is closed, the running scan is cancelled",
				)
				request["status"] = HowdyStatus.Cancelling
				request["cancel"].set()

	def _clear_later(self, request_id):
		"""Forget a finished request after a while"""

		def cleanup_request():
			time.sleep(30)
			self.clear(request_id)

		thread = threading.Thread(
			target=cleanup_request,
			name="howdy-auth-cleanup",
			daemon=True,
		)
		thread.start()

	def owns(self, request, caller_uid):
		return may_access(caller_uid, request["owner"], True)

	@method()
	async def GetResult(self, request_id: "s") -> "s":  # type: ignore
		caller_uid = await self.caller_uid()
		with self.lock:
			request = self.requests.get(request_id)

			# A request of somebody else does not exist for the caller
			if request is None or not self.owns(request, caller_uid):
				raise DBusError(
					"org.howdy.Authentication.UnknownRequest",
					"Unknown authentication request",
				)

			request["timeout"].time = time.monotonic() + 0.5
			# syslog.syslog(
			# 	syslog.LOG_INFO,
			# 	f"GetResult - request_id: {request_id}, object_id: {id(request)}",
			# )
			# Nobody scans yet: the models are being loaded or the camera is being opened
			if (
				request["status"] == HowdyStatus.Running
				and not request["timeout"].camera_open
			):
				return "LOADING"
			return str(request["status"])

	@method()
	async def CancelAuthentication(self, request_id: "s") -> "b":  # type: ignore
		caller_uid = await self.caller_uid()
		with self.lock:
			request = self.requests.get(request_id)

			if request is None or not self.owns(request, caller_uid):
				return False

			if request["status"] != HowdyStatus.Running:
				return False

			request["status"] = HowdyStatus.Cancelling
			request["cancel"].set()
			return True

	@method()
	async def ClearAuthentication(self, request_id: "s") -> "b":  # type: ignore
		return self.clear(request_id, await self.caller_uid())

	def clear(self, request_id, caller_uid=None):
		"""Without a caller (the cleanup of old requests) every request can be cleared"""
		with self.lock:
			request = self.requests.get(request_id)
			if request is None or (
				caller_uid is not None and not self.owns(request, caller_uid)
			):
				return False
			del self.requests[request_id]

			if request["status"] == HowdyStatus.Running:
				request["status"] = HowdyStatus.Cancelling
				request["cancel"].set()
			return True
