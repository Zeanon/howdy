// Test of the numbers of the config that may be unset: Config::get_optional_int().
#include <cstdio>
#include <fstream>
#include <optional>
#include <string>

#include "config.hh"
#include "paths.hh"

int main() {
	const std::string path = std::string(howdy::paths::CONFIG_DIR) + "/config_test.ini";
	bool failed = false;

	// The value as it is written in the file, and the number that is read, if there is one
	const auto check = [&](const std::string& line, std::optional<long> want) {
		std::ofstream(path) << "[video]\n" << line << "\n";
		const auto got = howdy::Config(path).get_optional_int("video", "brightness");
		const bool ok = got == want;
		failed = failed || !ok;
		std::printf("%s  '%s'\n", ok ? "PASS" : "FAIL", line.c_str());
		if (!ok) {
			std::printf("      got %s\n", got.has_value() ? std::to_string(*got).c_str() : "nothing");
		}
	};

	check("", std::nullopt);
	check("brightness =", std::nullopt);
	check("brightness = 50", 50);
	check("brightness = 0", 0);
	check("brightness = -5", -5);
	check("brightness = 0x20", 32);
	check("brightness = auto", std::nullopt);
	check("brightness = 50%", std::nullopt);
	check("brightness = 99999999999999999999", std::nullopt);

	return failed ? 1 : 0;
}
