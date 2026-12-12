#pragma once

#include <csignal>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include <systemd/sd-bus.h>

namespace howdy::cli {

struct Options {
	std::string command;
	// The arguments of add, disable, remove, rename and set
	std::vector<std::string> arguments;
	// The user the command works on
	std::string user;
	// Skip all questions
	bool yes = false;
	// Machine-friendly output
	bool plain = false;
	// Started by a graphical frontend: no chatter on stdout
	bool gui = false;
	// gui only: start the setup wizard even though there are models
	bool force_onboarding = false;
};

// Exit codes, shared with the Python implementation (exit_codes.py)
inline constexpr int EXIT_FAILURE_CODE = 1;
inline constexpr int EXIT_INVALID_DEVICE = 13;
// The user closed the dialog of `add`
inline constexpr int EXIT_CANCELLED = 3;

// Ends the command. A non-empty message is printed to stderr.
class CliError : public std::runtime_error {
  public:
	explicit CliError(const std::string& message, int code = EXIT_FAILURE_CODE) : std::runtime_error(message), code_(code) {
	}
	[[nodiscard]] int code() const {
		return code_;
	}

  private:
	int code_;
};

// The user cancelled, no message needed
class CliCancelled : public CliError {
  public:
	CliCancelled() : CliError("", EXIT_CANCELLED) {
	}
};

// While the camera is in use SIGINT, SIGTERM and SIGHUP must not end the process at once: the camera would
// keep the settings of Howdy. The first one is only noted, the command then releases the camera. SIGALRM
// ends the process 5 seconds later, a camera can hang, and so does a second SIGINT or SIGTERM. A second
// SIGHUP does not, a closed terminal can send more than one. An ignored SIGHUP (nohup) stays ignored.
// SIGPIPE is ignored: the program that reads the output can be gone before the camera is released. To be
// made before the camera, so that it ends after it.
class DeferredTermination {
  public:
	DeferredTermination();
	~DeferredTermination();
	DeferredTermination(const DeferredTermination&) = delete;
	DeferredTermination& operator=(const DeferredTermination&) = delete;
	DeferredTermination(DeferredTermination&&) = delete;
	DeferredTermination& operator=(DeferredTermination&&) = delete;

	// The signals are what they were before
	void restore();
	// One of them has arrived
	static bool requested();
	// SIGINT or SIGHUP has: the user wants nothing to be saved
	static bool interrupted();

  private:
	struct sigaction interrupt_{};
	struct sigaction terminate_{};
	struct sigaction hangup_{};
	struct sigaction pipe_{};
};

// Print a line of progress, unless a graphical frontend runs the command
void say(const Options& options, const std::string& line);

// Print the question and read the answer from stdin, an empty string on EOF
std::string ask(const std::string& prompt);

// Why `howdy add` and `howdy rename` do not take the name of a model, nullptr if they do: it has,
// without the commas that are removed from it, more than 24 characters (not bytes), or characters
// that a name can not have, like the ones an arrow key leaves
const char* label_refusal(const std::string& label);

// Ask a yes/no question that defaults to no
bool confirm(const std::string& prompt);

struct BusDeleter {
	void operator()(sd_bus* bus) const {
		sd_bus_flush_close_unref(bus);
	}
};
using BusPtr = std::unique_ptr<sd_bus, BusDeleter>;

BusPtr open_system_bus();

// Check with polkit that the current user may manage the models of the user
// of the command, throws CliError.
void authorize(sd_bus* bus, const Options& options);

// Commands, return the exit code and throw CliError
int run_list(const Options& options);
int run_keyring(const Options& options);
int run_remove(const Options& options);
int run_rename(const Options& options);
int run_clear(const Options& options);
int run_add(const Options& options);
int run_config(const Options& options, const std::vector<std::string>& original_arguments);
int run_disable(const Options& options, const std::vector<std::string>& original_arguments);
int run_set(const Options& options, const std::vector<std::string>& original_arguments);
int run_snapshot(const Options& options, const std::vector<std::string>& original_arguments);
int run_test(const Options& options, const std::vector<std::string>& original_arguments);
int run_gui(const Options& options);

// Re-run this command with root privileges (pkexec, gksudo, kdesudo or sudo)
// if it does not run as root yet. Only returns if the process is root already.
void elevate(const std::vector<std::string>& original_arguments);

// Tell the user to run the command as root and end it, for the commands that
// change the config.
void require_root(const std::vector<std::string>& original_arguments);

} // namespace howdy::cli
