#pragma once

#include <cstddef>
#include <string>

#include <INIReader.h>

#include "default_config.hh"

namespace howdy {

// A config file over the default one, assets/config/config.ini, which is built in: what the file does
// not say is taken from there, and so is a number or a switch that can not be read. Used by the
// programs and by the PAM module.
class LayeredIni {
  public:
	explicit LayeredIni(const std::string& path) : own_(path) {
	}
	LayeredIni(const char* data, std::size_t size) : own_(data, size) {
	}

	[[nodiscard]] int parse_error() const {
		return own_.ParseError();
	}

	// Whether the file itself has the option
	[[nodiscard]] bool has_own(const std::string& section, const std::string& key) const {
		return own_.HasValue(section, key);
	}

	// An option without a value in the default config is empty if the file does not have it
	[[nodiscard]] std::string get(const std::string& section, const std::string& key) const {
		return own_.Get(section, key, defaults().Get(section, key, ""));
	}

	// Like get(), for the options where an empty value is none
	[[nodiscard]] std::string get_non_empty(const std::string& section, const std::string& key) const {
		const std::string value = own_.Get(section, key, "");
		return value.empty() ? defaults().Get(section, key, "") : value;
	}

	[[nodiscard]] bool get_bool(const std::string& section, const std::string& key) const {
		return own_.GetBoolean(section, key, defaults().GetBoolean(section, key, false));
	}

	[[nodiscard]] long get_int(const std::string& section, const std::string& key) const {
		return own_.GetInteger(section, key, defaults().GetInteger(section, key, 0));
	}

	[[nodiscard]] double get_float(const std::string& section, const std::string& key) const {
		return own_.GetReal(section, key, defaults().GetReal(section, key, 0));
	}

  private:
	static const INIReader& defaults() {
		static const INIReader reader(DEFAULT_CONFIG.data(), DEFAULT_CONFIG.size());
		return reader;
	}

	INIReader own_;
};

} // namespace howdy
