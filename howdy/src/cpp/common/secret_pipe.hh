#pragma once

#include <cerrno>
#include <cstddef>
#include <cstring>

#include <fcntl.h>
#include <sys/mman.h>
#include <sys/uio.h>
#include <unistd.h>

namespace howdy {

// A page of its own for a password: it is locked, so that it is not swapped out, and wiped at the
// end. A child does not get it: a copy on write after a fork would leave the page of a pipe behind.
class LockedPage {
  public:
	static constexpr std::size_t SIZE = 4096;

	LockedPage() {
		void* memory = mmap(nullptr, SIZE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
		if (memory != MAP_FAILED) {
			data_ = static_cast<char*>(memory);
			madvise(data_, SIZE, MADV_DONTFORK);
			locked_ = mlock(data_, SIZE) == 0;
		}
	}
	~LockedPage() {
		if (data_ != nullptr) {
			explicit_bzero(data_, SIZE);
			munmap(data_, SIZE);
		}
	}
	LockedPage(const LockedPage&) = delete;
	LockedPage& operator=(const LockedPage&) = delete;
	LockedPage(LockedPage&&) = delete;
	LockedPage& operator=(LockedPage&&) = delete;

	// nullptr without memory
	[[nodiscard]] char* data() const {
		return data_;
	}
	[[nodiscard]] bool locked() const {
		return locked_;
	}

  private:
	char* data_ = nullptr;
	bool locked_ = false;
};

// The password of the wallet or keyring goes to the management daemon through a pipe, so that no
// message of D-Bus holds it: the bus daemon keeps a copy of each, in memory that can be swapped.
//
// vmsplice does not copy the password into the kernel, the pipe refers to the memory of the caller.
// So `secret` has to stay as it is until the daemon has answered, and wiping it then also wipes what
// the pipe held. Returns the end to read from, which the caller closes; -1 with errno if it did not
// work.
inline int secret_pipe(const char* secret, std::size_t length) {
	int ends[2];
	if (pipe2(ends, O_CLOEXEC) != 0) {
		return -1;
	}
	iovec part{const_cast<char*>(secret), length};
	ssize_t spliced = 0;
	do {
		// Nothing reads yet: a password that does not fit fails instead of waiting
		spliced = vmsplice(ends[1], &part, 1, SPLICE_F_NONBLOCK);
	} while (spliced < 0 && errno == EINTR);

	const bool complete = spliced >= 0 && static_cast<std::size_t>(spliced) == length;
	const int error = spliced < 0 ? errno : EMSGSIZE;
	close(ends[1]);
	if (!complete) {
		close(ends[0]);
		errno = error;
		return -1;
	}
	return ends[0];
}

} // namespace howdy
