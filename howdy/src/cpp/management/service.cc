#include "service.hh"

#include <array>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <systemd/sd-daemon.h>
#include <unistd.h>

#include "caller.hh"
#include "credentials.hh"
#include "keyring_secret.hh"
#include "paths.hh"
#include "polkit.hh"
#include "util.hh"

namespace howdy {

namespace {

constexpr std::uint64_t USEC_PER_SEC = 1000000ULL;

struct Method {
	std::string_view name;
	// Signature without the optional leading user name
	std::string_view arguments;
	const char* error;
	const char* failure;
};

// What a failed authorization is answered with, so that clients can tell it
// from other failures
constexpr const char* NOT_AUTHORIZED_ERROR = paths::MANAGEMENT_NOT_AUTHORIZED_ERROR;

constexpr std::array<Method, 9> METHODS{{
	{"Add", "s", paths::MANAGEMENT_ADD_ERROR, "Failed to add face model"},
	{"List", "", paths::MANAGEMENT_LIST_ERROR, "Failed to list face models"},
	{"Remove", "xsx", paths::MANAGEMENT_REMOVE_ERROR, "Failed to remove face model"},
	{"Rename", "xsxs", paths::MANAGEMENT_RENAME_ERROR, "Failed to rename face model"},
	{"Clear", "", paths::MANAGEMENT_CLEAR_ERROR, "Failed to clear face models"},
	{"Compare", "sad", paths::MANAGEMENT_COMPARE_ERROR, "Failed to compare the face"},
	{"SetSecret", "h", paths::MANAGEMENT_ADD_ERROR, "Failed to store the keyring password"},
	{"HasSecret", "", paths::MANAGEMENT_LIST_ERROR, "Failed to look for the keyring password"},
	{"RemoveSecret", "", paths::MANAGEMENT_REMOVE_ERROR, "Failed to remove the keyring password"},
}};

void check(int r, const char* what) {
	if (r < 0) {
		throw std::runtime_error(std::string(what) + ": " + std::strerror(-r));
	}
}

const Method* find_method(const char* interface, const char* member) {
	if (interface == nullptr || member == nullptr || std::strcmp(interface, paths::MANAGEMENT_INTERFACE) != 0) {
		return nullptr;
	}
	for (const auto& method : METHODS) {
		if (method.name == member) {
			return &method;
		}
	}
	return nullptr;
}

// The array of doubles of a call
void read_encoding(sd_bus_message* message, std::vector<double>& encoding) {
	const void* data = nullptr;
	std::size_t size = 0;
	check(sd_bus_message_read_array(message, 'd', &data, &size), "Failed to read the face");
	if (size % sizeof(double) != 0) {
		throw std::runtime_error("Invalid face encoding");
	}
	encoding.resize(size / sizeof(double));
	if (size != 0) {
		std::memcpy(encoding.data(), data, size);
	}
}

// The password of a SetSecret call, wiped at the end
struct Secret {
	std::string text;

