// Test of how the config is read: Config::get_optional_int(), and options that are there twice or have comments.
#include <cstdio>
#include <fstream>
#include <optional>
#include <stdexcept>
#include <string>

#include "config.hh"
#include "paths.hh"
#include "util.hh"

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

	// An option that is there twice, a comment behind a value and a list over several lines
	std::ofstream(path) << "[core]\ndisabled = false\ndisabled = true ; for now\nverbose = true\nverbose = false\n"
						   "blacklist = alice\nblacklist = bob\n[Video]\nframe_width = 100\nframe_width = 0x20\n"
						   "max_height = 10\nmax_height = 75.5\ndevice_path = /dev/video0\ndevice_path = /dev/video2 ; ir\n"
						   "rotate = 3\nrotate = x\n";
	const howdy::Config config(path);
	const auto expect = [&](const char* name, bool ok) {
		failed = failed || !ok;
		std::printf("%s  %s\n", ok ? "PASS" : "FAIL", name);
	};
	expect("twice: the last switch counts", config.get_bool("core", "disabled") && !config.get_bool("core", "verbose"));
	expect("twice: the last number counts", config.get_int("video", "frame_width") == 32 && config.get_float("video", "max_height") == 75.5);
	expect("twice: the last text counts", config.get("video", "device_path") == "/dev/video2");
	expect("twice, the last one can not be read: the default one", config.get_int("video", "rotate") == 0);
	expect("a list takes all of its lines", config.get("core", "blacklist") == "alice\nbob");
	std::ofstream(path) << "[rubberstamps]\nenabled = true\nenabled =\n[video]\ndevice_path = /dev/video2\ndevice_path =\n";
	const howdy::Config emptied(path);
	expect("twice, the last one empty", !emptied.get_bool("rubberstamps", "enabled") && emptied.get("video", "device_path").empty());

	bool refused = false;
	try {
		howdy::str_to_seconds("9000000000000000d");
	} catch (const std::out_of_range&) {
		refused = true;
	}
	expect("a time that is too large is refused", refused && howdy::str_to_seconds("2d") == 172800);

	return failed ? 1 : 0;
}
