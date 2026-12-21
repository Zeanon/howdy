// howdy config, disable and set: edit the config file

#include <algorithm>
#include <array>
#include <cerrno>
#include <climits>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <format>
#include <iostream>
#include <iterator>
#include <ranges>
#include <sstream>
#include <string_view>
#include <utility>

#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#include "cli.hh"
#include "config.hh"
#include "layered_ini.hh"
#include "paths.hh"
#include "util.hh"

namespace howdy::cli {

namespace {

std::filesystem::path config_path() {
	return std::filesystem::path(paths::CONFIG_DIR) / "config.ini";
}

std::string lower(std::string value) {
	std::transform(value.begin(), value.end(), value.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
	return value;
}

// The editor runs as root and EDITOR is the environment of the user, so only an executable that
// root owns and nobody else can change is run. Empty if there is none, `untrusted` tells if it
// was found but is not one of root.
std::string trusted_editor(const std::string& candidate, bool& untrusted);

// Look the program up in PATH, like shutil.which(). Empty if not found.
std::string which(const std::string& program) {
	const auto executable = [](const std::filesystem::path& path) {
		std::error_code ec;
		return std::filesystem::is_regular_file(path, ec) && access(path.c_str(), X_OK) == 0;
	};

	if (program.empty()) {
		return "";
	}
	if (program.find('/') != std::string::npos) {
		return executable(program) ? program : "";
	}

	const char* path_env = std::getenv("PATH");
	std::string directories = path_env != nullptr ? path_env : "/usr/local/bin:/usr/bin:/bin";
	for (std::size_t start = 0; start <= directories.size();) {
		std::size_t end = directories.find(':', start);
		if (end == std::string::npos) {
			end = directories.size();
		}
		const std::string directory = directories.substr(start, end - start);
		const auto candidate = std::filesystem::path(directory.empty() ? "." : directory) / program;
		if (executable(candidate)) {
			return candidate.string();
		}
		start = end + 1;
	}
	return "";
}

// Run a program and return its exit code
int run_program(const std::vector<std::string>& arguments) {
	std::vector<char*> argv;
	argv.reserve(arguments.size() + 1);
	for (const auto& argument : arguments) {
		argv.push_back(const_cast<char*>(argument.c_str())); // NOLINT(cppcoreguidelines-pro-type-const-cast)
	}
	argv.push_back(nullptr);

	const pid_t pid = fork();
	if (pid < 0) {
		throw CliError(std::string("Failed to start ") + arguments[0] + ": " + std::strerror(errno));
	}
	if (pid == 0) {
		execvp(argv[0], argv.data());
		_exit(127);
	}

	int status = 0;
	while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {
	}
	return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

// Split into lines, the line endings stay part of the lines
std::vector<std::string> split_lines(const std::string& text) {
	std::vector<std::string> lines;
	for (std::size_t start = 0; start < text.size();) {
		const std::size_t end = text.find('\n', start);
		const std::size_t stop = end == std::string::npos ? text.size() : end + 1;
		lines.push_back(text.substr(start, stop - start));
		start = stop;
	}
	return lines;
}

// Write the config file back with the permissions and owner it had
void save_config(const std::vector<std::string>& lines) {
	const auto path = config_path();

	struct stat info{};
	if (stat(path.c_str(), &info) != 0) {
		throw CliError("Could not access " + path.string() + ": " + std::strerror(errno));
	}

	std::string content;
	for (const auto& line : lines) {
		content += line;
	}

	try {
		write_file_atomic(path, content, info.st_mode & 07777, info.st_uid, info.st_gid);
	} catch (const std::exception& exc) {
		throw CliError(exc.what());
	}
}

// The indented lines behind an option belong to its value (stamp_rules has one rule on each), they
// go with the old value. Empty lines and comments between them stay.
void remove_continuation(std::vector<std::string>& lines, std::size_t option_line) {
	for (std::size_t i = option_line + 1; i < lines.size();) {
		const std::string text = trim(lines[i]);
		if (text.empty() || text.front() == '#' || text.front() == ';') {
			++i;
		} else if (std::isspace(static_cast<unsigned char>(lines[i].front())) != 0) {
			lines.erase(lines.begin() + static_cast<std::ptrdiff_t>(i));
		} else {
			break;
		}
	}
}

// The lines that the readers take for the option, in the section (in every one if it is empty), with
// the section each one is in: names count without regard to capitals, with "=" or ":" behind them.
// An indented line behind an option belongs to its value.
std::vector<std::pair<std::size_t, std::string>> option_lines(const std::vector<std::string>& lines, const std::string& section, const std::string& option) {
	std::vector<std::pair<std::size_t, std::string>> found;
	std::string current;
	bool behind_option = false;
	for (std::size_t i = 0; i < lines.size(); ++i) {
		const std::string& line = lines[i];
		if (line.starts_with("[")) {
			current = lower(line.substr(1, line.find(']') - 1));
			behind_option = false;
			continue;
		}
		const std::string text = trim(line);
		if (text.empty() || text.front() == '#' || text.front() == ';' || (behind_option && std::isspace(static_cast<unsigned char>(line.front())) != 0)) {
			continue;
		}
		const std::size_t name_end = text.find_first_of("=:");
		if (name_end == std::string::npos) {
			continue;
		}
		behind_option = true;
		if (lower(trim(text.substr(0, name_end))) == lower(option) && (section.empty() || lower(section) == current)) {
			found.emplace_back(i, current);
		}
	}
	return found;
}

// The comment behind the value of a line with the spaces in front of it, empty if there is none
std::string inline_comment(const std::string& line) {
	for (std::size_t i = 1; i < line.size(); ++i) {
		if (line[i] == ';' && std::isspace(static_cast<unsigned char>(line[i - 1])) != 0) {
			const std::size_t start = line.find_last_not_of(" \t", i - 1) + 1;
			return line.substr(start, line.find_last_not_of(" \t\r\n") + 1 - start);
		}
	}
	return "";
}

std::vector<std::string> load_config_lines() {
	try {
		return split_lines(read_file(config_path()));
	} catch (const std::exception& exc) {
		throw CliError(exc.what());
	}
}

// They open the file as the user and ask for the password themselves to save it
constexpr std::array<std::string_view, 2> SELF_SAVING_EDITORS{"kate", "kwrite"};

// Other graphical editors and the option that makes them stay until the file is closed
constexpr std::array<std::pair<std::string_view, std::string_view>, 4> GRAPHICAL_EDITORS{{
	{"code", "--wait"},
	{"codium", "--wait"},
	{"gedit", "--wait"},
	{"gnome-text-editor", "--standalone"},
}};

// Edit the config in the editor that was named on the command line, with its options if there are
// any: "kate" or "vim -n"
int edit_with(const std::string& command) {
	const std::string program = command.substr(0, command.find(' '));
	if (which(program).empty()) {
		throw CliError(std::string(S("Could not find the editor ")) + program);
	}
	const std::string name = std::filesystem::path(program).filename().string();
	const auto* const graphical = std::ranges::find(GRAPHICAL_EDITORS, name, &std::pair<std::string_view, std::string_view>::first);

	const bool saves_itself = std::ranges::find(SELF_SAVING_EDITORS, name) != SELF_SAVING_EDITORS.end();
	std::istringstream words(command);
	std::vector<std::string> arguments{std::istream_iterator<std::string>(words), std::istream_iterator<std::string>()};
	arguments.push_back(config_path().string());

	if (geteuid() == 0) {
		// Graphical editors refuse to run as root, or have no access to the screen of the user
		if (saves_itself || graphical != GRAPHICAL_EDITORS.end()) {
			throw CliError(name + S(" can not run as root, please run this command as your user:\n\n\thowdy config ") + name);
		}
		std::cout << S("Opening config.ini in ") << name << '\n';
		return run_program(arguments) == 0 ? 0 : 1;
	}

	if (saves_itself) {
		std::cout << S("Opening config.ini in ") << name << '\n';
		// exec does not write out what is buffered
		std::cout.flush();
		std::vector<char*> argv;
		argv.reserve(arguments.size() + 1);
		for (auto& argument : arguments) {
			argv.push_back(argument.data());
		}
		argv.push_back(nullptr);
		execvp(argv[0], argv.data());
		throw CliError("Failed to start " + program + ": " + std::strerror(errno));
	}

	// sudoedit runs the editor as the user on a copy of the file and writes it back as root
	if (which("sudoedit").empty()) {
		throw CliError(S("Choosing the editor needs sudoedit, which is not installed"));
	}
	std::string editor = command;
	if (graphical != GRAPHICAL_EDITORS.end() && command == program) {
		editor += " ";
		editor += graphical->second;
	}
	if (setenv("SUDO_EDITOR", editor.c_str(), 1) != 0) {
		throw CliError(std::string("Could not set SUDO_EDITOR: ") + std::strerror(errno));
	}
	std::cout << S("Opening config.ini in ") << name << '\n';
	// exec does not write out what is buffered
	std::cout.flush();
	const std::string path = config_path().string();
	execlp("sudoedit", "sudoedit", "--", path.c_str(), static_cast<char*>(nullptr));
	throw CliError(std::string("Failed to start sudoedit: ") + std::strerror(errno));
}

std::string trusted_editor(const std::string& candidate, bool& untrusted) {
	untrusted = false;
	std::string found = which(candidate);
	if (found.empty()) {
		return "";
	}
	// The editor is started under the name it was found with (a program can depend on its name,
	// busybox as vi). The file it leads to and the directories of both must be of root alone: if
	// others can change one, they could swap the file between this check and the start
	std::error_code ec;
	std::filesystem::path real = std::filesystem::canonical(found, ec);
	if (ec) {
		return "";
	}
	const auto only_root = [](const std::filesystem::path& path, bool file) {
		struct stat info{};
		if (stat(path.c_str(), &info) != 0) {
			return false;
		}
		return (file ? S_ISREG(info.st_mode) : S_ISDIR(info.st_mode)) && info.st_uid == 0 && (info.st_mode & (S_IWGRP | S_IWOTH)) == 0;
	};
	const bool trusted = only_root(real, true) && only_root(real.parent_path(), false) && only_root(std::filesystem::path(found).parent_path(), false);
	if (!trusted) {
		untrusted = true;
		return "";
	}
	return found;
}

} // namespace

void elevate(const std::vector<std::string>& original_arguments) {
	if (geteuid() == 0) {
		return;
	}

	std::array<char, PATH_MAX> self{};
	const ssize_t length = readlink("/proc/self/exe", self.data(), self.size() - 1);
	if (length < 0) {
		throw CliError(std::string("Could not find the howdy executable: ") + std::strerror(errno));
	}

	std::vector<std::string> arguments{std::string(self.data(), static_cast<std::size_t>(length))};
	arguments.insert(arguments.end(), original_arguments.begin(), original_arguments.end());

	// Keep the environment the graphical editors and howdy-gtk need
	std::vector<std::string> env{"env"};
	for (const char* name : {"DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS"}) {
		const char* value = std::getenv(name);
		if (value != nullptr) {
			env.push_back(std::string(name) + "=" + value);
		}
	}
	env.emplace_back("sudo");

	std::vector<std::vector<std::string>> commands;
	for (const char* launcher : {"pkexec", "gksudo", "kdesudo"}) {
		std::vector<std::string> command{launcher};
		command.insert(command.end(), env.begin(), env.end());
		command.insert(command.end(), arguments.begin(), arguments.end());
		commands.push_back(std::move(command));
	}
	std::vector<std::string> sudo{"sudo"};
	sudo.insert(sudo.end(), arguments.begin(), arguments.end());
	commands.push_back(std::move(sudo));

	for (const auto& command : commands) {
		std::vector<char*> argv;
		argv.reserve(command.size() + 1);
		for (const auto& argument : command) {
			argv.push_back(const_cast<char*>(argument.c_str())); // NOLINT(cppcoreguidelines-pro-type-const-cast)
		}
		argv.push_back(nullptr);

		execvp(argv[0], argv.data());
		// Try the next launcher if this one is not installed
		if (errno != ENOENT || command[0] == "sudo") {
			throw CliError(std::string("Failed to get root privileges with ") + command[0] + ": " + std::strerror(errno));
		}
	}
}

int run_config(const Options& options, const std::vector<std::string>& original_arguments) {
	// Before the elevation: the named editor is run as the user
	if (!options.arguments.empty()) {
		return edit_with(options.arguments[0]);
	}

	// Make sure we run as root
	elevate(original_arguments);
	// This is this far down so running the command for help is always possible
	require_root(original_arguments);

	// Determine the editor to use: the preferred one, nano or vi
	std::string editor;
	const char* preferred = std::getenv("EDITOR");
	if (preferred != nullptr && *preferred != '\0') {
		const std::string name = preferred;
		bool untrusted = false;
		editor = trusted_editor(name, untrusted);
		if (untrusted) {
			std::cout << std::vformat(S("Ignoring EDITOR {}: it is not an executable of root, or others can change it."), std::make_format_args(name)) << '\n';
		} else if (editor.empty()) {
			std::cout << std::vformat(S("Ignoring EDITOR {}: could not find it."), std::make_format_args(name)) << '\n';
		}
	}
	for (const char* candidate : {"nano", "vi"}) {
		if (!editor.empty()) {
			break;
		}
		bool untrusted = false;
		editor = trusted_editor(candidate, untrusted);
	}

	if (editor.empty()) {
		std::string reason = S("Error: Could not find a suitable text editor.\n");
		reason += S("Please install 'nano' or 'vi', or set the EDITOR environment variable.\n");
		reason += S("If you are running this command with sudo, try 'sudo -E howdy config' to preserve your EDITOR variable.");
		std::cout << reason << '\n';
		return 0;
	}

	// Let the user know what we're doing
	std::cout << S("Opening config.ini in ") << std::filesystem::path(editor).filename().string() << '\n';

	try {
		run_program({editor, config_path().string()});
	} catch (const std::exception& exc) {
		std::cout << S("Failed to open editor: ") << exc.what() << '\n';
	}
	return 0;
}

int run_disable(const Options& options, const std::vector<std::string>& original_arguments) {
	require_root(original_arguments);

	// Check if enough arguments have been passed
	if (options.arguments.empty()) {
		throw CliError(S("Please add a 0 (enable) or a 1 (disable) as an argument"));
	}

	// Translate the argument to the right string
	const std::string argument = lower(options.arguments[0]);
	std::string out_value;
	if (argument == "1" || argument == "true") {
		out_value = "true";
	} else if (argument == "0" || argument == "false") {
		out_value = "false";
	} else {
		throw CliError(S("Please only use 0 (enable) or 1 (disable) as an argument"));
	}

	const Config config(config_path().string());
	// Only the file itself counts: the line is changed there
	const std::string current = config.has_own("core", "disabled") ? config.get("core", "disabled") : "";
	if (current.empty()) {
		throw CliError("Could not find the \"disabled\" option in " + config_path().string());
	}

	// Don't do anything when the state is already the requested one
	if (out_value == lower(current)) {
		throw CliError(std::string(S("The disable option has already been set to ")) + out_value);
	}

	// Only the lines of the option are replaced, not a comment that says the same
	auto lines = load_config_lines();
	const auto found = option_lines(lines, "core", "disabled");
	if (found.empty()) {
		throw CliError("Could not find the \"disabled\" option in " + config_path().string());
	}
	for (const auto& [i, section] : found) {
		// A comment behind the value stays
		lines[i] = "disabled = " + out_value + inline_comment(lines[i]) + "\n";
	}
	save_config(lines);

	// Print what we just did
	std::cout << (out_value == "true" ? S("Howdy has been disabled") : S("Howdy has been enabled")) << '\n';
	return 0;
}

int run_set(const Options& options, const std::vector<std::string>& original_arguments) {
	require_root(original_arguments);

	// Check if enough arguments have been passed
	if (options.arguments.size() < 2) {
		std::string reason = S("Please add a setting you would like to change and the value to set it to\n");
		reason += S("For example:\n");
		reason += "\n\thowdy set certainty 3\n";
		throw CliError(reason);
	}
	// The rest of a value that is not in quotes would be lost, names of a blacklist for example
	if (options.arguments.size() > 2) {
		std::string values = options.arguments[1];
		for (std::size_t i = 2; i < options.arguments.size(); ++i) {
			values += " " + options.arguments[i];
		}
		std::string reason = S("Too many arguments, a value with spaces has to be in quotes:\n");
		reason += "\n\thowdy set " + options.arguments[0] + " \"" + values + "\"\n";
		throw CliError(reason);
	}

	// Get the name and value from the cli
	const std::string& name = options.arguments[0];
	const std::string& value = options.arguments[1];

	// "section.name" says which one is meant, several sections have an option of the same name
	const std::size_t dot = name.find('.');
	const std::string section = dot == std::string::npos ? "" : name.substr(0, dot);
	const std::string option = dot == std::string::npos ? name : name.substr(dot + 1);

	// The lines of the option and the sections they are in
	auto lines = load_config_lines();
	const auto found = option_lines(lines, section, option);
	std::vector<std::string> sections;
	for (const auto& [i, current] : found) {
		if (std::find(sections.begin(), sections.end(), current) == sections.end()) {
			sections.push_back(current);
		}
	}

	// If we don't have the line it is not in the config file
	if (found.empty()) {
		throw CliError(std::string("Could not find a \"") + name + "\" config option to set");
	}
	if (sections.size() > 1) {
		std::string choices;
		for (const auto& candidate : sections) {
			choices += "\n\thowdy set ";
			choices.append(candidate).append(".").append(option).append(" ").append(value);
		}
		throw CliError("\"" + option + "\" is in several sections, say which one:" + choices);
	}

	// The value is written as it is: a line of it that is not indented would be an option or a section of its
	// own. Only the lists go over several lines, with the further ones indented. Python also ends a line at "\r"
	const bool list = howdy::is_list_option(sections.front(), lower(option));
	for (std::size_t end = value.find_first_of("\r\n"); end != std::string::npos; end = value.find_first_of("\r\n", end + 1)) {
		if (!list) {
			throw CliError("\"" + option + "\" takes one line, only the lists (whitelist, blacklist, stamp_rules) go over several");
		}
		if (end + 1 < value.size() && std::string(" \t\r\n").find(value[end + 1]) == std::string::npos) {
			throw CliError("Every further line of \"" + option + "\" has to be indented");
		}
	}

	// From the last one on, so that removing lines does not move the ones that are still to do
	for (const auto& [i, current] : std::views::reverse(found)) {
		lines[i] = lower(option);
		lines[i] += " = ";
		lines[i] += value;
		lines[i] += "\n";
		remove_continuation(lines, i);
		// A list takes all of its lines, the new value is only to be there once
		if (list && i != found.front().first) {
			lines.erase(lines.begin() + static_cast<std::ptrdiff_t>(i));
		}
	}
	save_config(lines);

	std::cout << S("Config option updated") << '\n';
	return 0;
}

} // namespace howdy::cli
