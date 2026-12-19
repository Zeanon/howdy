import os
import sys
import pwd
import unicodedata
import json
import math
import syslog
import asyncio
import socket
import traceback

from . import paths_factory
from .file_util import (
	compare_face,
	encrypt_all_models,
	read_model_file,
	verify_models_key,
	write_model_file,
)
from .keyring_secret import (
	has_keyring_secret,
	read_secret,
	remove_keyring_secret,
	store_keyring_secret,
)
from .cli.auth import check_authorization
from .caller import MissingSenderError, is_privileged, query_caller_uid

from dbus_next.aio import MessageBus
from dbus_next import Message, MessageType, BusType


MANAGEMENT_BUS = "@management_bus@"
MANAGEMENT_PATH = "@management_path@"
MANAGEMENT_INTERFACE = "@management_interface@"

# The names of the errors of the management interface
# The same limits as the C++ daemon has
MAX_LABEL_BYTES = 256
MAX_ENCODINGS_PER_MODEL = 64
MAX_ENCODING_VALUES = 512
MAX_MODELS_PER_USER = 64

# A refused authorization has its own name, so that clients can tell it from
# other failures
NOT_AUTHORIZED_ERROR = "@management_interface@.NotAuthorized"
ADD_ERROR = "@management_interface@.Add.Error"
LIST_ERROR = "@management_interface@.List.Error"
REMOVE_ERROR = "@management_interface@.Remove.Error"
RENAME_ERROR = "@management_interface@.Rename.Error"
CLEAR_ERROR = "@management_interface@.Clear.Error"
COMPARE_ERROR = "@management_interface@.Compare.Error"
# Compare is called too often by this user, the client waits a moment and goes on


POLKIT_BUS = "org.freedesktop.PolicyKit1"
POLKIT_PATH = "/org/freedesktop/PolicyKit1/Authority"
POLKIT_INTERFACE = "org.freedesktop.PolicyKit1.Authority"

POLKIT_ACTION = "@management_interface@"
POLKIT_ALLOW_USER_INTERACTION = 1


IDLE_TIMEOUT = 30
# Time without requests after the name was given up until the process ends
DRAIN_TIMEOUT = 1


def validate_label(label):
	"""The label goes to terminals and dialogs: a text of a limited size without control
	characters (category Cc, which includes the C1 ones that some terminals take for
	escape sequences)"""
	if not isinstance(label, str):
		raise TypeError("Model has no valid label")
	# A model without a name can not be told from the others
	if label == "":
		raise ValueError("Model label is empty")
	if len(label.encode()) > MAX_LABEL_BYTES:
		raise ValueError("Model label is too long")
	if any(unicodedata.category(char) == "Cc" for char in label):
		raise ValueError("Model label has invalid characters")


def is_number(value):
	"""A finite number, as JSON has them: json.loads also takes NaN and Infinity"""
	return (
		isinstance(value, (int, float))
		and not isinstance(value, bool)
		and (isinstance(value, int) or math.isfinite(value))
	)


def validate_new_model(model):
	"""The model comes from a client, make sure it is something the authentication can
	work with and that is not too large. Returns what is stored of it: anything else
	would have no limit."""
	if not isinstance(model, dict):
		raise TypeError("Model must be a dictionary")
	# The clients read the time as a 64 bit integer
	time = model.get("time")
	if not is_number(time) or not -(2**63) <= time < 2**63:
		raise TypeError("Model has no valid time")
	validate_label(model.get("label"))
	data = model.get("data")
	if not isinstance(data, list):
		raise TypeError("Model has no valid data")
	if len(data) > MAX_ENCODINGS_PER_MODEL:
		raise ValueError("Model has too many encodings")
	for encoding in data:
		if (
			not isinstance(encoding, list)
			or len(encoding) > MAX_ENCODING_VALUES
			or not all(is_number(value) for value in encoding)
		):
			raise ValueError("Model has no valid data")
	return {"time": model["time"], "label": model["label"], "data": data}


