# Howdy PAM module

## Requirements

This module depends on `INIReader` and `libevdev`.
They can be installed with these packages:

```
Arch Linux - libinih libevdev
Debian     - libinih-dev libevdev-dev
Fedora     - inih-devel libevdev-devel
OpenSUSE   - inih libevdev-devel
```

If your distribution doesn't provide `INIReader`,
it will be automatically pulled from git at the subproject's pinned version.

## Build

``` sh
meson setup build
ninja -C build # or meson compile -C build
```

## Install

``` sh
meson install -C build
```

Add the following line to your PAM configuration (/etc/pam.d/your-service):

``` pam
auth  sufficient  pam_howdy.so
```

The `workaround` option from the config file can be overridden for a single service:

``` pam
auth  sufficient  pam_howdy.so  workaround=native
```

## Ending an authentication from the application

An application that is not run at a terminal, a lock screen for example, can end a running
authentication: it creates an `eventfd`, puts `HOWDY_CANCEL_FD=<descriptor>` into the environment of
PAM (`pam_putenv()`) before `pam_authenticate()`, and writes to it when the authentication is to end.
All methods end, the module returns `PAM_CONV_ERR` and takes the value from the descriptor.
What is in the descriptor when an authentication starts is discarded: it came too late for the one
before.
