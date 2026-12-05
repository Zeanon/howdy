# Create a snapshot

# Import required modules
import os
import sys
import atexit

from datetime import datetime, UTC

from ..i18n import S  # type: ignore
from .. import snapshot  # type: ignore
from ..config_file import read_config  # type: ignore
from ..exit_codes import CompareResult  # type: ignore
from ..enroll_helper import EXIT_CANCELLED  # type: ignore
from ..termination import DeferredTermination  # type: ignore
from ..recorders.video_capture import VideoCapture, NoDeviceException

# The snapshots are saved where only root can write, say so before the camera is used
if os.geteuid() != 0:
	print(S("Please run this command as root:\n"))
	print("\tsudo howdy " + " ".join(sys.argv[1:]))
	sys.exit(1)

# Read the config
config = read_config()

# Ctrl+C must not end the process while the camera has the settings of Howdy
termination = DeferredTermination()

# Start video capture
try:
	video_capture = VideoCapture(config)
except NoDeviceException as exc:
	print(exc.message)
	sys.exit(CompareResult.InvalidDevice)

# Also if a frame can not be read
atexit.register(video_capture.release)

# Read a frame to activate emitters
try:
	video_capture.read_frame()
except NoDeviceException as exc:
	print(exc.message)
	sys.exit(CompareResult.InvalidDevice)

dark_threshold = config.getfloat("video", "dark_threshold")

# COllection of recorded frames
frames = []

while True:
	# Grab a single frame of video
	try:
		frame, gsframe = video_capture.read_frame()
	except NoDeviceException as exc:
		print(exc.message)
		sys.exit(CompareResult.InvalidDevice)

	# Add the frame to the list
	frames.append(frame)

	# Stop the loop if we have 4 frames
	if len(frames) >= 4:
		break

video_capture.release()
termination.restore()
if termination.requested.is_set():
	sys.exit(EXIT_CANCELLED)

# Generate a snapshot image from the frames
file = snapshot.generate(
	frames,
	[
		S("GENERATED SNAPSHOT"),
		S("Date: ") + datetime.now(UTC).strftime("%Y/%m/%d %H:%M:%S UTC"),
		S("Dark threshold config: ") + str(config.getfloat("video", "dark_threshold")),
		S("Certainty config: ")
		+ str(config.getfloat("face_authentication", "certainty")),
	],
)

# Show the file location in console
print(S("Generated snapshot saved as"))
print(file)
