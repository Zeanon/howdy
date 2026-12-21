#include "main.hh"

#include "enter_device.hh"
#include "keyring.hh"
#include "layered_ini.hh"
#include "log.hh"
#include "optional_task.hh"
#include "translate.hh"

#include <dlfcn.h>
#include <fcntl.h>
#include <glob.h>
#include <poll.h>
#include <spawn.h>
#include <stdexcept>
#include <termios.h>

#include <vars.hh>

#include <security/pam_modules.h>
#include <sys/stat.h>
#include <sys/syslog.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <charconv>
#include <condition_variable>
#include <cstring>
#include <format>
#include <fstream>
#include <functional>
#include <future>
#include <mutex>
#include <optional>
#include <string_view>
#include <thread>

#define S(msg) translate(msg)

// Puts the signal mask of the thread back when the authentication is over
class SignalMaskRestorer {
  public:
	explicit SignalMaskRestorer(const sigset_t& mask) : mask_(mask) {
	}
	~SignalMaskRestorer() {
		pthread_sigmask(SIG_SETMASK, &mask_, nullptr);
	}

	SignalMaskRestorer(const SignalMaskRestorer&) = delete;
	SignalMaskRestorer& operator=(const SignalMaskRestorer&) = delete;
	SignalMaskRestorer(SignalMaskRestorer&&) = delete;
	SignalMaskRestorer& operator=(SignalMaskRestorer&&) = delete;

  private:
	sigset_t mask_;
};

// How long the messages about the methods wait for the answer whether they can be used at all
static const auto AVAILABILITY_WAIT = std::chrono::milliseconds(1000);
// How long the messages of the module wait after the start of the password task, so that its prompt comes
// first. pam_unix does not tell when it has asked, it takes a few milliseconds.
static const auto PROMPT_WAIT = std::chrono::milliseconds(100);
// The longest possible timeout, a setting of -1 results in this value being used
static const auto MAX_TIMEOUT = std::chrono::duration_cast<std::chrono::seconds>(std::chrono::hours(24 * 365));
// How often the delay after a wrong password looks whether the authentication is over
static const auto DELAY_STEP = std::chrono::milliseconds(50);
// The shortest wait before a password is asked for again after a prompt that got none
static const auto NO_ANSWER_DELAY = std::chrono::seconds(1);
static const auto DEFAULT_ENTER_TIMEOUT = std::chrono::duration<int, std::chrono::milliseconds::period>(500);
// The most presses of Enter, also for "-1": a prompt that does not have the focus never ends, and every press goes
// to the window that has it
static constexpr unsigned int MAX_ENTER_TRIES = 20;
// A config file that was changed this many seconds ago may still be written
static constexpr time_t CONFIG_RECENT_SECONDS = 2;
// How long it must stay the same then, and how often that is waited for
static const auto CONFIG_SETTLE_TIME = std::chrono::milliseconds(50);
static constexpr int CONFIG_ATTEMPTS = 10;

/**
 * A message with a name in it: the text is translated before the name is put in, the translation has the
 * "{}" of the name too. A translation that is broken does not end the program, the English text is used.
 */
inline std::string translate_with_name(const char* message, const std::string& name) {
	try {
		return std::vformat(S(message), std::make_format_args(name));
	} catch (const std::format_error&) {
		return std::vformat(message, std::make_format_args(name));
	}
}

// The configuration decides whether and how Howdy authenticates, so it is only used if nobody
// but root can change it. The checks run on the opened file, so it can not be swapped in between.
// `modified` is when the file was changed the last time.
inline std::optional<std::string> read_trusted_config(const char* path, time_t& modified) {
	const int fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0) {
		howdy_log(LOG_ERR, "Failed to open the configuration file %s: %s", path, strerror(errno));
		return std::nullopt;
	}

	struct stat info{};
	std::optional<std::string> content;
	if (fstat(fd, &info) != 0 || !S_ISREG(info.st_mode)) {
		howdy_log(LOG_ERR, "The configuration file %s is not a regular file", path);
	} else if (info.st_uid != 0 || (info.st_mode & (S_IWGRP | S_IWOTH)) != 0) {
		howdy_log(LOG_ERR, "Ignoring the configuration file %s: it must belong to root and must not be writable by others", path);
	} else {
		modified = info.st_mtime;
		std::string data;
		std::array<char, 4096> buffer{};
		ssize_t count = 0;
		while ((count = read(fd, buffer.data(), buffer.size())) > 0) {
			data.append(buffer.data(), static_cast<size_t>(count));
		}
		if (count < 0) {
			howdy_log(LOG_ERR, "Failed to read the configuration file %s: %s", path, strerror(errno));
		} else {
			content = std::move(data);
		}
	}
	close(fd);
	return content;
}

// The configuration once it is there as a whole: an editor that writes it in place leaves it empty or
// half written for a moment, and that the module is disabled or who may use it would be overlooked. A
// file that was just changed has to stay the same for a while. std::nullopt if it can not be used,
// empty if it is empty or does not stop changing.
inline std::optional<std::string> read_settled_config(const char* path) {
	time_t modified = 0;
	auto content = read_trusted_config(path, modified);
	for (int attempt = 0; attempt < CONFIG_ATTEMPTS; ++attempt) {
		if (!content.has_value()) {
			return std::nullopt;
		}
		const time_t age = time(nullptr) - modified;
		if (!content->empty() && (age >= CONFIG_RECENT_SECONDS || age <= -CONFIG_RECENT_SECONDS)) {
			return content;
		}
		std::this_thread::sleep_for(CONFIG_SETTLE_TIME);
		auto again = read_trusted_config(path, modified);
		if (again.has_value() && !again->empty() && again == content) {
			return again;
		}
		content = std::move(again);
	}
	return std::string();
}

// The controlling terminal of the program, if it runs at one, also when its input comes from somewhere else, as in
// `curl ... | sudo sh`: a Ctrl+C there reaches it, and a password is asked for there
class Terminal {
  public:
	Terminal() = default;
	~Terminal() {
		if (fd_ >= 0) {
			close(fd_);
		}
	}

	Terminal(const Terminal&) = delete;
	Terminal& operator=(const Terminal&) = delete;
	Terminal(Terminal&&) = delete;
	Terminal& operator=(Terminal&&) = delete;

	// Whether there is one
	bool attach() {
		fd_ = open("/dev/tty", O_RDONLY | O_NOCTTY | O_CLOEXEC);
		return fd_ >= 0;
	}

	// A password is going to be asked for: remembers the flags, for restore_flags()
	void save_flags() {
		prompt_ = true;
		saved_ = in_foreground() && tcgetattr(fd_, &flags_) == 0;
	}

	// Puts the flags back that were saved: a password prompt that is ended leaves the echo off. A program that
	// was started in the background has saved nothing (the flags were those of another program), and if it is in
	// the foreground now, only the echo is turned on again.
	void restore_flags() const {
		if (!prompt_ || !in_foreground()) {
			return;
		}
		if (saved_) {
			tcsetattr(fd_, TCSAFLUSH, &flags_);
			return;
		}
		termios current{};
		if (tcgetattr(fd_, &current) == 0 && (current.c_lflag & ECHO) == 0) {
			current.c_lflag |= ECHO;
			tcsetattr(fd_, TCSAFLUSH, &current);
		}
	}

  private:
	// Whether the program is the one in the foreground of the terminal. The flags belong to that one, and a
	// program in the background that sets them is stopped (SIGTTOU).
	[[nodiscard]] bool in_foreground() const {
		return fd_ >= 0 && tcgetpgrp(fd_) == getpgrp();
	}

