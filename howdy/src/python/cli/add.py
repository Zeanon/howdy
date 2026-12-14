# Save the face of the user in encoded form

# Force singlethreaded BLAS, dlib's matmuls can livelock when raced against other threads
import os
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("GOTO_NUM_THREADS", "1")

# Import required modules
import sys
import json
import time
import asyncio
import builtins
import contextlib
import threading

from ..i18n import S  # type: ignore
from ..model_limits import (  # type: ignore
	label_problem,
	label_refusal,
	many_models,
	many_models_warning,
	root_refusal,
)
from .. import enroll_helper  # type: ignore
from .. import paths_factory  # type: ignore
from ..config_file import read_config, get_non_empty  # type: ignore
from .. import enroll_capture  # type: ignore
from .list import list_models
from .auth import check_authorization
from .prompt import ask
from ..recorders.video_capture import VideoCapture, NoDeviceException
from ..termination import DeferredTermination  # type: ignore

from dbus_next.aio import MessageBus
from dbus_next import Message, MessageType, BusType


MANAGEMENT_BUS = "@management_bus@"
MANAGEMENT_PATH = "@management_path@"
MANAGEMENT_INTERFACE = "@management_interface@"


def exit(reason):
	if builtins.howdy_args.gui:
		if isinstance(reason, Exception):
			raise reason
		raise Exception(reason)
	if isinstance(reason, enroll_helper.EnrollCancelled):
		sys.exit(enroll_helper.EXIT_CANCELLED)
	print(reason)
	sys.exit(1)


def say(line):
	if not builtins.howdy_args.gui:
		# The terminal can be gone (SIGHUP), the camera is still to be released
		with contextlib.suppress(OSError):
			print(line)


async def send_model(bus, model):
	signature = "ss" if builtins.howdy_args.user else "s"
	body = [builtins.howdy_args.user] if builtins.howdy_args.user else []
	body.append(json.dumps(model))

	reply = await bus.call(
		Message(
			destination=MANAGEMENT_BUS,
			path=MANAGEMENT_PATH,
			interface=MANAGEMENT_INTERFACE,
			member="Add",
			signature=signature,
			body=body,
		)
	)

	if reply.message_type == MessageType.ERROR:
		raise RuntimeError(reply.body[0])

	if not reply.body[0]:
		raise RuntimeError("Failed to add face model")


def load_models(use_cnn, use_openvino, openvino_device, user):
	"""The face detector, the face encoder and, for dlib, the pose predictor"""
	pose_predictor = None

	if use_openvino:
		try:
			from .. import openvino_face  # type: ignore

			try:
				face_detector = openvino_face.FaceDetector(
					device=openvino_device,
					user=user,
				)
				face_encoder = openvino_face.FaceEncoder(
					device=openvino_device, user=user
				)
				if not builtins.howdy_args.plain:
					say(
						f"Using OpenVINO {openvino_device} for face detection and encoding"
					)
			except openvino_face.OpenVINOException as exc:
				reason = f"OpenVINO init failed: '{exc.message}'"
				reason += S(
					"OpenVINO data files have not been downloaded, please run the following commands:"
				)
				reason += "\tcd " + paths_factory.openvino_data_dir_path()
				reason += "\tsudo ./install.sh"
				exit(reason)
		except Exception as exc:
			exit(f"OpenVINO not available ({exc})")
	else:
		# Try to import dlib and give a nice error if we can't
		# Add should be the first point where import issues show up
		try:
			import dlib
		except ImportError as err:
			reason = str(err)
			reason += S("\nCan't import the dlib module, check the output of")
			reason += "\npip3 show dlib"
			exit(reason)

		def error_message(reason):
			reason += S(
				"DLIB data files have not been downloaded, please run the following commands:"
			)
			reason += "\tcd " + paths_factory.dlib_data_dir_path()
			reason += "\tsudo ./install.sh"
			exit(reason)

		if use_cnn:
			if not os.path.isfile(paths_factory.mmod_human_face_detector_path()):
				error_message(S("DLib Face-Detector model does not exist\n"))
			face_detector = dlib.cnn_face_detection_model_v1(
				paths_factory.mmod_human_face_detector_path()
			)
		else:
			face_detector = dlib.get_frontal_face_detector()

		if not os.path.isfile(paths_factory.shape_predictor_5_face_landmarks_path()):
			error_message(S("DLib Landmark-Model model does not exist\n"))
		pose_predictor = dlib.shape_predictor(
			paths_factory.shape_predictor_5_face_landmarks_path()
		)

		if not os.path.isfile(
			paths_factory.dlib_face_recognition_resnet_model_v1_path()
		):
			error_message(S("DLib Face-Encoder model does not exist\n"))
		face_encoder = dlib.face_recognition_model_v1(
			paths_factory.dlib_face_recognition_resnet_model_v1_path()
		)

	return face_detector, face_encoder, pose_predictor


