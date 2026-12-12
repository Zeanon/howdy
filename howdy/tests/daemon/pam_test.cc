// Run pam_authenticate() of a PAM configuration with the pam_howdy.so of the
// test and print what the module tells the user and what it returns.
// Usage: pam_test <confdir> <service> <user>
//   PAM_TEST_REPEAT=<n>        authenticate n times with the same handle, one RESULT line each
//   PAM_TEST_SWAP=<from>:<to>  copy <from> to <to> before the second time (another face model)
//   PAM_TEST_PARALLEL=<service>  while the authentication runs, authenticate with this service on a handle of
//                              its own in a second thread, its result is a PARALLEL line
//   PAM_TEST_TTY_PROMPT=1      a password prompt waits for a line at the terminal (/dev/tty) without echo, as
//                              sudo does it, and an ECHO line says at the end whether the terminal echoes
//   PAM_TEST_SESSION=1         set the credentials, open and close a session after a successful authentication
//   PAM_TEST_SERIAL=1          the conversation answers one call at a time: a message waits while a prompt is
//                              open
//   PAM_TEST_HOLD_PROMPT=<file>  a password prompt is answered once the file is there, as by somebody who is typing
//   PAM_TEST_PROMPT_FAIL=1     a password prompt can not be answered, the conversation fails
//   PAM_TEST_HOLD_MESSAGE=<file> showing "Please look directly into the camera" lasts until the file is there
//   PAM_TEST_UBSAN_LOG=<path>  where UBSan writes its reports, if the program is built with it
//   PAM_TEST_CANCEL_AFTER=<ms> the program ends the authentication itself after this time, through HOWDY_CANCEL_FD
//   PAM_TEST_CANCEL_STALE=1    HOWDY_CANCEL_FD holds a value before the authentication starts, as one that came
//                              too late for an earlier one
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <dlfcn.h>
#include <fcntl.h>
#include <filesystem>
#include <mutex>
#include <string>
#include <termios.h>
#include <thread>
#include <unistd.h>

#include <sys/eventfd.h>

#include <security/pam_appl.h>

