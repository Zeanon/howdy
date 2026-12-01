#include "config.hh"

#include <cerrno>
#include <cstdlib>

#include "util.hh"

namespace howdy {

Config::Config(const std::string& path) : ini_(path) {
}

bool Config::has_own(const std::string& section, const std::string& key) const {
	return ini_.has_own(section, key);
}

std::string Config::get(const std::string& section, const std::string& key) const {
	return ini_.get(section, key);
}

std::string Config::get_non_empty(const std::string& section, const std::string& key) const {
	return ini_.get_non_empty(section, key);
}

bool Config::get_bool(const std::string& section, const std::string& key) const {
	return ini_.get_bool(section, key);
}

long Config::get_int(const std::string& section, const std::string& key) const {
	return ini_.get_int(section, key);
}

double Config::get_float(const std::string& section, const std::string& key) const {
	return ini_.get_float(section, key);
}

std::optional<long> Config::get_optional_int(const std::string& section, const std::string& key) const {
	const std::string value = trim(get(section, key));
	if (value.empty()) {
		return std::nullopt;
	}
	// Decimal or hex as INIReader reads numbers, but all of the value: a guess like 0 would change the
	// camera
	char* end = nullptr;
	errno = 0;
	const long number = std::strtol(value.c_str(), &end, 0);
	if (*end != '\0' || errno == ERANGE) {
		log(LOG_WARNING, "[" + section + "] " + key + " is not set, it is no number: " + value);
		return std::nullopt;
	}
	return number;
}

std::string openvino_device(const Config& config) {
	return trim(to_upper(config.get_non_empty("video", "openvino_device")), "\"");
}

} // namespace howdy
