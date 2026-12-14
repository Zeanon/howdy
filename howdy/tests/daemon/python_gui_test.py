# The keyring tab of the Python window and the keyring and scan steps of its setup wizard, without the daemon:
# the calls to the management daemon are replaced and the dialogs are answered from here.
# Usage: python_gui_test.py <howdy-gtk/src> <work directory>   (needs a display and PyGObject)
import asyncio
import importlib.util
import os
import shutil
import sys
import threading
import types

SOURCE_DIR, WORK_DIR = sys.argv[1:3]

# The package the way it is installed: the source files next to each other
package_dir = os.path.join(WORK_DIR, "pygui", "howdy_gtk")
shutil.rmtree(os.path.join(WORK_DIR, "pygui"), ignore_errors=True)
os.makedirs(package_dir)
for name in os.listdir(SOURCE_DIR):
	if name.endswith(".py"):
		shutil.copy(os.path.join(SOURCE_DIR, name), package_dir)
open(os.path.join(package_dir, "__init__.py"), "a").close()
sys.path.insert(0, os.path.join(WORK_DIR, "pygui"))

# What the window takes from the howdy package
calls = []
fail_with = []


# Set for a call that lasts until the window has been served, as one that waits for polkit
probe = []
served = []


def run_for_gui(action, password=None):
	if probe:
		(window, action), done = probe.pop(), threading.Event()
		GLib.idle_add(
			lambda: (served.append(window.get_sensitive()), action(), done.set()) and False
		)
		served.append(done.wait(5))
	calls.append((action, password))
	if fail_with and action != "status":
		raise RuntimeError(fail_with[0])
	return stored[0] if action == "status" else True


stored = [False]
modules = {}
for name in (
	"howdy",
	"howdy.cli",
	"howdy.cli.add",
	"howdy.cli.auth",
	"howdy.cli.keyring",
	"howdy.cli.list",
	"howdy.model_limits",
	"howdy.config_file",
	"howdy.caller",
	"howdy.enroll_helper",
):
	modules[name] = types.ModuleType(name)
modules["howdy.cli.keyring"].run_for_gui = run_for_gui
asked_on = []


async def check_authorization(bus=None):
	asked_on.append(bus.unique_name)


modules["howdy.cli.auth"].check_authorization = check_authorization
modules["howdy.cli"].keyring = modules["howdy.cli.keyring"]
modules["howdy.cli"].add = modules["howdy.cli.add"]
models = []


async def list_models(bus):
	return models


modules["howdy.cli.list"].list_models = list_models
# Set: the list of the window fails with this
list_fails = []


def run_list(gui):
	if list_fails:
		raise RuntimeError(list_fails[0])
	return models


modules["howdy.cli.list"].run = run_list
modules["howdy.cli"].list = modules["howdy.cli.list"]
modules["howdy.model_limits"].many_models = lambda count: False
modules["howdy.model_limits"].many_models_warning = lambda: "many"
modules["howdy.model_limits"].root_refusal = lambda: "no model for root"
modules["howdy.config_file"].read_config = lambda *a, **k: {}
modules["howdy.caller"].session_user = lambda: "tester"
modules["howdy.config_file"].get_optional_int = lambda *a, **k: None
modules["howdy"].enroll_helper = modules["howdy.enroll_helper"]
modules["howdy.enroll_helper"].EnrollCancelled = type(
	"EnrollCancelled", (Exception,), {}
)
# What keeps the window answering is the real one
spec = importlib.util.spec_from_file_location(
	"real_enroll_helper",
	os.path.join(SOURCE_DIR, "..", "..", "howdy", "src", "python", "enroll", "enroll_helper.py"),
)
real_enroll_helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(real_enroll_helper)
modules["howdy.enroll_helper"].run_cancellable = real_enroll_helper.run_cancellable
modules["howdy.enroll_helper"].pump_gtk = real_enroll_helper.pump_gtk
sys.modules.update(modules)

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
from gi.repository import GLib  # noqa: E402
from gi.repository import Gtk as gtk  # noqa: E402

from howdy_gtk import authorize as authorize_module, onboarding, tab_keyring  # noqa: E402

failures = 0


def check(name, got, want):
	global failures
	if got == want:
		print(f"PASS  {name}: {got}")
	else:
		failures += 1
		print(f"FAIL  {name}: got {got!r}, expected {want!r}")


glade_dir = os.path.join(SOURCE_DIR)


def builder(name):
	result = gtk.Builder()
	result.add_from_file(os.path.join(glade_dir, name))
	return result


