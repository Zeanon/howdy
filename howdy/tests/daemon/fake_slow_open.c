/* Holds up the opening of a file whose name ends in HOWDY_SLOW_FILE for as long as the file
 * HOWDY_SLOW_GATE exists (LD_PRELOAD). The daemon only loads models from regular files, a pipe
 * can not be used for that. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static void gate(const char* path) {
	const char* file = getenv("HOWDY_SLOW_FILE");
	const char* gate_file = getenv("HOWDY_SLOW_GATE");
	if (path == NULL || file == NULL || gate_file == NULL) {
		return;
	}
	const size_t length = strlen(path);
	const size_t end = strlen(file);
	if (length < end || strcmp(path + length - end, file) != 0) {
		return;
	}
	/* 30 seconds at most, a test that fails must not hang */
	for (int i = 0; i < 600 && access(gate_file, F_OK) == 0; ++i) {
		usleep(50000);
	}
}

#define FOPEN(name)                                                                                                                                            \
	FILE* name(const char* path, const char* mode) {                                                                                                           \
		gate(path);                                                                                                                                            \
		return ((FILE * (*)(const char*, const char*)) dlsym(RTLD_NEXT, #name))(path, mode);                                                                   \
	}

#define OPEN(name)                                                                                                                                             \
	int name(const char* path, int flags, ...) {                                                                                                               \
		mode_t mode = 0;                                                                                                                                       \
		if ((flags & O_CREAT) != 0 || (flags & O_TMPFILE) == O_TMPFILE) {                                                                                      \
			va_list args;                                                                                                                                      \
			va_start(args, flags);                                                                                                                             \
			mode = (mode_t)va_arg(args, int);                                                                                                                  \
			va_end(args);                                                                                                                                      \
		}                                                                                                                                                      \
		gate(path);                                                                                                                                            \
		return ((int (*)(const char*, int, ...))dlsym(RTLD_NEXT, #name))(path, flags, mode);                                                                   \
	}

FOPEN(fopen)
FOPEN(fopen64)
OPEN(open)
OPEN(open64)
