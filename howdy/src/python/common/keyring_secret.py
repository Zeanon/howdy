"""The password of the wallet or keyring of a user, sealed to the TPM next to the face models"""

import os
import stat

from . import credentials, paths_factory
from .file_util import write_file_atomic


def secret_path(username):
	# The name is only used after it was looked up in the user database, but never trust that with a path
	if not username or username in (".", "..") or "/" in username or "\0" in username:
		raise ValueError("Invalid user name")
	return os.path.join(
		str(paths_factory.user_models_dir_path()),
		credentials.keyring_file_name(username),
	)


def read_secret(fd):
	"""What the caller has put into its pipe. The daemon must not wait for a caller, so only what
	is there is taken: splice does not wait with this flag, whatever the caller does with its end"""
	if not stat.S_ISFIFO(os.fstat(fd).st_mode):
		raise ValueError("The password has to come through a pipe")
	read_end, write_end = os.pipe()
	try:
		try:
			# One byte more than the longest password, so that a longer one is refused and not cut off
			os.splice(
				fd,
				write_end,
				credentials.MAX_KEYRING_SECRET + 1,
				flags=os.SPLICE_F_NONBLOCK,
			)
		except OSError as exc:
			raise ValueError("Failed to read the password") from exc
		finally:
			os.close(write_end)
		data = os.read(read_end, credentials.MAX_KEYRING_SECRET + 1)
	finally:
		os.close(read_end)
	try:
		return data.decode()
	except UnicodeDecodeError:
		# Its text would hold a byte of the password
		raise ValueError("The password is not valid UTF-8") from None


async def store_keyring_secret(username, secret):
	path = secret_path(username)
	credential = await credentials.seal_secret(
		credentials.keyring_credential_name(username), secret
	)
	models_dir = str(paths_factory.user_models_dir_path())
	os.makedirs(models_dir, mode=0o700, exist_ok=True)
	write_file_atomic(path, credential, 0o600)


def has_keyring_secret(username):
	return os.path.exists(secret_path(username))


def remove_keyring_secret(username):
	try:
		os.remove(secret_path(username))
	except FileNotFoundError:
		pass
	except OSError as exc:
		raise RuntimeError(f"Could not delete the stored password: {exc}") from exc
