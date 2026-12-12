// howdy keyring: the password of the wallet or keyring that is unlocked after the face was recognized

#include <array>
#include <cerrno>
#include <csignal>
#include <cstddef>
#include <cstring>
#include <iostream>
#include <optional>
#include <string>

#include <sys/mman.h>
#include <sys/prctl.h>
#include <termios.h>
#include <unistd.h>

#include "cli.hh"
#include "credentials.hh"
#include "management_client.hh"
#include "util.hh"

namespace howdy::cli {

namespace {

// The terminal as it was, for the signal handler, which gets no argument of its own
termios shown{}; // NOLINT(cppcoreguidelines-avoid-non-const-global-variables)

// Puts the echo back before the signal ends the program
void show_and_end(int signal) {
	tcsetattr(STDIN_FILENO, TCSAFLUSH, &shown);
	[[maybe_unused]] const ssize_t written = write(STDOUT_FILENO, "\n", 1);
	// The handler is gone by now (SA_RESETHAND)
	raise(signal);
}

// While one of these exists a signal that ends the program does not leave the echo off
class EchoGuard {
  public:
	EchoGuard() {
		struct sigaction action{};
		action.sa_handler = show_and_end;
		action.sa_flags = static_cast<int>(SA_RESETHAND);
		for (std::size_t i = 0; i < SIGNALS.size(); ++i) {
			sigaction(SIGNALS[i], nullptr, &previous_[i]);
			// An ignored one stays ignored
			if (previous_[i].sa_handler != SIG_IGN) {
				sigaction(SIGNALS[i], &action, nullptr);
			}
		}
	}

	~EchoGuard() {
		for (std::size_t i = 0; i < SIGNALS.size(); ++i) {
			sigaction(SIGNALS[i], &previous_[i], nullptr);
		}
	}

	EchoGuard(const EchoGuard&) = delete;
	EchoGuard& operator=(const EchoGuard&) = delete;
	EchoGuard(EchoGuard&&) = delete;
	EchoGuard& operator=(EchoGuard&&) = delete;

  private:
	static constexpr std::array<int, 4> SIGNALS{SIGINT, SIGQUIT, SIGTERM, SIGHUP};
	std::array<struct sigaction, SIGNALS.size()> previous_{};
};

// The password in a buffer of its own, which is not written to swap and is wiped when it goes out of scope. There
// is no copy in a stream or a string
class Password {
  public:
	Password() {
		// (Not unlocked again: another one can be on the same page, and the program ends soon)
		mlock(text_.data(), text_.size());
	}
	~Password() {
		explicit_bzero(text_.data(), text_.size());
	}
	Password(const Password&) = delete;
	Password& operator=(const Password&) = delete;
	Password(Password&&) = delete;
	Password& operator=(Password&&) = delete;

	// One line of stdin, without its end. Read a byte at a time, so that nothing of it lands anywhere else
	void read_line() {
		std::size_t length = 0;
		char character = 0;
		for (;;) {
			const ssize_t count = read(STDIN_FILENO, &character, 1);
			if (count < 0 && errno == EINTR) {
				continue;
			}
			// What was read up to here is not the whole password
			if (count < 0) {
				explicit_bzero(&character, sizeof(character));
				throw CliError(S("Could not read the password"));
			}
			if (count == 0 || character == '\n') {
				break;
			}
			// A null byte would cut the password off
			if (character == '\0') {
				throw CliError(S("The password must not contain a null byte"));
			}
			// The rest of the line is read all the same, the next one is not a part of this password
			if (length < MAX_KEYRING_SECRET) {
				text_[length] = character;
			}
			++length;
		}
		explicit_bzero(&character, sizeof(character));
		// Never a shortened one
		if (length > MAX_KEYRING_SECRET) {
			throw CliError(std::string(S("The password is too long, the limit in bytes is ")) + std::to_string(MAX_KEYRING_SECRET));
		}
		text_[length] = '\0';
	}

	[[nodiscard]] const char* text() const {
		return text_.data();
	}

  private:
	std::array<char, MAX_KEYRING_SECRET + 1> text_{};
};

// Hides what is typed at the terminal for as long as it lives. Switched once for both passwords: switching
// throws away what has come in, and between them the second one would be shown
class HiddenInput {
  public:
	HiddenInput() {
		if (tcgetattr(STDIN_FILENO, &shown) == 0) {
			guard_.emplace();
			termios silent = shown;
			silent.c_lflag &= ~static_cast<tcflag_t>(ECHO);
			hidden_ = tcsetattr(STDIN_FILENO, TCSAFLUSH, &silent) == 0;
		}
		// Without that the password would be on the screen
		if (!hidden_) {
			throw CliError(S("Could not hide the input of the terminal"));
		}
	}
	// The echo is put back also for a password that is refused
	~HiddenInput() {
		tcsetattr(STDIN_FILENO, TCSAFLUSH, &shown);
	}
	HiddenInput(const HiddenInput&) = delete;
	HiddenInput& operator=(const HiddenInput&) = delete;
	HiddenInput(HiddenInput&&) = delete;
	HiddenInput& operator=(HiddenInput&&) = delete;

