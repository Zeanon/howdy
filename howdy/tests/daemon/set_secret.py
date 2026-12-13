# SetSecret of the management daemon with stdin as the pipe of the password, which busctl can not
# pass on. Usage: set_secret.py <bus address> <user>. Prints the answer like busctl does.
import sys
import asyncio

from dbus_next import Message, MessageType
from dbus_next.aio import MessageBus


async def main():
	address, user = sys.argv[1:3]
	bus = await MessageBus(bus_address=address, negotiate_unix_fd=True).connect()
	reply = await bus.call(
		Message(
			destination="org.boltgolt.howdy.management",
			path="/org/boltgolt/howdy/Management",
			interface="org.boltgolt.howdy.Management",
			member="SetSecret",
			signature="sh",
			body=[user, 0],
			unix_fds=[0],
		)
	)
	if reply.message_type == MessageType.ERROR:
		print(f"Call failed: {reply.body[0]}")
	else:
		print("b true" if reply.body[0] else "b false")
	bus.disconnect()


asyncio.run(main())