def has_id(model, model_id):
	"""Whether this is the model with the id"""
	value = model.get("id") if isinstance(model, dict) else None
	return isinstance(value, int) and not isinstance(value, bool) and value == model_id


def check_model(model, model_id, expected_label, expected_time):
	"""The caller saw the model with this label and time. With others its list is out of date
	and the id means another model by now (the ids move up when a model is removed). The
	label alone is not enough, models may share one."""
	try:
		same_time = int(model.get("time")) == expected_time
	except (TypeError, ValueError):
		same_time = False
	if model.get("label") != expected_label or not same_time:
		raise ValueError(
			f"Model {model_id} has changed since the list was loaded, please reload the list"
		)


def notify_stopping():
	"""sd_notify STOPPING=1, nothing to do without systemd"""
	address = os.environ.get("NOTIFY_SOCKET")
	if not address:
		return
	# An @ at the start means the abstract namespace
	if address.startswith("@"):
		address = "\0" + address[1:]
	try:
		with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
			notify.sendto(b"STOPPING=1", address)
	except OSError as exc:
		syslog.syslog(syslog.LOG_WARNING, f"Failed to notify systemd: {exc}")


def close_descriptors(msg):
	"""The file descriptors that came with a message, nobody else closes them"""
	for fd in msg.unix_fds:
		try:
			os.close(fd)
		except OSError:
			pass


class NotAuthorized(Exception):
	"""The caller may not manage the face models"""


