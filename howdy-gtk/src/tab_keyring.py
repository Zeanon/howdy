# The tab with the password of the wallet or keyring
import builtins

from gi.repository import Gtk as gtk

from .i18n import S
from .served import run_served
from howdy.cli import keyring  # type: ignore
from collections import namedtuple

Args = namedtuple("args", ["y", "gui", "plain", "user", "arguments"])


def keyring_call(self, action, password=None):
	"""Ask the management daemon, the exception of a failure goes to the caller"""
	builtins.howdy_args = Args(
		y=True, gui=True, plain=True, user=self.active_user, arguments=[]
	)
	return wait_for_keyring(self.window, action, password)


def wait_for_keyring(window, action, password=None):
	"""keyring.run_for_gui() while the window is served"""
	return run_served(window, lambda: keyring.run_for_gui(action, password))


def show_error(self, subtext, error):
	dialog = gtk.MessageDialog(
		parent=self.window,
		flags=gtk.DialogFlags.MODAL,
		type=gtk.MessageType.ERROR,
		buttons=gtk.ButtonsType.CLOSE,
	)
	dialog.set_title(S("Howdy Error"))
	dialog.set_markup(subtext)
	dialog.format_secondary_text(str(error))
	dialog.run()
	dialog.destroy()


def load_keyring_status(self):
	"""Show whether a password is stored, and what can be done about it"""
	try:
		stored = keyring_call(self, "status")
	except Exception as exc:
		self.keyringstatus.set_text(S("Could not read the state: {}").format(exc))
		self.keyringremovebutton.set_sensitive(False)
		return
	self.keyringstatus.set_text(
		S("A keyring password is stored for ") + self.active_user
		if stored
		else S("No keyring password is stored for ") + self.active_user
	)
	self.keyringremovebutton.set_sensitive(stored)


def password_entry(grid, row, text, dialog):
	"""A row with a label and a field. A placeholder would be gone once something is
	typed, and two rows of dots look alike."""
	label = gtk.Label(label=text)
	label.set_xalign(1.0)
	grid.attach(label, 0, row, 1, 1)
	entry = gtk.Entry()
	entry.set_visibility(False)
	entry.set_input_purpose(gtk.InputPurpose.PASSWORD)
	entry.set_width_chars(24)
	entry.set_hexpand(True)
	entry.connect("activate", lambda _: dialog.response(gtk.ResponseType.OK))
	grid.attach(entry, 1, row, 1, 1)
	return entry


def confirm_replacing(parent):
	"""Whether the stored password is to be replaced, no is the default"""
	dialog = gtk.MessageDialog(
		parent=parent,
		flags=gtk.DialogFlags.MODAL,
		type=gtk.MessageType.WARNING,
		buttons=gtk.ButtonsType.YES_NO,
	)
	dialog.set_default_response(gtk.ResponseType.NO)
	dialog.set_title(S("Replace Keyring Password"))
	dialog.set_markup(
		S("A keyring password is already stored. Do you want to replace it?")
	)
	response = dialog.run()
	dialog.destroy()
	return response == gtk.ResponseType.YES


def on_keyring_set(self, button):
	# The command line stores none for root either. One that is there can still be deleted
	if self.active_user == "root":
		show_error(
			self,
			S("Error while storing the password"),
			S(
				"Howdy stores no keyring password for root. Log in as your own user and open the window there"
			),
		)
		return

	# Asked anew, the command line may have stored one meanwhile
	try:
		stored = keyring_call(self, "status")
	except Exception as exc:
		show_error(self, S("Error while storing the password"), exc)
		return
	if stored and not confirm_replacing(self.window):
		return

	dialog = gtk.MessageDialog(
		parent=self.window,
		flags=gtk.DialogFlags.MODAL,
		type=gtk.MessageType.QUESTION,
		buttons=gtk.ButtonsType.OK_CANCEL,
	)
	dialog.set_default_response(gtk.ResponseType.OK)
	dialog.set_title(S("Set Keyring Password"))
	dialog.set_markup(S("Please enter the password of your wallet or keyring"))
	grid = gtk.Grid(row_spacing=8, column_spacing=12)
	grid.set_margin_start(10)
	grid.set_margin_end(10)
	grid.set_margin_top(6)
	grid.set_margin_bottom(12)
	first = password_entry(grid, 0, S("Password"), dialog)
	second = password_entry(grid, 1, S("Repeat the password"), dialog)
	dialog.get_content_area().pack_start(grid, False, False, 0)
	dialog.show_all()

	response = dialog.run()
	password, repeated = first.get_text(), second.get_text()
	dialog.destroy()
	if response != gtk.ResponseType.OK:
		return

	if not password:
		show_error(self, S("No password given, nothing was stored"), "")
	elif password != repeated:
		show_error(self, S("The passwords are not the same, nothing was stored"), "")
	else:
		try:
			keyring_call(self, "set", password)
		except Exception as exc:
			show_error(self, S("Error while storing the password"), exc)
	load_keyring_status(self)


def on_keyring_remove(self, button):
	dialog = gtk.MessageDialog(
		parent=self.window,
		flags=gtk.DialogFlags.MODAL,
		buttons=gtk.ButtonsType.OK_CANCEL,
	)
	dialog.set_title(S("Confirm Password Deletion"))
	dialog.set_markup(S("Are you sure you want to delete the stored keyring password?"))
	response = dialog.run()
	dialog.destroy()

	if response == gtk.ResponseType.OK:
		try:
			keyring_call(self, "remove")
		except Exception as exc:
			show_error(self, S("Error while deleting the password"), exc)
		load_keyring_status(self)