	int fd_ = -1;
	bool prompt_ = false;
	bool saved_ = false;
	termios flags_{};
};

// The name of the service of PAM, the file in /etc/pam.d
static std::string service_name(pam_handle_t* pamh) {
	const void* service = nullptr;
	if (pam_get_item(pamh, PAM_SERVICE, &service) != PAM_SUCCESS || service == nullptr) {
		return "";
	}
	return static_cast<const char*>(service);
}

/**
 * One authentication: everything the module knows while it runs. A program may authenticate more than once with
 * the same handle (the next try after a wrong one), and more than one thread of it may authenticate at the same
 * time (the lock screen has a thread for every PAM stack): each call has its own state.
 */
class Authentication { // NOLINT(clang-analyzer-optin.performance.Padding) the members are in the order they belong together
  public:
	Authentication() = default;
	~Authentication() {
		wipe_orig_authtok();
	}
	Authentication(const Authentication&) = delete;
	Authentication& operator=(const Authentication&) = delete;
	Authentication(Authentication&&) = delete;
	Authentication& operator=(Authentication&&) = delete;

	/**
	 * The main function, runs the identification and authentication
	 * @param	pamh			The handle to interface directly with PAM
	 * @param	flags			Flags passed on to us by PAM, XORed
	 * @param	argc			Amount of rules in the PAM config (disregarded)
	 * @param	argv			Options defined in the PAM config
	 * @param	ask_auth_tok	True if we should ask for a password too
	 * @return					Returns a PAM return code
	 */
	int run(pam_handle_t* pamh, int flags, int argc, const char** argv, bool ask_auth_tok) { // NOLINT(readability-function-cognitive-complexity)
		// First of all, what is written from now on is meant for this authentication
		discard_old_cancel(pamh);

		const auto config_content = read_settled_config(CONFIG_FILE_PATH);
		if (!config_content.has_value()) {
			return PAM_SYSTEM_ERR;
		}
		if (config_content->empty()) {
			howdy_log(LOG_ERR, "Skipped authentication, the configuration file is empty or still being written");
			return PAM_IGNORE;
		}
		const howdy::LayeredIni config(config_content->data(), config_content->size());

		// Error out if we could not read the config file
		if (config.parse_error() != 0) {
			howdy_log(LOG_ERR, "Failed to parse the configuration file: %d", config.parse_error());
			return PAM_SYSTEM_ERR;
		}

		if (config.get_bool("core", "disabled")) {
			howdy_log(LOG_INFO, "Skipped authentication, Howdy is disabled");
			return PAM_IGNORE;
		}

		// get all values from the config
		bool abort_if_ssh = config.get_bool("core", "abort_if_ssh");
		bool abort_if_lid_closed = config.get_bool("core", "abort_if_lid_closed");

		quiet = config.get_bool("core", "quiet");
		verbose = config.get_bool("core", "verbose");
		blank_lines = config.get_bool("core", "blank_lines");
		timeout_notice = config.get_bool("core", "timeout_notice");
		detection_notice = config.get_bool("core", "detection_notice");
		no_confirmation = config.get_bool("core", "no_confirmation");
		init_message = config.get_bool("core", "init_message");

		whitelist = split_string(config.get("core", "whitelist"), ',');
		blacklist = split_string(config.get("core", "blacklist"), ',');

		global_timeout = str_to_seconds(config.get_non_empty("core", "global_timeout"), "global timeout");

		face_auth = config.get_bool("face_authentication", "enable");
		max_face_auth_tries = config_tries(config.get_int("face_authentication", "max_tries"));
		std::optional<std::string> show_auth_popup = std::nullopt;

		fingerprint = config.get_bool("fingerprint", "enable");
		fingerprint_timeout = str_to_seconds(config.get_non_empty("fingerprint", "timeout"), "fingerprint timeout");
		max_fingerprint_tries = config_tries(config.get_int("fingerprint", "max_tries"));

		password = config.get_bool("password", "enable");
		max_password_tries = config_tries(config.get_int("password", "max_tries"));
		max_enter_tries = config_tries(config.get_int("password", "max_enter_tries"));
		bool password_nodelay = config.get_bool("password", "nodelay");
		bool use_first_pass = false;
		std::chrono::seconds password_delay = str_to_delay(config.get_non_empty("password", "delay"), "password delay");
		Workaround workaround = get_workaround(config.get_non_empty("core", "workaround"));

		std::vector<const char*> password_args;

		// parse the options passed to the module
		std::string arg;
		for (int i = 0; i < argc; i++) {
			if (argv[i] == nullptr) {
				continue;
			}

			arg = std::string(argv[i]);
			if (arg == "abort-if-ssh") {
				abort_if_ssh = true;
			} else if (arg.starts_with("abort-if-ssh=")) {
				abort_if_ssh = str_to_bool(arg.substr(13, arg.length()));
			} else if (arg == "abort-if-lid-closed") {
				abort_if_lid_closed = true;
			} else if (arg.starts_with("abort-if-lid-closed=")) {
				abort_if_lid_closed = str_to_bool(arg.substr(20, arg.length()));
			} else if (arg == "quiet") {
				quiet = true;
			} else if (arg.starts_with("quiet=")) {
				quiet = str_to_bool(arg.substr(6, arg.length()));
			} else if (arg == "verbose") {
				verbose = true;
			} else if (arg.starts_with("verbose=")) {
				verbose = str_to_bool(arg.substr(8, arg.length()));
			} else if (arg == "blank-lines") {
				blank_lines = true;
			} else if (arg.starts_with("blank-lines=")) {
				blank_lines = str_to_bool(arg.substr(12, arg.length()));
			} else if (arg == "timeout-notice") {
				timeout_notice = true;
			} else if (arg.starts_with("timeout-notice=")) {
				timeout_notice = str_to_bool(arg.substr(15, arg.length()));
			} else if (arg == "detection-notice") {
				detection_notice = true;
			} else if (arg.starts_with("detection-notice=")) {
				detection_notice = str_to_bool(arg.substr(17, arg.length()));
			} else if (arg == "no-confirmation") {
				no_confirmation = true;
			} else if (arg.starts_with("no-confirmation=")) {
				no_confirmation = str_to_bool(arg.substr(16, arg.length()));
			} else if (arg == "face-auth") {
				face_auth = true;
			} else if (arg.starts_with("face-auth=")) {
				face_auth = str_to_bool(arg.substr(10, arg.length()));
			} else if (arg == "fingerprint") {
				fingerprint = true;
			} else if (arg.starts_with("fingerprint=")) {
				fingerprint = str_to_bool(arg.substr(12, arg.length()));
			} else if (arg == "password") {
				password = true;
			} else if (arg.starts_with("password=")) {
				password = str_to_bool(arg.substr(9, arg.length()));
			} else if (arg == "password:nodelay") {
				password_nodelay = true;
			} else if (arg.starts_with("password:nodelay=")) {
				password_nodelay = str_to_bool(arg.substr(17, arg.length()));
			} else if (arg == "password:use_first_pass") {
				use_first_pass = true;
				password_args.push_back(argv[i] + 9);
			} else if (arg == "init-message") {
				init_message = true;
			} else if (arg.starts_with("init-message=")) {
				init_message = str_to_bool(arg.substr(13, arg.length()));
			} else if (arg == "face-auth:show-auth-popup") {
				show_auth_popup = std::optional<std::string>("show-auth-popup");
			} else if (arg.starts_with("face-auth:show-auth-popup=")) {
				show_auth_popup = std::optional<std::string>(arg.substr(10, arg.length()));
			} else if (arg.starts_with("global-timeout=")) {
				global_timeout = str_to_seconds(arg.substr(15, arg.length()), "global timeout");
			} else if (arg.starts_with("face-auth:timeout=")) {
				face_auth_timeout = std::optional<std::string>(arg.substr(10, arg.length()));
			} else if (arg.starts_with("fingerprint:timeout=")) {
				fingerprint_timeout = str_to_seconds(arg.substr(20, arg.length()), "fingerprint timeout");
			} else if (arg.starts_with("password:max-tries=")) {
				read_tries(arg.substr(19), max_password_tries);
			} else if (arg.starts_with("face-auth:max-tries=")) {
				read_tries(arg.substr(20), max_face_auth_tries);
			} else if (arg.starts_with("fingerprint:max-tries=")) {
				read_tries(arg.substr(22), max_fingerprint_tries);
			} else if (arg.starts_with("password:max-enter-tries=")) {
				read_tries(arg.substr(25), max_enter_tries);
			} else if (arg.starts_with("password:delay=")) {
				password_delay = str_to_delay(arg.substr(15, arg.length()), "password delay");
			} else if (arg.starts_with("workaround=")) {
				workaround = get_workaround(arg.substr(11, arg.length()));
			} else if (arg.starts_with("whitelist=")) {
				whitelist = split_string(arg.substr(10, arg.length()), ',');
			} else if (arg.starts_with("blacklist=")) {
				blacklist = split_string(arg.substr(10, arg.length()), ',');
			} else if (arg.starts_with("password:")) {
				// A pointer into the argument of PAM, which stays as long as the call (not into `arg`)
				password_args.push_back(argv[i] + 9);
			}
		}

		if (password_delay.count() < 1) {
			password_nodelay = true;
		}
		if (password_nodelay) {
			password_args.push_back("nodelay");
		}
		if (quiet) {
			verbose = false;
			blank_lines = false;
			detection_notice = false;
			no_confirmation = true;
		}
		password_args.shrink_to_fit();
		password = password && ask_auth_tok;

		// Range checks for timeouts and max-tries, those of a method that is off do not matter
		if (global_timeout.count() < 1) {
			howdy_log(LOG_ERR, "Global-timeout needs to be greater than 0 or -1");
			return PAM_SERVICE_ERR;
		}

		if (fingerprint && fingerprint_timeout.count() < 1) {
			howdy_log(LOG_ERR, "Timeout for fingerprint needs to be greater than 0 or -1");
			return PAM_SERVICE_ERR;
		}
		global_timeout = std::min(global_timeout, MAX_TIMEOUT);
		fingerprint_timeout = std::min<decltype(fingerprint_timeout)>(fingerprint_timeout, MAX_TIMEOUT);

		if (password && max_password_tries < 1) {
			howdy_log(LOG_ERR, "Max-tries for password need to be greater than 0 or -1");
			return PAM_SERVICE_ERR;
		}
		if (face_auth && max_face_auth_tries < 1) {
			howdy_log(LOG_ERR, "Max-tries for face-auth need to be greater than 0 or -1");
			return PAM_SERVICE_ERR;
		}
		if (fingerprint && max_fingerprint_tries < 1) {
			howdy_log(LOG_ERR, "Max-tries for fingerprinr need to be greater than 0 or -1");
			return PAM_SERVICE_ERR;
		}
		if (password && max_enter_tries < 1) {
			howdy_log(LOG_ERR, "Max-tries for enter need to be greater than 0 or -1");
			return PAM_SERVICE_ERR;
		}

		// The authenticators count their tries in an int, -1 (no limit) would be none at all there
		max_face_auth_tries = std::min<unsigned>(max_face_auth_tries, INT_MAX);
		max_fingerprint_tries = std::min<unsigned>(max_fingerprint_tries, INT_MAX);
		// (not for -1 and the other negative numbers, which no int holds and which are read as "no limit")
		if (password && max_enter_tries > MAX_ENTER_TRIES && max_enter_tries <= INT_MAX) {
			howdy_log(LOG_WARNING, "Max-tries for enter is %u, at most %u are used", max_enter_tries, MAX_ENTER_TRIES);
		}
		max_enter_tries = std::min(max_enter_tries, MAX_ENTER_TRIES);

		// The terminal and the signals are of the whole program: they are only touched when it runs at a terminal
		// (sudo, su), not when it asks in its own window, as the lock screen does
		at_terminal = terminal.attach();

		// use_first_pass: the password of a module before is tried once, without one none is asked for. libpam
		// only reads that option from the arguments of this module, so passing it on to pam_unix is not enough
		if (password && use_first_pass) {
			const void* token = nullptr;
			password = pam_get_item(pamh, PAM_AUTHTOK, &token) == PAM_SUCCESS && token != nullptr;
			max_password_tries = 1;
		}
		// Nothing is shown or ended for a prompt that does not come
		prompt = password && !use_first_pass;

		// Save the original terminal flags to they can be reset after password
		// Only for a prompt: putting them back discards what was typed ahead
		if (prompt) {
			terminal.save_flags();
		}

		pam_handle = pamh;
		// The keyring password only goes to a login that is meant to unlock a wallet, and that runs as root
		keyring = ask_auth_tok && geteuid() == 0 && split_string(config.get("core", "keyring_services"), ',').contains(service_name(pamh));
		// Get the username from PAM, needed to match correct face model
		pam_res = pam_get_user(pam_handle, const_cast<const char**>(&username), nullptr);
		if (pam_res != PAM_SUCCESS) {
			howdy_log(LOG_ERR, "Failed to get username");
			return pam_res;
		}

		// The detection with the environment only, in case the one of the login session does not work:
		/*
		if (abort_if_ssh && (checkenv("SSH_CONNECTION") || checkenv("SSH_CLIENT") || checkenv("SSH_TTY") || checkenv("SSHD_OPTS"))) {
			howdy_log(LOG_INFO, "Skipped authentication, SSH session detected");
			return PAM_IGNORE;
		}
		*/

		if (abort_if_ssh && is_remote_session(username)) {
			howdy_log(LOG_INFO, "Skipped authentication, remote session detected");
			return PAM_IGNORE;
		}

		if (abort_if_lid_closed) {
			glob_t glob_result;

			// Get any files containing lid state
			int return_value = glob("/proc/acpi/button/lid/*/state", 0, nullptr, &glob_result);

			// GLOB_NOMATCH means there is no lid, which is normal on desktops
			if (return_value != 0 && return_value != GLOB_NOMATCH) {
				howdy_log(LOG_ERR, "Failed to read files from glob: %d", return_value);
				if (errno != 0) {
					howdy_log(LOG_ERR, "Underlying error: %s (%d)", strerror(errno), errno);
				}
			} else {
				for (size_t i = 0; i < glob_result.gl_pathc; i++) {
					std::ifstream file(std::string(glob_result.gl_pathv[i]));
					std::string lid_state;
					std::getline(file, lid_state, static_cast<char>(file.eof()));

					if (lid_state.find("closed") != std::string::npos) {
						globfree(&glob_result);

						howdy_log(LOG_INFO, "Skipped authentication, closed lid detected");
						return PAM_IGNORE;
					}
				}
			}
			globfree(&glob_result);
		}

		if ((!whitelist.empty() && !whitelist.contains(std::string(username))) || blacklist.contains(std::string(username))) {
			return PAM_IGNORE;
		}

		// Will contain PAM conversation structure
		struct pam_conv* conv = nullptr;
		const void** conv_ptr = const_cast<const void**>(reinterpret_cast<void**>(&conv));

		// Retrieve the PAM conversation structure
		pam_res = pam_get_item(pam_handle, PAM_CONV, conv_ptr);
		if (pam_res != PAM_SUCCESS || conv == nullptr || conv->conv == nullptr) {
			howdy_log(LOG_ERR, "Failed to acquire conversation");
			return PAM_SYSTEM_ERR;
		}

		// Wrap the PAM conversation function in our own, easier function
		conv_function = [conv](int msg_type, const char* msg_str) -> int {
			const struct pam_message msg = {.msg_style = msg_type, .msg = msg_str};
			const struct pam_message* msgp = &msg;

			struct pam_response* resp = nullptr;
			const int result = conv->conv(1, &msgp, &resp, conv->appdata_ptr);
			// The answer is allocated by the program and belongs to the caller, nothing is asked for here
			if (result == PAM_SUCCESS && resp != nullptr) {
				free(resp->resp); // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory)
				free(resp);		  // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory)
			}
			return result;
		};

		sigset_t set;
		sigemptyset(&set);
		if (at_terminal) {
			sigaddset(&set, SIGINT);
			sigaddset(&set, SIGTERM);
			sigaddset(&set, SIGQUIT);
		}

		// Only for the time of the authentication: the thread is not ours, the signals would stay blocked
		// for the rest of its life, and the threads of the tasks (which have to inherit the mask) end here
		sigset_t previous_mask;
		pthread_sigmask(SIG_BLOCK, &set, &previous_mask);
		const SignalMaskRestorer restore_mask(previous_mask);
		/*
		 * -----------------------------------------------------------------------
		 * Dummy process to capture SIGINT/SIGTERM/SIGQUIT to terminate everything
		 * -----------------------------------------------------------------------
		 */
		optional_task<void> signal_task([&] {
			/*
			 * Make the thread asynchronously cancellable.
			 */
			pthread_setcancelstate(PTHREAD_CANCEL_ENABLE, nullptr);
			pthread_setcanceltype(PTHREAD_CANCEL_DEFERRED, nullptr);

			int sig = 0;
			sigwait(&set, &sig);

			received_signal = sig;
			{
				// With the mutex: the wait for the methods must not miss this between its check and its sleep
				std::unique_lock<std::mutex> lock(mutx);
				terminate = true;
				if (confirmation_type == ConfirmationType::Unset) {
					confirmation_type = ConfirmationType::Terminated;
				}
			}
			convar.notify_one();
			return;
		});
		if (at_terminal) {
			signal_task.activate();
		}

		// An application that does not run at a terminal can end the authentication too (a lock screen whose
		// user has pressed Escape): it puts an eventfd into the PAM environment, HOWDY_CANCEL_FD, and writes to
		// it. The environment of PAM is the application's, not the one of its process
		std::optional<std::jthread> cancel_watcher;
		if (const int cancel_fd = cancel_descriptor(pamh); cancel_fd >= 0) {
			cancel_watcher.emplace([this, cancel_fd](const std::stop_token& stop) {
				while (!stop.stop_requested()) {
					pollfd watched{cancel_fd, POLLIN, 0};
					if (poll(&watched, 1, static_cast<int>(DELAY_STEP.count())) <= 0) {
						continue;
					}
					// Taken, so that it does not end the next authentication of the application as well
					std::uint64_t value = 0;
					if ((watched.revents & POLLIN) == 0 || read(cancel_fd, &value, sizeof(value)) != sizeof(value)) {
						return;
					}
					howdy_log(LOG_INFO, "The application has ended the authentication");
					{
						std::unique_lock<std::mutex> lock(mutx);
						terminate = true;
						if (confirmation_type == ConfirmationType::Unset) {
							confirmation_type = ConfirmationType::Terminated;
						}
					}
					convar.notify_one();
					return;
				}
			});
		}

		// The only settings of a face authentication that are passed to the daemon, everything else comes
		// from the config file
		std::vector<char const*> args;
		if (show_auth_popup) {
			args.push_back((*show_auth_popup).data());
		}
		if (face_auth_timeout) {
			args.push_back((*face_auth_timeout).data());
		}

		/*
		 * ---------------------------------------------------------------
		 * Password task
		 * ---------------------------------------------------------------
		 */
		optional_task<int> pass_task([&]() -> int {
			/*
			 * Make the thread asynchronously cancellable.
			 */
			pthread_setcancelstate(PTHREAD_CANCEL_ENABLE, nullptr);
			pthread_setcanceltype(PTHREAD_CANCEL_DEFERRED, nullptr);

			auto* handle = dlopen(PAM_UNIX_PATH, RTLD_NOW);
			if (!handle) {
				howdy_log(LOG_ERR, "Could not load %s: %s", PAM_UNIX_PATH, dlerror());

				{
					std::unique_lock<std::mutex> lock(mutx);

					password_finished = true;
					password_status_code = PAM_AUTHINFO_UNAVAIL;
				}

				convar.notify_one();
				return PAM_AUTHINFO_UNAVAIL;
			}
			dlerror();

			int (*password_pam_sm)(pam_handle_t* pam_handle, int flags, int argc, const char** argv);
			*reinterpret_cast<void**>(&password_pam_sm) = dlsym(handle, "pam_sm_authenticate");

			const char* err = dlerror();
			if (err) {
				howdy_log(LOG_ERR, "Could not load passwort authentication function: %s", err);

				{
					std::unique_lock<std::mutex> lock(mutx);

					password_finished = true;
					password_status_code = PAM_AUTHINFO_UNAVAIL;
				}

				convar.notify_one();
				return PAM_AUTHINFO_UNAVAIL;
			}

			// A copy: the one in PAM is freed when the password is dropped, see restore_authtok()
			orig_authtok = copy_of_authtok();
			had_authtok = orig_authtok != nullptr;
			authtok_saved = true;

			int rc = 0;
			bool success = false;
			bool keep_running = true;
			bool terminated = terminate;
			unsigned int retries = 0;
			while (retries < max_password_tries && keep_running) {
				rc = password_pam_sm(pam_handle, flags, static_cast<int>(password_args.size()), password_args.data());

				success = (rc == PAM_SUCCESS);
				terminated = (rc == PAM_AUTHTOK_ERR || rc == PAM_CONV_ERR || terminate);
				keep_running = (!success && !terminate && confirmation_type == ConfirmationType::Unset);

				retries++;
				// Before the delay: the attempt has failed, also when another method wins during it
				if (keep_running) {
					howdy_log(
						LOG_ERR,
						"Password authentication failed "
						"(attempt %u/%s)",
						retries, tries_limit(max_password_tries).c_str());

					// The wrong password is not for the next try, and not for a module that comes after this one.
					// pam_set_item() overwrites and frees it. (The one of the last try stays, see
					// drop_wrong_password().) Without one pam_unix asks for it. One that was there before is
					// kept as a copy for that, see restore_authtok()
					if (retries < max_password_tries) {
						pam_set_item(pam_handle, PAM_AUTHTOK, nullptr);
					}
				}
				auto delay = password_nodelay || !prompt ? std::chrono::seconds(0) : password_delay;
				if ((rc == PAM_AUTHTOK_ERR || rc == PAM_CONV_ERR) && retries < max_password_tries) {
					delay = std::max<std::chrono::seconds>(delay, NO_ANSWER_DELAY);
				}
				if (keep_running && delay.count() > 0) {
					// In small steps: another method may succeed during the delay, the password is not asked
					// for again then
					const auto delay_end = std::chrono::steady_clock::now() + delay;
					while (keep_running && std::chrono::steady_clock::now() < delay_end) {
						std::this_thread::sleep_for(DELAY_STEP);
						keep_running = !terminate && confirmation_type == ConfirmationType::Unset;
					}
				}
				if (keep_running && prompt) {
					if (retries > 1 && blank_lines) {
						conv_function(PAM_TEXT_INFO, "");
					}
					if (retries < max_password_tries) {
						conv_function(PAM_ERROR_MSG, S("Password authentication failed, please try again"));
					} else {
						conv_function(PAM_ERROR_MSG, S("Password authentication failed"));
					}
				}
			}

			// The password that is there is the right one, it stays: the copy of the one from before is wiped
			if (success) {
				wipe_orig_authtok();
			}

			{
				std::unique_lock<std::mutex> lock(mutx);

				password_finished = true;
				password_success = success;
				password_status_code = rc;

				if (confirmation_type == ConfirmationType::Unset) {
					if (success) {
						confirmation_type = ConfirmationType::Password;
					} else if (terminated) {
						confirmation_type = ConfirmationType::Terminated;
					}
				}
			}

			convar.notify_one();
			return rc;
		});
		pass_task_ptr = &pass_task;

		/*
		 * ---------------------------------------------------------------
		 * Howdy task
		 * ---------------------------------------------------------------
		 */
		auto face_authenticator = std::make_shared<FaceAuthenticator>(username, args);
		optional_task<int> howdy_task([&]() -> int {
			// The daemon looks for the face, so the user has a face model
			const auto on_scanning = [this] {
				{
					std::unique_lock<std::mutex> lock(mutx);
					face_availability = Availability::Available;
				}
				convar.notify_one();
			};
			FaceAuthenticator::Result rc = face_authenticator->authenticate(conv_function, on_scanning, static_cast<int>(max_face_auth_tries), timeout_notice);

			// A daemon that is lost is the failure of this method, the others go on. Only a cancel (another method
			// won, a password was typed) or a signal ends the authentication.
			bool terminated = (rc == FaceAuthenticator::Result::Cancelled || terminate);

			{
				std::unique_lock<std::mutex> lock(mutx);

				howdy_finished = true;
				// Without a scan there was nothing to look for
				if (face_availability == Availability::Unknown) {
					face_availability = (rc == FaceAuthenticator::Result::Success) ? Availability::Available : Availability::Unavailable;
				}
				howdy_success = (rc == FaceAuthenticator::Result::Success);
				howdy_status_code = face_auth_result_to_pam_result(rc);

				if (confirmation_type == ConfirmationType::Unset) {
					if (howdy_success) {
						confirmation_type = ConfirmationType::Howdy;
					} else if (terminated) {
						confirmation_type = ConfirmationType::Terminated;
					}
				}
			}
			convar.notify_one();
			return howdy_status_code;
		});
		howdy_task_ptr = &howdy_task;

		/*
		 * ---------------------------------------------------------------
		 * Fingerprint task
		 * ---------------------------------------------------------------
		 */
		auto fingerprint_authenticator = std::make_shared<FprintdAuthenticator>(username, conv_function);
		optional_task<int> fingerprint_task([&]() -> int {
			// fprintd waits for the finger, so the user has enrolled fingerprints and there is a reader
			const auto on_scanning = [this] {
				{
					std::unique_lock<std::mutex> lock(mutx);
					fingerprint_availability = Availability::Available;
				}
				convar.notify_one();
			};
			FprintdAuthenticator::Result rc =
				fingerprint_authenticator->authenticate(fingerprint_timeout, detection_notice, on_scanning, static_cast<int>(max_fingerprint_tries));

			// fprintd that is lost (the reader was reset) is the failure of this method, the others go on
			bool terminated = (rc == FprintdAuthenticator::Result::Cancelled || terminate);

			bool timed_out = false;
			{
				std::unique_lock<std::mutex> lock(mutx);

				fingerprint_finished = true;
				// Without a scan there was nothing to touch
				if (fingerprint_availability == Availability::Unknown) {
					fingerprint_availability = (rc == FprintdAuthenticator::Result::Success) ? Availability::Available : Availability::Unavailable;
				}
				fingerprint_success = (rc == FprintdAuthenticator::Result::Success);
				fingerprint_status_code = fingerprint_result_to_pam_result(rc);

				if (confirmation_type == ConfirmationType::Unset) {
					if (fingerprint_success) {
						confirmation_type = ConfirmationType::Fingerprint;
					} else if (terminated) {
						confirmation_type = ConfirmationType::Terminated;
					} else if (rc == FprintdAuthenticator::Result::Timeout && timeout_notice) {
						timed_out = true;
					}
				}
			}

			convar.notify_one();
			// Without the mutex: the conversation of the program may wait, the other methods must not
			if (timed_out) {
				conv_function(PAM_ERROR_MSG, S("Fingerprint authentication timeout reached"));
			}
			return fingerprint_status_code;
		});
		fingerprint_task_ptr = &fingerprint_task;

		/*
		 * ---------------------------------------------------------------
		 * EnterDevice
		 * ---------------------------------------------------------------
		 */
		if (workaround == Workaround::Input && prompt && euidaccess("/dev/uinput", W_OK | R_OK) == 0) {
			try {
				enter_device.emplace();
			} catch (const std::runtime_error& err) {
				// Without it the user has to press enter, see workaround_function()
				howdy_log(LOG_WARNING, "Failed to create the device for the enter press: %s", err.what());
			}
		}

		do_auth();

		signal_task.stop(true);

		// What has ended the wait, read before the methods are cancelled: a method that is cancelled says so, and
		// that is not an end of the authentication by itself (after the global timeout). A signal ends it also
		// when a method has won before: it was taken from the program, which has to get it back
		const ConfirmationType decided = received_signal != 0 ? ConfirmationType::Terminated : confirmation_type.load();

		face_authenticator->cancel();
		fingerprint_authenticator->cancel();

		switch (decided) {
			/*
			 * ---------------------------------------------------------------
			 * Fingerprint authenticated first
			 * ---------------------------------------------------------------
			 */
			case ConfirmationType::Fingerprint: {
				/**
				 * terminate all sub tasks
				 */
				// The prompt first: a thread of a method may be waiting for it with its message, in a program whose
				// conversation answers one call at a time
				workaround_function(workaround);
				drop_wrong_password();
				howdy_task.stop(false);
				fingerprint_task.stop(false);

				return authenticated(
					fingerprint_task.get(), "Authenticated with fingerprint", translate_with_name("Fingerprint authenticated as {}", username), blank_lines);
			}

			/*
			 * ---------------------------------------------------------------
			 * Howdy authenticated first
			 * ---------------------------------------------------------------
			 */
			case ConfirmationType::Howdy: {
				/**
				 * terminate all sub tasks
				 */
				// The prompt first: a thread of a method may be waiting for it with its message, in a program whose
				// conversation answers one call at a time
				workaround_function(workaround);
				drop_wrong_password();
				howdy_task.stop(false);
				fingerprint_task.stop(false);

				return authenticated(
					howdy_task.get(), "Authenticated with face authentication", translate_with_name("Face authenticated as {}", username), blank_lines);
			}

			/*
			 * ---------------------------------------------------------------
			 * Password authenticated first
			 * ---------------------------------------------------------------
			 */
			case ConfirmationType::Password: {
				/**
				 * terminate all sub tasks
				 */
				pass_task.stop(false);
				howdy_task.stop(false);
				fingerprint_task.stop(false);

				return authenticated(pass_task.get(), "Authenticated with password", translate_with_name("Password authenticated as {}", username), false);
			}

			/*
			 * ---------------------------------------------------------------
			 * Authentication was terminated
			 * ---------------------------------------------------------------
			 */
			case ConfirmationType::Terminated: {
				/**
				 * terminate all sub tasks
				 */
				// The prompt first: a thread of a method may be waiting for it with its message, in a program whose
				// conversation answers one call at a time
				workaround_function(Workaround::Native);
				howdy_task.stop(false);
				fingerprint_task.stop(false);

				// Give the signal back to the program, the one that was sent: it is delivered when the signals
				// are unblocked again, on the return. A method that is cancelled or lost (fprintd or the daemon of
				// the face went away) is no signal, the program must not get one: it would end the lock screen.
				if (received_signal != 0) {
					raise(received_signal.load());
				}
				return PAM_CONV_ERR;
			}

			default: break;
		}

		/*
		 * ---------------------------------------------------------------
		 * NO AUTHENTICATION SUCCEEDED
		 * ---------------------------------------------------------------
		 */

		/*
		 * At this point all available authentication mechanisms have
		 * finished unsuccessfully.
		 */

		// Only a prompt is ended by force, a check of a password without one is waited for
		pass_task.stop(timeouted && prompt);
		// The prompt was ended by force
		if (timeouted) {
			terminal.restore_flags();
		}
		howdy_task.stop(false);
		// cancel() was called above, the thread of the fingerprint ends by itself and puts the reader back
		fingerprint_task.stop(false);

		// For the modules after this one, as it was
		restore_authtok();

		// All tasks are over
		return failure_status();
	}