class ManagementInterface:
	def __init__(self, bus):
		self.bus = bus
		self.tasks = set()
		self.user_locks = {}

		self.idle_handle = None
		self.shutdown_event = asyncio.Event()
		self.stopping = False

		self.methods = {
			"Add": ("s", self.add),
			"List": ("", self.list),
			"Remove": ("xsx", self.remove),
			"Rename": ("xsxs", self.rename),
			"Clear": ("", self.clear),
			"Compare": ("sad", self.compare),
			"SetSecret": ("h", self.set_secret),
			"HasSecret": ("", self.has_secret),
			"RemoveSecret": ("", self.remove_secret),
		}

	def cancel_idle_timer(self):
		if self.idle_handle is not None:
			self.idle_handle.cancel()
			self.idle_handle = None

	def reset_idle_timer(self):
		if self.stopping or self.tasks:
			return

		self.cancel_idle_timer()

		loop = asyncio.get_running_loop()
		self.idle_handle = loop.call_later(
			IDLE_TIMEOUT,
			self.on_idle_timeout,
		)

	def on_idle_timeout(self):
		self.idle_handle = None

		if self.tasks:
			return

		self.stopping = True
		self.shutdown_event.set()

	async def drain(self):
		"""Answer what was sent here before the name was given up, until no call is
		left and none came for a moment"""
		while True:
			await asyncio.sleep(DRAIN_TIMEOUT)
			if not self.tasks:
				return
			await asyncio.wait(set(self.tasks))

	def handle_message(self, msg):
		handled = self.dispatch(msg)
		# Descriptors that came with a call nobody takes would stay open
		if not handled:
			close_descriptors(msg)
		return handled

	def dispatch(self, msg):
		if (
			msg.message_type != MessageType.METHOD_CALL
			or msg.path != MANAGEMENT_PATH
			or msg.interface != MANAGEMENT_INTERFACE
		):
			return False

		method = self.methods.get(msg.member)

		if method is None:
			return False

		signature, callback = method

		if msg.signature not in (signature, "s" + signature):
			return False

		self.cancel_idle_timer()

		task = asyncio.create_task(callback(msg))
		self.tasks.add(task)

		def task_finished(task):
			close_descriptors(msg)
			self.tasks.discard(task)

			if not self.tasks:
				self.reset_idle_timer()

		task.add_done_callback(task_finished)

		return True

	async def get_caller(self, msg, min_len):
		try:
			caller_uid = await query_caller_uid(self.bus, msg.sender)
		except MissingSenderError as exc:
			raise NotAuthorized(str(exc)) from exc

		if len(msg.body) > min_len:
			username = msg.body[0]
		else:
			username = pwd.getpwuid(caller_uid).pw_name

		try:
			await check_authorization(
				bus=self.bus,
				bus_name=msg.sender,
				caller_uid=caller_uid,
				target_user=username,
			)
		except PermissionError as exc:
			raise NotAuthorized(str(exc)) from exc
		return username

	def reply_failure(self, msg, exc, error, failure):
		"""Log a failed call and answer it with the error of its method, a refused
		authorization with NotAuthorized"""
		syslog.syslog(syslog.LOG_ERR, failure)
		syslog.syslog(syslog.LOG_ERR, traceback.format_exc())
		if isinstance(exc, NotAuthorized):
			error = NOT_AUTHORIZED_ERROR
		self.bus.send(Message.new_error(msg, error, str(exc)))

	async def add(self, msg):
		try:
			username = await self.get_caller(msg, 1)

			model = validate_new_model(json.loads(msg.body[-1]))

			# Get or create a lock for this user
			lock = self.user_locks.setdefault(username, asyncio.Lock())

			async with lock:
				models_dir = paths_factory.user_models_dir_path()
				os.makedirs(models_dir, mode=0o700, exist_ok=True)
				# Also for a directory of an older version that others could search
				os.chmod(models_dir, 0o700)

				enc_file = paths_factory.user_model_path(username)
				try:
					encodings = json.loads(read_model_file(enc_file, username))
				except FileNotFoundError:
					encodings = []

				# The file is checked before anything is read from it: a broken file must
				# be reported as such and not fail in the arithmetic below
				if not isinstance(encodings, list) or not all(
					isinstance(encoding, dict) for encoding in encodings
				):
					raise ValueError("Existing face model file is invalid")

				if len(encodings) >= MAX_MODELS_PER_USER:
					raise ValueError("Too many face models, please remove one first")

				last_id = encodings[-1].get("id") if encodings else -1
				if not isinstance(last_id, int) or isinstance(last_id, bool):
					raise ValueError("Existing face model file is invalid")

				model["id"] = last_id + 1

				encodings.append(model)

				write_model_file(enc_file, username, json.dumps(encodings))

			self.bus.send(Message.new_method_return(msg, "b", [True]))

		except Exception as exc:
			self.reply_failure(msg, exc, ADD_ERROR, "Failed to add face model")

	async def list(self, msg):
		try:
			username = await self.get_caller(msg, 0)

			enc_file = paths_factory.user_model_path(username)

			try:
				encodings = json.loads(read_model_file(enc_file, username))
				for i in range(len(encodings)):
					encodings[i] = {
						"time": encodings[i]["time"],
						"label": encodings[i]["label"],
						"id": encodings[i]["id"],
					}
			except FileNotFoundError:
				encodings = []

			self.bus.send(Message.new_method_return(msg, "s", [json.dumps(encodings)]))

		except Exception as exc:
			self.reply_failure(msg, exc, LIST_ERROR, "Failed to list face models")

	async def compare(self, msg):
		"""Compare a face with the models of the user, which are not given out.
		Reply: (found, value, label)"""
		try:
			# Compare answers how far a face is from the models of the user, for any face the caller
			# sends. A program that may ask often enough could work out the models from the
			# answers, so only root is let in (howdy test runs with sudo), and root needs no polkit:
			# it can read the models anyway.
			try:
				caller_uid = await query_caller_uid(self.bus, msg.sender)
			except MissingSenderError as exc:
				raise NotAuthorized(str(exc)) from exc
			if not is_privileged(caller_uid):
				raise NotAuthorized(
					"Only root may compare faces, please run howdy test with sudo"
				)

			username = (
				msg.body[0] if len(msg.body) > 2 else pwd.getpwuid(caller_uid).pw_name
			)
			try:
				pwd.getpwnam(username)
			except KeyError:
				raise ValueError(f"Unknown user: {username}") from None
			metric, face = msg.body[-2], msg.body[-1]

			try:
				models = json.loads(
					read_model_file(paths_factory.user_model_path(username), username)
				)
			except FileNotFoundError:
				models = []

			if not isinstance(models, list):
				raise TypeError("Face model file is invalid")

			match = compare_face(models, metric, face)
			body = [False, 0.0, ""] if match is None else [True, match[0], match[1]]
			self.bus.send(Message.new_method_return(msg, "bds", body))

		except Exception as exc:
			self.reply_failure(msg, exc, COMPARE_ERROR, "Failed to compare the face")

	async def remove(self, msg):
		try:
			username = await self.get_caller(msg, 3)
			model_id = msg.body[-3]
			expected_label = msg.body[-2]
			expected_time = msg.body[-1]

			lock = self.user_locks.setdefault(username, asyncio.Lock())

			async with lock:
				enc_file = paths_factory.user_model_path(username)

				try:
					encodings = json.loads(read_model_file(enc_file, username))
				except FileNotFoundError:
					raise FileNotFoundError(f"No face model known for user {username}")

				if not isinstance(encodings, list):
					raise ValueError("Face model file is invalid")

				remaining = []
				for enc in encodings:
					if not has_id(enc, model_id):
						remaining.append(enc)
					else:
						check_model(enc, model_id, expected_label, expected_time)

				if len(remaining) == len(encodings):
					raise ValueError(
						f"No model with ID {model_id} exists for {username}"
					)

				if len(remaining) == 0:
					os.remove(enc_file)
				else:
					# The models behind the removed one move up, so the ids stay without gaps
					for enc in remaining:
						if isinstance(enc.get("id"), int) and enc["id"] > model_id:
							enc["id"] -= 1
					write_model_file(enc_file, username, json.dumps(remaining))

				self.bus.send(Message.new_method_return(msg, "b", [True]))

		except Exception as exc:
			self.reply_failure(msg, exc, REMOVE_ERROR, "Failed to remove face model")

	async def rename(self, msg):
		try:
			username = await self.get_caller(msg, 4)
			model_id = msg.body[-4]
			expected_label = msg.body[-3]
			expected_time = msg.body[-2]
			new_label = msg.body[-1]

			validate_label(new_label)

			lock = self.user_locks.setdefault(username, asyncio.Lock())

			async with lock:
				enc_file = paths_factory.user_model_path(username)

				try:
					encodings = json.loads(read_model_file(enc_file, username))
				except FileNotFoundError:
					raise FileNotFoundError(f"No face model known for user {username}")

				if not isinstance(encodings, list):
					raise ValueError("Face model file is invalid")

				for enc in encodings:
					if has_id(enc, model_id):
						check_model(enc, model_id, expected_label, expected_time)
						enc["label"] = new_label
						break
				else:
					raise ValueError(
						f"No model with ID {model_id} exists for {username}"
					)

				write_model_file(enc_file, username, json.dumps(encodings))

			self.bus.send(Message.new_method_return(msg, "b", [True]))

		except Exception as exc:
			self.reply_failure(msg, exc, RENAME_ERROR, "Failed to rename face model")

	async def clear(self, msg):
		try:
			username = await self.get_caller(msg, 0)

			lock = self.user_locks.setdefault(username, asyncio.Lock())

			async with lock:
				enc_file = paths_factory.user_model_path(username)

				if not os.path.isfile(enc_file):
					raise FileNotFoundError(
						f"{username} has no models or they have already been cleared"
					)

				os.remove(enc_file)

			self.bus.send(Message.new_method_return(msg, "b", [True]))

		except Exception as exc:
			self.reply_failure(msg, exc, CLEAR_ERROR, "Failed to clear face models")


	async def set_secret(self, msg):
		"""Store the password of the wallet or keyring, sealed to the TPM. It only goes in:
		no method gives it back, the PAM module unseals it itself."""
		try:
			username = await self.get_caller(msg, 1)
			index = msg.body[-1]
			if not 0 <= index < len(msg.unix_fds):
				raise ValueError("The pipe of the password is missing")
			secret = read_secret(msg.unix_fds[index])

			lock = self.user_locks.setdefault(username, asyncio.Lock())

			async with lock:
				await store_keyring_secret(username, secret)

			self.bus.send(Message.new_method_return(msg, "b", [True]))

		except Exception as exc:
			# The log must not get the password: the traceback of a failure holds no argument values
			self.reply_failure(
				msg, exc, ADD_ERROR, "Failed to store the keyring password"
			)

	async def has_secret(self, msg):
		try:
			username = await self.get_caller(msg, 0)

			self.bus.send(
				Message.new_method_return(msg, "b", [has_keyring_secret(username)])
			)

		except Exception as exc:
			self.reply_failure(
				msg, exc, LIST_ERROR, "Failed to look for the keyring password"
			)

	async def remove_secret(self, msg):
		try:
			username = await self.get_caller(msg, 0)

			lock = self.user_locks.setdefault(username, asyncio.Lock())

			async with lock:
				remove_keyring_secret(username)

			self.bus.send(Message.new_method_return(msg, "b", [True]))

		except Exception as exc:
			self.reply_failure(
				msg, exc, REMOVE_ERROR, "Failed to remove the keyring password"
			)


