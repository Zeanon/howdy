# From this many models on, adding another one gets a warning: `howdy add` and the windows give
# it. The C++ version of this is src/cpp/common/model_limits.hh

import unicodedata

from .i18n import S

MANY_MODELS = 3

# The longest name that `howdy add` and `howdy rename` accept, in characters
MAX_LABEL_CHARACTERS = 24

# The longest name of a model that is stored, as the management daemon has it
MAX_LABEL_BYTES = 256


def label_too_long(label):
	"""Whether the name, without the commas that are removed from it, is too long"""
	return len(label.replace(",", "")) > MAX_LABEL_CHARACTERS


def label_too_long_message():
	"""What `howdy add` and `howdy rename` say to such a name"""
	return S("The name is longer than 24 characters, please choose a shorter one")


def label_problem(label):
	"""Why the management daemon would not store the label, None if it would"""
	if label == "":
		return "Model label is empty"
	if len(label.encode(errors="replace")) > MAX_LABEL_BYTES:
		return "Model label is too long"
	if any(unicodedata.category(char) == "Cc" for char in label):
		return "Model label has invalid characters"
	return None


def many_models(count):
	"""Whether a user with this many models gets the warning when adding another one"""
	return count > MANY_MODELS


def many_models_warning():
	"""What the warning says"""
	return S("Each additional model slows down the face recognition engine slightly")
