#include "service.hh"

#include <array>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iterator>
#include <stdexcept>
#include <string_view>

#include <fcntl.h>
#include <sys/eventfd.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <unistd.h>

#include <systemd/sd-id128.h>

#include "caller.hh"
#include "paths.hh"
#include "util.hh"

namespace howdy {

namespace {

constexpr auto CLEANUP_AFTER = std::chrono::seconds(30);
constexpr std::uint64_t CLEANUP_INTERVAL_USEC = 5ULL * 1000000ULL;
// How long the computer is held back at most for the end of a scan: logind lets a delay lock hold
// back the sleep for 5 seconds
constexpr auto SLEEP_WAIT = std::chrono::milliseconds(3000);
constexpr const char* LOGIN_BUS = "org.freedesktop.login1";
constexpr const char* LOGIN_PATH = "/org/freedesktop/login1";
constexpr const char* LOGIN_INTERFACE = "org.freedesktop.login1.Manager";
constexpr auto INITIAL_KEEPALIVE = std::chrono::seconds(2);
constexpr auto KEEPALIVE_EXTENSION = std::chrono::milliseconds(500);
// How long the popup may go without a signal before its text is sent again, it hides
// itself after a second
constexpr auto POPUP_KEEPALIVE = std::chrono::milliseconds(400);

void check(int r, const char* what) {
	if (r < 0) {
		throw std::runtime_error(std::string(what) + ": " + std::strerror(-r));
	}
}

// The start of an ID is enough to tell the requests in the log apart
std::string short_id(const std::string& id) {
	return id.substr(0, 8);
}

// A pidfd of the program that has sent the message, -1 if there is none to be had
int client_pidfd_of(sd_bus_message* message) {
	sd_bus_creds* creds = nullptr;
	if (sd_bus_query_sender_creds(message, SD_BUS_CREDS_PID, &creds) < 0) {
		return -1;
	}
	pid_t pid = 0;
	const int r = sd_bus_creds_get_pid(creds, &pid);
	sd_bus_creds_unref(creds);
	if (r < 0) {
		return -1;
	}
	return static_cast<int>(syscall(SYS_pidfd_open, pid, 0));
}

std::string new_request_id() {
	sd_id128_t id;
	if (sd_id128_randomize(&id) < 0) {
		throw std::runtime_error("Could not generate a request id");
	}
	// sd_id128_randomize() generates a v4 UUID, format it like uuid.uuid4()
	std::array<char, 37> buffer{};
	const auto& b = id.bytes;
	std::snprintf(
		buffer.data(), buffer.size(), "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x", b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
		b[8], b[9], b[10], b[11], b[12], b[13], b[14], b[15]);
	return {buffer.data()};
}

const sd_bus_vtable POPUP_VTABLE[] = {
	SD_BUS_VTABLE_START(0),
	SD_BUS_SIGNAL_WITH_NAMES("Show", "us", SD_BUS_PARAM(target_uid) SD_BUS_PARAM(message), 0),
	SD_BUS_SIGNAL_WITH_NAMES("UpdateMessage", "us", SD_BUS_PARAM(target_uid) SD_BUS_PARAM(message), 0),
	SD_BUS_SIGNAL_WITH_NAMES("UpdateSubtext", "us", SD_BUS_PARAM(target_uid) SD_BUS_PARAM(subtext), 0),
	SD_BUS_SIGNAL_WITH_NAMES("Close", "u", SD_BUS_PARAM(target_uid), 0),
	SD_BUS_VTABLE_END,
};

} // namespace

// -----------------------------------------------------------------------------
// PopupSignals
// -----------------------------------------------------------------------------

PopupSignals::PopupSignals(sd_bus* bus, sd_event* event) : bus_(bus) {
	check(sd_bus_add_object_vtable(bus_, &slot_, paths::POPUP_PATH, paths::POPUP_INTERFACE, POPUP_VTABLE, this), "Failed to export the popup interface");

	eventfd_ = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
	if (eventfd_ < 0) {
		throw std::runtime_error(std::string("eventfd failed: ") + std::strerror(errno));
	}
	check(sd_event_add_io(event, &source_, eventfd_, EPOLLIN, on_wakeup, this), "Failed to watch the eventfd");
}

PopupSignals::~PopupSignals() {
	sd_event_source_disable_unref(source_);
	sd_bus_slot_unref(slot_);
	if (eventfd_ >= 0) {
		::close(eventfd_);
	}
}

void PopupSignals::show(std::uint32_t uid, const std::string& message) {
	post({"Show", uid, message});
}

void PopupSignals::update_message(std::uint32_t uid, const std::string& message) {
	post({"UpdateMessage", uid, message});
}

void PopupSignals::update_subtext(std::uint32_t uid, const std::string& subtext) {
	post({"UpdateSubtext", uid, subtext});
}

void PopupSignals::close(std::uint32_t uid) {
	post({"Close", uid, std::nullopt});
}

void PopupSignals::keep_alive(std::uint32_t uid) {
	{
		const std::lock_guard<std::mutex> lock(mutex_);
		const auto it = last_state_.find(uid);
		if (it == last_state_.end() || !it->second.message.has_value() || Clock::now() - it->second.sent < POPUP_KEEPALIVE) {
			return;
		}
		it->second.sent = Clock::now();
		// The text it already shows: the popup only has to hear from the daemon
		queue_.push_back({"UpdateMessage", uid, it->second.message});
	}
	const std::uint64_t one = 1;
	[[maybe_unused]] const auto written = ::write(eventfd_, &one, sizeof(one));
}

void PopupSignals::post(Signal signal) {
	{
		const std::lock_guard<std::mutex> lock(mutex_);

		// The popup of a user starts with the text of Show and no subtext
		const std::string_view member = signal.member;
		if (member == "Show") {
			last_state_[signal.uid] = Shown{signal.text, std::nullopt, Clock::now()};
		} else if (member == "Close") {
			last_state_.erase(signal.uid);
		} else if (member == "UpdateMessage" || member == "UpdateSubtext") {
			auto& shown = last_state_[signal.uid];
			auto& text = member == "UpdateMessage" ? shown.message : shown.subtext;
			if (text == signal.text) {
				return;
			}
			text = signal.text;
			shown.sent = Clock::now();
		}

		queue_.push_back(std::move(signal));
	}
	const std::uint64_t one = 1;
	// Failing to wake up only delays the popup, which is fine
	[[maybe_unused]] const auto written = ::write(eventfd_, &one, sizeof(one));
}

void PopupSignals::flush() {
	std::deque<Signal> signals;
	{
		const std::lock_guard<std::mutex> lock(mutex_);
		signals.swap(queue_);
	}

	for (const auto& signal : signals) {
		int r = 0;
		if (signal.text.has_value()) {
			r = sd_bus_emit_signal(bus_, paths::POPUP_PATH, paths::POPUP_INTERFACE, signal.member, "us", signal.uid, signal.text->c_str());
		} else {
			r = sd_bus_emit_signal(bus_, paths::POPUP_PATH, paths::POPUP_INTERFACE, signal.member, "u", signal.uid);
		}
		if (r < 0) {
			log(LOG_WARNING, std::string("Failed to emit popup signal ") + signal.member + ": " + std::strerror(-r));
		}
	}
}

int PopupSignals::on_wakeup(sd_event_source* /*source*/, int fd, std::uint32_t /*revents*/, void* userdata) {
	std::uint64_t counter = 0;
	[[maybe_unused]] const auto read_bytes = ::read(fd, &counter, sizeof(counter));
	static_cast<PopupSignals*>(userdata)->flush();
	return 0;
}

// -----------------------------------------------------------------------------
// AuthenticationService
// -----------------------------------------------------------------------------

AuthenticationService::AuthenticationService(sd_bus* bus, sd_event* event, Authenticator& authenticator) : authenticator_(authenticator), bus_(bus) {
	// The methods are restricted by the D-Bus policy, so sd-bus must not
	// additionally require privileges from the callers (the PAM module runs
	// with the privileges of e.g. the screen locker).
	static const sd_bus_vtable VTABLE[] = {
		SD_BUS_VTABLE_START(0),
		SD_BUS_METHOD_WITH_NAMES(
			"StartAuthentication", "sas", SD_BUS_PARAM(username) SD_BUS_PARAM(args), "s", SD_BUS_PARAM(request_id), method_start, SD_BUS_VTABLE_UNPRIVILEGED),
		SD_BUS_METHOD_WITH_NAMES("GetResult", "s", SD_BUS_PARAM(request_id), "s", SD_BUS_PARAM(status), method_get_result, SD_BUS_VTABLE_UNPRIVILEGED),
		SD_BUS_METHOD_WITH_NAMES(
			"CancelAuthentication", "s", SD_BUS_PARAM(request_id), "b", SD_BUS_PARAM(cancelled), method_cancel, SD_BUS_VTABLE_UNPRIVILEGED),
		SD_BUS_METHOD_WITH_NAMES("ClearAuthentication", "s", SD_BUS_PARAM(request_id), "b", SD_BUS_PARAM(cleared), method_clear, SD_BUS_VTABLE_UNPRIVILEGED),
		SD_BUS_VTABLE_END,
	};

	check(
		sd_bus_add_object_vtable(bus, &slot_, paths::AUTHENTICATION_PATH, paths::AUTHENTICATION_INTERFACE, VTABLE, this),
		"Failed to export the authentication interface");

	check(
		sd_event_add_time_relative(event, &cleanup_timer_, CLOCK_MONOTONIC, CLEANUP_INTERVAL_USEC, 0, on_cleanup_timer, this),
		"Failed to add the cleanup timer");
	check(sd_event_source_set_enabled(cleanup_timer_, SD_EVENT_ON), "Failed to enable the cleanup timer");

	worker_ = std::thread([this] { worker_loop(); });
}

AuthenticationService::~AuthenticationService() {
	shutdown();
	watches_.clear();
	sd_event_source_disable_unref(cleanup_timer_);
	sd_bus_slot_unref(slot_);
}

void AuthenticationService::shutdown() {
	{
		const std::lock_guard<std::mutex> lock(mutex_);
		stopping_ = true;
		for (auto& [id, request] : requests_) {
			request->control.cancel.store(true);
		}
	}
	wakeup_.notify_all();
	if (worker_.joinable()) {
		worker_.join();
	}
}

void AuthenticationService::worker_loop() {
	// When the models are to be unloaded
	std::optional<Clock::time_point> unload_at;
	const auto unload_later = [this, &unload_at] {
		const auto delay = authenticator_.unload_delay();
		// A scan within preload_for does not end that time early
		const auto kept_until = authenticator_.preload_until();
		unload_at = delay.count() >= 0 && kept_until != Clock::time_point::max() ? std::optional(std::max<Clock::time_point>(Clock::now() + delay, kept_until)) : std::nullopt;
	};
	// Models preloaded at the start go after preload_for, without it like those of a scan. Without any there is
	// nothing to unload
	unload_later();
	if (unload_at.has_value() && authenticator_.preload_until() != Clock::time_point{}) {
		unload_at = authenticator_.preload_until();
	}
	for (;;) {
		std::shared_ptr<Request> request;
		std::string request_id;
		{
			std::unique_lock<std::mutex> lock(mutex_);
			const auto woken = [this] { return stopping_ || pending_ != nullptr || reload_models_; };
			if (!unload_at.has_value()) {
				wakeup_.wait(lock, woken);
			} else if (!wakeup_.wait_until(lock, *unload_at, woken)) {
				lock.unlock();
				unload_at.reset();
				try {
					authenticator_.unload_models();
				} catch (const std::exception& exc) {
					log(LOG_ERR, std::string("Unloading the models failed: ") + exc.what());
				}
				continue;
			}
			if (stopping_) {
				return;
			}
			if (reload_models_) {
				reload_models_ = false;
				lock.unlock();
				// Before the request that waits: its models would be the stale ones
				try {
					authenticator_.reload_models();
				} catch (const std::exception& exc) {
					log(LOG_ERR, std::string("Loading the models anew failed: ") + exc.what());
				} catch (...) {
					log(LOG_ERR, "Loading the models anew failed");
				}
				continue;
			}
			request = std::move(pending_);
			pending_.reset();
			request_id = active_request_.value_or("");
		}

		Status result = Status::Error;
		try {
			result = authenticator_.authenticate(request->username, request->args, request->control);
		} catch (const std::exception& exc) {
			log(LOG_ERR, std::string("Authentication worker failed: ") + exc.what());
		} catch (...) {
			log(LOG_ERR, "Authentication worker failed");
		}

		const std::lock_guard<std::mutex> lock(mutex_);
		// Cancellation takes precedence over a late result.
		request->status = request->control.cancel.load() ? Status::Cancelled : result;
		const auto finished = Clock::now();
		request->finished = finished;
		if (!is_privileged(request->owner_uid, true) && authenticator_.start_cooldown().count() > 0) {
			cooldown_until_[request->owner_uid] = finished + authenticator_.start_cooldown();
		}
		if (active_request_ == request_id) {
			active_request_.reset();
			busy_callers_.clear();
		}
		idle_.notify_all();

		// From the last scan on
		unload_later();
	}
}

bool AuthenticationService::interrupt_for_sleep(std::chrono::milliseconds wait) {
	std::unique_lock<std::mutex> lock(mutex_);
	sleeping_ = true;
	for (auto it = requests_.begin(); it != requests_.end();) {
		if (it->second->status != Status::Running) {
			++it;
			continue;
		}
		log(LOG_INFO, "Authentication " + short_id(it->first) + ": the computer goes to sleep, the running scan is cancelled");
		// Forgotten, not only cancelled: the client that asks for it is told that there is no such
		// request and starts a new one, which is a clean scan after the wakeup
		it->second->status = Status::Cancelling;
		it->second->control.cancel.store(true);
		watches_.erase(it->first);
		it = requests_.erase(it);
	}
	return idle_.wait_for(lock, wait, [this] { return !active_request_.has_value(); });
}

void AuthenticationService::resume() {
	{
		const std::lock_guard<std::mutex> lock(mutex_);
		sleeping_ = false;
		reload_models_ = true;
	}
	wakeup_.notify_all();
}

void AuthenticationService::purge_finished() {
	const auto now = Clock::now();
	const std::lock_guard<std::mutex> lock(mutex_);
	for (auto it = requests_.begin(); it != requests_.end();) {
		const auto& finished = it->second->finished;
		if (finished.has_value() && now - *finished >= CLEANUP_AFTER) {
			watches_.erase(it->first);
			it = requests_.erase(it);
		} else {
			++it;
		}
	}
	for (auto it = cooldown_until_.begin(); it != cooldown_until_.end();) {
		it = it->second <= now ? cooldown_until_.erase(it) : std::next(it);
	}
}

bool AuthenticationService::clear(const std::string& request_id, uid_t caller_uid) {
	const std::lock_guard<std::mutex> lock(mutex_);
	const auto it = requests_.find(request_id);
	if (it == requests_.end() || !may_access(caller_uid, it->second->owner_uid, true)) {
		return false;
	}
	if (it->second->status == Status::Running) {
		it->second->status = Status::Cancelling;
		it->second->control.cancel.store(true);
	}
	requests_.erase(it);
	watches_.erase(request_id);
	return true;
}

void AuthenticationService::watch_client(const std::string& request_id, sd_bus_message* message) {
	auto watch = std::make_unique<Watch>(this, request_id);
	int r = sd_bus_track_new(bus_, &watch->track, on_connection_gone, watch.get());
	if (r >= 0) {
		r = sd_bus_track_add_sender(watch->track, message);
	}
	if (r == -ENXIO) {
		// It has left the bus already
		connection_gone(request_id);
		return;
	}
	if (r < 0) {
		// Without it the keepalive ends the request, as it did before
		log(LOG_WARNING, "Authentication " + short_id(request_id) + ": the client can not be followed: " + std::strerror(-r));
		return;
	}
	watches_[request_id] = std::move(watch);
}

int AuthenticationService::on_connection_gone(sd_bus_track* /*track*/, void* userdata) {
	const auto* watch = static_cast<Watch*>(userdata);
	watch->service->connection_gone(watch->request_id);
	// Not 0: sd-bus queues a handler that returns 0 again at once, the event loop would do nothing else
	return 1;
}

void AuthenticationService::connection_gone(const std::string& request_id) {
	const std::lock_guard<std::mutex> lock(mutex_);
	const auto it = requests_.find(request_id);
	if (it == requests_.end()) {
		return;
	}
	it->second->control.connection_lost.store(true);
	if (it->second->status != Status::Running) {
		return;
	}
	log(LOG_INFO, "Authentication " + short_id(request_id) + ": bus gone, the connection of the client is closed, the running scan is cancelled");
	it->second->status = Status::Cancelling;
	it->second->control.cancel.store(true);
}

int AuthenticationService::method_start(sd_bus_message* message, void* userdata, sd_bus_error* ret_error) {
	auto* self = static_cast<AuthenticationService*>(userdata);

	const char* username = nullptr;
	int r = sd_bus_message_read(message, "s", &username);
	if (r < 0) {
		return r;
	}

	char** strv = nullptr;
	r = sd_bus_message_read_strv(message, &strv);
	if (r < 0) {
		return r;
	}
	std::vector<std::string> args;
	// The PAM module asks for this: it keeps its connection while it waits for the result
	bool track_client = false;
	for (char** s = strv; s != nullptr && *s != nullptr; ++s) {
		if (std::string_view(*s) == "track-client") {
			track_client = true;
		} else {
			args.emplace_back(*s);
		}
		std::free(*s); // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory)
	}
	std::free(static_cast<void*>(strv)); // NOLINT(cppcoreguidelines-no-malloc,cppcoreguidelines-owning-memory,bugprone-multi-level-implicit-pointer-conversion)

	const auto target_uid = lookup_uid(username);
	if (!target_uid.has_value()) {
		return sd_bus_error_set(ret_error, "org.howdy.Authentication.InvalidUser", "Unknown user");
	}

	uid_t caller_uid = 0;
	r = query_caller_uid(message, caller_uid);
	if (r < 0) {
		return r;
	}
	const bool trusted = is_privileged(caller_uid, true);
	if (!trusted && *target_uid != caller_uid) {
		return sd_bus_error_set(ret_error, "org.howdy.Authentication.NotAuthorized", "Only the own user can be authenticated");
	}

	// Reject callers already known to be blocked by an active authentication,
	// and callers in cooldown, before reading and parsing the model again.
	{
		const std::lock_guard<std::mutex> lock(self->mutex_);
		if (!trusted && self->active_request_.has_value() && self->busy_callers_.contains(caller_uid)) {
			return sd_bus_error_set(ret_error, "org.howdy.Authentication.Busy", "An authentication is already running");
		}
		if (!trusted) {
			const auto cooldown = self->cooldown_until_.find(caller_uid);
			if (cooldown != self->cooldown_until_.end() && Clock::now() < cooldown->second) {
				return sd_bus_error_set(ret_error, "org.howdy.Authentication.Busy", "Too many authentications, try again in a moment");
			}
		}
	}

	// A user without a face model is answered at once, without the camera and whatever else is running. The
	// client must not tell it from a scan that is about to start, it would ask the user to look into the camera.
	const Preview preview = self->authenticator_.preview(username);
	const bool has_model = preview.has_face_model;

	// What the bus is asked about the caller, before the lock: the worker must not wait for the bus to
	// answer. The request closes the pidfd again, also when it is refused below
	auto request = std::make_shared<Request>();
	if (has_model) {
		if (track_client) {
			// Looked at by the worker at every frame, besides the connection that the event loop follows
			request->control.client_pidfd = client_pidfd_of(message);
		}
	}

	std::string request_id;
	{
		const std::lock_guard<std::mutex> lock(self->mutex_);
		if (self->stopping_) {
			return sd_bus_error_set(ret_error, "org.howdy.Authentication.Busy", "An authentication is already running");
		}
		// No camera is opened on the way to sleep, the client asks again
		if (has_model && self->sleeping_) {
			return sd_bus_error_set(ret_error, "org.howdy.Authentication.Sleeping", "The computer goes to sleep");
		}
		if (has_model && self->active_request_.has_value()) {
			if (!trusted) {
				self->busy_callers_.insert(caller_uid);
			}
			return sd_bus_error_set(ret_error, "org.howdy.Authentication.Busy", "An authentication is already running");
		}
		if (!trusted) {
			const auto cooldown = self->cooldown_until_.find(caller_uid);
			if (cooldown != self->cooldown_until_.end() && Clock::now() < cooldown->second) {
				return sd_bus_error_set(ret_error, "org.howdy.Authentication.Busy", "Too many authentications, try again in a moment");
			}
		}

		request_id = new_request_id();
		if (!has_model) {
			request->owner_uid = caller_uid;
			request->username = username;
			request->status = Status::NoEnrolledFaces;
			const auto now = Clock::now();
			request->finished = now;
			self->requests_[request_id] = request;
			// Nobody can use this to keep asking, either
			if (!trusted && self->authenticator_.start_cooldown().count() > 0) {
				self->cooldown_until_[caller_uid] = now + self->authenticator_.start_cooldown();
			}
			return sd_bus_reply_method_return(message, "s", request_id.c_str());
		}

		request->owner_uid = caller_uid;
		request->username = username;
		request->args = std::move(args);
		request->control.limit_timeout = !trusted;
		request->control.config_changed = preview.config_changed;
		request->control.extend_keepalive(INITIAL_KEEPALIVE);

		self->requests_[request_id] = request;
		self->busy_callers_.clear();
		self->active_request_ = request_id;
		self->pending_ = std::move(request);
	}
	self->wakeup_.notify_one();
	if (track_client) {
		self->watch_client(request_id, message);
	}

	return sd_bus_reply_method_return(message, "s", request_id.c_str());
}

int AuthenticationService::method_get_result(sd_bus_message* message, void* userdata, sd_bus_error* ret_error) {
	auto* self = static_cast<AuthenticationService*>(userdata);

	const char* request_id = nullptr;
	const int r = sd_bus_message_read(message, "s", &request_id);
	if (r < 0) {
		return r;
	}

	uid_t caller_uid = 0;
	if (const int q = query_caller_uid(message, caller_uid); q < 0) {
		return q;
	}

	Status status = Status::Error;
	bool loading = false;
	{
		const std::lock_guard<std::mutex> lock(self->mutex_);
		const auto it = self->requests_.find(request_id);
		// A request of somebody else does not exist for the caller
		if (it == self->requests_.end() || !may_access(caller_uid, it->second->owner_uid, true)) {
			return sd_bus_error_set(ret_error, "org.howdy.Authentication.UnknownRequest", "Unknown authentication request");
		}
		it->second->control.extend_keepalive(KEEPALIVE_EXTENSION);
		status = it->second->status;
		loading = status == Status::Running && !it->second->control.camera_open.load();
	}

	// syslog(LOG_DEBUG, "GetResult - request_id: %s, status: %s", request_id, to_string(status));
	// Nobody scans yet: the models are being loaded or the camera is being opened
	return sd_bus_reply_method_return(message, "s", loading ? "LOADING" : to_string(status));
}

int AuthenticationService::method_cancel(sd_bus_message* message, void* userdata, sd_bus_error* /*ret_error*/) {
	auto* self = static_cast<AuthenticationService*>(userdata);

	const char* request_id = nullptr;
	const int r = sd_bus_message_read(message, "s", &request_id);
	if (r < 0) {
		return r;
	}

	uid_t caller_uid = 0;
	if (const int q = query_caller_uid(message, caller_uid); q < 0) {
		return q;
	}

	bool cancelled = false;
	{
		const std::lock_guard<std::mutex> lock(self->mutex_);
		const auto it = self->requests_.find(request_id);
		if (it != self->requests_.end() && it->second->status == Status::Running && may_access(caller_uid, it->second->owner_uid, true)) {
			it->second->status = Status::Cancelling;
			it->second->control.cancel.store(true);
			cancelled = true;
		}
	}
	return sd_bus_reply_method_return(message, "b", static_cast<int>(cancelled));
}

int AuthenticationService::method_clear(sd_bus_message* message, void* userdata, sd_bus_error* /*ret_error*/) {
	auto* self = static_cast<AuthenticationService*>(userdata);

	const char* request_id = nullptr;
	const int r = sd_bus_message_read(message, "s", &request_id);
	if (r < 0) {
		return r;
	}
	uid_t caller_uid = 0;
	if (const int q = query_caller_uid(message, caller_uid); q < 0) {
		return q;
	}
	return sd_bus_reply_method_return(message, "b", static_cast<int>(self->clear(request_id, caller_uid)));
}

int AuthenticationService::on_cleanup_timer(sd_event_source* source, std::uint64_t /*usec*/, void* userdata) {
	static_cast<AuthenticationService*>(userdata)->purge_finished();
	sd_event_source_set_time_relative(source, CLEANUP_INTERVAL_USEC);
	sd_event_source_set_enabled(source, SD_EVENT_ON);
	return 0;
}

// -----------------------------------------------------------------------------
// SleepGuard
// -----------------------------------------------------------------------------

SleepGuard::SleepGuard(sd_bus* bus, AuthenticationService& service) : bus_(bus), service_(service) {
	const int r = sd_bus_match_signal(bus_, &slot_, LOGIN_BUS, LOGIN_PATH, LOGIN_INTERFACE, "PrepareForSleep", on_prepare_for_sleep, this);
	if (r < 0) {
		log(LOG_WARNING, std::string("Could not watch for the sleep of the computer: ") + std::strerror(-r));
		return;
	}
	take_lock();
}

SleepGuard::~SleepGuard() {
	release_lock();
	sd_bus_slot_unref(slot_);
}

void SleepGuard::take_lock() {
	if (lock_fd_ >= 0) {
		return;
	}
	sd_bus_error error = SD_BUS_ERROR_NULL;
	sd_bus_message* reply = nullptr;
	const int r = sd_bus_call_method(
		bus_, LOGIN_BUS, LOGIN_PATH, LOGIN_INTERFACE, "Inhibit", &error, &reply, "ssss", "sleep", "Howdy", "Release the camera before the computer sleeps",
		"delay");
	if (r < 0) {
		log(LOG_WARNING, std::string("Could not take a delay lock for the sleep: ") + (error.message != nullptr ? error.message : std::strerror(-r)));
		sd_bus_error_free(&error);
		return;
	}
	int fd = -1;
	if (sd_bus_message_read(reply, "h", &fd) >= 0 && fd >= 0) {
		// The descriptor belongs to the message
		lock_fd_ = fcntl(fd, F_DUPFD_CLOEXEC, 3);
	}
	sd_bus_message_unref(reply);
}

void SleepGuard::release_lock() {
	if (lock_fd_ >= 0) {
		close(lock_fd_);
		lock_fd_ = -1;
	}
}

int SleepGuard::on_prepare_for_sleep(sd_bus_message* message, void* userdata, sd_bus_error* /*ret_error*/) {
	auto* self = static_cast<SleepGuard*>(userdata);
	// Anybody can send a signal straight to the daemon: only the one of root (logind) counts
	uid_t sender_uid = 0;
	if (query_caller_uid(message, sender_uid) < 0 || !is_privileged(sender_uid, true)) {
		return 0;
	}
	int sleeping = 0;
	if (sd_bus_message_read(message, "b", &sleeping) < 0) {
		return 0;
	}
	if (sleeping != 0) {
		if (!self->service_.interrupt_for_sleep(SLEEP_WAIT)) {
			log(LOG_WARNING, "The authentication did not end before the computer goes to sleep");
		}
		// Now the computer can go to sleep
		self->release_lock();
	} else {
		self->service_.resume();
		self->take_lock();
	}
	return 0;
}

} // namespace howdy
