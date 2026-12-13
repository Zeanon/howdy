#include "credentials.hh"

#include <array>
#include <cerrno>
#include <cstring>
#include <stdexcept>
#include <string_view>

#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#include <nlohmann/json.hpp>

namespace howdy {

namespace {

// A TPM can take a moment
constexpr time_t TIMEOUT_SECONDS = 10;
// Far more than a sealed password is
constexpr std::size_t MAX_REPLY = 64UL * 1024UL;

struct Socket {
	int fd = -1;
	~Socket() {
		if (fd >= 0) {
			close(fd);
		}
	}
};

void wipe(std::string& text) {
	explicit_bzero(text.data(), text.size());
}

// The strings in the parameters of a message, the password is one of them
void wipe_parameters(nlohmann::json& message) {
	const auto parameters = message.find("parameters");
	if (parameters != message.end() && parameters->is_object()) {
		for (auto& value : *parameters) {
			if (value.is_string()) {
				wipe(value.get_ref<std::string&>());
			}
		}
	}
}

// One method call: the request and the reply are JSON, each ended by a null byte
nlohmann::json call(const char* socket_path, const char* method, nlohmann::json parameters) {
	sockaddr_un address{};
	address.sun_family = AF_UNIX;
	if (std::strlen(socket_path) >= sizeof(address.sun_path)) {
		throw std::runtime_error("The path of the credential service is too long");
	}
	std::strncpy(address.sun_path, socket_path, sizeof(address.sun_path) - 1);

	Socket socket;
	socket.fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
	const timeval timeout{TIMEOUT_SECONDS, 0};
	if (socket.fd < 0 || setsockopt(socket.fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) != 0 ||
		setsockopt(socket.fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) != 0 ||
		connect(socket.fd, reinterpret_cast<const sockaddr*>(&address), sizeof(address)) != 0) {
		throw std::runtime_error(std::string("The credential service of systemd can not be reached: ") + std::strerror(errno));
	}

	// Not built from a list, that would copy the parameters
	nlohmann::json message;
	message["method"] = method;
	message["parameters"] = std::move(parameters);
	std::string request;
	try {
		request = message.dump();
	} catch (const nlohmann::json::type_error&) {
		// Its text would hold a byte of the password
		wipe_parameters(message);
		throw std::runtime_error("The text for the credential service of systemd is not valid UTF-8");
	}
	wipe_parameters(message);
	// The null byte ends the message
	for (std::size_t sent = 0; sent < request.size() + 1;) {
		const ssize_t count = send(socket.fd, request.c_str() + sent, request.size() + 1 - sent, MSG_NOSIGNAL);
		// A signal of the program that logs in is no failure, with a timeout the kernel does not go on by itself
		if (count < 0 && errno == EINTR) {
			continue;
		}
		if (count <= 0) {
			wipe(request);
			throw std::runtime_error("The credential service of systemd did not take the request");
		}
		sent += static_cast<std::size_t>(count);
	}
	wipe(request);

	std::array<char, 4096> buffer{};
	// (enough for every answer there is, so that it is not moved while it grows)
	std::string reply;
	reply.reserve(buffer.size());
	while (reply.find('\0') == std::string::npos) {
		const ssize_t count = recv(socket.fd, buffer.data(), buffer.size(), 0);
		if (count < 0 && errno == EINTR) {
			continue;
		}
		if (count <= 0 || reply.size() > MAX_REPLY) {
			wipe(reply);
			explicit_bzero(buffer.data(), buffer.size());
			throw std::runtime_error("The credential service of systemd did not answer");
		}
		reply.append(buffer.data(), static_cast<std::size_t>(count));
	}
	explicit_bzero(buffer.data(), buffer.size());

	auto answer = nlohmann::json::parse(reply.c_str(), nullptr, false);
	wipe(reply);
	if (answer.is_discarded() || !answer.is_object()) {
		throw std::runtime_error("Invalid answer of the credential service of systemd");
	}
	if (const auto error = answer.find("error"); error != answer.end() && error->is_string()) {
		throw std::runtime_error("The credential service of systemd refused: " + error->get<std::string>());
	}
	return answer;
}

std::string text_of(const nlohmann::json& answer, const char* member) {
	const auto parameters = answer.find("parameters");
	if (parameters == answer.end() || !parameters->is_object() || !parameters->contains(member) || !parameters->at(member).is_string()) {
		throw std::runtime_error("Invalid answer of the credential service of systemd");
	}
	return parameters->at(member).get<std::string>();
}

std::string decode_base64(const std::string& text) {
	static constexpr std::string_view ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
	std::string bytes;
	// Not moved while it grows, which would leave parts of it behind
	bytes.reserve(text.size());
	unsigned bits = 0;
	int count = 0;
	for (const char character : text) {
		if (character == '=') {
			break;
		}
		const auto value = ALPHABET.find(character);
		if (value == std::string_view::npos) {
			throw std::runtime_error("Invalid answer of the credential service of systemd");
		}
		bits = (bits << 6U) | static_cast<unsigned>(value);
		count += 6;
		if (count >= 8) {
			count -= 8;
			bytes.push_back(static_cast<char>((bits >> static_cast<unsigned>(count)) & 0xFFU));
		}
	}
	return bytes;
}

} // namespace

std::string seal_secret(const char* socket_path, const std::string& name, const std::string& secret) {
	// A null byte would cut the password off on its way to PAM
	if (secret.empty() || secret.size() > MAX_KEYRING_SECRET || secret.find('\0') != std::string::npos) {
		throw std::runtime_error("The password must not be empty or longer than " + std::to_string(MAX_KEYRING_SECRET) + " bytes");
	}
	// Only the TPM: without one nothing is stored
	nlohmann::json parameters;
	parameters["name"] = name;
	parameters["text"] = secret;
	parameters["withKey"] = "tpm2";
	return text_of(call(socket_path, "io.systemd.Credentials.Encrypt", std::move(parameters)), "blob");
}

std::string unseal_secret(const char* socket_path, const std::string& name, const std::string& credential) {
	auto answer = call(socket_path, "io.systemd.Credentials.Decrypt", {{"name", name}, {"blob", credential}});
	std::string encoded = text_of(answer, "data");
	wipe_parameters(answer);
	std::string secret = decode_base64(encoded);
	wipe(encoded);
	return secret;
}

} // namespace howdy