# --- the start of the window, on the private test bus
# Of a process that can not be read the files in /proc belong to root
authorize_module.protect_memory()
check("start: the memory is closed to other programs", os.stat("/proc/self/environ").st_uid, 0)


class RecordingBus(authorize_module.MessageBus):
	sent = []

	def send(self, message):
		self.sent.append(message)
		return super().send(message)


authorize_module.MessageBus = RecordingBus
asyncio.run(authorize_module.authorize())
started = [m for m in RecordingBus.sent if m.member == "StartServiceByName"]
check(
	"start: the management daemon is started",
	[(m.destination, m.signature, m.body) for m in started],
	[("org.freedesktop.DBus", "su", ["org.boltgolt.howdy.management", 0])],
)
check("start: polkit is asked on a connection", len(asked_on), 1)

# --- the tab of the window
main = builder("main.glade")
for widget in ("keyringsetbutton", "keyringremovebutton", "keyringstatus"):
	check(f"main.glade has {widget}", main.get_object(widget) is not None, True)


class Window:
	window = gtk.Window()
	active_user = "tester"
	keyringstatus = main.get_object("keyringstatus")
	keyringremovebutton = main.get_object("keyringremovebutton")


answers = {
	"response": gtk.ResponseType.OK,
	"replace": gtk.ResponseType.YES,
	"texts": ("", ""),
}
shown = []


def answer(dialog):
	"""Fills the password fields of a dialog and answers it"""
	shown.append(dialog.get_property("text") or dialog.get_property("title"))
	if dialog.get_title() == "Replace Keyring Password":
		return answers["replace"]
	# The fields of the dialog are in a grid, from the top
	entries = [
		child
		for box in dialog.get_content_area().get_children()
		if isinstance(box, gtk.Grid)
		for child in sorted(box.get_children(), key=lambda c: box.child_get_property(c, "top-attach"))
		if isinstance(child, gtk.Entry)
	]
	for entry, text in zip(entries, answers["texts"]):
		entry.set_text(text)
	return answers["response"]


gtk.MessageDialog.run = answer

window = Window()
tab_keyring.load_keyring_status(window)
check(
	"nothing stored",
	window.keyringstatus.get_text(),
	"No keyring password is stored for tester",
)
check("so nothing to delete", window.keyringremovebutton.get_sensitive(), False)
stored[0] = True
tab_keyring.load_keyring_status(window)
check(
	"a stored password is shown",
	window.keyringstatus.get_text(),
	"A keyring password is stored for tester",
)
check("and can be deleted", window.keyringremovebutton.get_sensitive(), True)

probe.append((window.window, lambda: None))
tab_keyring.load_keyring_status(window)
check(
	"the window is served and locked while the daemon is asked",
	(served, window.window.get_sensitive()),
	([False, True], True),
)

# Closing the window meanwhile ends the program, a daemon that hangs does not keep it open
quits = []
real_exit, real_quit = sys.exit, gtk.main_quit
sys.exit, gtk.main_quit = quits.append, lambda: None
probe.append((window.window, lambda: onboarding.OnboardingWindow.exit(window)))
tab_keyring.load_keyring_status(window)
sys.exit, gtk.main_quit = real_exit, real_quit
check("closing is possible while the daemon is asked", quits, [0])

calls.clear()
answers["texts"] = ("", "")
tab_keyring.on_keyring_set(window, None)
check("an empty password is not stored", [c for c in calls if c[0] == "set"], [])
answers["texts"] = ("correct horse", "another")
tab_keyring.on_keyring_set(window, None)
check(
	"a password that is not repeated is not stored",
	[c for c in calls if c[0] == "set"],
	[],
)
answers["texts"] = ("correct horse", "correct horse")
tab_keyring.on_keyring_set(window, None)
check(
	"the password is stored",
	[c for c in calls if c[0] == "set"],
	[("set", "correct horse")],
)
# A password is stored: asked first, and no asks for nothing else
answers["replace"] = gtk.ResponseType.NO
calls.clear()
before = len(shown)
tab_keyring.on_keyring_set(window, None)
check(
	"a stored password is not replaced without a yes",
	([c for c in calls if c[0] == "set"], len(shown) - before),
	([], 1),
)
answers["replace"] = gtk.ResponseType.YES
answers["response"] = gtk.ResponseType.CANCEL
calls.clear()
tab_keyring.on_keyring_set(window, None)
check("cancel stores nothing", [c for c in calls if c[0] == "set"], [])

calls.clear()
tab_keyring.on_keyring_remove(window, None)
check("cancel deletes nothing", [c for c in calls if c[0] == "remove"], [])
answers["response"] = gtk.ResponseType.OK
tab_keyring.on_keyring_remove(window, None)
check(
	"the password is deleted",
	[c for c in calls if c[0] == "remove"],
	[("remove", None)],
)

