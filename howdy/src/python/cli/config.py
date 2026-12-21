# Open the config file in an editor

# Import required modules
import os
import sys
import errno
import shutil
import stat
import subprocess
import builtins

from ..i18n import S  # type: ignore
from .. import paths_factory  # type: ignore


# Copied from the python elevate module (https://github.com/barneygale/elevate/blob/master/elevate/posix.py)
# Modified to accept environment variables so howdy-gtk starts properly
def elevate(env):
	if os.getuid() == 0:
		return

	env = ["env"] + env + ["sudo"]
	args = [sys.executable, "-I", "-m", "howdy.cli", *sys.argv[1:]]

	commands = [
		["pkexec"] + env + args,
		["gksudo"] + env + args,
		["kdesudo"] + env + args,
		["sudo"] + args,
	]

	for args in commands:
		try:
			os.execlp(args[0], *args)
		except OSError as exc:
			if exc.errno != errno.ENOENT or args[0] == "sudo":
				raise


# Other graphical editors and the option that makes them stay until the file is closed
GRAPHICAL_EDITORS = {
	"code": "--wait",
	"codium": "--wait",
	"gedit": "--wait",
	"gnome-text-editor": "--standalone",
}

# They open the file as the user and ask for the password themselves to save it
SELF_SAVING_EDITORS = ("kate", "kwrite")


def edit_with(command):
	"""Edit the config in the editor that was named on the command line, with its
	options if there are any: "kate" or "vim -n". Ends the process."""
	program = command.split(" ")[0]
	if not shutil.which(program):
		print(S("Could not find the editor {}").format(program))
		sys.exit(1)
	name = os.path.basename(program)
	config_path = str(paths_factory.config_file_path())

	if os.geteuid() == 0:
		# Graphical editors refuse to run as root, or have no access to the screen of
		# the user
		if name in SELF_SAVING_EDITORS or name in GRAPHICAL_EDITORS:
			print(
				S(
					"{0} can not run as root, please run this command as your user:\n\n\thowdy config {0}"
				).format(name)
			)
			sys.exit(1)
		print(S("Opening config.ini in {}").format(name))
		sys.exit(1 if subprocess.call([*command.split(), config_path]) else 0)

	if name in SELF_SAVING_EDITORS:
		print(S("Opening config.ini in {}").format(name), flush=True)
		arguments = command.split()
		os.execvp(arguments[0], [*arguments, config_path])

	# sudoedit runs the editor as the user on a copy of the file and writes it back as
	# root
	if not shutil.which("sudoedit"):
		print(S("Choosing the editor needs sudoedit, which is not installed"))
		sys.exit(1)
	if name in GRAPHICAL_EDITORS and command == program:
		command += " " + GRAPHICAL_EDITORS[name]
	os.environ["SUDO_EDITOR"] = command
	print(S("Opening config.ini in {}").format(name), flush=True)
	os.execlp("sudoedit", "sudoedit", "--", config_path)


# Before the elevation: the named editor is run as the user
if builtins.howdy_args.arguments:
	edit_with(builtins.howdy_args.arguments[0])

# Make sure we run as sudo
# Only what is set, without a graphical session none of them are
elevate(
	env=[
		f"{name}={os.environ[name]}"
		for name in ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS")
		if name in os.environ
	]
)

# Check if we have rootish rights
# This is this far down the file so running the command for help is always possible
if os.geteuid() != 0:
	print(S("Please run this command as root:\n"))
	print("\tsudo howdy " + " ".join(sys.argv[1:]))
	sys.exit(1)

def trusted_editor(candidate):
	"""The path of an editor that only root can change, False if others can change it
	or the directory it lies in, None if there is none. The editor runs as root and
	EDITOR is the environment of the user: a directory that others can change could
	swap the file between this check and the start of the editor."""
	found = shutil.which(candidate)
	if found is None:
		return None
	path = os.path.realpath(found)

	def only_root(name, kind):
		try:
			info = os.stat(name)
		except OSError:
			return False
		return kind(info.st_mode) and info.st_uid == 0 and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)

	if not os.path.exists(path):
		return None
	if not only_root(path, stat.S_ISREG):
		return False
	if not only_root(os.path.dirname(path), stat.S_ISDIR) or not only_root(os.path.dirname(found), stat.S_ISDIR):
		return False
	# Started under the name it was found with, a program can depend on its name (busybox)
	return found


# Determine the editor to use
editor = None
preferred_editor = os.environ.get("EDITOR")

# Use the user preferred editor if it is an executable of root
if preferred_editor:
	editor = trusted_editor(preferred_editor)
	if editor is False:
		print(
			S(
				"Ignoring EDITOR {}: it is not an executable of root, or others can change it."
			).format(preferred_editor)
		)
	elif editor is None:
		print(S("Ignoring EDITOR {}: could not find it.").format(preferred_editor))

if not editor:
	for candidate in ("nano", "vi"):
		editor = trusted_editor(candidate)
		if editor:
			break

if editor:
	editor_name = os.path.basename(editor)

	# Let the user know what we're doing
	print(S("Opening config.ini in {}").format(editor_name))

	# Open the editor as a subprocess and fork it
	try:
		subprocess.call([editor, paths_factory.config_file_path()])
	except Exception as exc:
		print(S("Failed to open editor: {}").format(exc))

else:
	print(S("Error: Could not find a suitable text editor."))
	print(S("Please install 'nano' or 'vi', or set the EDITOR environment variable."))
	print(
		S(
			"If you are running this command with sudo, try 'sudo -E howdy config' to preserve your EDITOR variable."
		)
	)
