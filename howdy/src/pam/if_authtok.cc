// pam_howdy_if_authtok.so: calls another module only if there is a password in PAM_AUTHTOK, for the auth part
// of a stack with Howdy:
//
//   auth optional pam_howdy_if_authtok.so [quiet_missing] <module> [arguments of the module]
//
// quiet_missing writes nothing to the log if the module is not there.
//
// It is for modules that take the password of the login on the side and ask for one if there is none, as
// pam_kwallet5 does after a face or a finger without a stored password. The login screen of GDM can not take
// that: it aborts while the prompt that workaround=native has ended is still open for it. Without a password
// nothing happens and PAM_AUTHTOK stays as it is. Not for a module that decides about the login, that one would
// be skipped.
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <dlfcn.h>
#include <syslog.h>
#include <unistd.h>

#include <security/pam_modules.h>

#include <vars.hh>

#include "log.hh"

namespace {

// Calls the function of the module in the first argument after the own options, with the arguments after it
int call_module(const char* name, pam_handle_t* pamh, int flags, int argc, const char** argv) {
	// The own options are before the module, what comes after it belongs to the module
	const bool quiet_missing = argc > 0 && std::strcmp(argv[0], "quiet_missing") == 0;
	if (quiet_missing) {
		argc--;
		argv++;
	}
	if (argc < 1) {
		howdy_log(LOG_ERR, "pam_howdy_if_authtok.so needs the module to call as argument");
		return PAM_SERVICE_ERR;
	}
	// As in the files of /etc/pam.d, a name without a path is one of the modules of the system
	char path[4096];
	const int length = argv[0][0] == '/' ? std::snprintf(path, sizeof(path), "%s", argv[0])
	                                     : std::snprintf(path, sizeof(path), "%s/%s", PAM_MODULE_DIR, argv[0]);
	if (length < 0 || static_cast<size_t>(length) >= sizeof(path)) {
		howdy_log(LOG_ERR, "The path of the module %s is too long", argv[0]);
		return PAM_MODULE_UNKNOWN;
	}
	if (quiet_missing && access(path, F_OK) != 0 && errno == ENOENT) {
		return PAM_MODULE_UNKNOWN;
	}
	// Stays loaded: PAM calls the cleanup functions of what it keeps in the handle later
	void* handle = dlopen(path, RTLD_NOW | RTLD_NODELETE);
	if (handle == nullptr) {
		howdy_log(LOG_ERR, "Failed to load %s: %s", path, dlerror());
		return PAM_MODULE_UNKNOWN;
	}
	auto* function = reinterpret_cast<int (*)(pam_handle_t*, int, int, const char**)>(dlsym(handle, name));
	int result = PAM_MODULE_UNKNOWN;
	if (function != nullptr) {
		result = function(pamh, flags, argc - 1, argv + 1);
	} else {
		howdy_log(LOG_ERR, "%s has no %s", path, name);
	}
	dlclose(handle);
	return result;
}

// The name under which the handle keeps that the module of a line was called, made of all its arguments: lines
// that differ in them have their own. (One that does not fit is cut off.)
void mark_name(char (&name)[4096], int argc, const char** argv) {
	auto length = static_cast<std::size_t>(std::snprintf(name, sizeof(name), "pam_howdy_if_authtok"));
	for (int i = 0; i < argc && length < sizeof(name); i++) {
		length += static_cast<std::size_t>(std::snprintf(name + length, sizeof(name) - length, " %s", argv[i]));
	}
}

} // namespace

PAM_EXTERN int pam_sm_authenticate(pam_handle_t* pamh, int flags, int argc, const char** argv) {
	char mark[4096];
	mark_name(mark, argc, argv);
	const void* token = nullptr;
	const bool there = pam_get_item(pamh, PAM_AUTHTOK, &token) == PAM_SUCCESS && token != nullptr;
	// For pam_setcred, also over one from an authentication before on this handle. Only whether it is set counts
	static const char CALLED = '\0';
	if (pam_set_data(pamh, mark, there ? const_cast<char*>(&CALLED) : nullptr, nullptr) != PAM_SUCCESS) {
		howdy_log(LOG_ERR, "Failed to keep that %s is called", argc > 0 ? argv[0] : "the module");
	}
	return there ? call_module("pam_sm_authenticate", pamh, flags, argc, argv) : PAM_IGNORE;
}

// PAM has cleared PAM_AUTHTOK by now, so what pam_sm_authenticate() did decides
PAM_EXTERN int pam_sm_setcred(pam_handle_t* pamh, int flags, int argc, const char** argv) {
	char mark[4096];
	mark_name(mark, argc, argv);
	const void* called = nullptr;
	if (pam_get_data(pamh, mark, &called) != PAM_SUCCESS || called == nullptr) {
		return PAM_IGNORE;
	}
	return call_module("pam_sm_setcred", pamh, flags, argc, argv);
}
