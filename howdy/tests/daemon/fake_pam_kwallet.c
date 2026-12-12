// Stands in for pam_kwallet5.so behind pam_howdy_if_authtok.so: says what it is called with, keeps the password in
// the handle as that one keeps its key, and says at the session what is there
#include <stdlib.h>
#include <string.h>

#include <security/pam_ext.h>
#include <security/pam_modules.h>

static void free_key(pam_handle_t* pamh, void* data, int error_status) {
	(void)pamh;
	(void)error_status;
	free(data);
}

PAM_EXTERN int pam_sm_authenticate(pam_handle_t* pamh, int flags, int argc, const char** argv) {
	const void* authtok = NULL;
	pam_get_item(pamh, PAM_AUTHTOK, &authtok);
	pam_info(pamh, "KWALLET <%s> %s", authtok != NULL ? (const char*)authtok : "(null)", argc > 0 ? argv[0] : "");
	if (authtok != NULL) {
		pam_set_data(pamh, "fake_kwallet_key", strdup(authtok), free_key);
	}
	return PAM_SUCCESS;
}

PAM_EXTERN int pam_sm_setcred(pam_handle_t* pamh, int flags, int argc, const char** argv) {
	pam_info(pamh, "SETCRED");
	return PAM_SUCCESS;
}

PAM_EXTERN int pam_sm_open_session(pam_handle_t* pamh, int flags, int argc, const char** argv) {
	const void* key = NULL;
	pam_get_data(pamh, "fake_kwallet_key", &key);
	pam_info(pamh, "SESSION <%s>", key != NULL ? (const char*)key : "(null)");
	return PAM_SUCCESS;
}