  private:
	// The descriptor of HOWDY_CANCEL_FD in the environment of PAM, -1 without one
	static int cancel_descriptor(pam_handle_t* pamh) {
		const char* text = pam_getenv(pamh, "HOWDY_CANCEL_FD");
		if (text == nullptr) {
			return -1;
		}
		const std::string_view value(text);
		int fd = -1;
		const auto result = std::from_chars(value.data(), value.data() + value.size(), fd);
		return result.ec == std::errc() && result.ptr == value.data() + value.size() && fd >= 0 ? fd : -1;
	}

	// What the application has written after an earlier authentication had ended is not meant for this one
	static void discard_old_cancel(pam_handle_t* pamh) {
		const int fd = cancel_descriptor(pamh);
		if (fd < 0) {
			return;
		}
		pollfd watched{fd, POLLIN, 0};
		std::uint64_t value = 0;
		if (poll(&watched, 1, 0) > 0 && (watched.revents & POLLIN) != 0 && read(fd, &value, sizeof(value)) == sizeof(value)) {
			howdy_log(LOG_DEBUG, "Discarded an end of an earlier authentication in HOWDY_CANCEL_FD");
		}
	}

	// The start of the authentication, the wait for the answers of the methods counts from here
	std::chrono::steady_clock::time_point auth_started;

