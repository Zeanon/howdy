#include "keyring_secret.hh"

#include <stdexcept>
#include <system_error>

#include "paths.hh"
#include "util.hh"

namespace howdy {

namespace {

std::filesystem::path secret_path(const std::filesystem::path& directory, const std::string& username) {
	// The name is only used after it was looked up in the user database, but never trust that with a path
	if (username.empty() || username == "." || username == ".." || username.find('/') != std::string::npos || username.find('\0') != std::string::npos) {
		throw std::runtime_error("Invalid user name");
	}
	return directory / keyring_file_name(username);
}

} // namespace

void store_keyring_secret(const std::filesystem::path& directory, const std::string& username, const std::string& secret) {
	const auto path = secret_path(directory, username);
	const auto credential = seal_secret(paths::CREDENTIALS_SOCKET, keyring_credential_name(username), secret);

	std::error_code ec;
	if (std::filesystem::create_directories(directory, ec)) {
		std::filesystem::permissions(directory, std::filesystem::perms::owner_all, ec);
	}
	write_file_atomic(path, credential, 0600);
}

bool has_keyring_secret(const std::filesystem::path& directory, const std::string& username) {
	std::error_code ec;
	return std::filesystem::exists(secret_path(directory, username), ec);
}

void remove_keyring_secret(const std::filesystem::path& directory, const std::string& username) {
	std::error_code ec;
	std::filesystem::remove(secret_path(directory, username), ec);
	if (ec) {
		throw std::runtime_error("Could not delete the stored password: " + ec.message());
	}
}

} // namespace howdy
