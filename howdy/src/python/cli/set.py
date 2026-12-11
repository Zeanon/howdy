# Set a config value

# Import required modules
import os
import re
import sys
import builtins
import fileinput

from ..i18n import S  # type: ignore
from .. import paths_factory  # type: ignore
from ..config_file import LISTS, option_lines  # type: ignore

# Check if we have rootish rights
# This is this far down the file so running the command for help is always possible
if os.geteuid() != 0:
	print(S("Please run this command as root:\n"))
	print("\tsudo howdy " + " ".join(sys.argv[1:]))
	sys.exit(1)

# Get the absolute filepath
config_path = paths_factory.config_file_path()

# Check if enough arguments have been passed
if len(builtins.howdy_args.arguments) < 2:
	print(S("Please add a setting you would like to change and the value to set it to"))
	print(S("For example:"))
	print("\n\thowdy set certainty 3\n")
	sys.exit(1)

# The rest of a value that is not in quotes would be lost, names of a blacklist for
# example
if len(builtins.howdy_args.arguments) > 2:
	name, *values = builtins.howdy_args.arguments
	print(S("Too many arguments, a value with spaces has to be in quotes:"))
	print(f'\n\thowdy set {name} "{" ".join(values)}"\n')
	sys.exit(1)

# Get the name and value from the cli
set_name = builtins.howdy_args.arguments[0]
set_value = builtins.howdy_args.arguments[1]

# "section.name" says which one is meant, several sections have an option of the same name
section, _, option = set_name.rpartition(".")


with open(config_path) as config_file:
	found = list(option_lines(config_file, section, option))

# If we don't have the line it is not in the config file
if not found:
	print(S('Could not find a "{}" config option to set').format(set_name))
	sys.exit(1)

sections = list(dict.fromkeys(name for _, name in found))
if len(sections) > 1:
	print(f'"{option}" is in several sections, say which one:')
	for name in sections:
		print(f"\thowdy set {name}.{option} {set_value}")
	sys.exit(1)


# The value is written as it is: a line of it that is not indented would be an option or
# a section of its own. Only the lists go over several lines, with the further ones
# indented. "\r" ends a line too when the file is read
is_list = (sections[0], option.lower()) in LISTS
further_lines = re.split(r"[\r\n]", set_value)[1:]
if further_lines and not is_list:
	print(
		f'"{option}" takes one line, only the lists (whitelist, blacklist, stamp_rules) go over several'
	)
	sys.exit(1)
if any(line and line[0] not in " \t" for line in further_lines):
	print(f'Every further line of "{option}" has to be indented')
	sys.exit(1)


def continuation_lines(numbers):
	"""The indented lines behind an option belong to its value (stamp_rules has one
	rule on each), they go with the old value. Empty lines and comments between them
	stay."""
	inside = False
	with open(config_path) as config_file:
		for number, line in enumerate(config_file):
			text = line.strip()
			if number in numbers:
				inside = True
			elif not inside or not text or text.startswith(("#", ";")):
				continue
			elif line[0].isspace():
				yield number
			else:
				inside = False


# Go through the file again and update the lines
numbers = {number for number, _ in found}
removed = set(continuation_lines(numbers))
# A list takes all of its lines, the new value is only to be there once
if is_list:
	removed |= numbers - {min(numbers)}
for number, line in enumerate(fileinput.input([config_path], inplace=1)):
	if number in removed:
		continue
	if number in numbers:
		line = option.lower() + " = " + set_value + "\n"
	print(line, end="")

print(S("Config option updated"))