	Terminal terminal;
	// The program runs at a terminal: the signals of a Ctrl+C are taken
	bool at_terminal{};

	std::mutex mutx;
	std::condition_variable convar;

	std::set<std::string> whitelist;
	std::set<std::string> blacklist;

	unsigned int max_password_tries{};
	unsigned int max_face_auth_tries{};
	unsigned int max_fingerprint_tries{};
	unsigned int max_enter_tries{};

	bool quiet{};
	bool verbose{};
	bool blank_lines{};
	bool timeout_notice{};
	bool detection_notice{};
	bool no_confirmation{};
	bool init_message{};

	std::chrono::seconds global_timeout{};

	bool face_auth{};
	std::optional<std::string> face_auth_timeout = std::nullopt;

	bool fingerprint{};
	std::chrono::seconds fingerprint_timeout{};

	bool password{};
	// The password is asked for, not only checked as it is there (password:use_first_pass)
	bool prompt{};

	std::function<int(int, const char*)> conv_function;

	char* username = nullptr;

	char* orig_authtok = nullptr;
	// The password task has started to ask, orig_authtok is a copy of the password that was there before
	bool authtok_saved = false;
	// There was a password before, also after the copy was wiped
	bool had_authtok = false;
	// Whether a stored wallet password is handed on after a success, see hand_on_keyring_secret()
	bool keyring = false;
	pam_handle_t* pam_handle = nullptr;
	// Written with the mutex, also read without it
	std::atomic<ConfirmationType> confirmation_type{ConfirmationType::Unset};
	std::optional<EnterDevice> enter_device = std::nullopt;

