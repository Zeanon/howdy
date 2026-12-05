# Guided multi-sample face capture used by `howdy add`.
#
# A model used to be one 128-d descriptor from the first frame that showed a
# face: one pose, one expression, one IR exposure. Authentication is a nearest
# neighbour distance to a stored descriptor, so that single snapshot often
# landed just past the certainty threshold when the head or the light moved
# a little. Windows Hello enrolls from many frames while guiding the user
# through small head movements; this module does the same. All the camera /
# dlib work is passed in as callables so the sequencing is unit-testable.

import os
import time
import queue
import threading

from .i18n import S  # type: ignore


os.environ["GDK_BACKEND"] = "x11"


# Guidance steps: (key, translatable prompt). `key` is the machine-readable id
# printed as `@guide <key>` for the GTK apps; the prompt is for the terminal.
# The steps are small movements the frontal detector still handles.
GUIDE_STEPS = [
	"Look straight at the camera",
	"Turn your head slightly to the left",
	"Turn your head slightly to the right",
	"Tilt your chin up a little",
	"Tilt your chin down a little",
	"Look straight at the camera again",
]

# Seconds the user gets to move after each prompt (frames are read and
# discarded so the capture never sees a stale buffered frame).
SETTLE_SECONDS = 2.8
# Per step: how many samples to keep, a step goes on until it has them. After
# HINT_SECONDS the user is told to move, a head that is held still only gives
# duplicates.
HINT_SECONDS = 6.0
HINT = "Move your head a little"
# The one if the frames are mostly too different
HINT_LESS = "Turn your head less"
# The one if there is mostly not exactly one face to be seen
HINT_UNSEEN = "Keep only your face in view"
# The one if no frame was bright enough, and the one if all of them were black
HINT_DARK = "Too dark, move closer to the camera"
HINT_BLACK = "Only black frames, check the IR emitter"
SAMPLES_PER_STEP = 2
# After this many frames in a row that are too different from the sample of the
# step, that sample was the wrong one
SUDDEN_CHANGES_BEFORE_RESTART = 5
# The thresholds come from the settings of the authentication, where a value can be
# far stricter than a head that moves a little allows: no model could be added then.
# They are not taken beyond these
MIN_DUPLICATE_SIMILARITY = 0.995
MAX_SUDDEN_CHANGE_SIMILARITY = 0.95
# What became of a frame: the samples have changed, or it was too like a sample of
# the step, or too different from it
CHANGED, ALIKE, DIFFERENT = "changed", "alike", "different"
# Safety cap on samples per model (auth cost is one norm per stored vector).
MAX_SAMPLES = 1 + len(GUIDE_STEPS) * SAMPLES_PER_STEP
INIT_WAIT_SECONDS = 2
END_WAIT_SECONDS = 1
# How long a cancelled capture is waited for
CAMERA_WAIT_SECONDS = 3

HIGHLIGHT_COLOR = (42, 170, 229)  # 2AAAE5


def frame_darkness(gsframe, np, cv2):
	"""Percentage of pixels in the darkest of 8 histogram bins, or None for an empty frame."""
	hist = cv2.calcHist([gsframe], [0], None, [8], [0, 256])
	total = np.sum(hist)
	if total == 0:
		return None
	return float(np.asarray(hist).ravel()[0] / total * 100)


def similarities(descriptor, existing, np):
	"""The cosine similarity of `descriptor` to each vector in `existing`, as the
	similarity detection of an authentication compares them."""
	vectors = np.array(existing, dtype=float)
	vector = np.array(descriptor, dtype=float)
	norms = np.linalg.norm(vectors, axis=1) * np.linalg.norm(vector)
	return vectors @ vector / np.where(norms > 0, norms, 1)