fail_with.append("The credential service of systemd can not be reached")
before = len(shown)
answers["texts"] = ("correct horse", "correct horse")
tab_keyring.on_keyring_set(window, None)
# The question about replacing and the dialog that asks for the password come first
check(
	"a failure is shown",
	shown[before + 2 :],
	["Error while storing the password"],
)
fail_with.clear()

window.active_user = "root"
calls.clear()
before = len(shown)
tab_keyring.on_keyring_set(window, None)
check(
	"no keyring password is taken for root",
	(calls, shown[before:]),
	([], ["Error while storing the password"]),
)
window.active_user = "tester"

# --- the step of the setup wizard
wizard = builder("onboarding.glade")
for widget in [f"slide{i}" for i in range(9)] + [
	"keyringentry",
	"keyringrepeat",
	"keyringstorebutton",
	"keyringresult",
]:
	check(f"onboarding.glade has {widget}", wizard.get_object(widget) is not None, True)


class Wizard:
	builder = wizard
	window = gtk.Window()

	on_keyring_store = onboarding.OnboardingWindow.on_keyring_store


def type_into(entry, text):
	wizard.get_object(entry).set_text(text)


def result():
	return wizard.get_object("keyringresult").get_text()


calls.clear()
step = Wizard()
step.on_keyring_store(None)
check("wizard: an empty password", result(), "No password given, nothing was stored")
type_into("keyringentry", "correct horse")
type_into("keyringrepeat", "another")
step.on_keyring_store(None)
check(
	"wizard: not repeated",
	result(),
	"The passwords are not the same, nothing was stored",
)
type_into("keyringrepeat", "correct horse")
served.clear()
probe.append((step.window, lambda: None))
step.on_keyring_store(None)
check(
	"wizard: served and locked while the daemon is asked",
	(served, step.window.get_sensitive()),
	([False, True], True),
)
check(
	"wizard: stored",
	(result(), [c for c in calls if c[0] == "set"]),
	("The password is stored", [("set", "correct horse")]),
)
check(
	"wizard: the fields are emptied",
	(
		wizard.get_object("keyringentry").get_text(),
		wizard.get_object("keyringrepeat").get_text(),
	),
	("", ""),
)
# Once more, with one stored: no keeps it
stored[0] = True
answers["replace"] = gtk.ResponseType.NO
calls.clear()
type_into("keyringentry", "battery staple")
type_into("keyringrepeat", "battery staple")
step.on_keyring_store(None)
check(
	"wizard: a stored password is not replaced without a yes",
	(result(), [c for c in calls if c[0] == "set"]),
	("The stored password was not replaced", []),
)
answers["replace"] = gtk.ResponseType.YES
fail_with.append("not allowed")
type_into("keyringentry", "x")
type_into("keyringrepeat", "x")
step.on_keyring_store(None)
check(
	"wizard: a failure is shown",
	result().startswith("Error while storing the password"),
	True,
)

# --- the scan of the setup wizard runs `howdy add` in the window
cancelled_type = modules["howdy.enroll_helper"].EnrollCancelled
for name, error, want in (
	("a model is saved", None, (["next"], True)),
	("cancelled: it can be started again", cancelled_type(), ([], True)),
	("a failure is shown", RuntimeError("no camera"), (["no camera"], False)),
):
	did, ran, closed = [], [], []

	served = []

	def add_run(dialog, cancelled, error=error):
		ran.append((onboarding.builtins.howdy_args.user, dialog, cancelled))
		served.append(scan.window.get_sensitive())
		# Closing the window meanwhile is ignored, it would end the process
		served.append(onboarding.OnboardingWindow.exit(scan))
		if error is not None:
			raise error

	modules["howdy.cli.add"].run = add_run
	scan = Wizard()
	scan.dialog = types.SimpleNamespace(destroy=lambda: closed.append(True))
	scan.cancelled = "the event of Cancel"
	scan.window = gtk.Box()

	def next_slide():
		did.append("next")
		unlocked.append(scan.window.get_sensitive())

	unlocked = []
	scan.go_next_slide = next_slide
	scan.show_error = lambda _, text: did.append(text)
	wizard.get_object("scanbutton").set_sensitive(False)
	onboarding.OnboardingWindow.run_add(scan)
	check(
		f"wizard scan, {name}",
		(did, wizard.get_object("scanbutton").get_sensitive() or error is None),
		want,
	)
	check(
		f"wizard scan, {name}: its dialog and user",
		(ran == [("tester", scan.dialog, "the event of Cancel")], closed),
		(True, [True]),
	)
	check(
		f"wizard scan, {name}: the window is locked while it runs",
		(served, scan.window.get_sensitive()),
		([False, True], True),
	)
	check(
		f"wizard scan, {name}: unlocked before the next slide takes the focus",
		unlocked,
		[True] if error is None else [],
	)

