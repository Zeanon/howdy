#include "gdbus_client.hh"

#include <cerrno>
#include <cstring>
#include <memory>

#include <gio/gunixfdlist.h>

#include "paths.hh"
#include "secret_pipe.hh"

namespace gtkui {

namespace {

// The daemon answers a failed authorization with this name
constexpr const char* NOT_AUTHORIZED_ERROR = howdy::paths::MANAGEMENT_NOT_AUTHORIZED_ERROR;

// The time the user gets to answer the password prompt of polkit
constexpr gint TIMEOUT_MSEC = 300 * 1000;

struct Pending {
	ManagementClient::Callback callback;
	// The reply is an answer, not a success flag: false is no failure
	bool asks = false;
};

void on_reply(GObject* source, GAsyncResult* async_result, gpointer data) {
	const std::unique_ptr<Pending> pending(static_cast<Pending*>(data));

	ManagementResult result;
	GError* error = nullptr;
	GVariant* reply = g_dbus_connection_call_finish(G_DBUS_CONNECTION(source), async_result, &error);

	if (reply != nullptr) {
		result.ok = true;
		// List answers with its JSON, the others with a success flag
		if (g_variant_is_of_type(reply, G_VARIANT_TYPE("(s)"))) {
			const gchar* json = nullptr;
			g_variant_get(reply, "(&s)", &json);
			result.reply = json;
		} else if (g_variant_is_of_type(reply, G_VARIANT_TYPE("(b)"))) {
			gboolean success = FALSE;
			g_variant_get(reply, "(b)", &success);
			result.ok = success || pending->asks;
			result.flag = success != FALSE;
			if (!result.ok) {
				result.error = "The management daemon did not accept the request";
			}
		}
		g_variant_unref(reply);
	} else {
		if (g_dbus_error_is_remote_error(error)) {
			gchar* name = g_dbus_error_get_remote_error(error);
			result.not_authorized = name != nullptr && std::string(name) == NOT_AUTHORIZED_ERROR;
			g_free(name);
		}
		// Without the name of the D-Bus error in front of it
		g_dbus_error_strip_remote_error(error);
		result.error = error->message;
		g_clear_error(&error);
	}

	pending->callback(result);
}

// Gives the callback the failure from the main loop, like the answer of a call
void report_failure(ManagementClient::Callback callback, const std::string& problem) {
	auto* failed = new std::pair<ManagementClient::Callback, std::string>(std::move(callback), problem); // NOLINT(cppcoreguidelines-owning-memory)
	g_idle_add(
		+[](gpointer data) -> gboolean {
			const std::unique_ptr<std::pair<ManagementClient::Callback, std::string>> failed(static_cast<std::pair<ManagementClient::Callback, std::string>*>(data));
			ManagementResult result;
			result.error = failed->second;
			failed->first(result);
			return G_SOURCE_REMOVE;
		},
		failed);
}

// The reply of polkit to CheckAuthorization
void on_authorization(GObject* source, GAsyncResult* async_result, gpointer data) {
	const std::unique_ptr<Pending> pending(static_cast<Pending*>(data));

	ManagementResult result;
	GError* error = nullptr;
	GVariant* reply = g_dbus_connection_call_finish(G_DBUS_CONNECTION(source), async_result, &error);

	if (reply != nullptr) {
		gboolean authorized = FALSE;
		gboolean challenge = FALSE;
		g_variant_get(reply, "((bba{ss}))", &authorized, &challenge, nullptr);
		result.ok = authorized != FALSE;
		result.not_authorized = authorized == FALSE;
		if (result.not_authorized) {
			result.error = challenge != FALSE ? "Polkit authorization denied (authentication required)" : "Polkit authorization denied";
		}
		g_variant_unref(reply);
	} else {
		result.error = error->message;
		g_clear_error(&error);
	}

	pending->callback(result);
}

} // namespace

ManagementClient::~ManagementClient() {
	if (connection_ != nullptr) {
		g_object_unref(connection_);
	}
}

bool ManagementClient::connect(std::string& problem) {
	if (connection_ == nullptr) {
		GError* error = nullptr;
		connection_ = g_bus_get_sync(G_BUS_TYPE_SYSTEM, nullptr, &error);
		if (connection_ == nullptr) {
			problem = error != nullptr ? error->message : "No connection to the system bus";
			g_clear_error(&error);
			return false;
		}
	}
	return true;
}

void ManagementClient::authorize(Callback callback) {
	std::string problem;
	if (!connect(problem)) {
		// The first call to the daemon reports it
		report_failure(std::move(callback), problem);
		return;
	}

	// The daemon is started while the user types the password, its answer is not needed
	g_dbus_connection_call(
		connection_, "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "StartServiceByName",
		g_variant_new("(su)", howdy::paths::MANAGEMENT_BUS, 0U), nullptr, G_DBUS_CALL_FLAGS_NONE, -1, nullptr, nullptr, nullptr);

	// The subject is the connection the daemon is called over, the action has the name of its interface
	GVariantBuilder subject;
	g_variant_builder_init(&subject, G_VARIANT_TYPE("a{sv}"));
	g_variant_builder_add(&subject, "{sv}", "name", g_variant_new_string(g_dbus_connection_get_unique_name(connection_)));
	GVariantBuilder details;
	g_variant_builder_init(&details, G_VARIANT_TYPE("a{ss}"));
	constexpr guint32 ALLOW_USER_INTERACTION = 1;

	auto* pending = new Pending{std::move(callback)}; // NOLINT(cppcoreguidelines-owning-memory)
	g_dbus_connection_call(
		connection_, "org.freedesktop.PolicyKit1", "/org/freedesktop/PolicyKit1/Authority", "org.freedesktop.PolicyKit1.Authority",
		"CheckAuthorization",
		g_variant_new("((sa{sv})sa{ss}us)", "system-bus-name", &subject, howdy::paths::MANAGEMENT_INTERFACE, &details, ALLOW_USER_INTERACTION, ""),
		G_VARIANT_TYPE("((bba{ss}))"), G_DBUS_CALL_FLAGS_NONE, TIMEOUT_MSEC, nullptr, on_authorization, pending);
}

void ManagementClient::call(const char* method, GVariant* parameters, Callback callback, bool asks, GUnixFDList* fds) {
	std::string problem;
	if (!connect(problem)) {
		g_variant_unref(g_variant_ref_sink(parameters));
		report_failure(std::move(callback), problem);
		return;
	}

	auto* pending = new Pending{std::move(callback), asks}; // NOLINT(cppcoreguidelines-owning-memory)
	g_dbus_connection_call_with_unix_fd_list(
		connection_, howdy::paths::MANAGEMENT_BUS, howdy::paths::MANAGEMENT_PATH, howdy::paths::MANAGEMENT_INTERFACE, method, parameters, nullptr,
		G_DBUS_CALL_FLAGS_NONE, TIMEOUT_MSEC, fds, nullptr, on_reply, pending);
}

void ManagementClient::list(const std::string& user, Callback callback) {
	call("List", g_variant_new("(s)", user.c_str()), std::move(callback));
}

void ManagementClient::add(const std::string& user, const std::string& model_json, Callback callback) {
	call("Add", g_variant_new("(ss)", user.c_str(), model_json.c_str()), std::move(callback));
}

void ManagementClient::remove(const std::string& user, std::int64_t id, const std::string& expected_label, std::int64_t expected_time, Callback callback) {
	call(
		"Remove", g_variant_new("(sxsx)", user.c_str(), static_cast<gint64>(id), expected_label.c_str(), static_cast<gint64>(expected_time)),
		std::move(callback));
}

void ManagementClient::rename(
	const std::string& user, std::int64_t id, const std::string& expected_label, std::int64_t expected_time, const std::string& label, Callback callback) {
	call(
		"Rename", g_variant_new("(sxsxs)", user.c_str(), static_cast<gint64>(id), expected_label.c_str(), static_cast<gint64>(expected_time), label.c_str()),
		std::move(callback));
}

void ManagementClient::has_secret(const std::string& user, Callback callback) {
	call("HasSecret", g_variant_new("(s)", user.c_str()), std::move(callback), true);
}

void ManagementClient::set_secret(const std::string& user, const std::string& secret, Callback callback) {
	// The pipe refers to the memory it is made from until the daemon has read it, the field can be
	// changed or gone by then. So it is made from a copy that is kept for the answer.
	auto kept = std::make_shared<howdy::LockedPage>();
	const std::size_t length = secret.size();
	int fd = -1;
	if (kept->data() == nullptr || length >= howdy::LockedPage::SIZE) {
		errno = kept->data() == nullptr ? ENOMEM : EMSGSIZE;
	} else {
		std::memcpy(kept->data(), secret.data(), length);
		fd = howdy::secret_pipe(kept->data(), length);
	}
	if (fd < 0) {
		report_failure(std::move(callback), std::string("Failed to hand over the password: ") + g_strerror(errno));
		return;
	}
	// The list closes the descriptor, "h" is its place in the list
	GUnixFDList* fds = g_unix_fd_list_new_from_array(&fd, 1);
	call(
		"SetSecret", g_variant_new("(sh)", user.c_str(), 0),
		[kept, callback = std::move(callback)](const ManagementResult& result) mutable {
			kept.reset();
			callback(result);
		},
		false, fds);
	g_object_unref(fds);
}

void ManagementClient::remove_secret(const std::string& user, Callback callback) {
	call("RemoveSecret", g_variant_new("(s)", user.c_str()), std::move(callback));
}

} // namespace gtkui