	/**
	 * ---------------------------------------------------------------
	 * Authentication state
	 * ---------------------------------------------------------------
	 */
	int pam_res = PAM_IGNORE;
	// Read by the loops of the tasks without the mutex
	std::atomic<bool> terminate{false};
	// The signal that ended the authentication (SIGINT, SIGTERM or SIGQUIT), 0 if it was not one
	std::atomic<int> received_signal{0};

	bool howdy_finished = false;
	// Whether a method looks for the user (face model, enrolled fingerprints and a reader are
	// there) or has said that it can not be used, set by the tasks of the methods
	Availability face_availability = Availability::Unknown;
	Availability fingerprint_availability = Availability::Unknown;
	bool howdy_success = false;

	bool fingerprint_finished = false;
	bool fingerprint_success = false;

	bool password_finished = false;
	bool password_success = false;

	int howdy_status_code = PAM_AUTH_ERR;
	int fingerprint_status_code = PAM_AUTH_ERR;
	int password_status_code = PAM_AUTH_ERR;

	/**
	 * ---------------------------------------------------------------
	 * Parallel tasks
	 * ---------------------------------------------------------------
	 */
	optional_task<int>* howdy_task_ptr = nullptr;
	optional_task<int>* pass_task_ptr = nullptr;
	optional_task<int>* fingerprint_task_ptr = nullptr;
	bool timeouted = false;

