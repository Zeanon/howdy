# A stand-in for the credential service of systemd (io.systemd.Credentials over Varlink).
# Usage: fake_credentials.py <socket path> <log file>
#
# The "sealed" credential is the name and the text in base64, unsealing it checks the name as systemd does.
# Every call is logged as "<method> <name> <withKey>".
import base64
import json
import os
import socket
import sys

path, log_file = sys.argv[1], sys.argv[2]
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
if os.path.exists(path):
	os.unlink(path)
server.bind(path)
server.listen()


def answer(method, parameters):
	with open(log_file, "a") as log:
		log.write(f"{method} {parameters.get('name')} {parameters.get('withKey', '-')}\n")
	if method == "io.systemd.Credentials.Encrypt":
		blob = json.dumps([parameters["name"], parameters["text"]]).encode()
		return {"parameters": {"blob": base64.b64encode(blob).decode()}}
	name, text = json.loads(base64.b64decode(parameters["blob"]))
	if name != parameters["name"]:
		return {"error": "io.systemd.Credentials.NameMismatch"}
	return {"parameters": {"data": base64.b64encode(text.encode()).decode()}}


while True:
	connection, _ = server.accept()
	with connection:
		data = b""
		while not data.endswith(b"\0"):
			chunk = connection.recv(4096)
			if not chunk:
				break
			data += chunk
		if data:
			request = json.loads(data[:-1])
			reply = answer(request["method"], request["parameters"])
			connection.sendall(json.dumps(reply).encode() + b"\0")
