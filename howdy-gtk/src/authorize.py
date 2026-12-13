# The protection of the window and the permission to open it

import ctypes

from howdy.cli.auth import check_authorization  # type: ignore
from dbus_next import BusType, Message, MessageFlag  # type: ignore
from dbus_next.aio import MessageBus  # type: ignore


_PR_SET_DUMPABLE = 4


def protect_memory():
	"""The password of the wallet passes through the windows: no core dump holds it, and no
	other program of the user can read the memory"""
	ctypes.CDLL(None).prctl(_PR_SET_DUMPABLE, 0)


async def authorize():
	"""Ask polkit and start the management daemon meanwhile, its start takes a while (the key
	of the models is unsealed by the TPM). The password prompt does not wait for it."""
	bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
	try:
		await bus.send(
			Message(
				destination="org.freedesktop.DBus",
				path="/org/freedesktop/DBus",
				interface="org.freedesktop.DBus",
				member="StartServiceByName",
				signature="su",
				body=["org.boltgolt.howdy.management", 0],
				flags=MessageFlag.NO_REPLY_EXPECTED,
			)
		)
		await check_authorization(bus=bus)
	finally:
		bus.disconnect()