	~Secret() {
		explicit_bzero(text.data(), text.size());
	}
};

// Reads what the caller has put into its pipe. The daemon must not wait for a caller, so only what
// is there is taken: splice does not wait with this flag, whatever the caller does with its end
void read_secret(int fd, std::string& secret) {
	struct stat status{};
	if (fstat(fd, &status) != 0 || !S_ISFIFO(status.st_mode)) {
		throw std::runtime_error("The password has to come through a pipe");
	}
	std::array<int, 2> own{};
	if (pipe2(own.data(), O_CLOEXEC) != 0) {
		throw std::runtime_error(std::string("Failed to create a pipe: ") + std::strerror(errno));
	}
	// One byte more than the longest password, so that a longer one is refused and not cut off
	const ssize_t moved = splice(fd, nullptr, own[1], nullptr, MAX_KEYRING_SECRET + 1, SPLICE_F_NONBLOCK);
	close(own[1]);

	secret.resize(MAX_KEYRING_SECRET + 1);
	const ssize_t count = moved < 0 ? -1 : read(own[0], secret.data(), secret.size());
	close(own[0]);
	if (count < 0) {
		throw std::runtime_error("Failed to read the password");
	}
	secret.resize(static_cast<std::size_t>(count));
}

void reply_error(sd_bus_message* message, const char* name, const std::string& text) {
	sd_bus_error error = SD_BUS_ERROR_NULL;
	sd_bus_error_set(&error, name, text.c_str());
	sd_bus_reply_method_error(message, &error);
	sd_bus_error_free(&error);
}

} // namespace

// A call that waits for the polkit authorization
struct ManagementService::Request {
	ManagementService* service;
	sd_bus_message* message;
	const Method* method;
	std::string username;
	// Model (Add), metric (Compare), unused for the others
	std::string argument;
	// SetSecret: the pipe with the password, it belongs to the message
	int secret_fd = -1;
	// Remove, Rename: the model, and the label and time the caller saw it with: the model is only
	// changed if it still has them (the ids move up when a model is removed)
	std::int64_t model_id = 0;
	std::string expected_label;
	std::int64_t expected_time = 0;
	// Compare: the face
	std::vector<double> encoding;
	// Rename: the new label
	std::string label;
};

ManagementService::ManagementService(sd_bus* bus, sd_event* event, ModelStore store) : bus_(bus), event_(event), store_(std::move(store)) {
	// All methods exist with and without a user name as first argument, which
	// a vtable can not express. Handle the calls of the path ourselves.
	check(sd_bus_add_object(bus_, &slot_, paths::MANAGEMENT_PATH, on_message, this), "Failed to export the management interface");

	check(
		sd_event_add_time_relative(event_, &idle_timer_, CLOCK_MONOTONIC, static_cast<std::uint64_t>(IDLE_TIMEOUT.count()) * USEC_PER_SEC, 0, on_idle, this),
		"Failed to add the idle timer");
	check(sd_event_source_set_enabled(idle_timer_, SD_EVENT_ONESHOT), "Failed to enable the idle timer");
}

ManagementService::~ManagementService() {
	sd_event_source_disable_unref(idle_timer_);
	sd_bus_slot_unref(slot_);
}

int ManagementService::on_message(sd_bus_message* message, void* userdata, sd_bus_error* /*ret_error*/) {
	return static_cast<ManagementService*>(userdata)->handle(message);
}

int ManagementService::handle(sd_bus_message* message) {
	uint8_t type = 0;
	if (sd_bus_message_get_type(message, &type) < 0 || type != SD_BUS_MESSAGE_METHOD_CALL) {
		return 0;
	}

	const Method* method = find_method(sd_bus_message_get_interface(message), sd_bus_message_get_member(message));
	if (method == nullptr) {
		return 0;
	}

	const std::string signature = sd_bus_message_get_signature(message, 1);
	const bool with_user = signature == "s" + std::string(method->arguments);
	if (signature != method->arguments && !with_user) {
		reply_error(message, SD_BUS_ERROR_INVALID_ARGS, "Invalid arguments for " + std::string(method->name));
		return 1;
	}

	// Stop the idle timer while a request is processed
	++pending_;
	sd_event_source_set_enabled(idle_timer_, SD_EVENT_OFF);

	auto request = std::make_unique<Request>(Request{this, message, method, "", "", -1, 0, "", 0, {}, ""});
	try {
		if (with_user) {
			const char* user = nullptr;
			check(sd_bus_message_read(message, "s", &user), "Failed to read the user");
			request->username = user;
		}
		if (method->name == "Remove" || method->name == "Rename") {
			check(sd_bus_message_read(message, "x", &request->model_id), "Failed to read the id of the model");
			const char* expected = nullptr;
			check(sd_bus_message_read(message, "s", &expected), "Failed to read the label of the model");
			request->expected_label = expected;
			check(sd_bus_message_read(message, "x", &request->expected_time), "Failed to read the time of the model");
		} else if (method->name == "SetSecret") {
			// Read after the authorization
			check(sd_bus_message_read(message, "h", &request->secret_fd), "Failed to read the pipe of the password");
		} else if (!method->arguments.empty()) {
			const char* argument = nullptr;
			check(sd_bus_message_read(message, "s", &argument), "Failed to read the argument");
			request->argument = argument;
		}
		if (method->name == "Rename") {
			const char* label = nullptr;
			check(sd_bus_message_read(message, "s", &label), "Failed to read the label");
			request->label = label;
		}
		if (method->name == "Compare") {
			read_encoding(message, request->encoding);
		}

		// The caller is identified by the bus, not by what it claims
		uid_t caller_uid = 0;
		check(query_caller_uid(message, caller_uid), "Failed to identify the caller");

		if (!with_user) {
			const auto name = lookup_username(caller_uid);
			if (!name.has_value()) {
				throw std::runtime_error("Could not determine the user of the caller");
			}
			request->username = *name;
		}

		// Compare answers how far a face is from the models of the user, for any face the caller sends. A
		// program that may ask often enough could work out the model from the answers, so only root is
		// let in (howdy test runs with sudo), and root needs no polkit: it can read the models anyway.
		// This comes first, so that a caller that is not root is told that, and not that the models of
		// another user are not its own.
		if (method->name == "Compare" && !is_privileged(caller_uid)) {
			throw AuthorizationError("Only root may compare faces, please run howdy test with sudo");
		}

		check_caller_may_manage(caller_uid, request->username);

		// Root needs no polkit for Compare (see above)
		if (method->name == "Compare") {
			execute(*request);
			--pending_;
			arm_idle_timer();
			return 1;
		}

		const char* sender = sd_bus_message_get_sender(message);
		if (sender == nullptr) {
			throw AuthorizationError("Missing D-Bus sender");
		}

		sd_bus_message* call = new_check_authorization_call(bus_, sender);
		const int r = sd_bus_call_async(bus_, nullptr, call, on_authorization, request.get(), POLKIT_TIMEOUT_USEC);
		sd_bus_message_unref(call);
		check(r, "Failed to call polkit");

		// The request now belongs to the pending call, on_authorization takes it back
		static_cast<void>(sd_bus_message_ref(message));
		request.release(); // NOLINT(bugprone-unused-return-value)
	} catch (const AuthorizationError& exc) {
		log(LOG_ERR, std::string(method->failure) + ": " + exc.what());
		reply_error(message, NOT_AUTHORIZED_ERROR, exc.what());
		--pending_;
		arm_idle_timer();
	} catch (const std::exception& exc) {
		log(LOG_ERR, std::string(method->failure) + ": " + exc.what());
		reply_error(message, method->error, exc.what());
		--pending_;
		arm_idle_timer();
	}
	return 1;
}

int ManagementService::on_authorization(sd_bus_message* reply, void* userdata, sd_bus_error* /*ret_error*/) {
	// Takes the request over from the pending call
	const std::unique_ptr<Request> request(static_cast<Request*>(userdata));
	ManagementService* self = request->service;

	try {
		evaluate_check_authorization_reply(reply);
		self->execute(*request);
	} catch (const AuthorizationError& exc) {
		log(LOG_ERR, std::string(request->method->failure) + ": " + exc.what());
		reply_error(request->message, NOT_AUTHORIZED_ERROR, exc.what());
	} catch (const std::exception& exc) {
		log(LOG_ERR, std::string(request->method->failure) + ": " + exc.what());
		reply_error(request->message, request->method->error, exc.what());
	}

	sd_bus_message_unref(request->message);
	--self->pending_;
	self->arm_idle_timer();
	return 0;
}

void ManagementService::execute(const Request& request) {
	const std::string_view name = request.method->name;

	if (name == "Add") {
		const auto model = nlohmann::json::parse(request.argument, nullptr, false);
		if (model.is_discarded()) {
			throw std::runtime_error("Model is not valid JSON");
		}
		store_.add(request.username, model);
		check(sd_bus_reply_method_return(request.message, "b", 1), "Failed to send the reply");
	} else if (name == "List") {
		check(sd_bus_reply_method_return(request.message, "s", store_.list(request.username).c_str()), "Failed to send the reply");
	} else if (name == "Remove") {
		store_.remove(request.username, request.model_id, request.expected_label, request.expected_time);
		check(sd_bus_reply_method_return(request.message, "b", 1), "Failed to send the reply");
	} else if (name == "Rename") {
		store_.rename(request.username, request.model_id, request.expected_label, request.expected_time, request.label);
		check(sd_bus_reply_method_return(request.message, "b", 1), "Failed to send the reply");
	} else if (name == "Compare") {
		Metric metric{};
		if (request.argument == "euclidean") {
			metric = Metric::Euclidean;
		} else if (request.argument == "dot") {
			metric = Metric::Dot;
		} else {
			throw std::runtime_error("Unknown metric " + request.argument);
		}
		const auto match = store_.compare(request.username, metric, request.encoding);
		check(
			sd_bus_reply_method_return(
				request.message, "bds", match.has_value() ? 1 : 0, match.has_value() ? match->value : 0.0, match.has_value() ? match->label.c_str() : ""),
			"Failed to send the reply");
	} else if (name == "SetSecret") {
		Secret secret;
		read_secret(request.secret_fd, secret.text);
		store_keyring_secret(paths::USER_MODELS_DIR, request.username, secret.text);
		check(sd_bus_reply_method_return(request.message, "b", 1), "Failed to send the reply");
	} else if (name == "HasSecret") {
		check(
			sd_bus_reply_method_return(request.message, "b", has_keyring_secret(paths::USER_MODELS_DIR, request.username) ? 1 : 0), "Failed to send the reply");
	} else if (name == "RemoveSecret") {
		remove_keyring_secret(paths::USER_MODELS_DIR, request.username);
		check(sd_bus_reply_method_return(request.message, "b", 1), "Failed to send the reply");
	} else {
		store_.clear(request.username);
		check(sd_bus_reply_method_return(request.message, "b", 1), "Failed to send the reply");
	}
}

void ManagementService::arm_idle_timer() {
	if (pending_ > 0) {
		return;
	}
	const auto timeout = stopping_ ? DRAIN_TIMEOUT : IDLE_TIMEOUT;
	sd_event_source_set_time_relative(idle_timer_, static_cast<std::uint64_t>(timeout.count()) * USEC_PER_SEC);
	sd_event_source_set_enabled(idle_timer_, SD_EVENT_ONESHOT);
}

int ManagementService::on_idle(sd_event_source* /*source*/, std::uint64_t /*usec*/, void* userdata) {
	auto* self = static_cast<ManagementService*>(userdata);
	if (self->pending_ != 0) {
		return 0;
	}
	if (!self->stopping_) {
		// Give up the name before the end: a call that comes now starts a new service, the
		// ones that were sent here already are still answered
		self->stopping_ = true;
		// Else systemd takes the lost name for a failure and kills the process
		sd_notify(0, "STOPPING=1");
		const int r = sd_bus_release_name(self->bus_, paths::MANAGEMENT_BUS);
		if (r < 0) {
			log(LOG_WARNING, std::string("Failed to release the bus name: ") + std::strerror(-r));
		}
		self->arm_idle_timer();
		return 0;
	}
	log(LOG_INFO, "Howdy Management D-Bus service stopped after inactivity");
	sd_event_exit(self->event_, 0);
	return 0;
}

} // namespace howdy
