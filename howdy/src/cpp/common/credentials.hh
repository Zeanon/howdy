#pragma once

// systemd seals and unseals credentials for root over Varlink (systemd-creds.socket). Used for the password
// of the wallet or keyring: the management daemon seals it to the TPM, the PAM module unseals it after a
// login. Neither of them needs access to the TPM. No dependency but the JSON header, as the module uses it.

#include <string>

namespace howdy {

// The longest password that is taken
inline constexpr std::size_t MAX_KEYRING_SECRET = 512;

// The file of a user in the directory of the face models
inline std::string keyring_file_name(const std::string& username) {
	return username + ".keyring";
}

// Authenticated by the credential: a file of one user is not taken for another
inline std::string keyring_credential_name(const std::string& username) {
	return "howdy-keyring-" + username;
}

// The credential (as text) that holds the secret, sealed to the TPM. Throws std::runtime_error
std::string seal_secret(const char* socket_path, const std::string& name, const std::string& secret);

// The secret of a credential of seal_secret() with the same name. Throws std::runtime_error
std::string unseal_secret(const char* socket_path, const std::string& name, const std::string& credential);

} // namespace howdy
