/* A stand-in for the functions of libsystemd that tell if the login session is remote, preloaded into
 * the test of the PAM module. HOWDY_TEST_REMOTE=1 makes the session a remote one, otherwise it is
 * local, whatever the session the test is started from.
 *
 * HOWDY_TEST_NO_SESSION=1: the process belongs to no session. It runs for the user 4242 then, or for
 * nobody with HOWDY_TEST_NO_OWNER=1. HOWDY_TEST_OTHER_UID names the user who has another session, and
 * HOWDY_TEST_OTHER says which one: "remote", "closing" (a remote one that has ended) or "local". */
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

static int is_set(const char* name) {
	const char* value = getenv(name);
	return value != NULL && value[0] == '1';
}

static const char* other(void) {
	const char* value = getenv("HOWDY_TEST_OTHER");
	return value != NULL ? value : "";
}

int sd_pid_get_session(pid_t pid, char** session) {
	(void)pid;
	if (is_set("HOWDY_TEST_NO_SESSION")) {
		return -ENODATA;
	}
	*session = strdup("test");
	return *session != NULL ? 0 : -1;
}

int sd_pid_get_owner_uid(pid_t pid, uid_t* uid) {
	(void)pid;
	if (is_set("HOWDY_TEST_NO_OWNER")) {
		return -ENODATA;
	}
	*uid = 4242;
	return 0;
}

int sd_uid_get_sessions(uid_t uid, int require_active, char*** sessions) {
	const char* value = getenv("HOWDY_TEST_OTHER_UID");
	(void)require_active;
	*sessions = NULL;
	if (value == NULL || (uid_t)strtoul(value, NULL, 10) != uid) {
		return 0;
	}
	*sessions = calloc(2, sizeof(char*));
	if (*sessions == NULL) {
		return -ENOMEM;
	}
	(*sessions)[0] = strdup("other");
	return 1;
}

int sd_session_get_state(const char* session, char** state) {
	(void)session;
	*state = strdup(strcmp(other(), "closing") == 0 ? "closing" : "active");
	return *state != NULL ? 0 : -ENOMEM;
}

int sd_session_is_remote(const char* session) {
	if (strcmp(session, "other") == 0) {
		return strcmp(other(), "local") != 0;
	}
	return is_set("HOWDY_TEST_REMOTE");
}
