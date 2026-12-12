"""systemd seals and unseals credentials for root over Varlink (systemd-creds.socket). The
management daemon seals the password of the wallet or keyring to the TPM with it, the PAM
module unseals it after a login. Neither of them needs access to the TPM."""

import asyncio
import json

from . import paths_factory

# The longest password that is taken
MAX_KEYRING_SECRET = 512
# A TPM can take a moment
TIMEOUT_SECONDS = 10
# Far more than a sealed password is
MAX_REPLY = 64 * 1024


def keyring_file_name(username):
	"""The file of a user in the directory of the face models"""
	return f"{username}.keyring"


def keyring_credential_name(username):
	"""Authenticated by the credential: a file of one user is not taken for another"""
	return f"howdy-keyring-{username}"


async def call(method, parameters):
	"""One method call: the request and the reply are JSON, each ended by a null byte"""
	try:
		reader, writer = await asyncio.wait_for(
			asyncio.open_unix_connection(paths_factory.credentials_socket_path()),
			TIMEOUT_SECONDS,
		)
	except (OSError, asyncio.TimeoutError) as exc:
		raise RuntimeError(
			f"The credential service of systemd can not be reached: {exc}"
		) from exc

	try:
		# Bytes that are zeroed after they were sent. The password as a str can not be wiped, which is
		# a limit of Python: only this copy is.
		request = bytearray(
			json.dumps({"method": method, "parameters": parameters}).encode()
		)
		request.append(0)
		try:
			writer.write(bytes(request))
			await asyncio.wait_for(writer.drain(), TIMEOUT_SECONDS)
		finally:
			request[:] = bytes(len(request))
		try:
			reply = await asyncio.wait_for(reader.readuntil(b"\0"), TIMEOUT_SECONDS)
		except (
			asyncio.IncompleteReadError,
			asyncio.LimitOverrunError,
			asyncio.TimeoutError,
			OSError,
		) as exc:
			raise RuntimeError(
				"The credential service of systemd did not answer"
			) from exc
	finally:
		writer.close()

	if len(reply) > MAX_REPLY:
		raise RuntimeError("Invalid answer of the credential service of systemd")
	try:
		answer = json.loads(reply[:-1])
	except ValueError as exc:
		raise RuntimeError(
			"Invalid answer of the credential service of systemd"
		) from exc
	if not isinstance(answer, dict):
		raise RuntimeError("Invalid answer of the credential service of systemd")
	if isinstance(answer.get("error"), str):
		raise RuntimeError(
			f"The credential service of systemd refused: {answer['error']}"
		)
	return answer


async def seal_secret(name, secret):
	"""The credential (as text) that holds the secret, sealed to the TPM"""
	# A null byte would cut the password off on its way to PAM
	if not secret or len(secret.encode()) > MAX_KEYRING_SECRET or "\0" in secret:
		raise ValueError(
			f"The password must not be empty or longer than {MAX_KEYRING_SECRET} bytes"
		)
	# Only the TPM: without one nothing is stored
	answer = await call(
		"io.systemd.Credentials.Encrypt",
		{"name": name, "text": secret, "withKey": "tpm2"},
	)
	parameters = answer.get("parameters")
	blob = parameters.get("blob") if isinstance(parameters, dict) else None
	if not isinstance(blob, str):
		raise RuntimeError("Invalid answer of the credential service of systemd")
	return blob
