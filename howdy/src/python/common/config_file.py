# The config file over the default one, assets/config/config.ini, which is built in

import re
import syslog
import configparser

from . import paths_factory
from .default_config import DEFAULT_CONFIG

# The numbers as the C programs read them (strtol and strtod): decimal, hex with 0x,
# and for whole numbers octal with a leading 0
WHOLE_NUMBER = re.compile(
	r"([+-]?)(?:0x([0-9a-f]+)|(0[0-7]*)|([1-9][0-9]*))", re.IGNORECASE
)
REAL_NUMBER = re.compile(
	r"[+-]?(?:(?P<hex>0x(?:[0-9a-f]+(?:\.[0-9a-f]*)?|\.[0-9a-f]+)(?:p[+-]?[0-9]+)?)"
	r"|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?|inf(?:inity)?|nan)",
	re.IGNORECASE,
)
# The range of a long
LOWEST, HIGHEST = -(2**63), 2**63 - 1

_NO_FALLBACK = object()

# The lists, whose value can go on over several lines
LISTS = {
	("core", "whitelist"),
	("core", "blacklist"),
	("rubberstamps", "stamp_rules"),
}
# The names of the sections are read without regard to capitals, as INIReader does
SECTION_LINE = re.compile(r"^\[[^\]\n]*\]", re.MULTILINE)


class _Appending(dict):
	"""A list that the file has twice keeps both values, as lines of one, as INIReader
	does. Of every other option the last one stays, also if it is empty"""

	def __setitem__(self, key, value):
		list_option = any(key == option for _, option in LISTS)
		if list_option and isinstance(value, list) and isinstance(self.get(key), list):
			value = self[key] + value
		super().__setitem__(key, value)


def _whole_number(match):
	sign, hexadecimal, octal, decimal = match.groups()
	if hexadecimal:
		number = int(hexadecimal, 16)
	else:
		number = int(octal, 8) if octal else int(decimal)
	return -number if sign == "-" else number


def _parse_int(value):
	"""The number the value starts with, None if it starts with none"""
	match = WHOLE_NUMBER.match(value)
	return min(max(_whole_number(match), LOWEST), HIGHEST) if match else None


def _parse_float(value):
	"""The number the value starts with, None if it starts with none"""
	match = REAL_NUMBER.match(value)
	if not match:
		return None
	return float.fromhex(match[0]) if match["hex"] else float(match[0])


def _parse_boolean(value):
	"""None for anything that is neither on nor off"""
	return configparser.ConfigParser.BOOLEAN_STATES.get(value.lower())


def _new_parser():
	# As INIReader reads it for the C++ programs: "%" is a character like any other, a
	# ";" behind a space starts a comment, and an option may be there twice
	return Config(
		interpolation=None,
		inline_comment_prefixes=(";",),
		strict=False,
		dict_type=_Appending,
	)


def _read(config, text):
	config.read_string(SECTION_LINE.sub(lambda line: line[0].lower(), text))


def _file_text(path):
	"""Empty if the file can not be read"""
	try:
		with open(path) as file:
			return file.read()
	except OSError:
		return ""


def _default(section, option):
	defaults = _new_parser()
	defaults.read_string(DEFAULT_CONFIG)
	return defaults.get(section, option, fallback="")


class Config(configparser.ConfigParser):
	"""The values are read like the C++ programs and the PAM module read them (see
	layered_ini.hh): of an option that is there twice the last line counts, except for
	the lists, and a number or a switch that can not be read is the one of the default
	config"""

	def get(self, section, option, **kwargs):
		value = super().get(section, option, **kwargs)
		if isinstance(value, str) and (section, option.lower()) not in LISTS:
			return value.rsplit("\n", 1)[-1]
		return value

	def _read_as(self, section, option, parse, otherwise, fallback):
		if fallback is not _NO_FALLBACK and not self.has_option(section, option):
			return fallback
		value = parse(self.get(section, option))
		if value is None:
			value = parse(_default(section, option))
		return otherwise if value is None else value

	def getint(self, section, option, fallback=_NO_FALLBACK):
		return self._read_as(section, option, _parse_int, 0, fallback)

	def getfloat(self, section, option, fallback=_NO_FALLBACK):
		return self._read_as(section, option, _parse_float, 0.0, fallback)

	def getboolean(self, section, option, fallback=_NO_FALLBACK):
		return self._read_as(section, option, _parse_boolean, False, fallback)


def read_config(path=None, text=None):
	"""A Config with the options of the config file (of text, if it is given). What
	the file does not have, and all of it if it can not be read, is taken from the
	default config."""
	config = _new_parser()
	config.read_string(DEFAULT_CONFIG)
	# Without it the frame rate of the camera is left alone, so that the setups of
	# before the option do not change. New configs have it
	config.remove_option("video", "device_fps")
	if text is None:
		text = _file_text(paths_factory.config_file_path() if path is None else path)
	_read(config, text)
	return config


def read_own_config(path):
	"""A Config with only what the file says, empty if it can not be read"""
	config = _new_parser()
	_read(config, _file_text(path))
	return config


def get_non_empty(config, section, key):
	"""Like config.get(), for the options where an empty value is none: it is the one
	of the default config then"""
	return config.get(section, key) or _default(section, key)


def get_optional_int(config, section, key):
	"""None if the option is not set or empty, and if it is no number: all of the
	value has to be one, a guess would change the camera"""
	value = config.get(section, key, fallback="").strip()
	if not value:
		return None
	match = WHOLE_NUMBER.fullmatch(value)
	if match and LOWEST <= (number := _whole_number(match)) <= HIGHEST:
		return number
	syslog.syslog(
		syslog.LOG_WARNING,
		f"[{section}] {key} is not set, it is no number: {value}",
	)
	return None


def option_lines(lines, section, option):
	"""(index, section) of every line that the readers take for the option, in the
	section (in every one if it is ""): names count without regard to capitals, with
	"=" or ":" behind them. An indented line behind an option belongs to its value."""
	wanted = section.lower()
	current, behind_option = "", False
	for index, line in enumerate(lines):
		if line.startswith("["):
			current, behind_option = line[1:].split("]")[0].lower(), False
			continue
		text = line.strip()
		if not text or text.startswith(("#", ";")):
			continue
		if line[0].isspace() and behind_option:
			continue
		name = re.match(r"([^=:]*)[=:]", text)
		if name:
			behind_option = True
			if name[1].strip().lower() == option.lower() and wanted in ("", current):
				yield index, current
