![](https://boltgolt.nl/howdy/banner.png)

<p align="center">
	<a href="https://github.com/boltgolt/howdy/releases">
		<img src="https://img.shields.io/github/release/boltgolt/howdy.svg?colorB=4c1">
	</a>
	<a href="https://github.com/boltgolt/howdy/graphs/contributors">
		<img src="https://img.shields.io/github/contributors/boltgolt/howdy.svg?style=flat">
	</a>
	<a href="https://www.buymeacoffee.com/boltgolt">
		<img src="https://img.shields.io/badge/endpoint.svg?url=https://boltgolt.nl/howdy/shield.json">
	</a>
	<a href="https://aur.archlinux.org/packages/howdy">
		<img src="https://img.shields.io/aur/votes/howdy?color=4c1&label=aur%20votes">
	</a>
</p>

Howdy provides Windows Hello™ style authentication for Linux. Use your built-in IR emitters and camera in combination with facial recognition to prove who you are.

Using the central authentication system (PAM), this works everywhere you would otherwise need your password: login, lock screen, sudo, su, polkit, etc.

## Contents

- [How it works](#how-it-works)
- [Installation](#installation)
- [Setup](#setup)
- [Configuration](#configuration)
- [Command line](#command-line)
- [Troubleshooting](#troubleshooting)
- [Uninstallation](#uninstallation)
- [Contributing](#contributing)
- [A note on security](#a-note-on-security)

## How it works

Howdy consists of a few cooperating components:

| Component | Description |
|-----------|-------------|
| `pam_howdy.so` | The PAM module. It asks the authentication daemon to verify the user and can also run a fingerprint or password prompt in parallel. |
| `howdy-authentication-daemon` | Runs as a systemd service, keeps the models loaded and does the camera capture, face detection, recognition and the anti-spoofing checks. |
| `howdy-management-daemon` | Stores and manages the face models of the users. Accessed through D-Bus and polkit. |
| `howdy` | The command line tool. It also contains the configuration window (`howdy gui`, also available as `howdy-gtk`). |
| `howdy-auth-popup.service` | Optional user service that shows a popup while a scan is running. |

Everything is written in C++. The authentication daemon, the management daemon, the command line tool and the configuration window each also exist as a Python implementation, which can be chosen at build time (see [Build options](#build-options)).

Two recognition backends are available:

- **dlib** (default): works everywhere. It has two face detectors, selected with `use_cnn` in `[face_authentication]`:
  - **HOG** (`use_cnn = false`, default): fast on the CPU, less accurate.
  - **CNN** (`use_cnn = true`): much more accurate, but needs a lot more power and is meant to run on a GPU to be fast enough. It uses the `mmod_human_face_detector` model.
- **OpenVINO**: runs on Intel iGPUs / CPUs and is a lot faster. Needs additional models and the OpenVINO runtime at build time.

## Installation

Howdy is packaged for Debian/Ubuntu, Arch Linux, Fedora and openSUSE. If you are interested in packaging Howdy for your distro, don't hesitate to open an issue. The packages are maintained separately, so they may not offer every build option described in this document.

**Note:** The build of dlib can hang on 100% for over a minute, give it time.

### Packages

#### Ubuntu or Linux Mint

Run the installer by pasting (`ctrl+shift+V`) the following commands into the terminal one at a time:

```
sudo add-apt-repository ppa:boltgolt/howdy
sudo apt update
sudo apt install howdy-gtk
```

This  installs Howdy together with its graphical interface. Once installed, run this command to use the installation wizard:

```
howdy-gtk
```

#### Debian

Build the package from the source (the build dependencies are listed in `debian/control`) and install it with apt:

```
sudo apt build-dep .
dpkg-buildpackage -us -uc -b
sudo apt install ../howdy_*.deb
```

Then download the dlib models and start the authentication service:

```
sudo /usr/share/howdy/dlib-models/install.sh
sudo systemctl restart howdy-authentication.service
```

The package holds the C++ implementation without OpenVINO and without the [encryption of the face models](#encrypting-the-face-models), for these build from source. The configuration is `/etc/howdy/config.ini`. Face models of older packages are moved to `/var/lib/howdy/models`, a file that can not be moved there (there is another model of the same user) is reported and stays, only readable for root. `apt purge howdy` deletes all of them.

#### Arch Linux

Build the package from the source and install it:

```
cd howdy/archlinux/howdy
makepkg -si
```

Dependencies that are not in the official repositories (check `dlib`) have to be installed from the AUR first, `makepkg` does not fetch them. The package holds what the Debian package holds: the C++ implementation without OpenVINO and without the [encryption of the face models](#encrypting-the-face-models). The PAM configuration is not changed, the messages of the installation say what is left to do. The package has not been tried on Arch Linux yet.

The `howdy` package of the AUR holds the upstream project, not this one.

#### Fedora

The `howdy` package is available as a [Fedora COPR repository](https://copr.fedorainfracloud.org/coprs/alvarogarinf/howdy/), install it by simply executing the following commands in a terminal:

```
sudo dnf copr enable alvarogarinf/howdy
sudo dnf --refresh install howdy
```

See the link to the COPR repository for detailed configuration steps.

#### openSUSE

Go to the [openSUSE wiki page](https://en.opensuse.org/SDB:Facial_authentication) for detailed installation instructions.

### Building from source

If there is no package for your distribution, or you want to change the build options, build Howdy from source as described in the following sections.

### Dependencies

Building Howdy needs a C++20 compiler, the following build tools and development packages:

- meson (version 1.1.0 or higher), ninja, pkg-config
- Python 3 (used by meson, and by the optional Python components)
- PAM, libevdev, libinih (INIReader), libsystemd
- GTK 3 (version 3.24 or higher), cairo and GIO
- OpenCV 4
- dlib, BLAS and LAPACK
- nlohmann-json
- OpenSSL (`libssl-dev`)
- `wget` or `curl` and `bzip2` to download the models
- `v4l-utils` to find your IR camera (recommended)

On Debian/Ubuntu:

```
sudo apt-get update && sudo apt-get install -y \
	git build-essential meson ninja-build pkg-config python3 python3-venv \
	libpam0g-dev libevdev-dev libinih-dev libsystemd-dev libssl-dev libgtk-3-dev \
	libopencv-dev libdlib-dev libblas-dev liblapack-dev nlohmann-json3-dev \
	wget bzip2 v4l-utils
```

Package names differ on other distributions. If `INIReader` is not found, meson falls back to fetching the `inih` subproject.

#### OpenVINO (optional)

OpenVINO is picked up automatically (`-Dopenvino=auto`), in this order:

1. A system wide installation (CMake config or pkg-config)
2. The runtime of the `openvino` pip wheel in the Python environment configured with `python_path`

To use the pip wheel, install it into the Howdy virtual environment, see [Python environment](#python-environment). The installation then makes the directory `<install_dir>/OpenVINO` (`-Dopenvino_runtime_dir`) with a link to every library of the wheel, and the programs find OpenVINO there. The links point to the wheel, which has to stay where it was when you built.

##### NPU

The NPU needs the user space driver of Intel (`linux-npu-driver`): the compiler (`libopenvino_intel_npu_compiler*.so`) and `libze_intel_npu`. The plugin of OpenVINO looks for its compiler next to itself, so give the directory of the driver to meson, its libraries are linked into the OpenVINO directory. `./install.sh` does that by itself if the snap `intel-npu-driver` is there and `npu_driver_dir` is not set. By hand, for the snap:

```
meson configure build -Dnpu_driver_dir=/snap/intel-npu-driver/current/usr/lib/x86_64-linux-gnu
```

The loader of Level Zero does not find the driver through the links, it has to be named: Howdy does that itself when it loads OpenVINO, unless `ZE_ENABLE_ALT_DRIVERS` is set already. With the driver linked, the service override of the setup step (see [Give the daemons camera access](#3-give-the-daemons-camera-access)) has the two lines for the NPU switched on, `DeviceAllow=/dev/accel/accel0 rw` and `Environment=ZE_ENABLE_ALT_DRIVERS=<install_dir>/OpenVINO/libze_intel_npu.so`. Without the driver they are comments. Then set `openvino_device = NPU`. If the compiler says "Unsupported platform", the NPU was not found (the driver is not linked, or the service has no access to the device) or the compiler is too old for it.

Use `-Dopenvino=disabled` to build without it, or `-Dopenvino=enabled` to fail if it can't be found.

### Python environment

Meson needs a Python interpreter, and Howdy installs its Python code and the Python components into the virtual environment (`venv`) behind `python_path`. The default is `<install_dir>/.venv/bin/python3`, e.g. `/usr/local/lib/x86_64-linux-gnu/Howdy/.venv/bin/python3`. You need it if you

- use any Python implementation (`-Dauth_daemon=python`, `-Dmanagement_daemon=python`, `-Dcli=python` or `-Dgtk_app=python`),
- want OpenVINO from the `openvino` pip wheel, or
- use the Python implementation of the authentication daemon together with the `hotkey` rubber stamp (the C++ daemon has its own implementation).

The environment has to exist **before** `meson setup`, because the interpreter is looked up then. Modern distributions refuse to install pip packages into the system Python ([PEP 668](https://peps.python.org/pep-0668/)), so a venv is the proper way. Don't use `--break-system-packages`, and always call the pip of the venv (not the system `pip`), also when using `sudo`.

1. Create an isolated environment where `python_path` points to. It deliberately does **not** use `--system-site-packages`: Howdy runs as root, and a venv that is cut off from the system packages can't be influenced by anything installed globally or in a user directory (no dependency injection). Everything the Python components import comes from this one directory, which only root can write to.

   ```
   sudo apt-get install -y python3-venv python3-dev
   sudo python3 -m venv /usr/local/lib/x86_64-linux-gnu/Howdy/.venv
   ```

   To keep it elsewhere, create it there and pass it to meson with `-Dpython_path=/path/to/.venv/bin/python3`. Keep that directory owned by root and not writable by other users.

2. Install **all** Python dependencies into it with the pip of the venv. Nothing is taken from the system, so numpy, OpenCV and PyGObject need to be installed too:

   ```
   VENV_PIP=/usr/local/lib/x86_64-linux-gnu/Howdy/.venv/bin/pip

   # Needed to compile PyGObject (GUI, popup, enrollment dialog) and dlib
   sudo apt-get install -y build-essential cmake pkg-config \
   	libgirepository1.0-dev libcairo2-dev gir1.2-gtk-3.0 \
   	libblas-dev liblapack-dev

   sudo $VENV_PIP install numpy opencv-python dbus-next PyGObject pycairo

   # Python implementation of the dlib backend (compiles dlib, takes a while)
   sudo $VENV_PIP install dlib

   # OpenVINO backend, either as the C++ runtime or for the Python daemon
   sudo $VENV_PIP install openvino

   # Hotkey rubber stamp of the Python authentication daemon
   sudo $VENV_PIP install keyboard

   # Encryption of the face models with the Python daemons (models_key_file option)
   sudo $VENV_PIP install cryptography
   ```

   Install only what you use. If you only need the OpenVINO runtime for the C++ daemon, `openvino` is enough. PyGObject loads the GTK typelibs (`gir1.2-gtk-3.0`) from the system, those are data files, not Python code. `opencv-python` ships its own OpenCV, if you only need the daemon without `howdy test` windows, `opencv-python-headless` works as well.

   Pin the versions (`pip install numpy==X.Y.Z ...`, or a `--require-hashes` requirements file) if you want reproducible installs and protection against a tampered package update.

3. Configure meson so it installs into that environment, then build and install as described above:

   ```
   meson setup build --python.install-env venv
   ```

   With a venv at the default location this is already what `./install.sh` does when there is no build directory yet (and `--reconfigure`, which keeps the options of the old one).

Reinstalling Howdy replaces the `howdy` package in the venv. `install.sh` removes the old copies first, so no stale files stay behind. If your Python version changes (e.g. after a distribution upgrade), recreate the venv and reinstall.

### Build

Clone the repository to somewhere it won't be accidentally modified, then configure and compile:

```
git clone https://github.com/boltgolt/howdy.git
cd howdy

meson setup build --python.install-env venv
meson compile -C build
```

### Install

The repository contains an `install.sh` script that compiles, installs and (re)starts everything:

```
./install.sh
```

It calls `sudo` where needed. In detail it:

- rebuilds the project and the additional files
- creates the user models directory with the right permissions
- runs `meson install`
- enables and (re)starts `howdy-authentication.service`
- enables the `howdy-auth-popup.service` user service

Other arguments are refused, build options are set with `meson configure build -D...`. Without a build directory it sets one up first. Add `--reconfigure` to remove and recreate it, the options that were chosen for it (`-D...`) are kept.

At the end the script tells you to run the model installers if the face models are not installed yet, see below. Without the installer script you can also install manually with `sudo meson install -C build`. That does not create the key of the [face model encryption](#encrypting-the-face-models), without which the services do not start: run `./install.sh`, or build with `-Dmodels_key_file=`.

Howdy is installed to `/usr/local/lib/<multiarch>/Howdy`, the configuration to `/usr/local/etc/howdy`, the PAM module to the `security` directory below the library directory of the system (`/lib/<multiarch>/security` on Debian and Ubuntu) and the models to `/usr/local/share/howdy`. All of these locations can be changed, see [Build options](#build-options).

An older installation may have put `pam_howdy.so` somewhere else, for example into `/usr/lib/security`. PAM files that name it with its full path go on loading that old module. After an update run `sudo pam-auth-update`, install the additional PAM files again if you use them (`sudo additional/install-additional.sh`, see [Setup](#setup)) and delete the old module when no file in `/etc/pam.d` names it any more. `./install.sh` says so when it finds one.

### Encrypting the face models

The face models are only readable by root. They are also encrypted (AES-256-GCM), which needs a TPM 2.0. Without one, build with `-Dmodels_key_file=` (empty), the models are plain JSON then. The key is a systemd credential that is sealed to the TPM, so it never lies on the disk in the clear.

**What this protects against, and what not.** The key is sealed to the TPM of this computer, **without PCRs**, so it is not tied to a boot state. The encrypted files are therefore useless when they are copied to *another* computer, or if only the disk is taken out. They are **not** protected against someone who has the computer itself: whoever boots it from a USB stick and is root there can read the credential from the disk and ask the TPM to unseal it, because nothing in the TPM checks what was booted. Also not against root on the running system, or an attacker who can change the boot chain. Against theft of the whole computer, encrypt the disk with LUKS and bind it to the TPM (`systemd-cryptenroll`), then the models are protected with everything else on it.

```bash
sudo systemd-creds has-tpm2   # must report "yes"
meson setup build -Dmodels_key_file=   # only without a TPM, or to keep the models unencrypted
```

`install.sh` creates the sealed key if it does not exist yet, and both services get it with `LoadCredentialEncrypted=`. With an empty `models_key_file` there is no key.

- **Migration:** as long as there is no key, plain files are read. With a key only encrypted files count, a plain one is refused until it is encrypted. `./install.sh` encrypts all plain model files at the end, when `models_key_file` is set. `./install.sh --encrypt-models` does only that, without installing. A file it can not read as models is reported and left alone (the installation goes on), one that is already encrypted is only checked, and it can be run again at any time. It works with the C++ and with the Python management daemon. Plain files that were deleted earlier can not be wiped from an SSD reliably.
- **Authenticated:** the file format (`HWDM`, version, nonce, ciphertext, tag) authenticates the user and file name, so a file of one user can not be passed off as the file of another and nobody can add encodings without the key. A plain file is not accepted instead.
- **Recovery key:** When `install.sh` creates the key it shows it once, as 64 hex digits (`xxxxxxxx-xxxxxxxx-…`). It is not stored anywhere, write it down and keep it away from the computer. The recovery key is the key of the models itself, so whoever has it can read the models of a copied disk.
- **After a TPM or firmware change** the key can not be unsealed any more and the services fail to start. Seal the recovery key to the new TPM and the models are kept:

```bash
./install.sh --restore-models-key
```

  Before it is sealed, the key is checked against the encrypted model files, a wrong key is refused and nothing changes (without an encrypted file there is nothing to check against). The old credential is kept as `models-key.cred.old`. Without the recovery key the only way is to delete the models and the credential and to enroll your face anew. The password stays the fallback.
- **Python daemons** (`-Dauth_daemon=python`, `-Dmanagement_daemon=python`) need the Python package `cryptography` in the venv (`sudo /usr/local/lib/x86_64-linux-gnu/Howdy/.venv/bin/python3 -m pip install cryptography`; if the `pip` script of the venv does not run, its first line points to an old place of the venv, `python3 -m pip` does not need it). The management daemon needs Python 3.10 or newer (`os.splice`, to read the pipe of the keyring password).
- **`howdy test`** needs no access to the models: it sends each face it finds to the management daemon, which compares it with the models of the user and answers with the best value and the label. The models are not given out. The daemon only answers **root**, so run it with `sudo howdy test` (as the user that started sudo, `-U` selects another one). The answers say how far a face is from the models, for any face a program sends, and a program that may ask often enough could work out the face model from them, so a program of your user must not be able to ask: the D-Bus policy lets only root call `Compare`, and the daemon checks it again. Root needs no polkit for it, it can read the models anyway. The key stays in the daemon. The window of `howdy test` always uses X (XWayland on a Wayland session, `QT_QPA_PLATFORM=xcb`), like the other windows of Howdy (`GDK_BACKEND`), because the native Wayland window of OpenCV is slow and the video stutters. The daemon is started by D-Bus on the first call and stays for 30 seconds after the last frame.

### Unlocking the wallet or keyring

A face or a fingerprint gives no password, so KWallet and GNOME Keyring would ask for theirs after such a login. Howdy can store it and hand it to them:

```bash
sudo howdy keyring set      # asks for the password of the wallet or keyring, and before it replaces one (-y does not)
sudo howdy keyring status
sudo howdy keyring remove
```

It needs:

- A TPM 2.0 and a systemd with the credential service (`systemd-creds.socket`): systemd seals the password to the TPM (`systemd-creds`, without PCRs) and unseals it for root. Neither the daemons nor the module open the TPM themselves, and the encryption of the face models is not needed.
- The management daemon and the command line program, the C++ or the Python ones. The PAM module is C++ in any case.
- A service of PAM that is listed in `keyring_services` in `[core]` and runs as root, as a login screen does. Lock screens of a session are not served.
- The Howdy line of that file has to jump past `pam_unix` after a success (`success=2` as in the sample for GDM, not `optional`). Else `pam_unix` checks the stored password, or asks for one if there is none.
- `pam_kwallet5.so` (through `pam_howdy_if_authtok.so`, see below) or `pam_gnome_keyring.so` in that file of `/etc/pam.d`, in the `auth` part **after** Howdy, where a success of Howdy still reaches them. After `sufficient pam_howdy.so` they are skipped. The session part is the usual one, `pam_kwallet5.so auto_start` or `pam_gnome_keyring.so auto_start`.

```
auth		optional		pam_howdy_if_authtok.so pam_kwallet5.so
```

`pam_howdy_if_authtok.so [quiet_missing] <module> [arguments]` calls the module with these arguments, but only if a password is there. The module is a name from the directory of `pam_unix.so` or a full path. With `quiet_missing` nothing is written to the log if the module is not installed. Do not put `pam_kwallet5.so` without it in the `auth` part: without a password (a face or a finger, and none stored) it asks for one, and the login screen of GDM can crash at that. The same goes for any other module that asks for a password after Howdy. Use it only for modules that take the password on the side: a module that decides about the login would be skipped without a password.

After a login of Howdy by face, fingerprint or password the stored password is put into `PAM_AUTHTOK`, also in place of the one that was typed. If another module after Howdy needs the login password and the wallet has another one, do not list that service. A password that is checked by another module than Howdy reaches the wallet as it was typed. Without a stored password (or if it can not be unsealed) a face or a finger leaves none, and the wallet stays closed. When you change the password of the wallet, store it again.

**What it means for the safety of the password.** No daemon gives it out, but root can unseal it, and on a disk that is not encrypted so can whoever has the computer and boots it from a USB stick. A copy of the disk alone is of no use, and there is no recovery key: after a change of the TPM that breaks the seal, store the password again. Whoever gets past the face recognition gets the open wallet. Encrypt the disk (LUKS) and use a password for the wallet that you use nowhere else.

### Models

The models are not part of the repository and have to be downloaded once. The installer scripts are placed next to the models directories during installation.

**dlib** (required for the default backend):

```
sudo /usr/local/share/howdy/dlib-models/install.sh
```

This downloads `dlib_face_recognition_resnet_model_v1`, `mmod_human_face_detector` and `shape_predictor_5_face_landmarks`. The `mmod_human_face_detector` is only used with `use_cnn = true`, but the installer always downloads all three.

**OpenVINO** (only if you want to use it):

```
sudo /usr/local/share/howdy/openvino-models/install.sh
```

This downloads the face detection, re-identification, landmark and anti-spoofing models.

`install.sh` prints a reminder after an installation, but only if one or more of these models are missing.

### Build options

Options are passed to `meson setup` (or `meson configure build`), for example `meson setup build -Dopenvino=disabled`.

| Option | Default | Description |
|--------|---------|-------------|
| `install_dir` | `<prefix>/lib/<multiarch>/Howdy` | Where the daemons and the Python sources are installed |
| `pam_dir` | `/<libdir>/security` | Where `pam_howdy.so` is installed. `libdir` is the one of meson, on Debian and Ubuntu `lib/<multiarch>` |
| `pam_unix_path` | found automatically | Full path of `pam_unix.so`, which `pam_howdy.so` uses for the password. Empty: searched in the usual directories of the distributions |
| `config_dir` | `<prefix>/etc/howdy` | Configuration directory |
| `user_models_dir` | `/var/lib/howdy/models` | Where the face models are stored. They are data of the daemon and not configuration (`/etc` is often versioned or backed up), so they are not below `config_dir`. Only for root (mode `0700`), below `/var/lib` systemd creates the directory. Models of an older installation have to be moved here once |
| `models_key_file` | `/var/lib/howdy/models-key.cred` | Encrypts the face models. The path of a [systemd credential](https://systemd.io/CREDENTIALS/) with the key, e.g. `/var/lib/howdy/models-key.cred`, which is sealed to the TPM. Empty: the models stay plain JSON. See [Encrypting the face models](#encrypting-the-face-models) |
| `dlib_data_dir` | `<prefix>/share/howdy/dlib-models` | dlib model directory |
| `openvino_data_dir` | `<prefix>/share/howdy/openvino-models` | OpenVINO model directory |
| `openvino_cache_dir` | `/var/cache/howdy/openvino` | Cache for the compiled OpenVINO model blobs |
| `openvino_runtime_dir` | `<install_dir>/OpenVINO` | Links to the libraries of the OpenVINO pip wheel, where the C++ programs look for them. Not used with a system wide OpenVINO |
| `npu_driver_dir` | | Directory of the user space driver of the Intel NPU. Its compiler and `libze_intel_npu` are linked into `openvino_runtime_dir`, see [NPU](#npu) |
| `log_path` | `/var/log/howdy` | Log and snapshot directory. Below `/var/log` the unit of the authentication daemon creates it, for another path it has to exist |
| `python_path` | `<install_dir>/.venv/bin/python3` | Python used by meson and the Python components |
| `install_config` | `true` | Install the default `config.ini` (an existing one is never overwritten) |
| `install_pam_config` | `true` | Install the PAM config for `pam-auth-update` (Debian/Ubuntu) |
| `with_wakeup_hook` | `true` | Installs a systemd sleep hook for fprintd, where it is installed, also when fingerprint authentication is off in Howdy. Before the system goes to sleep it stops fprintd and waits for it, after the wakeup it starts it again without holding up the wakeup (`systemctl --no-block`). The Howdy authentication daemon goes on running unless `wakeup_restart_auth_daemon` is set |
| `wakeup_restart_auth_daemon` | `false` | The sleep hook stops and starts the Howdy authentication daemon too. Without it the daemon is there at once after the wakeup, it makes the OpenVINO context and the models anew at once (a GPU can lose what was loaded onto it while the computer sleeps), and if the face recognition fails with an error it loads its models anew for the next authentication (`sudo systemctl restart howdy-authentication.service` starts it anew by hand). With it every wakeup starts with a fresh daemon, which first loads its models for a few seconds; the PAM module waits for it (up to 20 seconds in all) and asks again |
| `openvino` | `auto` | OpenVINO support in the authentication daemon |
| `auth_daemon` | `cpp` | `cpp` or `python` implementation of the authentication daemon |
| `management_daemon` | `cpp` | `cpp` or `python` implementation of the management daemon |
| `cli` | `cpp` | `cpp` or `python` implementation of the command line tool |
| `gtk_app` | `cpp` | `cpp` builds the configuration window into `howdy` (needs `-Dcli=cpp`), `python` installs the Python app |
| `hardening` | `true` | Build with the hardening options of the compiler and linker: position independent executables, stack protector, stack clash and control flow protection, bounds checks of the standard library, fortify (when optimizing), relro and bind now |

## Setup

### 1. Find your IR camera

List the video devices with:

```
v4l2-ctl --list-devices
```

Usually one of them is the IR camera. `qv4l2` helps to identify it: open each device and press "Start Capturing" until you find the one that shows a grayscale image and makes the IR emitter blink (a red light).

Prefer the stable name in `/dev/v4l/by-path/` over `/dev/videoN`, since the latter can change between boots. Inspect one with `v4l2-ctl -d /dev/v4l/by-path/<name> -D`.

If the camera shows an image but the emitter doesn't light up, take a look at [linux-enable-ir-emitter](https://github.com/EmixamPP/linux-enable-ir-emitter).

### 2. Configure Howdy

Open the configuration with `sudo howdy config` (or edit `/usr/local/etc/howdy/config.ini`) and set at least (the daemon loads a changed config at the next authentication, it needs no restart):

- `device_path` in `[video]` to the camera from step 1
- `dark_threshold` in `[video]` if scans are rejected as too dark. A larger value accepts darker images.

You can also use the setup wizard of the configuration window: `howdy gui --force-onboarding`. It downloads the dlib models, and the OpenVINO models only if `use_openvino` is set (see [Enabling OpenVINO](#enabling-openvino)).

### 3. Give the daemons camera access

The authentication daemon runs sandboxed. Copy the contents of `additional/howdy-authentication-service.override` to the service and adjust the `DeviceAllow` lines for your camera and GPU:

```
sudo systemctl edit howdy-authentication.service
```

Unlike `config.ini`, changes of the service only count after a restart:

```
sudo systemctl restart howdy-authentication.service
```

Polkit prompts (e.g. for the lock screen on some desktops) need nothing more: the installation puts a drop-in for `polkit-agent-helper@.service` that gives it `/dev/uinput`, which `workaround=input` presses Enter with (meson option `install_polkit_dropin`). It is `10-howdy.conf` in `polkit-agent-helper@.service.d` below the system unit directory of systemd, and counts after `sudo systemctl daemon-reload`.

`additional/install-additional.sh` installs optional PAM files for the lock screen of KDE, the login of gdm, `sudo` and `su`, and polkit. They replace the files of the distribution (written for Debian), so look at them first and keep a root shell open until you have tried them. The script asks for each group before changing anything and backs up existing files unless told not to.

The file for KDE's password prompt (`kde`) includes `common-auth`. Leave Howdy off there when you use it: run `sudo pam-auth-update` and deselect `Howdy`. Otherwise the password prompt scans for the face as well, beside the one of `kde-fingerprint`.

### 4. Add your face

```
sudo howdy add
```

This opens a dialog that guides you through small head movements. Several descriptors are stored per model, which makes recognition more reliable than a single snapshot. If a scan is too dark, raise `dark_threshold` as described above.

You can add multiple models, for example with and without glasses. Give them a label when asked.

### 5. Test it

```
sudo howdy test
```

shows the camera feed with detected faces, the recognition values and the state of the anti-spoofing checks. Then open a new terminal and run `sudo -i` to try it for real. Keep your original terminal open until you are sure everything works.

### Enabling OpenVINO

1. Build with OpenVINO support (see [OpenVINO](#openvino-optional)) and install the [OpenVINO models](#models)
2. Set `use_openvino = true` in `[face_authentication]`
3. Select the device with `openvino_device` in `[video]` (`GPU`, `CPU`, `NPU`, ...). The NPU needs its user space driver and compiler (`linux-npu-driver` of Intel) and the NPU lines of the service override from the setup step. With `AUTO` OpenVINO picks the device, which need not be the NPU. It falls back to the CPU without an error, which only the debug log of the daemon tells, and it may run on the CPU at first while the models are compiled for the device
4. Run `sudo howdy add` again. Models are created by one backend and can't be used by the other.

The first start compiles the models for your device. The result is cached in `openvino_cache_dir`.

## Configuration

The authentication daemon loads the models at its start and keeps them loaded between the authentications. With `unload_models_after = 30s` it unloads them once no scan has used them for that long (`0`: right after a scan), loads them again for the next one and loads them at its first start since the boot only. `preload_models` changes that (`always`: at every start, `never`: at none), and `preload_for` sets how long the models loaded at a start are kept, instead of `unload_models_after`.

All options are documented in the comments of `config.ini`. An option that your config does not have, or a number or switch that can not be read, has the value of the default config, `howdy/assets/config/config.ini`, which is built into the programs; the one exception is `device_fps`, without which the frame rate of the camera is left alone. Of an option that is there twice the last line counts, the lists (`whitelist`, `blacklist`, `stamp_rules`) take all of them. Some highlights:

| Section | Option | Description |
|---------|--------|-------------|
| `[core]` | `disabled` | Turn Howdy off (also available as `howdy disable 1`) |
| `[core]` | `abort_if_ssh`, `abort_if_lid_closed` | Skip face recognition in these situations. A remote session is recognized by the login session of logind (also for `sudo` in an SSH session whose environment was cleared) and by the SSH variables of the environment. A program that belongs to no session (a user service as `systemd-run --user` starts it, the helper of polkit) counts as remote while the user is logged in over SSH; not recognized are a command that runs only after the SSH session has ended, and a polkit request from an SSH session that is authenticated as another user (the module does not see who asks) |
| `[face_authentication]` | `certainty` | How strict the match is, in percent from 0 to 100 (default 75). Higher is stricter. |
| `[face_authentication]` | `start_cooldown` | How long a caller without privileges has to wait after an authentication before it can start the next one (default `2s`, `0` for no limit). Root and the user of the daemon are not limited |
| `[face_authentication]` | `use_cnn` | Use the more accurate dlib CNN detector instead of HOG. Needs a GPU to be fast. Ignored with OpenVINO. |
| `[face_authentication]` | `use_openvino` | Use the OpenVINO backend |
| `[face_authentication]` | `unload_models_after` | Unload the models (dlib or OpenVINO) this long after the last scan (default `-1`, never, `0` at once). Saves memory, the next authentication takes the time to load them again |
| `[face_authentication]` | `preload_models` | With `unload_models_after` set, at which starts of the daemon the models are loaded all the same: `boot` (default, the first start since the boot), `always` or `never`. A load that fails is only logged, the first authentication tries again |
| `[face_authentication]` | `preload_for` | With `unload_models_after` set, how long the models loaded at the start are kept without an authentication, for example `10min`, or `-1`: until the first one; empty (default): as `unload_models_after` says |
| `[face_authentication]` | `use_anti_spoof`, `use_damo_flir`, `micromotion_detection`, `texture_detection`, `similarity_detection` | Liveness checks against photos and screens |
| `[fingerprint]`, `[password]` | `enable` | Run a fingerprint or password prompt in parallel with the face scan |
| `[video]` | `device_path` | The IR camera |
| `[video]` | `dark_threshold` | Frames darker than this are skipped |
| `[video]` | `rotate` | Rotation of the captured frames, see below |
| `[snapshots]` | `save_failed`, `save_successful` | Save snapshots of login attempts to `log_path/snapshots` |
| `[snapshots]` | `retention`, `max_snapshots` | Delete snapshots older than this (default `7d`) and keep at most this many (default `100`), the oldest go first. `0` means no limit |
| `[rubberstamps]` | `enabled`, `stamp_rules` | Extra checks after a successful recognition, see the [rubber stamp guide](https://github.com/boltgolt/howdy/wiki/Rubber-Stamp-Guide) |

### Rubber stamps

Rubber stamps are extra checks that run after a successful face recognition and can still deny the authentication. Enable them with `enabled = true` in `[rubberstamps]` and list them in `stamp_rules`, one per line:

```
stamp_rules =
	nod 5s failsafe
	hotkey 10 faildeadly abort_key=esc confirm_key=ctrl+y
```

The format is `type timeout (failsafe | faildeadly) [option=value ...]`. The timeout is in seconds, or has `s`, `m` or `h` behind it (`5s`, `1m`). With `failsafe` a stamp that runs into its timeout denies the authentication, with `faildeadly` it lets it pass.

| Stamp | Description | Options |
|-------|-------------|---------|
| `nod` | Nod to confirm, shake your head to abort | `min_distance` (6), `min_directions` (2) |
| `hotkey` | Press a key to confirm or abort | `abort_key` (`esc`), `confirm_key` (`enter`) |

Both daemons implement the stamps. A stamp that can't run (no camera, no keyboard) denies the authentication. So does a line that is not valid or names no stamp, an argument without `=` (also a comment behind a rule), an option the stamp does not have and a value that is no number where one is needed; no stamp runs then. A cancelled authentication stops the running stamp right away. The texts are shown in the authentication popup, so enable `show_auth_popup` to see them.

The C++ `hotkey` stamp reads the keyboards in `/dev/input` through evdev, the daemon needs access to them. Uncomment the `SupplementaryGroups` and `DeviceAllow` lines for input devices in the service override from the setup step and restart the service. Keys are named like the Linux key codes (`a`, `f5`, `space`, `esc`, ...), with `ctrl`, `shift`, `alt` and `windows` as modifiers, e.g. `ctrl+alt+x`.

### Camera rotation

Some cameras deliver an image that is rotated, for example the IR camera of the Surface Pro 7+. Use `rotate` in `[video]`:

| Value | Behaviour |
|-------|-----------|
| `0` | Landscape orientation only |
| `1` | Alternates between landscape and both portrait orientations |
| `2` | Portrait orientations only, alternating the direction every frame |
| `3` | Always rotate 90° counter-clockwise |
| `4` | Always rotate 90° clockwise |

Modes 1 and 2 alternate the direction every frame, which lines up badly with IR emitters that light up every second frame. For a sideways mounted camera use `3` or `4`. The nod rubber stamp turns its frames like the one the face was recognised in; with a camera that is always sideways and mode `1` that can be a lying face, where nodding and shaking the head are swapped.

`howdy add` and `howdy test` only apply the fixed modes 3 and 4. They would flicker (test) or store models of mixed orientations (add) otherwise. A model is therefore always created from the same upright image that is used for authentication.

## Command line

```
howdy [-U user] [-y] command [argument]
```

Use `howdy --help` or `man howdy` for the full list.

| Command | Description |
|---------|-------------|
| `add` | Add a new face model for a user |
| `clear` | Remove all face models for a user |
| `config` | Open the config file in `$EDITOR`, nano or vi. The editor runs as root, so it is only used if root owns it and the directory it is in and nobody else can change them, an editor in your home directory for example is ignored with a message. `howdy config EDITOR` opens it in that one, for example `howdy config kate`: run it without sudo, the editor runs as your user. Kate and KWrite open the file directly and ask for the password when you save, for other editors `sudoedit` writes the file back |
| `disable` | Disable or enable Howdy |
| `gui` | Open the configuration window (also started as `howdy-gtk`). `--force-onboarding` starts the setup wizard. |
| `list` | List all saved face models for a user |
| `remove` | Remove a specific model for a user. The models behind it move up, so the IDs stay without gaps |
| `keyring` | Store the password of the wallet or keyring: `howdy keyring set`, `status` or `remove`, see [Unlocking the wallet or keyring](#unlocking-the-wallet-or-keyring) |
| `rename` | Give a model another name: `howdy rename ID NAME`. Names have at most 24 characters, also with `add`; a longer one is refused and a new one asked for (with `-y` or without a terminal the command ends) |
| `set` | Change a config option. An option that several sections have is named `section.option`, as `howdy set fingerprint.max_tries 3` |
| `snapshot` | Take a snapshot of your camera input. Needs root: `sudo howdy snapshot` |
| `test` | Test the camera and recognition methods. Needs root: `sudo howdy test` |
| `version` | Print the current version number |

## Troubleshooting

- Errors of the commands are printed to the terminal. The authentication daemon logs to the journal: `journalctl -u howdy-authentication.service`. PAM related messages end up in `/var/log/auth.log` or the journal. They carry the name of the program that uses PAM (`sudo`, the lock screen) and start with `pam_howdy: `, show them with `sudo journalctl -q -g "^pam_howdy: "`.
- **"Face models are not installed" / missing model errors:** run the model installers from the [Models](#models) section.
- **All frames are too dark:** increase `dark_threshold`, and check that the IR emitter actually lights up.
- **No camera / permission denied:** check `device_path` and that the camera is allowed in the service override (step 3).
- **The scan works on the command line but not at the login screen:** the daemon needs to be running (`systemctl status howdy-authentication.service`), and `ProtectHome` / `DeviceAllow` settings of your display manager's PAM service can matter.
- **The wallet or keyring stays locked after a face login.** A face has no password that could unlock it. Store the password once with `howdy keyring set`, see [Unlocking the wallet or keyring](#unlocking-the-wallet-or-keyring) for what else is needed.
- More tips in the [wiki on common issues](https://github.com/boltgolt/howdy/wiki/Common-issues). If you encounter an error that hasn't been reported yet, don't be afraid to [open an issue](https://github.com/boltgolt/howdy/issues).

## Uninstallation

Run the following in the build directory:

```
sudo ninja -C build uninstall
```

Stop and disable the services before, and remove the files that meson does not track:

```
sudo systemctl disable --now howdy-authentication.service
sudo systemctl --global disable howdy-auth-popup.service
```

The face models in `/var/lib/howdy` (before: `/usr/local/etc/howdy/models`), the downloaded models in `/usr/local/share/howdy`, the cache in `/var/cache/howdy` and the logs in `/var/log/howdy` can be deleted manually. If you installed PAM files with `install-additional.sh`, restore your backups from `/etc/pam.d/*.bak`.

## Contributing

The easiest ways to contribute to Howdy is by starring the repository and opening GitHub issues for features you'd like to see. If you want to do more, you can also [buy me a coffee](https://www.buymeacoffee.com/boltgolt).

Code contributions are also very welcome. If you want to port Howdy to another distro, feel free to open an issue for that too.

## A note on security

This package is in no way as secure as a password and will never be. Although it's harder to fool than normal face recognition, a person who looks similar to you, or a well-printed photo of you could be enough to do it. Howdy is a more quick and convenient way of logging in, not a more secure one.

To minimize the chance of this program being compromised, it's recommended to leave Howdy where it is installed (the daemons in `/usr/local/lib/<multiarch>/Howdy`, `pam_howdy.so` in the `security` directory of the system libraries, the configuration in `/usr/local/etc/howdy`) and to keep these owned by root and writable by nobody else.

DO NOT USE HOWDY AS THE SOLE AUTHENTICATION METHOD FOR YOUR SYSTEM.
