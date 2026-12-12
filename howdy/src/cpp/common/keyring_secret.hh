#pragma once

#include <filesystem>
#include <string>

#include "credentials.hh"

namespace howdy {

// The sealed password of the wallet or keyring of a user, kept next to the face models. It is only stored
// here, the PAM module unseals it. All functions throw std::runtime_error.

void store_keyring_secret(const std::filesystem::path& directory, const std::string& username, const std::string& secret);

[[nodiscard]] bool has_keyring_secret(const std::filesystem::path& directory, const std::string& username);

void remove_keyring_secret(const std::filesystem::path& directory, const std::string& username);

} // namespace howdy