	/**
	 * What follows a method that has authenticated: the log, the password of the wallet and the message for the user
	 * @param	status		What the method returned
	 * @param	log_text	For the log, which says how the authentication went even with quiet
	 * @param	message		Tells the user who has authenticated, unless there is no_confirmation
	 * @param	blank_line	Whether an empty line comes before the message
	 * @return				The status, unchanged
	 */
	int authenticated(int status, const char* log_text, const std::string& message, bool blank_line) {
		if (status != PAM_SUCCESS) {
			return status;
		}

		howdy_log(LOG_INFO, "%s", log_text);
		// Also with a password of Howdy: the one of the wallet may be another one than the one that was typed
		if (keyring) {
			hand_on_keyring_secret(pam_handle, username);
		}
		if (!no_confirmation) {
			if (blank_line) {
				conv_function(PAM_TEXT_INFO, "");
			}
			conv_function(PAM_TEXT_INFO, message.c_str());
		}

		return PAM_SUCCESS;
	}

	/**
	 * What the module returns when no method has succeeded, by what says the most, not by which method ended
	 * first: the result of a password with a failed attempt, the user has typed it on purpose. Then
	 * PAM_MAXTRIES if the face or the fingerprint has used up its tries, then their other failed attempts.
	 * PAM_CONV_ERR (an error of a method, a daemon that is not there) only if no method has a failed attempt,
	 * so that it does not hide a wrong password. PAM_AUTHINFO_UNAVAIL only if none of the methods can be used
	 * for the user: the lock screen does not ask a module that says so again until the screen is locked the
	 * next time. After the global timeout neither of the two: it is a failed attempt, also when a method that
	 * was cancelled still says so.
	 */
	int failure_status() {
		struct Method {
			bool enabled;
			bool finished;
			int status;
		};
		// Of the same rank the one that is first counts
		const std::array<Method, 3> methods{{
			{password, password_finished, password_status_code},
			{face_auth, howdy_finished, howdy_status_code},
			{fingerprint, fingerprint_finished, fingerprint_status_code},
		}};

		bool unavailable = false;
		bool unanswered = false;
		bool error = false;
		std::optional<int> attempt;
		for (const auto& method : methods) {
			if (!method.enabled) {
				continue;
			}
			if (!method.finished) {
				unanswered = true;
			} else if (method.status == PAM_AUTHINFO_UNAVAIL) {
				unavailable = true;
			} else if (method.status == PAM_CONV_ERR) {
				error = true;
			} else if (&method == &methods.front()) {
				// The password
				return method.status;
			} else if (!attempt.has_value() || method.status == PAM_MAXTRIES) {
				attempt = method.status;
			}
		}

		if (attempt.has_value()) {
			return *attempt;
		}
		if (timeouted) {
			return PAM_AUTH_ERR;
		}
		if (error) {
			return PAM_CONV_ERR;
		}
		return unavailable && !unanswered ? PAM_AUTHINFO_UNAVAIL : PAM_AUTH_ERR;
	}

