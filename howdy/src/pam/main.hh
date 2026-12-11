#pragma once

#include "face_authenticator.hh"
#include "fingerprint_authenticator.hh"
#include "log.hh"

#include <algorithm>
#include <array>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <climits>
#include <cstdint>
#include <cstdlib>
#include <pwd.h>
#include <set>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

#include <systemd/sd-login.h>

static inline bool str_equal(const char* a, const char* b) {
	if (a == nullptr && b == nullptr) {
		return true;
	}
	if (a == nullptr || b == nullptr) {
		return false;
	}
	return strcmp(a, b) == 0;
}

enum class ConfirmationType : std::uint_fast8_t { Unset, Terminated, Howdy, Fingerprint, Password };

enum class Workaround : std::uint_fast8_t { Off, Input, Native };

enum class Availability : std::uint_fast8_t { Unknown, Available, Unavailable };

// Part of the definition of pam_handle so we can access the authtok to reset it for password auth
struct pam_handle {
	char* authtok;
};

// Parse string to Workaround enum
inline Workaround get_workaround(const std::string& workaround) {
	if (workaround == "input") {
		return Workaround::Input;
	}

	if (workaround == "native") {
		return Workaround::Native;
	}

	return Workaround::Off;
}

// The names of a list like "alice, bob", also on several lines and if the value or the names are in quotes: neither spaces
// nor quotes are part of a user name, and a name with one would not keep anybody out
inline std::set<std::string> split_string(const std::string& str, const char& delimiter) {
	static constexpr std::string_view AROUND = " \t\r\n\"'";
	const std::string_view list(str);
	std::set<std::string> tokens;
	for (std::size_t start = 0; start < list.size();) {
		const std::array<char, 2> separators{delimiter, '\n'};
		const std::size_t end = std::min(list.find_first_of(std::string_view(separators.data(), separators.size()), start), list.size());
		const std::string_view token = list.substr(start, end - start);
		const std::size_t first = token.find_first_not_of(AROUND);
		if (first != std::string_view::npos) {
			tokens.emplace(token.substr(first, token.find_last_not_of(AROUND) - first + 1));
		}
		start = end + 1;
	}
	return tokens;
}

inline bool str_to_bool(std::string str) {
	std::transform(str.begin(), str.end(), str.begin(), ::tolower);
	return str == "true" || str == "yes" || str == "on" || str == "y" || str == "1";
}

// `setting` is the name of what is read, for the warning in the log
inline std::chrono::seconds str_to_seconds(const std::string_view& str, const char* setting = "timeout") {
	int value = 0;

	const auto* first = str.data();
	const auto* last = first + str.size();

	const auto [ptr, ec] = std::from_chars(first, last, value);

	if (ec != std::errc{}) {
		howdy_log(LOG_WARNING, "The %s '%.*s' is not a number that can be read", setting, static_cast<int>(str.size()), str.data());
		return std::chrono::seconds{0};
	}

	// Spaces between the number and its unit are fine, and so are capitals
	const auto* unit_start = ptr;
	while (unit_start != last && (*unit_start == ' ' || *unit_start == '\t')) {
		++unit_start;
	}

	// What the config file documents (and seconds). Everything else is still read as it always was, a value that
	// was refused now could lock somebody out, but it is said in the log
	static constexpr std::array<std::string_view, 17> UNITS{"",		  "s",		 "sec", "secs", "second", "seconds", "m",	"min", "mins",
															"minute", "minutes", "h",	"hour", "hours",  "d",		 "day", "days"};
	std::string unit(unit_start, last);
	std::transform(unit.begin(), unit.end(), unit.begin(), ::tolower);
	if (std::ranges::find(UNITS, unit) == UNITS.end() || (value < 0 && !(value == -1 && unit.empty()))) {
		howdy_log(
			LOG_WARNING, "The %s '%.*s' is not valid, only -1 or a positive number with s, m, h or d is", setting, static_cast<int>(str.size()), str.data());
	}

	if (unit.empty()) {
		return std::chrono::seconds{static_cast<unsigned>(value)};
	}

	switch (unit.front()) {
		// (in 64 bits, the hours of many days do not fit into an unsigned)
		case 'd': return std::chrono::hours{std::int64_t{static_cast<unsigned>(value)} * 24};
		case 'h': return std::chrono::hours{static_cast<unsigned>(value)};
		case 'm': return std::chrono::minutes{static_cast<unsigned>(value)};
		default: return std::chrono::seconds{static_cast<unsigned>(value)};
	}
}

// A number of tries has -1 for no limit. Other negative numbers are read like it, as they always were
// (a value that was refused now could lock somebody out), but it is said in the log
inline void check_tries(long value) {
	if (value < -1) {
		howdy_log(LOG_WARNING, "The number of tries '%ld' is not valid, only -1 or a positive number is", value);
	}
}

