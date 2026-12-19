from .i18n import S
from . import paths_factory
from howdy.config_file import read_config, get_optional_int  # type: ignore

from gi.repository import Gtk as gtk
from gi.repository import GLib as glib
from gi.repository import GdkPixbuf as gdkPixbuf

MAX_HEIGHT = 300
MAX_WIDTH = 300


def no_picture(self, message):
	"""Say why there is no preview, not to leave the last picture standing"""
	print(message)
	self.opencvimage.set_from_icon_name("camera-disabled", gtk.IconSize.DIALOG)
	# Nor what was said about the camera of that picture
	for name in ("videoid", "videores", "videoresused", "videorecorder"):
		self.builder.get_object(name).set_text("")


def on_page_switch(self, notebook, page, page_num):
	if page_num == 1:
		try:
			self.config = read_config(paths_factory.config_file_path())
		except Exception:
			no_picture(self, S("Can't open camera"))
			return

		path = self.config.get("video", "device_path")

		try:
			# if not self.cv2:
			import cv2

			self.cv2 = cv2
		except Exception:
			no_picture(self, S("Can't import OpenCV2"))
			return

		try:
			self.capture = cv2.VideoCapture(path, cv2.CAP_V4L)
		except Exception:
			no_picture(self, S("Can't open camera"))
			return

		# A device that can not be opened raises nothing
		if not self.capture.isOpened():
			self.capture.release()
			self.capture = None
			no_picture(self, S("Can't open camera"))
			return

		self.original_brightness = None
		# Empty or no number is not set
		self.brightness = get_optional_int(self.config, "video", "brightness")
		if self.brightness is not None:
			self.original_brightness = self.capture.get(cv2.CAP_PROP_BRIGHTNESS)
			self.capture.set(cv2.CAP_PROP_BRIGHTNESS, self.brightness)

		opencvbox = self.builder.get_object("opencvbox")

		# Give the video preview a black background
		css = gtk.CssProvider()
		css.load_from_data(b"* { background-color: black; }")
		opencvbox.get_style_context().add_provider(
			css, gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
		)

		height = self.capture.get(self.cv2.CAP_PROP_FRAME_HEIGHT) or 1
		width = self.capture.get(self.cv2.CAP_PROP_FRAME_WIDTH) or 1

		self.scaling_factor = (MAX_HEIGHT / height) or 1

		if width * self.scaling_factor > MAX_WIDTH:
			self.scaling_factor = (MAX_WIDTH / width) or 1

		config_height = self.config.getfloat("video", "max_height")
		config_scaling = (config_height / height) or 1

		self.builder.get_object("videoid").set_text(path.split("/")[-1])
		self.builder.get_object("videores").set_text(
			str(int(width)) + "x" + str(int(height))
		)
		self.builder.get_object("videoresused").set_text(
			str(int(width * config_scaling)) + "x" + str(int(height * config_scaling))
		)
		self.builder.get_object("videorecorder").set_text(
			self.config.get("video", "recording_plugin")
		)

		glib.timeout_add(10, self.capture_frame)

	else:
		self.release()


def __del__(self):
	"""
	Frees resources when destroyed
	"""
	if self is not None:
		try:
			self.release()
		except AttributeError:
			pass


def release(self):
	"""
	Release cameras
	"""
	if self is not None and self.capture is not None:
		if self.original_brightness is not None:
			self.capture.set(self.cv2.CAP_PROP_BRIGHTNESS, self.original_brightness)
		self.capture.release()
		self.capture = None


def capture_frame(self):
	if self.capture is None:
		return

	ok, frame = self.capture.read()
	if not ok:
		# No picture: say so and stop, the next switch to the tab tries again
		no_picture(self, S("Can't open camera"))
		return

	frame = self.cv2.flip(frame, 1)
	frame = self.cv2.resize(
		frame,
		None,
		fx=self.scaling_factor,
		fy=self.scaling_factor,
		interpolation=self.cv2.INTER_AREA,
	)

	_, buffer = self.cv2.imencode(".png", frame)

	loader = gdkPixbuf.PixbufLoader()
	loader.write(buffer)
	loader.close()
	buffer = loader.get_pixbuf()

	self.opencvimage.set_from_pixbuf(buffer)

	glib.timeout_add(20, self.capture_frame)
