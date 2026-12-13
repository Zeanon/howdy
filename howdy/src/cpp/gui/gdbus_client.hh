#pragma once

#include <cstdint>
#include <functional>
#include <string>

#include <gio/gio.h>

namespace gtkui {

struct ManagementResult {
	bool ok = false;
	// The daemon did not allow it: polkit said no, or it is somebody else's models
	bool not_authorized = false;
	// What went wrong, for the user
	std::string error;
	// The JSON of the list
	std::string reply;
	// The answer of a call that asks a yes or no question (the success flag is for the other calls)
	bool flag = false;
};

// The client of the management daemon.
//
// All calls go over the same connection to the system bus, so for polkit they
// come from the same process. polkit keeps a password that was entered for a
// process for a few minutes (auth_self_keep), which is why the user is not
// asked again for every action while the window is open. A program that is
// started again for each action would be asked every time.
class ManagementClient {
  public:
	using Callback = std::function<void(const ManagementResult&)>;

	ManagementClient() = default;
	~ManagementClient();

	ManagementClient(const ManagementClient&) = delete;
	ManagementClient& operator=(const ManagementClient&) = delete;
	ManagementClient(ManagementClient&&) = delete;
	ManagementClient& operator=(ManagementClient&&) = delete;

	// Asks polkit for the permission the daemon asks for, and starts the daemon meanwhile. Its start
	// takes a while (the key of the models is unsealed by the TPM), so the password prompt does not wait
	// for it. polkit keeps the answer for this process. not_authorized: polkit said no. Anything else that
	// goes wrong is not ok, then the daemon is left to ask.
	void authorize(Callback callback);

	// The callbacks run in the main loop. The daemon may wait for the user to
	// enter a password, so the calls have a long timeout.
	void list(const std::string& user, Callback callback);
	void add(const std::string& user, const std::string& model_json, Callback callback);
	void remove(const std::string& user, std::int64_t id, const std::string& expected_label, std::int64_t expected_time, Callback callback);
	void rename(
		const std::string& user, std::int64_t id, const std::string& expected_label, std::int64_t expected_time, const std::string& label, Callback callback);

	// The password of the wallet or keyring, sealed to the TPM by the daemon. It only goes in.
	void has_secret(const std::string& user, Callback callback);
	void set_secret(const std::string& user, const std::string& secret, Callback callback);
	void remove_secret(const std::string& user, Callback callback);

  private:
	// false if there is no connection to the system bus, `problem` says why
	bool connect(std::string& problem);
	void call(const char* method, GVariant* parameters, Callback callback, bool asks = false, GUnixFDList* fds = nullptr);

	GDBusConnection* connection_ = nullptr;
};

} // namespace gtkui