// A number of tries of an option of the module. One that can not be read leaves `tries` as it was and is said
// in the log, the exception of std::stoi() would end the program that uses PAM.
inline void read_tries(const std::string& str, unsigned int& tries) {
	try {
		const int value = std::stoi(str);
		check_tries(value);
		tries = static_cast<unsigned>(value);
	} catch (const std::logic_error&) {
		howdy_log(LOG_WARNING, "The number of tries '%s' is not a number that can be read", str.c_str());
	}
}

// The limit of the tries for the log, "-1" and other numbers that no int holds are none
inline std::string tries_limit(long long tries) {
	return tries >= INT_MAX ? std::string("no limit") : std::to_string(tries);
}

// A number of tries of the config file
inline unsigned int config_tries(long value) {
	check_tries(value);
	return static_cast<unsigned>(value);
}

// The wait after a wrong password
constexpr auto DEFAULT_DELAY = std::chrono::seconds(2);
constexpr auto MAX_DELAY = std::chrono::seconds(60);

/**
 * Like str_to_seconds() for a delay: it has no "-1", a negative one or one that can not be read is the default
 * (a typo does not turn the delay off), and the password is not asked for later than after a minute.
 */
inline std::chrono::seconds str_to_delay(const std::string_view& str, const char* setting) {
	if (str.starts_with('-')) {
		howdy_log(LOG_WARNING, "The %s '%.*s' is negative, the default is used", setting, static_cast<int>(str.size()), str.data());
		return DEFAULT_DELAY;
	}
	int value = 0;
	if (std::from_chars(str.data(), str.data() + str.size(), value).ec != std::errc{}) {
		howdy_log(LOG_WARNING, "The %s '%.*s' is not a number that can be read, the default is used", setting, static_cast<int>(str.size()), str.data());
		return DEFAULT_DELAY;
	}
	const auto delay = str_to_seconds(str, setting);
	if (delay > MAX_DELAY) {
		howdy_log(LOG_WARNING, "The %s '%.*s' is too long, a minute is used", setting, static_cast<int>(str.size()), str.data());
		return MAX_DELAY;
	}
	return delay;
}

/**
 * Check if an environment variable exists either in the environ array or using
 * getenv.
 * @param name The name of the environment variable.
 * @return The value of the environment variable or nullptr if it doesn't exist
 * or environ is nullptr.
 * @note This function was created because `getenv` wasn't working properly in
 * some contexts (like sudo).
 */
inline bool checkenv(const char* name) {
	if (std::getenv(name) != nullptr) {
		return true;
	}

	auto len = strlen(name);

	for (char** env = environ; *env != nullptr; env++) {
		// The whole name, not a longer one that starts like it
		if (strncmp(*env, name, len) == 0 && (*env)[len] == '=') {
			return true;
		}
	}

	return false;
}

// Whether the user is logged in remotely at the moment. A session that is closing is only what is left
// of a login that has ended.
inline bool has_remote_session(uid_t uid) {
	char** sessions = nullptr;
	if (sd_uid_get_sessions(uid, 0, &sessions) < 0 || sessions == nullptr) {
		return false;
	}
	bool remote = false;
	for (char** session = sessions; *session != nullptr; session++) {
		char* state = nullptr;
		if (sd_session_is_remote(*session) > 0 && (sd_session_get_state(*session, &state) < 0 || !str_equal(state, "closing"))) {
			remote = true;
		}
		free(state);	// NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory)
		free(*session); // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory)
	}
	free(static_cast<void*>(sessions)); // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory,bugprone-multi-level-implicit-pointer-conversion)
	return remote;
}

/**
 * Whether the authentication is for a remote session (SSH). The login session of logind says it, which the
 * user can not change, unlike the environment: whoever clears SSH_CONNECTION before sudo is still in the
 * remote session. A process that belongs to no session (a user service, as `systemd-run --user` starts
 * one, or the helper of polkit) can have been started from anywhere: it counts as remote while the user it
 * runs for, or the one who is authenticated, is logged in remotely. The environment is looked at, too, for
 * the systems without logind.
 */
inline bool is_remote_session(const char* username) {
	char* session = nullptr;
	if (sd_pid_get_session(0, &session) >= 0) {
		const int remote = sd_session_is_remote(session);
		free(session); // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory)
		if (remote > 0) {
			return true;
		}
	} else {
		uid_t owner = 0;
		if (sd_pid_get_owner_uid(0, &owner) >= 0 && has_remote_session(owner)) {
			return true;
		}
		passwd entry{};
		passwd* found = nullptr;
		// An entry can be larger than the buffer, which grows until it fits
		std::vector<char> buffer(1024);
		while (username != nullptr && getpwnam_r(username, &entry, buffer.data(), buffer.size(), &found) == ERANGE && buffer.size() < (1U << 20U)) {
			buffer.resize(buffer.size() * 2);
		}
		if (found != nullptr && has_remote_session(found->pw_uid)) {
			return true;
		}
	}

	return checkenv("SSH_CONNECTION") || checkenv("SSH_CLIENT") || checkenv("SSH_TTY") || checkenv("SSHD_OPTS");
}