# Held while the camera is opened: the thread of a capture that was cancelled closes it
# again before the next one opens it
_camera_opening = threading.Lock()
# How long the opening of the camera by an earlier attempt is waited for, in seconds
CAMERA_OPEN_WAIT = 10


def open_camera(config, cancelled=None):
	def check(camera=None):
		if cancelled is not None and cancelled.is_set():
			if camera is not None:
				camera.release()
			raise enroll_helper.EnrollCancelled()

	if not _camera_opening.acquire(timeout=CAMERA_OPEN_WAIT):
		raise NoDeviceException(
			S("The camera does not answer, an earlier attempt is still opening it")
		)
	try:
		check()
		camera = VideoCapture(config)
		check(camera)
		return camera
	finally:
		_camera_opening.release()


def run(dialog=None, cancelled=None):
	asyncio.run(_run(dialog=dialog, cancelled=cancelled))


async def _run(dialog=None, cancelled=None):
	def while_loading(work, discard=lambda value: None):
		# The window GUI runs this in its main loop and gives the event of its Cancel
		# button: the window has to keep answering while this takes long
		if cancelled is None:
			return work()
		return enroll_helper.run_cancellable(
			work, cancelled, enroll_helper.pump_gtk, discard
		)

	async def while_waiting(request, cancellable=True):
		# Polkit may ask for a password, the management daemon may have to start: the window
		# has to keep answering meanwhile
		if cancelled is None:
			return await request
		task = asyncio.ensure_future(request)
		# The request is sent before the window is served for the first time
		while not (await asyncio.wait({task}, timeout=0.02))[0]:
			enroll_helper.pump_gtk()
			if cancellable and cancelled.is_set():
				task.cancel()
				raise enroll_helper.EnrollCancelled()
		return task.result()

	# As the command line refuses it
	if builtins.howdy_args.gui and builtins.howdy_args.user == "root":
		exit(root_refusal())

	bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
	try:
		user = builtins.howdy_args.user
		try:
			await while_waiting(
				check_authorization(bus=bus, caller_uid=os.geteuid(), target_user=user)
			)
		except enroll_helper.EnrollCancelled:
			raise
		except Exception as exc:
			exit(f"Authorization failed: {exc}")

		# Read config from disk
		config = read_config()

		use_cnn = config.getboolean("face_authentication", "use_cnn")
		use_openvino = config.getboolean("face_authentication", "use_openvino")
		openvino_device = (
			get_non_empty(config, "video", "openvino_device").upper().strip('"')
		)

		face_detector, face_encoder, pose_predictor = while_loading(
			lambda: load_models(use_cnn, use_openvino, openvino_device, user)
		)

		try:
			encodings = await while_waiting(list_models(bus))
		except enroll_helper.EnrollCancelled:
			raise
		except Exception:
			encodings = []

		# Print a warning if too many encodings are being added
		if many_models(len(encodings)):
			say(S("NOTICE: ") + many_models_warning())
			say(S("Press Ctrl+C to cancel\n"))

		# Make clear what we are doing if not human
		if not builtins.howdy_args.plain:
			say(S("Adding face model for the user ") + user)

		default_label = S("Model #") + str(encodings[-1]["id"] + 1 if encodings else 0)
		label = default_label
		# Get the label from the cli arguments if provided, an empty one (an empty field
		# of the settings window) keeps the default
		if builtins.howdy_args.arguments and builtins.howdy_args.arguments[0].strip():
			label = builtins.howdy_args.arguments[0]

		# Nobody can answer with -y, or without a TTY / with a closed stdin as when the
		# setup wizard / Settings runs add with capture_output
		interactive = not builtins.howdy_args.y and sys.stdin.isatty()
		# A name that is not taken, another one has to be given
		if refusal := label_refusal(label):
			if not interactive:
				exit(refusal)
			print(refusal)
			label = default_label

		if not interactive:
			if not builtins.howdy_args.gui:
				say(S('Using default label "{}" because of -y flag').format(label))
		else:
			# Ask the user for a custom label
			while True:
				try:
					label_in = ask(
						input,
						S("Enter a label for this new model [{}]: ").format(label),
					)
				except EOFError:
					label_in = ""
				if not (refusal := label_refusal(label_in)):
					break
				print(refusal)

			# Set the custom label (if any)
			if label_in != "":
				label = label_in

		# Remove illegal characters
		if "," in label:
			say(S('NOTICE: Removing illegal character "," from model name'))
			label = label.replace(",", "")
			if not label.strip():
				label = default_label
		# Now, not after the recording
		if problem := label_problem(label):
			exit(problem)

		# Prepare the metadata for insertion
		insert_model = {"time": int(time.time()), "label": label, "data": []}

		# The window GUI has signals of its own
		termination = None if builtins.howdy_args.gui else DeferredTermination()

		# Set up video_capture
		try:
			video_capture = while_loading(
				lambda: open_camera(config, cancelled), lambda camera: camera.release()
			)
		except NoDeviceException as exc:
			exit(exc.message)

		dark_threshold = config.getfloat("video", "dark_threshold")

		# First sample: the frontal frame that started the scan. Then guide the user
		# through small head movements and keep a few more descriptors per pose so
		# the model covers more than one snapshot (see enroll_capture.py).
		try:
			samples = enroll_capture.capture_guided_samples(
				say=say,
				use_cnn=use_cnn,
				use_openvino=use_openvino,
				face_encoder=face_encoder,
				face_detector=face_detector,
				video_capture=video_capture,
				pose_predictor=pose_predictor,
				dark_threshold=dark_threshold,
				dialog=dialog,
				stop_requested=termination and termination.requested.is_set,
				rotate=config.getint("video", "rotate"),
				identical_threshold=config.getfloat(
					"face_authentication", "identical_threshold"
				)
				/ 100,
				sudden_change_threshold=config.getfloat(
					"face_authentication", "sudden_change_threshold"
				)
				/ 100,
			)
		except Exception as exc:
			exit(exc)
		finally:
			# Release the camera on success and on any detection / encoding / read error
			# (the wizard's live preview reopens the device right after add exits).
			# A camera that is still being read is released when that has ended
			if not getattr(video_capture, "still_reading", False):
				video_capture.release()
			if termination is not None:
				termination.restore()

		# Ctrl+C after the last sample: the user wants no model. SIGTERM is taken as
		# Cancel is, which keeps it then
		if termination is not None and termination.interrupted.is_set():
			exit(enroll_helper.EnrollCancelled())

		if not samples:
			reason = S("No samples captured, aborting")
			exit(reason)

		insert_model["data"].extend(samples)
		say(S("Captured {} face samples").format(len(samples)))

		try:
			# Not cancelled any more, the samples are there: the buttons of the dialog go grey
			if dialog is not None:
				dialog.get_content_area().set_sensitive(False)
			await while_waiting(send_model(bus, insert_model), cancellable=False)
		except Exception as exc:
			exit(f"Failed to save face model: {exc}")

		# Give let the user know how it went
		say(S("\nScan complete\nAdded a new model to {}").format(user))
	finally:
		bus.disconnect()
