#include "config.hh"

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
	if (trim(get(section, key)).empty()) {
		return std::nullopt;
	}
	return get_int(section, key);
}

std::string openvino_device(const Config& config) {
	return trim(to_upper(config.get("video", "openvino_device")), "\"");
}

} // namespace howdy
