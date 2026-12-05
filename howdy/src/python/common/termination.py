# SIGINT, SIGTERM and SIGHUP while a command uses the camera

import os
import signal
import threading

from .enroll_helper import EXIT_CANCELLED  # type: ignore

# After the first signal the camera has this long to be released, in seconds
TERMINATION_DEADLINE = 5


class DeferredTermination:
	"""While the camera is in use SIGINT, SIGTERM and SIGHUP must not end the process at
	once: the camera would keep the settings of Howdy. The first one only sets
	`requested` (and `interrupted` if it is SIGINT or SIGHUP), the command then releases
	the camera and calls restore(). The process ends TERMINATION_DEADLINE later, a
	camera can hang, and so does a second SIGINT or SIGTERM. A second SIGHUP does not,
	a closed terminal can send more than one. An ignored SIGHUP (nohup) stays ignored.

	A signal handler only runs when the main thread runs Python, not while it hangs in
	a call of the camera. So a thread is told of the signals too, through the wakeup
	descriptor. A main loop of GLib takes that descriptor while it runs, the handler
	works then. Only for the main thread."""

	def __init__(self):
		self.requested = threading.Event()
		self.interrupted = threading.Event()
		self.deadline = None
		self.seen = {"handler": 0, "thread": 0}
		self.lock = threading.RLock()
		read_end, self.write_end = os.pipe()
		os.set_blocking(self.write_end, False)
		numbers = [signal.SIGINT, signal.SIGTERM]
		if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
			numbers.append(signal.SIGHUP)
		self.previous = {
			number: signal.signal(number, self._handle) for number in numbers
		}
		self.previous_fd = signal.set_wakeup_fd(
			self.write_end, warn_on_full_buffer=False
		)
		self.thread = threading.Thread(
			target=self._watch, args=(read_end,), daemon=True
		)
		self.thread.start()

	def _handle(self, number, _frame):
		self._note("handler", number)

	def _watch(self, read_end):
		with open(read_end, "rb", buffering=0) as signals:
			while data := signals.read(1):
				if data[0] in self.previous:
					self._note("thread", data[0])

	def _note(self, by, number):
		with self.lock:
			if number != signal.SIGHUP:
				self.seen[by] += 1
				if self.seen[by] > 1:
					os._exit(EXIT_CANCELLED)
			if number in (signal.SIGINT, signal.SIGHUP):
				self.interrupted.set()
			self.requested.set()
			if self.deadline is None:
				self.deadline = threading.Timer(
					TERMINATION_DEADLINE, os._exit, (EXIT_CANCELLED,)
				)
				self.deadline.daemon = True
				self.deadline.start()

	def restore(self):
		signal.set_wakeup_fd(self.previous_fd)
		os.close(self.write_end)
		# It reads what is still there first
		self.thread.join()
		for number, handler in self.previous.items():
			signal.signal(number, handler)
		if self.deadline is not None:
			self.deadline.cancel()