	/**
	 * What a method says about whether it can be used: waits for the answer until the authentication is
	 * done, at the latest until the global timeout, and with `bounded` until AVAILABILITY_WAIT after the
	 * start (Unknown then).
	 */
	Availability wait_for_answer(bool enabled, const Availability& state, bool bounded) {
		if (!enabled) {
			return Availability::Unavailable;
		}
		std::unique_lock<std::mutex> lock(mutx);
		const auto answered = [this, &state] { return state != Availability::Unknown || terminate || confirmation_type != ConfirmationType::Unset; };
		const auto wait = bounded ? std::min<std::chrono::milliseconds>(AVAILABILITY_WAIT, global_timeout) : std::chrono::milliseconds(global_timeout);
		convar.wait_until(lock, auth_started + wait, answered);
		return state;
	}

	/**
	 * Whether a method can be used for the user. A method answers at once whether it can (a face model,
	 * enrolled fingerprints and a reader are there), only what can be used is announced. Each method is
	 * waited for on its own, until AVAILABILITY_WAIT after the start, so that a slow method holds back only
	 * the messages that come after its own. A method that does not answer in time is not announced: the
	 * face waits for a daemon that is still starting (after a restart, say) or loading its models, and a user
	 * without a face model would be told to look into the camera before the daemon says that there is nothing
	 * to look for.
	 * The notices of a method come when it answers, so a slow one is announced then. Without detection_notice
	 * the start message names a slow face then.
	 */
	bool method_available(bool enabled, const Availability& state) {
		return wait_for_answer(enabled, state, true) == Availability::Available;
	}

	void print_init_message() {
		const auto face_state = wait_for_answer(face_auth, face_availability, true);
		const bool face_available = face_state == Availability::Available;
		const bool fingerprint_available = method_available(fingerprint, fingerprint_availability);
		// The wait ends when the authentication is done, a method that did not answer is not announced then
		if (terminate || confirmation_type != ConfirmationType::Unset) {
			return;
		}
		if (face_available && fingerprint_available) {
			conv_function(PAM_TEXT_INFO, S("Place your finger on the fingerprint reader\nOr look directly into the camera"));
		} else if (fingerprint_available) {
			conv_function(PAM_TEXT_INFO, S("Place your finger on the fingerprint reader"));
		} else if (face_available) {
			conv_function(PAM_TEXT_INFO, S("Look directly into the camera"));
		}
		// The face answers only once its models are loaded and its camera is open. Without the detection
		// notices nothing else names it when that takes longer
		if (face_state == Availability::Unknown && !detection_notice && wait_for_answer(face_auth, face_availability, false) == Availability::Available &&
			!terminate && confirmation_type == ConfirmationType::Unset) {
			conv_function(PAM_TEXT_INFO, S("Look directly into the camera"));
		}
	}

	/**
	 * The notices of the methods that can be used, in this order, each one when its own method has answered.
	 * A method that has not answered after AVAILABILITY_WAIT is announced after the others, when it does.
	 */
	void print_detection_notices() {
		// The blank lines set the messages of the methods apart from the password prompt. Without a message there
		// is nothing to set apart, and they would come before the prompt, which the password task prints at the
		// same time.
		bool separated = false;
		const auto separate = [this, &separated] {
			if (!separated && prompt && blank_lines) {
				conv_function(PAM_TEXT_INFO, "");
				conv_function(PAM_TEXT_INFO, "");
			}
			separated = true;
		};

		// The wait for an answer ends when the authentication is done, a method that did not answer is not announced then
		const auto done = [this] { return terminate || confirmation_type != ConfirmationType::Unset; };

		// A blank line between two notices, whichever comes first (a slow method comes last)
		bool announced = false;
		const auto set_apart = [&] {
			separate();
			if (announced && blank_lines) {
				conv_function(PAM_TEXT_INFO, "");
			}
			announced = true;
		};
		const auto announce_face = [&] {
			set_apart();
			if (verbose) {
				conv_function(PAM_TEXT_INFO, S("Facial authentication..."));
			}
			conv_function(PAM_TEXT_INFO, S("Please look directly into the camera"));
		};
		const auto announce_fingerprint = [&] {
			set_apart();
			if (verbose) {
				conv_function(PAM_TEXT_INFO, S("Fingerprint authentication..."));
			}
			// For the first attempt, so that it comes in this order. The authenticator says it for the next ones.
			conv_function(PAM_TEXT_INFO, S("Place your finger on the fingerprint reader"));
		};

		auto face_state = wait_for_answer(face_auth, face_availability, true);
		if (face_state == Availability::Available && !done()) {
			announce_face();
		}
		auto fingerprint_state = wait_for_answer(fingerprint, fingerprint_availability, true);
		if (fingerprint_state == Availability::Available && !done()) {
			announce_fingerprint();
		}

		// A method that has not answered in time (the daemon of the face is still starting after a
		// restart) is announced when it does, if it can be used: without a face model there is nothing to say.
		// This does not wait for good: the method answers when its task ends (Unavailable at the latest, after
		// the 20 seconds the face waits for its daemon), a success or an end of the authentication ends the wait,
		// and so does the global timeout.
		if (face_state == Availability::Unknown) {
			face_state = wait_for_answer(face_auth, face_availability, false);
			if (face_state == Availability::Available && !done()) {
				announce_face();
			}
		}
		if (fingerprint_state == Availability::Unknown) {
			fingerprint_state = wait_for_answer(fingerprint, fingerprint_availability, false);
			if (fingerprint_state == Availability::Available && !done()) {
				announce_fingerprint();
			}
		}
	}

