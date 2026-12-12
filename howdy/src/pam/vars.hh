const auto CONFIG_FILE_PATH = "@config_file_path@";
// The module that checks the password if both are asked at the same time
const auto PAM_UNIX_PATH = "@pam_unix_path@";
// Where pam_howdy_if_authtok.so finds a module that is named without a path
const auto PAM_MODULE_DIR = "@pam_module_dir@";

const auto HOWDY_BUS = "@authentication_bus@";
const auto AUTHENTICATION_PATH = "@authentication_path@";
const auto AUTHENTICATION_INTERFACE = "@authentication_interface@";

// Where systemd unseals the stored password of the wallet or keyring
const auto CREDENTIALS_SOCKET = "@credentials_socket@";
const auto USER_MODELS_DIR = "@user_models_dir@";
