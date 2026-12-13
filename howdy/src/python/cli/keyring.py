# The password of the wallet or keyring that is unlocked after the face was recognized

# Import required modules
import os
import sys
import signal
import asyncio
import builtins
import termios
import contextlib
import ctypes

from ..i18n import S  # type: ignore
from .auth import check_authorization
from .prompt import ask

from dbus_next.aio import MessageBus
from dbus_next import Message, MessageType, BusType


MANAGEMENT_BUS = "@management_bus@"
MANAGEMENT_PATH = "@management_path@"
MANAGEMENT_INTERFACE = "@management_interface@"

_PR_SET_DUMPABLE = 4


def exit(reason):
	if builtins.howdy_args.gui:
		raise Exception(reason)
	print(reason)
	sys.exit(1)


@contextlib.contextmanager
def hidden_input():
	"""What is typed at the terminal is not shown in here. Switched once for both passwords:
	switching throws away what has come in, and between them the second one would be shown
	(getpass switches for each of them)"""
	if not sys.stdin.isatty():
		yield
		return
	terminal = sys.stdin.fileno()
	shown = termios.tcgetattr(terminal)
	silent = termios.tcgetattr(terminal)
	silent[3] &= ~termios.ECHO

	def show():
		termios.tcsetattr(terminal, termios.TCSAFLUSH, shown)

	# A signal that ends the program would else leave the terminal without echo, as in C++.
	# Ctrl+C is the business of ask()
	def show_and_end(number, frame):
		show()
		signal.signal(number, signal.SIG_DFL)
		os.kill(os.getpid(), number)

	previous = {}
	for number in (signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
		# An ignored one stays ignored
		if signal.getsignal(number) != signal.SIG_IGN:
			previous[number] = signal.signal(number, show_and_end)
	try:
		termios.tcsetattr(terminal, termios.TCSAFLUSH, silent)
		yield
	finally:
		show()
		for number, handler in previous.items():
			signal.signal(number, handler)


def read_password(prompt):
	"""A line from the terminal, which is to be hidden (hidden_input), or from stdin if that
	is no terminal"""
	if sys.stdin.isatty():
		try:
			# To stderr, seen also if the output goes into a file
			print(prompt, end="", file=sys.stderr, flush=True)
			return ask(input, "")
		except EOFError:
			# Ctrl+D: the same as no password
			return ""
		finally:
			# The end of the line was not shown either
			print(file=sys.stderr, flush=True)
	return sys.stdin.readline().rstrip("\n")


def secret_pipe(password):
	"""The password goes to the management daemon through a pipe, so that no message of D-Bus
	holds it. Returns the end to read from, with all of it, which the caller closes"""
	data = bytearray(password.encode())
	read_end, write_end = os.pipe()
	try:
		# Nothing reads yet: a password that does not fit fails instead of waiting
		os.set_blocking(write_end, False)
		if data and os.write(write_end, data) != len(data):
			raise RuntimeError("The password is too long")
	except BaseException:
		os.close(read_end)
		raise
	finally:
		os.close(write_end)
		data[:] = bytes(len(data))
	return read_end


async def call(bus, member, password=None):
	user = builtins.howdy_args.user
	pipes = [] if password is None else [secret_pipe(password)]
	try:
		reply = await bus.call(
			Message(
				destination=MANAGEMENT_BUS,
				path=MANAGEMENT_PATH,
				interface=MANAGEMENT_INTERFACE,
				member=member,
				# "h" is the place of the pipe among the descriptors
				signature="sh" if pipes else "s",
				body=[user, 0] if pipes else [user],
				unix_fds=pipes,
			)
		)
	finally:
		for end in pipes:
			os.close(end)

	if reply.message_type == MessageType.ERROR:
		raise RuntimeError(reply.body[0])

	return reply.body[0]


def run():
	asyncio.run(_run())


def run_for_gui(action, password=None):
	"""For the windows: "status" tells whether a password is stored, "set" and "remove"
	do what they say. Raises an exception with the reason if it did not work."""
	return asyncio.run(_run_for_gui(action, password))


async def _run_for_gui(action, password):
	bus = await MessageBus(
		bus_type=BusType.SYSTEM, negotiate_unix_fd=True
	).connect()
	try:
		await check_authorization(
			bus=bus, caller_uid=os.geteuid(), target_user=builtins.howdy_args.user
		)
		if action == "status":
			return bool(await call(bus, "HasSecret"))
		if action == "set":
			return await call(bus, "SetSecret", password)
		return await call(bus, "RemoveSecret")
	finally:
		bus.disconnect()


async def _run():
	arguments = builtins.howdy_args.arguments
	action = arguments[0] if len(arguments) == 1 else ""
	if action not in ("set", "remove", "status"):
		exit(S("Please add what to do: howdy keyring set, remove or status"))

	bus = await MessageBus(
		bus_type=BusType.SYSTEM, negotiate_unix_fd=True
	).connect()
	try:
		user = builtins.howdy_args.user
		try:
			await check_authorization(
				bus=bus, caller_uid=os.geteuid(), target_user=user
			)
		except Exception as exc:
			exit(f"Authorization failed: {exc}")

		try:
			if action == "status":
				stored = await call(bus, "HasSecret")
				print(
					(
						S("A keyring password is stored for ")
						if stored
						else S("No keyring password is stored for ")
					)
					+ user
				)
			elif action == "remove":
				# Nothing to ask about, and nothing that could be called deleted
				if not await call(bus, "HasSecret"):
					print(S("No keyring password is stored for ") + user)
					return
				# Only ask the user if there's no -y flag
				if not builtins.howdy_args.y:
					print(S("This will delete the stored keyring password of ") + user)
					try:
						ans = ask(input, S("Do you want to continue [y/N]: "))
					except EOFError:
						ans = ""

					if ans.lower() != "y":
						print(S('\nInterpreting as a "NO", aborting'))
						sys.exit(1)
				await call(bus, "RemoveSecret")
				print(S("The stored keyring password is deleted"))
			else:
				# Not replaced by accident, asked before the password is typed
				if not builtins.howdy_args.y and await call(bus, "HasSecret"):
					# To stderr like the question for the password
					print(
						S("This will replace the stored keyring password of ") + user,
						file=sys.stderr,
					)
					try:
						print(
							S("Do you want to continue [y/N]: "),
							end="",
							file=sys.stderr,
							flush=True,
						)
						ans = ask(input, "")
					except EOFError:
						ans = ""

					if ans.lower() != "y":
						print(S('\nInterpreting as a "NO", aborting'))
						sys.exit(1)
				print(
					S(
						"The password of your wallet (KWallet) or keyring (GNOME) is stored sealed to the TPM. "
						"A login with the face, a fingerprint or the password then unlocks it."
					)
				)
				# No core dump holds the password, and no other program of the user can read
				# the memory
				ctypes.CDLL(None).prctl(_PR_SET_DUMPABLE, 0)
				with hidden_input():
					password = read_password("Password: ")
					if not password:
						exit(S("No password given, nothing was stored"))
					# A typing mistake would only show at the next login
					if (
						sys.stdin.isatty()
						and read_password("Repeat the password: ") != password
					):
						exit(S("The passwords are not the same, nothing was stored"))
				await call(bus, "SetSecret", password)
				print(S("The password is stored"))
		except SystemExit:
			raise
		except UnicodeError:
			# Its text would hold a byte of the password
			exit(S("The input is not valid UTF-8"))
		except Exception as exc:
			exit(str(exc))
	finally:
		bus.disconnect()