	/**
	 * Start the authentication process with the selected modules and
	 * wait for a result
	 */
	void do_auth() {
		auth_started = std::chrono::steady_clock::now();
		if (fingerprint) {
			fingerprint_task_ptr->activate();
		}

		if (terminate || confirmation_type != ConfirmationType::Unset) {
			return;
		}
		if (face_auth) {
			howdy_task_ptr->activate();
		}

		if (terminate || confirmation_type != ConfirmationType::Unset) {
			return;
		}
		if (password) {
			pass_task_ptr->activate();
		}

		if (terminate || confirmation_type != ConfirmationType::Unset) {
			return;
		}

		// A method may answer before the password prompt is there, its messages would come first then
		if (prompt && (init_message || detection_notice || blank_lines)) {
			std::unique_lock<std::mutex> lock(mutx);
			convar.wait_until(lock, auth_started + PROMPT_WAIT, [this] { return terminate || confirmation_type != ConfirmationType::Unset; });
		}

		if (terminate || confirmation_type != ConfirmationType::Unset) {
			return;
		}

		if (init_message) {
			print_init_message();
		}

		if (terminate || confirmation_type != ConfirmationType::Unset) {
			return;
		}
		if (detection_notice) {
			print_detection_notices();
		} else if (prompt && blank_lines && (method_available(face_auth, face_availability) || method_available(fingerprint, fingerprint_availability))) {
			conv_function(PAM_TEXT_INFO, "");
		}

		if (!terminate && confirmation_type == ConfirmationType::Unset) {
			std::unique_lock<std::mutex> lock(mutx);

			// Counted from the start, the waits for the notices above are part of it
			timeouted = !convar.wait_until(lock, auth_started + global_timeout, [&]() -> bool {
				/*
				 * One option authenticated successfully
				 */
				if (confirmation_type != ConfirmationType::Unset) {
					return true;
				}

				/*
				 * If every available authentication method has finished
				 * unsuccessfully, we also need to leave the wait.
				 */
				return (!face_auth || howdy_finished) && (!fingerprint || fingerprint_finished) && (!password || password_finished);
			});
		}
	}

	/**
	 * Another method has authenticated: a password that was typed and not accepted (also the empty one of the
	 * Enter that ends the prompt) is not for the modules after this one. Only after the password task has ended.
	 */
	void drop_wrong_password() {
		if (authtok_saved && !had_authtok && !password_success) {
			pam_set_item(pam_handle, PAM_AUTHTOK, nullptr);
		}
	}

	/**
	 * Puts the password back that was there before the password task, one that was typed since is wiped.
	 * Only after the password task has ended.
	 */
	void restore_authtok() {
		if (orig_authtok == nullptr) {
			return;
		}
		// Overwrites and frees what is there now, a password that was typed
		const char* current = nullptr;
		if (pam_get_item(pam_handle, PAM_AUTHTOK, reinterpret_cast<const void**>(&current)) != PAM_SUCCESS || current == nullptr ||
			strcmp(current, orig_authtok) != 0) {
			pam_set_item(pam_handle, PAM_AUTHTOK, orig_authtok);
		}
		wipe_orig_authtok();
	}

	/**
	 * A copy of the password that PAM has now, nullptr if there is none
	 */
	[[nodiscard]] char* copy_of_authtok() const {
		const char* current = nullptr;
		if (pam_get_item(pam_handle, PAM_AUTHTOK, reinterpret_cast<const void**>(&current)) != PAM_SUCCESS || current == nullptr) {
			return nullptr;
		}
		return strdup(current);
	}

	void wipe_orig_authtok() {
		if (orig_authtok != nullptr) {
			explicit_bzero(orig_authtok, strlen(orig_authtok));
			free(orig_authtok); // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory)
			orig_authtok = nullptr;
		}
	}

	// Presses Enter until the password task has ended, up to max_enter_tries times, and tells the user if that
	// did not end it
	void end_prompt_with_enter() {
		if (!enter_device.has_value()) {
			howdy_log(LOG_WARNING, "No device to send the enter press with: no access to /dev/uinput, or it could not be created");
			conv_function(
				PAM_ERROR_MSG, S("Could not send Enter press, waiting for user "
								 "to press it instead"));
			return;
		}
		try {
			bool ended = false;
			for (unsigned int sent = 0; sent < max_enter_tries && !ended; sent++) {
				enter_device.value().send_enter_press();
				ended = pass_task_ptr->wait(DEFAULT_ENTER_TIMEOUT) != std::future_status::timeout;
			}

			if (!ended) {
				howdy_log(LOG_WARNING, "Failed to send enter input before the retries limit");
				conv_function(
					PAM_ERROR_MSG, S("Failed to send Enter press before the "
									 "retries limit, waiting for user to press it instead"));
			}
		} catch (std::runtime_error& err) {
			howdy_log(LOG_WARNING, "Failed to send enter input: %s", err.what());
			conv_function(
				PAM_ERROR_MSG, S("Failed to send Enter press, waiting for user "
								 "to press it instead"));
		}
	}

	/**
	 * Workaround function for the password prompt
	 * @param	workaround		Workaround method to use
	 */
	void workaround_function(const Workaround& workaround) {
		// We want to stop the password prompt, either by canceling the thread when
		// workaround is set to "native", or by emulating "Enter" input with
		// "input"
		switch (workaround) {
			// UNSAFE: We cancel the thread using pthread, pam_get_authtok seems to be
			// a cancellation point
			// Without a prompt the check of the password is waited for
			case Workaround::Native: pass_task_ptr->stop(prompt); break;
			case Workaround::Input:
				// Only for a prompt that is open: an Enter without one goes to whatever has the focus. A task that
				// waits after a wrong password ends by itself, it is given the time for that. pam_unix does not tell
				// whether it still asks: while it checks a password that was sent, for longer than this, an Enter is
				// pressed without a prompt.
				if (prompt && pass_task_ptr->active() && pass_task_ptr->wait(2 * DELAY_STEP) == std::future_status::timeout) {
					end_prompt_with_enter();
				}
				[[fallthrough]];
			// No automated workaround, the user has to press enter themselves
			case Workaround::Off:
				// We stop the thread (will block until the enter key is pressed if the
				// input wasn't focused or if the uinput device failed to send keypress)
				pass_task_ptr->stop(false);
			default: break;
		}

		// reset the terminal flags, so input does not stay hidden for example
		terminal.restore_flags();
		restore_authtok();
	}
};

inline int identify(pam_handle_t* pamh, int flags, int argc, const char** argv, bool ask_auth_tok) {
	Authentication authentication;
	return authentication.run(pamh, flags, argc, argv, ask_auth_tok);
}

// Called by PAM when a user needs to be authenticated, for example by running
// the sudo command
PAM_EXTERN int pam_sm_authenticate(pam_handle_t* pamh, int flags, int argc, const char** argv) {
	return identify(pamh, flags, argc, argv, true);
}

// Called by PAM when a session is started, such as by the su command
PAM_EXTERN auto pam_sm_open_session(pam_handle_t* pamh, int flags, int argc, const char** argv) -> int {
	return identify(pamh, flags, argc, argv, false);
}

// The functions below are required by PAM, but not needed in this module
PAM_EXTERN auto pam_sm_acct_mgmt(pam_handle_t* pamh, int flags, int argc, const char** argv) -> int {
	return PAM_IGNORE;
}
PAM_EXTERN auto pam_sm_close_session(pam_handle_t* pamh, int flags, int argc, const char** argv) -> int {
	return PAM_IGNORE;
}
PAM_EXTERN auto pam_sm_chauthtok(pam_handle_t* pamh, int flags, int argc, const char** argv) -> int {
	return PAM_IGNORE;
}
PAM_EXTERN auto pam_sm_setcred(pam_handle_t* pamh, int flags, int argc, const char** argv) -> int {
	return PAM_IGNORE;
}
