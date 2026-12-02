"""A client that starts an authentication on one connection and keeps the connection for a while, as the PAM
module does. Prints the request ID, then ends after the given time, the connection goes with it.
Usage: track_client.py <user> <seconds to keep the connection> [argument ...]
With LEAVE_CHILD=1 the program ends at once and leaves a child that holds the connection for that time,
as a program does that has forked: only the process tells that nobody waits any more.
"""

import asyncio
import os
import sys
import time

from dbus_next import BusType, Message
from dbus_next.aio import MessageBus


async def main(user, seconds, arguments):
	bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
	reply = await bus.call(
		Message(
			destination="org.boltgolt.howdy.authentication",
			path="/org/boltgolt/howdy/Authentication",
			interface="org.boltgolt.howdy.Authentication",
			member="StartAuthentication",
			signature="sas",
			body=[user, arguments],
		)
	)
	print(reply.body[0], flush=True)
	if os.environ.get("LEAVE_CHILD"):
		if os.fork() == 0:
			# Nothing of the child may talk to the bus, it only keeps the socket open. Without
			# the output, so that who reads it does not wait for the child
			os.close(1)
			time.sleep(seconds)
		os._exit(0)
	await asyncio.sleep(seconds)
	bus.disconnect()


asyncio.run(main(sys.argv[1], float(sys.argv[2]), sys.argv[3:]))
