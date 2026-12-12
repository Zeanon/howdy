// The module that the pam_howdy.so of the test asks for the password: writes the arguments it gets to the file
// in PAM_TEST_UNIX_ARGS, one per line, and leaves the rest to the real pam_unix.so (REAL_PAM_UNIX).
// With the argument "refuse" (password:refuse) it says that the password is wrong, whatever pam_unix.so says: in
// the namespace of the test that one can not look the password up and says that it can not tell
// With the argument "show_authtok" it is a module of the stack of its own instead: it says whether a password
// is there for it, with "print_authtok" which one. With "set_authtok" it is one that leaves a wrong password for the modules after it.
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <security/pam_ext.h>
#include <security/pam_modules.h>

PAM_EXTERN int pam_sm_authenticate(pam_handle_t* pamh, int flags, int argc, const char** argv) {
	if (argc == 1 && strcmp(argv[0], "show_authtok") == 0) {
		const void* authtok = NULL;
		pam_get_item(pamh, PAM_AUTHTOK, &authtok);
		pam_info(pamh, "AUTHTOK %s", authtok != NULL ? "set" : "unset");
		return PAM_SUCCESS;
	}
	if (argc == 1 && strcmp(argv[0], "print_authtok") == 0) {
		const void* authtok = NULL;
		pam_get_item(pamh, PAM_AUTHTOK, &authtok);
		pam_info(pamh, "TOKEN <%s>", authtok != NULL ? (const char*)authtok : "(null)");
		return PAM_SUCCESS;
	}
	if (argc == 1 && strcmp(argv[0], "set_authtok") == 0) {
		pam_set_item(pamh, PAM_AUTHTOK, "not the password");
		return PAM_IGNORE;
	}
	for (int i = 0; i < argc; i++) {
		// As if the right password had been typed
		if (strcmp(argv[i], "accept") == 0) {
			pam_set_item(pamh, PAM_AUTHTOK, "typed password");
			return PAM_SUCCESS;
		}
	}
	const char* path = getenv("PAM_TEST_UNIX_ARGS");
	if (path != NULL) {
		FILE* file = fopen(path, "w");
		if (file != NULL) {
			for (int i = 0; i < argc; i++) {
				fprintf(file, "%s\n", argv[i]);
			}
			fclose(file);
		}
	}
	// (stays loaded, as the module loads it for every authentication)
	void* handle = dlopen(REAL_PAM_UNIX, RTLD_NOW);
	if (handle == NULL) {
		return PAM_AUTHINFO_UNAVAIL;
	}
	int (*authenticate)(pam_handle_t*, int, int, const char**);
	*(void**)(&authenticate) = dlsym(handle, "pam_sm_authenticate");
	const int result = authenticate != NULL ? authenticate(pamh, flags, argc, argv) : PAM_AUTHINFO_UNAVAIL;
	for (int i = 0; i < argc; i++) {
		if (strcmp(argv[i], "refuse") == 0) {
			return PAM_AUTH_ERR;
		}
	}
	return result;
}
