#pragma once

#include <cstddef>
#include <string>

#include "util.hh"

namespace howdy {

// The longest name of a model that is stored, `howdy add` and `howdy rename` ask for shorter ones
inline constexpr std::size_t MAX_LABEL_BYTES = 256;

// The text goes to terminals and dialogs: no control characters, which includes the C1 ones that some
// terminals take for escape sequences (U+0080 to U+009F, in UTF-8 0xC2 0x80 to 0xC2 0x9F)
inline bool has_control_characters(const std::string& text) {
	for (std::size_t i = 0; i < text.size(); ++i) {
		const auto byte = static_cast<unsigned char>(text[i]);
		if (byte < 0x20 || byte == 0x7F) {
			return true;
		}
		if (byte == 0xC2 && i + 1 < text.size() && static_cast<unsigned char>(text[i + 1]) >= 0x80 && static_cast<unsigned char>(text[i + 1]) <= 0x9F) {
			return true;
		}
	}
	return false;
}

// What a label has to be: not empty (a model without a name can not be told from the others), not too
// long, and without control characters. Why it can not be stored, nullptr if it can.
inline const char* label_problem(const std::string& label) {
	if (label.empty()) {
		return "Model label is empty";
	}
	if (label.size() > MAX_LABEL_BYTES) {
		return "Model label is too long";
	}
	if (has_control_characters(label)) {
		return "Model label has invalid characters";
	}
	return nullptr;
}

// From this many models on, adding another one gets a warning: `howdy add` and the windows give
// it, and the Python version of this is src/python/common/model_limits.py
inline constexpr std::size_t MANY_MODELS = 3;

// Whether a user with this many models gets the warning when adding another one
inline bool many_models(std::size_t count) {
	return count > MANY_MODELS;
}

// Why the windows add no model for root, as the command line refuses it
inline const char* root_refusal() {
	return S("Howdy adds no face model for root. Log in as your own user and open the window there");
}

// What the warning says
inline const char* many_models_warning() {
	return S("Each additional model slows down the face recognition engine slightly");
}

} // namespace howdy