# --- the models tab records in the window
from howdy_gtk import tab_models  # noqa: E402


class Tab:
	window = gtk.Window()
	active_user = "tester"
	loaded = []

	def load_model_list(self):
		self.loaded.append(True)


tab = Tab()
box = gtk.Box()
add_button = gtk.Button(label="Add")
box.add(gtk.Button(label="Other"))
box.add(add_button)
tab.window.add(box)
tab.window.show_all()
for name, error in (("a model is saved", None), ("a failure", RuntimeError("no camera"))):
	served = []

	def add_run(dialog, cancelled, error=error):
		served.append(tab.window.get_sensitive())
		if error is not None:
			raise error

	modules["howdy.cli.add"].run = add_run
	tab.window.set_focus(add_button)
	before = len(shown)
	tab_models.execute_add(tab, gtk.Dialog(), "laptop", threading.Event())
	check(
		f"models tab, {name}: locked while it runs, then as before",
		(served, tab.window.get_sensitive(), tab.window.get_focus() is add_button),
		([False], True, True),
	)
	check(
		f"models tab, {name}: its message",
		shown[before:],
		[] if error is None else ["Error while adding model:"],
	)

ran = []
modules["howdy.cli.add"].run = lambda dialog, cancelled: ran.append(True)
cancelled = threading.Event()
cancelled.set()
tab_models.execute_add(tab, gtk.Dialog(), "laptop", cancelled)
check("models tab, cancelled before the scan: it does not start", ran, [])

# Root is told before it is asked for a name
tab.active_user = "root"
before = len(shown)
tab_models.on_model_add(tab, None)
check(
	"models tab as root: refused at once",
	shown[before:],
	["Error while adding model:"],
)
tab.window.destroy()

# --- the start of the whole window, with the wizard and the main loop replaced
import runpy  # noqa: E402

from howdy_gtk import paths_factory  # noqa: E402

paths_factory.main_window_wireframe_path = lambda: os.path.join(glade_dir, "main.glade")
started = []
onboarding.OnboardingWindow = lambda: started.append("wizard")


closed_without_loop = []


def main_loop():
	window = sys._getframe(1).f_locals["self"]
	started.append("window")
	# Closing is ignored while a model is recorded, it would end the process
	window.window.set_sensitive(False)
	started.append(window.exit())
	window.window.set_sensitive(True)
	# No loop of GTK runs here, as while the models are loaded at the start
	quits, real_quit = [], gtk.main_quit
	gtk.main_quit = lambda: quits.append(True)
	try:
		window.exit()
	except SystemExit:
		closed_without_loop.append(quits)
	gtk.main_quit = real_quit


gtk.main = main_loop
gtk.main_quit = lambda: None
answers["response"] = gtk.ResponseType.CLOSE
for name, user, have, argv, want in (
	("with a model", "tester", [["0", "now", "laptop", "1"]], [], (["window", True], [])),
	("without one", "tester", [], [], (["wizard"], [])),
	("root without one", "root", [], [], (["window", True], ["Howdy"])),
	("root, the wizard forced", "root", [], ["--force-onboarding"], (["window", True], ["Howdy"])),
):
	started.clear()
	models[:] = have
	modules["howdy.caller"].session_user = lambda user=user: user
	sys.argv[1:] = argv
	before = len(shown)
	try:
		runpy.run_module("howdy_gtk.__main__", run_name="howdy_gtk_window")
	except SystemExit:
		pass
	messages = ["Howdy" for text in shown[before:] if text == "no model for root"]
	check(f"start, {name}", (started, messages), want)

check("closed before the loop runs: it ends, nothing to quit", closed_without_loop[:1], [[]])

# polkit says no to the list: the window stays and says why
list_fails.append("Authorization failed: no")
started.clear()
models[:] = [["0", "now", "laptop", "1"]]
modules["howdy.caller"].session_user = lambda: "tester"
sys.argv[1:] = []
before = len(shown)
try:
	runpy.run_module("howdy_gtk.__main__", run_name="howdy_gtk_window")
except SystemExit:
	pass
check(
	"a list that is refused: the window is there and says why",
	(started[:1], shown[before:]),
	(["window"], ["Error while loading the models"]),
)

print("all checks passed" if failures == 0 else f"{failures} checks failed")
sys.exit(1 if failures else 0)
