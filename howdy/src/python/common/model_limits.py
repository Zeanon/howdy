# From this many models on, adding another one gets a warning: `howdy add` and the windows give
# it. The C++ version of this is src/cpp/common/model_limits.hh

import unicodedata

from .i18n import S

MANY_MODELS = 3

# The longest name that `howdy add` and `howdy rename` accept, in characters
MAX_LABEL_CHARACTERS = 24

# The longest name of a model that is stored, as the management daemon has it
MAX_LABEL_BYTES = 256


def label_refusal(label):
	"""Why `howdy add` and `howdy rename` do not take the name of a model, None if
	they do: it has, without the commas that are removed from it, too many
	characters, or ones that a name can not have, like the ones an arrow key leaves"""
	if len(label.replace(",", "")) > MAX_LABEL_CHARACTERS:
		return S("The name is longer than 24 characters, please choose a shorter one")
	if any(unicodedata.category(char) == "Cc" for char in label):
		return S(
			"The name has characters that can not be used, please choose another one"
		)
	return None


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


def root_refusal():
	"""Why the windows add no model for root"""
	return S(
		"Howdy adds no face model for root. Log in as your own user and open the window there"
	)


def many_models_warning():
	"""What the warning says"""
	return S("Each additional model slows down the face recognition engine slightly")
