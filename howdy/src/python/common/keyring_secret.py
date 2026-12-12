"""The password of the wallet or keyring of a user, sealed to the TPM next to the face models"""

import os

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
