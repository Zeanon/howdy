#pragma once

#include <algorithm>
#include <cctype>
#include <cstddef>
#include <cstdlib>
#include <string>

#include <INIReader.h>

#include "default_config.hh"

namespace howdy {

// Whether the option is a list: it can go on over several lines and takes all of them. Both names
// in lower case
inline bool is_list_option(const std::string& section, const std::string& key) {
	return (section == "core" && (key == "whitelist" || key == "blacklist")) || (section == "rubberstamps" && key == "stamp_rules");
}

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
		return own_value(section, key, defaults().Get(section, key, ""));
	}

	// Like get(), for the options where an empty value is none
	[[nodiscard]] std::string get_non_empty(const std::string& section, const std::string& key) const {
		const std::string value = own_value(section, key, "");
		return value.empty() ? defaults().Get(section, key, "") : value;
	}

	// The numbers and the switches are read like INIReader reads them, from own_value()
	[[nodiscard]] bool get_bool(const std::string& section, const std::string& key) const {
		std::string value = own_value(section, key, "");
		std::transform(value.begin(), value.end(), value.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
		if (value == "true" || value == "yes" || value == "on" || value == "1") {
			return true;
		}
		if (value == "false" || value == "no" || value == "off" || value == "0") {
			return false;
		}
		return defaults().GetBoolean(section, key, false);
	}

	[[nodiscard]] long get_int(const std::string& section, const std::string& key) const {
		const std::string value = own_value(section, key, "");
		char* end = nullptr;
		const long number = std::strtol(value.c_str(), &end, 0);
		return end > value.c_str() ? number : defaults().GetInteger(section, key, 0);
	}

	[[nodiscard]] double get_float(const std::string& section, const std::string& key) const {
		const std::string value = own_value(section, key, "");
		char* end = nullptr;
		const double number = std::strtod(value.c_str(), &end);
		return end > value.c_str() ? number : defaults().GetReal(section, key, 0);
	}

  private:
	// What the file says, `otherwise` if it does not have the option. INIReader puts the values of an
	// option that is there twice into one, a line for each: the last one counts, except for the lists,
	// which can go on over several lines and take all of them
	[[nodiscard]] std::string own_value(const std::string& section, const std::string& key, const std::string& otherwise) const {
		std::string value = own_.Get(section, key, otherwise);
		if (const auto last = value.rfind('\n'); !is_list_option(section, key) && last != std::string::npos) {
			value.erase(0, last + 1);
		}
		return value;
	}

	static const INIReader& defaults() {
		static const INIReader reader(DEFAULT_CONFIG.data(), DEFAULT_CONFIG.size());
		return reader;
	}

	INIReader own_;
};

} // namespace howdy
