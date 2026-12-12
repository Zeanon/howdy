#pragma once

#include <security/pam_modules.h>

// Puts the password of the wallet or keyring that the user has stored (howdy keyring set) into
// PAM_AUTHTOK, from where the modules after Howdy take it (pam_kwallet5, pam_gnome_keyring). Only works as
// root. Without one, or if it can not be unsealed, PAM_AUTHTOK stays as it is (see pam_howdy_if_authtok.so).
void hand_on_keyring_secret(pam_handle_t* pamh, const char* username);
