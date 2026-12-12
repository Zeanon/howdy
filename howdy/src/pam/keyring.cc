#include "keyring.hh"

#include <cstring>
#include <exception>
#include <fstream>
#include <iterator>
#include <string>

#include <vars.hh>

#include "credentials.hh"
#include "log.hh"

namespace {

// The secret of the user, empty if there is none or it can not be unsealed
std::string stored_secret(const std::string& name) {
	if (name.empty() || name.find('/') != std::string::npos) {
		return "";
	}
	// Only root can look into the directory
	std::ifstream file(std::string(USER_MODELS_DIR) + "/" + howdy::keyring_file_name(name), std::ios::binary);
	if (!file) {
		return "";
	}
	const std::string credential{std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>()};
	try {
		return howdy::unseal_secret(CREDENTIALS_SOCKET, howdy::keyring_credential_name(name), credential);
	} catch (const std::exception& exc) {
		// Nothing of the module may end the program that logs in
		howdy_log(LOG_WARNING, "Failed to get the keyring password: %s", exc.what());
		return "";
	}
}

} // namespace

void hand_on_keyring_secret(pam_handle_t* pamh, const char* username) {
	std::string secret = stored_secret(username);
	if (!secret.empty()) {
		if (pam_set_item(pamh, PAM_AUTHTOK, secret.c_str()) != PAM_SUCCESS) {
			howdy_log(LOG_WARNING, "Failed to hand on the keyring password");
		}
		explicit_bzero(secret.data(), secret.size());
	}
}