class StepSamples:
	"""Takes the samples of one step."""

	def __init__(self, samples, np, identical_threshold, sudden_change_threshold):
		self.samples = samples
		self.np = np
		self.begin = len(samples)
		self.identical = max(identical_threshold, MIN_DUPLICATE_SIMILARITY)
		self.sudden_change = min(sudden_change_threshold, MAX_SUDDEN_CHANGE_SIMILARITY)
		self.sudden_changes = 0

	def count(self):
		return len(self.samples) - self.begin

	def offer(self, descriptor):
		"""CHANGED (the descriptor was added, or the ones of the step were dropped),
		ALIKE or DIFFERENT"""
		step = self.samples[self.begin :]
		if step:
			alike = similarities(descriptor, step, self.np)
			# Adds nothing to the matcher
			if self.np.max(alike) >= self.identical:
				self.sudden_changes = 0
				return ALIKE
		if step and self.np.min(alike) < self.sudden_change:
			self.sudden_changes += 1
			if self.sudden_changes < SUDDEN_CHANGES_BEFORE_RESTART:
				return DIFFERENT
			# The step starts again
			del self.samples[self.begin :]
		else:
			self.samples.append(descriptor)
		self.sudden_changes = 0
		return CHANGED


def progress_line(count, total):
	return "@progress %d/%d" % (count, total)


def guide_line(key):
	return "@guide " + key


