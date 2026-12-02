"""dlib's CNN face detector in a process of its own, for the authentication daemon.

dlib keeps Python's global interpreter lock while this detector runs, which can take
seconds on the CPU. No other thread runs meanwhile, so the daemon could not answer its
client and the keepalive of the request ran out. Waiting for another process does not
hold the lock. This file is also the program of that process: the path of the model is
its argument, frames come on stdin and the faces go out on stdout.
"""

import os
import struct
import subprocess
import sys
import syslog
from typing import NamedTuple

import numpy as np

# Height, width, channels (0 for a grayscale image) and how often to upsample, then the
# pixels
REQUEST = struct.Struct("<IIII")
# The number of faces, then the rectangle and the confidence of each
COUNT = struct.Struct("<I")
FACE = struct.Struct("<iiiid")
# Sent once the model is loaded
READY = b"R"


class Face(NamedTuple):
	"""What dlib calls a mmod_rectangle"""

	rect: object
	confidence: float


class CnnDetector:
	"""Called like dlib.cnn_face_detection_model_v1, by one thread at a time"""

	def __init__(self, model):
		self._model = model
		self.process = None
		self._start()

	def _start(self):
		self.process = subprocess.Popen(
			[sys.executable, "-I", os.path.abspath(__file__), self._model],
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
		)
		if self.process.stdout.read(len(READY)) != READY:
			self.close()
			raise RuntimeError("The process of the CNN face detector did not start")

	def _read(self, size):
		data = self.process.stdout.read(size)
		if len(data) != size:
			raise EOFError("it has ended")
		return data

	def __call__(self, image, upsample=0):
		image = np.ascontiguousarray(image, dtype=np.uint8)
		try:
			return self._detect(image, upsample)
		except (OSError, EOFError) as exc:
			# It has ended while it was at the frame, a new one gets the frame once more
			syslog.syslog(
				syslog.LOG_WARNING,
				f"The CNN face detector failed, starting it anew: {exc}",
			)
			self.close()
		try:
			return self._detect(image, upsample)
		except (OSError, EOFError) as exc:
			self.close()
			raise RuntimeError(f"The CNN face detector failed: {exc}") from exc

	def _detect(self, image, upsample):
		import dlib

		# One that has died is replaced
		if self.process is None or self.process.poll() is not None:
			self.close()
			self._start()
		channels = image.shape[2] if image.ndim == 3 else 0
		self.process.stdin.write(
			REQUEST.pack(image.shape[0], image.shape[1], channels, upsample)
		)
		self.process.stdin.write(image)
		self.process.stdin.flush()
		faces = []
		for _ in range(COUNT.unpack(self._read(COUNT.size))[0]):
			*corners, confidence = FACE.unpack(self._read(FACE.size))
			faces.append(Face(dlib.rectangle(*corners), confidence))
		return faces

	def close(self):
		process, self.process = self.process, None
		if process is None:
			return
		# The end of its input ends it
		try:
			process.stdin.close()
		except OSError:
			pass
		process.stdout.close()
		try:
			process.wait(5)
		except subprocess.TimeoutExpired:
			process.kill()
			process.wait()


def serve(model):
	import dlib

	# Only the answers go to the pipe, whatever else is printed goes to stderr
	answers = os.fdopen(os.dup(1), "wb")
	os.dup2(2, 1)
	detector = dlib.cnn_face_detection_model_v1(model)
	answers.write(READY)
	answers.flush()

	requests = sys.stdin.buffer
	while len(header := requests.read(REQUEST.size)) == REQUEST.size:
		height, width, channels, upsample = REQUEST.unpack(header)
		shape = (height, width, channels) if channels else (height, width)
		size = height * width * (channels or 1)
		pixels = requests.read(size)
		if len(pixels) != size:
			break
		image = np.frombuffer(pixels, dtype=np.uint8).reshape(shape).copy()
		faces = detector(image, upsample)
		answers.write(COUNT.pack(len(faces)))
		for face in faces:
			rect = face.rect
			answers.write(
				FACE.pack(
					rect.left(),
					rect.top(),
					rect.right(),
					rect.bottom(),
					face.confidence,
				)
			)
		answers.flush()


if __name__ == "__main__":
	serve(sys.argv[1])
