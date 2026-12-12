// Preloaded into pam_test: prints what a module writes to the log of the system
#include <stdarg.h>
#include <stdio.h>

void vsyslog(int priority, const char* format, va_list arguments) {
	(void)priority;
	printf("SYSLOG ");
	vprintf(format, arguments);
	printf("\n");
}

// What a build with _FORTIFY_SOURCE calls instead
void __vsyslog_chk(int priority, int flag, const char* format, va_list arguments) {
	(void)flag;
	vsyslog(priority, format, arguments);
}