def capture_guided_samples(
	say,
	use_cnn,
	use_openvino,
	face_encoder,
	face_detector,
	video_capture,
	pose_predictor,
	dark_threshold,
	dialog=None,
	clock=time.monotonic,
	steps=GUIDE_STEPS,
	settle_seconds=SETTLE_SECONDS,
	hint_seconds=HINT_SECONDS,
	init_wait_seconds=INIT_WAIT_SECONDS,
	end_wait_seconds=END_WAIT_SECONDS,
	samples_per_step=SAMPLES_PER_STEP,
	max_samples=MAX_SAMPLES,
	ring_color=HIGHLIGHT_COLOR,
	rotate=0,
	identical_threshold=0.9975,
	sudden_change_threshold=0.9,
	stop_requested=None,
):
	import gi
	import cv2
	import numpy as np

	gi.require_version("Gtk", "3.0")
	gi.require_version("Gdk", "3.0")
	from gi.repository import Gdk as gdk
	from gi.repository import Gtk as gtk
	from gi.repository import GLib as glib
	from gi.repository import GdkPixbuf as gdkPixbuf

	from . import enroll_helper
	from .rotation import fixed_rotation, rotate_frame
	from .recorders.video_capture import NoDeviceException

	# The camera is shown in a window while it records
	if gdk.Screen.get_default() is None:
		raise Exception(
			S(
				"Adding a model shows the camera in a window, run it in a graphical session"
			)
		)

	rotate = fixed_rotation(rotate)

	# Count the number of illuminated read frames
	valid_frames = 0
	# Count the number of illuminated frames that
	# were rejected for being too dark
	dark_tries = 0
	# Track the running darkness total
	dark_running_total = 0
	# The same prompts go to a desktop notification card: the banner sits right
	# under the camera, where the user is looking during the scan.
	progress = {"count": 0, "total": 0, "prompt": ""}
	events = queue.Queue()
	cancel = threading.Event()
	finished = threading.Event()
	latest_frame = None
	last_overlay = None
	frame_lock = threading.Lock()
	result = {"samples": None, "error": None}

	clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))

	"""Same public API; capture runs in a worker while GTK stays responsive."""
	builder = gtk.Builder()
	window = builder.get_object("mainwindow")

	box = gtk.Box(orientation=gtk.Orientation.VERTICAL, spacing=8)
	# box.set_border_width(12)

	inner_box = gtk.Box(orientation=gtk.Orientation.VERTICAL, spacing=8)
	guide_label = gtk.Label()
	guide_label.set_line_wrap(True)
	guide_label.set_justify(gtk.Justification.CENTER)
	inner_box.pack_start(guide_label, False, False, 0)

	progress_label = gtk.Label()
	progress_label.get_style_context().add_class("dim-label")
	inner_box.pack_start(progress_label, False, False, 0)

	box.pack_start(inner_box, False, False, 30)

	image = gtk.Image()
	image.set_hexpand(True)
	# image.set_vexpand(True)
	box.pack_start(image, True, True, 0)

	abort_button = gtk.Button(label="Cancel")
	abort_button.set_hexpand(False)

	def abort(*_):
		# With the samples complete only the time they are shown is cut short
		if result["samples"] is None and result["error"] is None:
			result["error"] = enroll_helper.EnrollCancelled()
		cancel.set()
		finished.set()

	abort_button.connect("clicked", abort)
	button_box = gtk.Box(orientation=gtk.Orientation.HORIZONTAL)
	button_box.pack_start(abort_button, True, True, 75)
	box.pack_start(button_box, False, False, 20)

	if dialog is None:
		dialog = enroll_helper.create_enroll_dialog(parent=window)
		content = dialog.get_content_area()
	else:
		content = dialog.get_content_area()
		content.foreach(lambda child: content.remove(child))
	content.add(box)

	def encode(frame, face_location):
		if use_openvino:
			face_encoding = face_encoder.encode(frame, face_location)
			if face_encoding is None:
				raise Exception(S("Failed to encode face, aborting"))
			return face_encoding.tolist()
		else:
			face_landmark = pose_predictor(
				frame, face_location.rect if use_cnn else face_location
			)
			return np.array(
				face_encoder.compute_face_descriptor(frame, face_landmark, 1)
			).tolist()

	def compute_face_locations(overlay):
		nonlocal valid_frames, dark_tries, dark_running_total

		# If the image is fully black due to a bad camera read, skip it
		darkness = frame_darkness(overlay, np, cv2)
		if darkness is None or darkness == 100:
			return [], None

		# Include this frame in calculating our average session brightness
		dark_running_total += darkness
		valid_frames += 1

		# If the image exceeds darkness threshold due to subject distance, skip it
		if darkness > dark_threshold:
			dark_tries += 1
			return [], None

		face_locations = face_detector(overlay, 1)
		overlay = np.zeros((*overlay.shape, 3), dtype=np.uint8)
		for loc in face_locations:
			# The CNN detector of dlib wraps the rectangle
			loc = getattr(loc, "rect", loc)
			half_width = (loc.right() - loc.left()) / 2
			half_height = (loc.bottom() - loc.top()) / 2

			# Get the center X and Y from the rectangular points
			x = int(half_width) + loc.left()
			y = int(half_height) + loc.top()

			# Get the radius from the with of the square
			r_horizontal = int(half_width * 1.3)
			r_vertical = int(half_height * 1.3)

			cv2.ellipse(
				overlay, (x, y), (r_horizontal, r_vertical), 0, 0, 360, ring_color, 3
			)  # Thickness 2 or 3?
		return face_locations, overlay

	# The last frame was black or darker than dark_threshold, or fully black
	last_dark = False
	last_black = False

	def get_frame():
		nonlocal latest_frame, last_overlay, last_dark, last_black

		try:
			frame, gsframe = video_capture.read_frame()
		except NoDeviceException as exc:
			# Ends the capture, there is nothing to look for without a picture
			raise Exception(exc.message) from exc

		# Turn sideways mounted cameras upright, so the model is built from the
		# same image that is used for authentication
		frame = rotate_frame(frame, rotate, 0)
		gsframe = rotate_frame(gsframe, rotate, 0)

		gsframe = clahe.apply(gsframe)

		too_dark = dark_tries
		face_locations, overlay = compute_face_locations(gsframe)
		# No overlay: no faces were looked for. A black frame is not counted as too dark
		last_dark = overlay is None
		last_black = last_dark and dark_tries == too_dark

		gsframe = cv2.cvtColor(gsframe, cv2.COLOR_GRAY2RGB)
		if overlay is not None:
			alpha = 0.75
			mask = np.any(overlay != 0, axis=2)
			gsframe[mask] = (
				overlay[mask].astype(np.float32) * alpha
				+ gsframe[mask].astype(np.float32) * (1 - alpha)
			).astype(np.uint8)
			# cv2.addWeighted(overlay, alpha, display_frame, 1 - alpha, 0, display_frame)

		gsframe = cv2.flip(gsframe, 1)
		height, width = gsframe.shape[:2]
		data = glib.Bytes.new(gsframe.tobytes())

		with frame_lock:
			latest_frame = (data, width, height)

		return frame, face_locations

	def emit(line):
		nonlocal progress
		"""Print one capture line; mirror prompts / progress onto the notification."""
		if line.startswith("@progress "):
			try:
				count, total = line[len("@progress ") :].split("/", 1)
				progress["count"], progress["total"] = int(count), int(total)
			except ValueError:
				pass
			progress_label.set_markup(
				S("<span foreground='#2AAAE5'><b>Samples: {}/{}</b></span>").format(
					count, total
				)
			)
			return
		if line.startswith("@guide "):
			# if builtins.howdy_args.gui:
			# 	say(line)
			line = line[len("@guide ") :]
			# What follows a line break is a hint, shown below the prompt in the
			# size of the sample counter
			prompt, _, hint = line.partition("\n")
			markup = S("<big><span foreground='#2AAAE5'><b>{}</b></span></big>").format(
				prompt
			)
			if hint:
				markup += f"\n<span foreground='#2AAAE5'>{hint}</span>"
			guide_label.set_markup(markup)
		say(S(line))

	def worker():
		try:
			capture()
		except Exception as exc:
			# The first reason counts (the user has cancelled, for example)
			if result["error"] is None:
				result["error"] = exc
		finally:
			# Always, the window waits for it
			finished.set()

	def capture():
		nonlocal valid_frames, dark_tries, dark_running_total

		# Give the user time to read
		deadline = clock() + init_wait_seconds
		while not cancel.is_set() and clock() < deadline:
			get_frame()

		# Loop through frames till we hit a timeout
		face_locations = []
		for _ in range(60):
			if cancel.is_set():
				return

			# Get all faces from that frame as encodings
			frame, face_locations = get_frame()

			# If we've found at least one, we can continue
			if face_locations:
				break

		# If we've found no faces, try to determine why
		if not face_locations:
			# video_capture.release()
			if valid_frames == 0:
				reason = S("Camera saw only black frames - is IR emitter working?")
			elif valid_frames == dark_tries:
				reason = (
					S("All frames were too dark, please check dark_threshold in config")
					+ " "
					+ S("Average darkness: {}, Threshold: {}").format(
						dark_running_total / valid_frames, dark_threshold
					)
				)
			else:
				reason = S("No face detected, aborting")
			raise Exception(reason)

		# If more than 1 faces are detected we can't know which one belongs to the user
		elif len(face_locations) > 1:
			# video_capture.release()
			raise Exception(S("Multiple faces detected, aborting"))

		first_sample = encode(frame, face_locations[0])
		samples = [list(first_sample)]
		total = min(max_samples, 1 + len(steps) * samples_per_step)

		events.put(("progress", len(samples), total))

		for prompt in steps:
			if cancel.is_set() or len(samples) >= max_samples:
				break

			events.put(("emit", guide_line(prompt)))

			settle_until = clock() + settle_seconds
			while not cancel.is_set() and clock() < settle_until:
				get_frame()

			hint_at = clock() + hint_seconds
			step = StepSamples(
				samples,
				np,
				identical_threshold,
				sudden_change_threshold,
			)
			hinted = None
			rejected = {ALIKE: 0, DIFFERENT: 0}
			# Frames without exactly one face (none or several), those too dark to look and
			# the black ones
			unseen = 0
			dark = 0
			black = 0

			# A frame that can not be used is replaced by another one, the user can
			# always cancel
			while (
				not cancel.is_set()
				and step.count() < samples_per_step
				and len(samples) < max_samples
			):
				# Every hint_seconds, what the frames since then ask for
				if clock() >= hint_at:
					# Single dark frames say nothing, an IR emitter may blink
					if (
						dark + black
						and unseen + rejected[ALIKE] + rejected[DIFFERENT] == 0
					):
						hint = HINT_DARK if dark else HINT_BLACK
					elif unseen > rejected[ALIKE] + rejected[DIFFERENT]:
						hint = HINT_UNSEEN
					elif rejected[DIFFERENT] > rejected[ALIKE]:
						hint = HINT_LESS
					else:
						hint = HINT
					if hint != hinted:
						events.put(("emit", guide_line(prompt + "\n" + hint)))
						hinted = hint
					rejected = {ALIKE: 0, DIFFERENT: 0}
					unseen = 0
					dark = 0
					black = 0
					hint_at = clock() + hint_seconds

				frame, face_locations = get_frame()
				if len(face_locations) != 1:
					if last_black:
						black += 1
					elif last_dark:
						dark += 1
					else:
						unseen += 1
					continue

				offered = step.offer(list(encode(frame, face_locations[0])))
				if offered == CHANGED:
					events.put(("progress", len(samples), total))
				else:
					rejected[offered] += 1

		if cancel.is_set():
			return

		result["samples"] = samples
		# The result is shown for a moment
		events.put(("finished",))
		cancel.wait(end_wait_seconds)

	def update_ui():
		nonlocal latest_frame

		# Ends the capture as Cancel does
		if stop_requested is not None and stop_requested():
			abort()

		with frame_lock:
			current = latest_frame
			latest_frame = None

		if current is not None:
			data, width, height = current
			pixbuf = gdkPixbuf.Pixbuf.new_from_bytes(
				data,
				gdkPixbuf.Colorspace.RGB,
				False,
				8,
				width,
				height,
				width * 3,
			)
			image.set_from_pixbuf(pixbuf)

		while True:
			try:
				event = events.get_nowait()
			except queue.Empty:
				break

			kind = event[0]

			if kind == "emit":
				emit(event[1])
			elif kind == "progress":
				count, maximum = event[1:]
				emit(progress_line(count, maximum))
			elif kind == "finished":
				progress_label.set_markup(
					f"<span foreground='#2AAAE5'><b>Captured {len(result['samples'])} face samples</b></span>"
				)

		if finished.is_set():
			loop.quit()
			return glib.SOURCE_REMOVE
		return glib.SOURCE_CONTINUE

	dialog.show_all()

	loop = glib.MainLoop()
	glib.timeout_add(33, update_ui)

	# The window is only touched here, in the thread of the UI
	emit(S("\nPlease look straight into the camera"))
	guide_label.set_markup(
		f"<big><span foreground='#2AAAE5'><b>{GUIDE_STEPS[0]}</b></span></big>"
	)

	thread = threading.Thread(
		target=worker,
		name="howdy-enroll",
		daemon=True,
	)
	thread.start()

	# Closing the dialog is cancelling too
	dialog.connect("response", abort)

	try:
		loop.run()
	finally:
		cancel.set()
		dialog.destroy()
		# The caller releases the camera, nothing may read it any more then. A camera
		# that does not answer must not hold up the window for good.
		thread.join(CAMERA_WAIT_SECONDS)
		if thread.is_alive():
			video_capture.still_reading = True

	if result["error"] is not None:
		raise result["error"]

	return result["samples"]


def flatten_models(models, data_size):
	"""(encodings, owners): every stored descriptor plus the index of the model it came from.

	Models now hold several descriptors each, so the argmin over the flat
	encodings list is no longer a model index; `owners[i]` maps it back.
	"""
	encodings = []
	owners = []
	for index, model in enumerate(models):
		data = model.get("data", [])
		if all(len(dat) == data_size for dat in data):
			encodings.extend(data)
			owners.extend([index] * len(data))
	return encodings, owners