namespace {

// When a message came, in milliseconds since the start, written to the file in PAM_TEST_TIMES (tab, text)
void log_time(const char* text) {
	const char* path = std::getenv("PAM_TEST_TIMES");
	if (path == nullptr) {
		return;
	}
	static timespec start{};
	timespec now{};
	clock_gettime(CLOCK_MONOTONIC, &now);
	if (start.tv_sec == 0 && start.tv_nsec == 0) {
		start = now;
	}
	FILE* file = std::fopen(path, "a");
	if (file != nullptr) {
		std::fprintf(file, "%ld\t%s\n", ((now.tv_sec - start.tv_sec) * 1000) + ((now.tv_nsec - start.tv_nsec) / 1000000), text);
		std::fclose(file);
	}
}

// Waits until the file named by the variable is there, if the variable is set (a minute at most)
void hold(const char* variable) {
	const char* file = std::getenv(variable);
	if (file == nullptr) {
		return;
	}
	for (int i = 0; i < 1200 && access(file, F_OK) != 0; i++) {
		std::this_thread::sleep_for(std::chrono::milliseconds(50));
	}
}

// Turns the echo of the terminal off and waits for a line. The flags are put back afterwards, a thread that is
// ended while it waits does not get there.
void read_without_echo() {
	const int fd = open("/dev/tty", O_RDWR | O_NOCTTY | O_CLOEXEC);
	if (fd < 0) {
		return;
	}
	termios flags{};
	tcgetattr(fd, &flags);
	termios quiet = flags;
	quiet.c_lflag &= ~static_cast<tcflag_t>(ECHO);
	tcsetattr(fd, TCSAFLUSH, &quiet);
	char line[64];
	if (read(fd, line, sizeof(line)) < 0) {
		std::printf("reading the terminal failed\n");
	}
	tcsetattr(fd, TCSAFLUSH, &flags);
	close(fd);
}

void print_echo() {
	const int fd = open("/dev/tty", O_RDWR | O_NOCTTY | O_CLOEXEC);
	termios flags{};
	if (fd >= 0 && tcgetattr(fd, &flags) == 0) {
		std::printf("ECHO %s\n", (flags.c_lflag & ECHO) != 0 ? "on" : "off");
	}
	if (fd >= 0) {
		close(fd);
	}
}

int conversation(int count, const struct pam_message** messages, struct pam_response** responses, void* /*data*/) {
	// (a thread that is ended while it waits at the prompt releases the lock)
	static std::mutex serial;
	std::unique_lock<std::mutex> lock(serial, std::defer_lock);
	if (std::getenv("PAM_TEST_SERIAL") != nullptr) {
		lock.lock();
	}
	*responses = static_cast<struct pam_response*>(calloc(static_cast<size_t>(count), sizeof(struct pam_response)));
	for (int i = 0; i < count; ++i) {
		std::printf("MSG %d: %s\n", messages[i]->msg_style, messages[i]->msg);
		log_time(messages[i]->msg);
		if (std::strcmp(messages[i]->msg, "Please look directly into the camera") == 0) {
			std::fflush(stdout);
			hold("PAM_TEST_HOLD_MESSAGE");
		}
		// A wrong password for a prompt, nobody types here
		if (messages[i]->msg_style == PAM_PROMPT_ECHO_OFF || messages[i]->msg_style == PAM_PROMPT_ECHO_ON) {
			if (std::getenv("PAM_TEST_TTY_PROMPT") != nullptr) {
				read_without_echo();
			}
			hold("PAM_TEST_HOLD_PROMPT");
			if (std::getenv("PAM_TEST_PROMPT_FAIL") != nullptr) {
				// (a password prompt comes alone)
				free(*responses);
				*responses = nullptr;
				return PAM_CONV_ERR;
			}
			(*responses)[i].resp = strdup("wrong");
		}
	}
	return PAM_SUCCESS;
}

// Starts a handle for the service, authenticates `times` times with it and prints the results
bool authenticate(const char* confdir, const char* service, const char* user, int times, const char* label) {
	const struct pam_conv conv = {conversation, nullptr};
	pam_handle_t* handle = nullptr;
	if (pam_start_confdir(service, user, &conv, confdir, &handle) != PAM_SUCCESS) {
		std::printf("pam_start failed\n");
		return false;
	}
	int result = PAM_SUCCESS;
	for (int i = 0; i < times; i++) {
		const char* swap = std::getenv("PAM_TEST_SWAP");
		if (i == 1 && swap != nullptr) {
			const std::string files = swap;
			const auto colon = files.find(':');
			std::filesystem::copy_file(files.substr(0, colon), files.substr(colon + 1), std::filesystem::copy_options::overwrite_existing);
		}
		if (std::getenv("PAM_TEST_CANCEL_STALE") != nullptr) {
			const int stale = eventfd(1, EFD_CLOEXEC | EFD_NONBLOCK);
			pam_putenv(handle, ("HOWDY_CANCEL_FD=" + std::to_string(stale)).c_str());
		}
		std::thread canceller;
		const char* cancel_after = std::getenv("PAM_TEST_CANCEL_AFTER");
		if (cancel_after != nullptr) {
			const int fd = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
			pam_putenv(handle, ("HOWDY_CANCEL_FD=" + std::to_string(fd)).c_str());
			canceller = std::thread([fd, ms = std::atoi(cancel_after)] {
				std::this_thread::sleep_for(std::chrono::milliseconds(ms));
				const std::uint64_t one = 1;
				if (write(fd, &one, sizeof(one)) != sizeof(one)) {
					std::printf("could not cancel\n");
				}
			});
		}
		result = pam_authenticate(handle, 0);
		if (canceller.joinable()) {
			canceller.join();
		}
		std::printf("%s %d %s\n", label, result, pam_strerror(handle, result));
		std::fflush(stdout);
	}
	if (result == PAM_SUCCESS && std::getenv("PAM_TEST_SESSION") != nullptr) {
		pam_setcred(handle, PAM_ESTABLISH_CRED);
		pam_open_session(handle, 0);
		pam_close_session(handle, 0);
	}
	pam_end(handle, result);
	return true;
}

} // namespace

int main(int argc, char** argv) {
	if (argc != 4) {
		return 2;
	}
	log_time("start");
	// UBSan has a path of its own for the reports, next to the one of AddressSanitizer
	const char* ubsan_log = std::getenv("PAM_TEST_UBSAN_LOG");
	void* ubsan = ubsan_log != nullptr ? dlopen("libubsan.so.1", RTLD_NOW | RTLD_NOLOAD) : nullptr;
	if (ubsan != nullptr) {
		auto* set_path = reinterpret_cast<void (*)(const char*)>(dlsym(ubsan, "__sanitizer_set_report_path"));
		if (set_path != nullptr) {
			set_path(ubsan_log);
		}
	}
	std::thread parallel;
	const char* parallel_service = std::getenv("PAM_TEST_PARALLEL");
	if (parallel_service != nullptr) {
		parallel = std::thread([&] {
			// After the first one has started
			std::this_thread::sleep_for(std::chrono::milliseconds(300));
			authenticate(argv[1], parallel_service, argv[3], 1, "PARALLEL");
		});
	}
	const char* repeat = std::getenv("PAM_TEST_REPEAT");
	const bool started = authenticate(argv[1], argv[2], argv[3], repeat != nullptr ? std::atoi(repeat) : 1, "RESULT");
	if (parallel.joinable()) {
		parallel.join();
	}
	if (std::getenv("PAM_TEST_TTY_PROMPT") != nullptr) {
		print_echo();
	}
	return started ? 0 : 2;
}