  private:
	std::optional<EchoGuard> guard_;
	bool hidden_ = false;
};

// A line from stdin, asked for if that is a terminal, which has to be hidden then. Empty on EOF
void read_password(const char* prompt, Password& password) {
	const bool terminal = isatty(STDIN_FILENO) != 0;
	if (terminal) {
		// To stderr, seen also if the output goes into a file
		std::cerr << prompt << std::flush;
	}
	// The end of the line was not shown either
	const auto end_line = [terminal] {
		if (terminal) {
			std::cerr << '\n';
		}
	};
	try {
		password.read_line();
	} catch (const CliError&) {
		end_line();
		throw;
	}
	end_line();
}

// Like confirm(), but without a buffer: from a pipe that one would take the password behind the answer with it
bool confirm_replacing() {
	// To stderr like the question for the password
	std::cerr << S("Do you want to continue [y/N]: ") << std::flush;
	std::string answer;
	char character = 0;
	for (;;) {
		const ssize_t count = read(STDIN_FILENO, &character, 1);
		if (count < 0 && errno == EINTR) {
			continue;
		}
		if (count <= 0 || character == '\n') {
			break;
		}
		answer += character;
	}
	return answer == "y" || answer == "Y";
}

} // namespace

int run_keyring(const Options& options) {
	const std::string action = options.arguments.size() == 1 ? options.arguments.front() : "";
	if (action != "set" && action != "remove" && action != "status") {
		throw CliError(S("Please add what to do: howdy keyring set, remove or status"));
	}

	const BusPtr bus = open_system_bus();
	// Before anything is asked of the user
	authorize(bus.get(), options);
	try {
		if (action == "status") {
			std::cout << (has_keyring_secret_stored(bus.get(), options.user) ? S("A keyring password is stored for ") : S("No keyring password is stored for "))
					  << options.user << '\n';
		} else if (action == "remove") {
			// Nothing to ask about, and nothing that could be called deleted
			if (!has_keyring_secret_stored(bus.get(), options.user)) {
				std::cout << S("No keyring password is stored for ") << options.user << '\n';
				return 0;
			}
			// Only ask the user if there's no -y flag
			if (!options.yes) {
				std::cout << S("This will delete the stored keyring password of ") << options.user << "\n";
				if (!confirm(S("Do you want to continue [y/N]: "))) {
					throw CliError(std::string("\n") + S("Interpreting as a \"NO\", aborting"));
				}
			}
			remove_stored_keyring_secret(bus.get(), options.user);
			say(options, S("The stored keyring password is deleted"));
		} else {
			// Not replaced by accident, asked before the password is typed
			if (!options.yes && has_keyring_secret_stored(bus.get(), options.user)) {
				std::cerr << S("This will replace the stored keyring password of ") << options.user << "\n";
				if (!confirm_replacing()) {
					throw CliError(std::string("\n") + S("Interpreting as a \"NO\", aborting"));
				}
			}
			say(options, S("The password of your wallet (KWallet) or keyring (GNOME) is stored sealed to the TPM. "
						   "A login with the face, a fingerprint or the password then unlocks it."));
			// No core dump holds the password, and no other program of the user can read the memory
			prctl(PR_SET_DUMPABLE, 0);
			std::optional<HiddenInput> hidden;
			if (isatty(STDIN_FILENO) != 0) {
				hidden.emplace();
			}
			Password password;
			read_password("Password: ", password);
			if (*password.text() == '\0') {
				throw CliError(S("No password given, nothing was stored"));
			}
			// A typing mistake would only show at the next login
			if (isatty(STDIN_FILENO) != 0) {
				Password repeated;
				read_password("Repeat the password: ", repeated);
				if (std::strcmp(repeated.text(), password.text()) != 0) {
					throw CliError(S("The passwords are not the same, nothing was stored"));
				}
			}
			// Typed, the daemon may take a while
			hidden.reset();
			set_keyring_secret(bus.get(), options.user, password.text());
			say(options, S("The password is stored"));
		}
	} catch (const CliError&) {
		throw;
	} catch (const std::exception& exc) {
		throw CliError(exc.what());
	}
	return 0;
}

} // namespace howdy::cli
