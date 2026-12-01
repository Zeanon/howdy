# The config file over the default one, assets/config/config.ini, which is built in

import configparser

from . import paths_factory
from .default_config import DEFAULT_CONFIG


def read_config(path=None, text=None):
	"""A ConfigParser with the options of the config file (of text, if it is given).
	What the file does not have, and all of it if it can not be read, is taken from the
	default config."""
	config = configparser.ConfigParser()
	config.read_string(DEFAULT_CONFIG)
	# Without it the frame rate of the camera is left alone, so that the setups of
	# before the option do not change. New configs have it
	config.remove_option("video", "device_fps")
	if text is None:
		config.read(paths_factory.config_file_path() if path is None else path)
	else:
		config.read_string(text)
	return config


def get_non_empty(config, section, key):
	"""Like config.get(), for the options where an empty value is none: it is the one
	of the default config then"""
	value = config.get(section, key)
	if value:
		return value
	defaults = configparser.ConfigParser()
	defaults.read_string(DEFAULT_CONFIG)
	return defaults.get(section, key)