async def main():
	bus = await MessageBus(bus_type=BusType.SYSTEM, negotiate_unix_fd=True).connect()

	management_service = ManagementInterface(bus)

	bus.add_message_handler(management_service.handle_message)
	await bus.request_name(MANAGEMENT_BUS)

	syslog.syslog(
		syslog.LOG_INFO,
		"Howdy Management D-Bus service started",
	)

	# Start the idle timer
	management_service.reset_idle_timer()

	# Wait until the service becomes idle
	await management_service.shutdown_event.wait()

	# Give up the name before the end: a call that comes now starts a new service, the
	# ones that were sent here already are still answered. systemd is told first, else
	# it takes the lost name for a failure and kills the process.
	notify_stopping()
	await bus.release_name(MANAGEMENT_BUS)
	await management_service.drain()

	syslog.syslog(
		syslog.LOG_INFO,
		"Howdy Management D-Bus service stopped after inactivity",
	)

	bus.disconnect()


def encrypt_models():
	"""--encrypt-models: encrypt the models that are still plain JSON, without the bus"""
	try:
		encrypted, already, failures = encrypt_all_models(
			str(paths_factory.user_models_dir_path())
		)
	except (OSError, ValueError, TypeError, RuntimeError) as exc:
		print(f"Failed to encrypt the models: {exc}", file=sys.stderr)
		return 1
	print(f"{encrypted} model file(s) encrypted, {already} already encrypted")
	for failure in failures:
		print(f"Not encrypted: {failure}", file=sys.stderr)
	return 1 if failures else 0


def verify_key():
	"""--verify-key: does the key on stdin (64 hex digits) decrypt the models?
	0 yes, 1 no, 3 nothing to check it against"""
	try:
		text = sys.stdin.readline().strip()
		if len(text) != 64:
			raise ValueError("the key must be 64 hex digits")
		matching, failures = verify_models_key(
			str(paths_factory.user_models_dir_path()), bytes.fromhex(text)
		)
	except (OSError, ValueError, RuntimeError) as exc:
		print(f"Failed to check the key: {exc}", file=sys.stderr)
		return 1
	for failure in failures:
		print(f"Does not decrypt: {failure}", file=sys.stderr)
	if failures:
		return 1
	if matching == 0:
		print("There is no encrypted model file to check the key against")
		return 3
	print(f"The key decrypts {matching} model file(s)")
	return 0


if __name__ == "__main__":
	if sys.argv[1:] == ["--verify-key"]:
		sys.exit(verify_key())
	if sys.argv[1:] == ["--encrypt-models"]:
		sys.exit(encrypt_models())
	if len(sys.argv) != 1:
		print(
			f"Usage: {sys.argv[0]} [--encrypt-models | --verify-key]", file=sys.stderr
		)
		sys.exit(2)
	asyncio.run(main())
