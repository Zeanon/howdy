# What takes long in a window runs here, so that the window is drawn meanwhile
import threading

from howdy import enroll_helper  # type: ignore


def run_served(window, work):
	"""work() on a thread: a call to the management daemon, before which polkit may ask for a
	password. No button may be used meanwhile, but the window can be closed (exit() of the
	windows looks at `waiting`): a daemon that hangs must not keep it open"""
	focus = window.get_focus()
	window.waiting = True
	window.set_sensitive(False)
	try:
		return enroll_helper.run_cancellable(
			work, threading.Event(), enroll_helper.pump_gtk
		)
	finally:
		window.waiting = False
		window.set_sensitive(True)
		# Locking the window has taken the focus
		if focus is not None:
			window.set_focus(focus)
