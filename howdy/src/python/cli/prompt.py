# Questions of the command line, asked while an event loop runs

import signal
import sys


def ask(read, prompt):
	"""The answer of read(prompt), Ctrl+C ends the program. asyncio turns the first one
	into a cancel of its task, which a read that blocks does not notice."""
	previous = signal.signal(signal.SIGINT, signal.default_int_handler)
	try:
		return read(prompt)
	except KeyboardInterrupt:
		print()
		sys.exit(130)
	finally:
		signal.signal(signal.SIGINT, previous)
