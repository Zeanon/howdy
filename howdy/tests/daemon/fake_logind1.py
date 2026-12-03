"""A stand-in for logind on the private bus: it hands out delay locks for the sleep and says when the
computer goes to sleep. Over org.howdy.Test the test asks for PrepareForSleep (Sleep) and whether a lock
is held (Held)."""

import asyncio
import os
import select

from dbus_next import BusType
from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, method, signal


class Manager(ServiceInterface):
	def __init__(self):
		super().__init__("org.freedesktop.login1.Manager")
		# The read ends of the locks: at its end once nobody holds the other one
		self.locks = []

	@method()
	def Inhibit(self, what: "s", who: "s", why: "s", mode: "s") -> "h":  # noqa: F821
		read_end, write_end = os.pipe()
		self.locks.append(read_end)
		# After the reply with it has gone out
		asyncio.get_running_loop().call_later(0.2, os.close, write_end)
		return write_end

	def held(self):
		poller = select.poll()
		count = 0
		for lock in self.locks:
			poller.register(lock, select.POLLIN)
			if not poller.poll(0):
				count += 1
			poller.unregister(lock)
		return count

	@signal()
	def PrepareForSleep(self, sleeping) -> "b":  # noqa: F821
		return sleeping


class Test(ServiceInterface):
	def __init__(self, manager):
		super().__init__("org.howdy.Test")
		self.manager = manager

	@method()
	def Sleep(self, sleeping: "b"):  # noqa: F821
		self.manager.PrepareForSleep(sleeping)

	@method()
	def Held(self) -> "u":  # noqa: F821
		return self.manager.held()


async def main():
	bus = await MessageBus(bus_type=BusType.SYSTEM, negotiate_unix_fd=True).connect()
	manager = Manager()
	bus.export("/org/freedesktop/login1", manager)
	bus.export("/org/freedesktop/login1", Test(manager))
	await bus.request_name("org.freedesktop.login1")
	await asyncio.get_running_loop().create_future()


asyncio.run(main())
