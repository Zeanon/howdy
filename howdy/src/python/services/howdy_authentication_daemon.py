import syslog
import asyncio

from dbus_next.aio import MessageBus
from dbus_next import BusType

from .howdy_popup_interface import ThreadsafeUI, UIInterface
from .howdy_authentication_interface import (
	AuthenticationInterface,
	remember_sender,
)


BUS_NAME = "@authentication_bus@"
POPUP_PATH = "@popup_path@"
AUTHENTICATION_PATH = "@authentication_path@"


async def main():
	# With file descriptors: the delay lock of logind is one
	bus = await MessageBus(bus_type=BusType.SYSTEM, negotiate_unix_fd=True).connect()

	# Init the services once.
	ui_service = UIInterface()
	# It is used from the thread of the authentication
	auth_service = AuthenticationInterface(
		ThreadsafeUI(ui_service, asyncio.get_running_loop()), bus
	)

	# The authentication methods need to know who calls
	bus.add_message_handler(remember_sender)
	# And when a caller goes away
	bus.add_message_handler(auth_service.on_message)
	await auth_service.watch_disconnects()
	await auth_service.watch_sleep()

	bus.export(POPUP_PATH, ui_service)
	bus.export(AUTHENTICATION_PATH, auth_service)
	await bus.request_name(BUS_NAME)

	syslog.syslog(syslog.LOG_INFO, "Howdy Authentication D-Bus service is ready")

	# Keep the process and dbus-eventloop alive
	await asyncio.get_running_loop().create_future()


if __name__ == "__main__":
	asyncio.run(main())
