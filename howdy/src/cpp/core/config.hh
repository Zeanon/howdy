#pragma once

#include <optional>
#include <string>

#include "layered_ini.hh"

namespace howdy {

// The config file with the default config behind it, see LayeredIni. Mirrors the configparser calls of
// the Python daemon. A missing or unreadable file yields the defaults.
class Config {
  public:
	explicit Config(const std::string& path);

	// Whether the file itself has the option
	[[nodiscard]] bool has_own(const std::string& section, const std::string& key) const;

	[[nodiscard]] std::string get(const std::string& section, const std::string& key) const;
	// Like get(), for the options where an empty value is none
	[[nodiscard]] std::string get_non_empty(const std::string& section, const std::string& key) const;
	[[nodiscard]] bool get_bool(const std::string& section, const std::string& key) const;
	[[nodiscard]] long get_int(const std::string& section, const std::string& key) const;
	[[nodiscard]] double get_float(const std::string& section, const std::string& key) const;

	// Unset or empty values yield std::nullopt, and so does a value that is no number.
	[[nodiscard]] std::optional<long> get_optional_int(const std::string& section, const std::string& key) const;

	[[nodiscard]] int parse_error() const {
		return ini_.parse_error();
	}

  private:
	LayeredIni ini_;
};

// The device OpenVINO loads the models to, [video] openvino_device, also if it is written in quotes
[[nodiscard]] std::string openvino_device(const Config& config);

} // namespace howdy
