#include "gui.hh"

#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <memory>

#include <sys/prctl.h>
#include <unistd.h>

#include <gtk/gtk.h>

#include "main_window.hh"
#include "onboarding.hh"
#include "paths.hh"
#include "process.hh"

namespace gtkui {

namespace {

// How often is looked whether the windows are to be closed, in milliseconds
constexpr guint STOP_CHECK_INTERVAL = 100;

// What close_when_asked() is given: a function pointer can not be passed as gpointer without a cast that
// clang-tidy refuses
struct StopCheck {
	bool (*requested)();
};

// Ends the loops of the dialogs, the one of an enrollment is cancelled by it, and then the one of the windows:
// they release the camera when they are destroyed. Again and again, until the process ends.
gboolean close_when_asked(gpointer data) {
	if (!static_cast<const StopCheck*>(data)->requested()) {
		return G_SOURCE_CONTINUE;
	}
	GList* windows = gtk_window_list_toplevels();
	for (GList* item = windows; item != nullptr; item = item->next) {
		if (GTK_IS_DIALOG(item->data) && gtk_widget_get_visible(GTK_WIDGET(item->data)) != FALSE) { // NOLINT(bugprone-assignment-in-if-condition)
			gtk_dialog_response(GTK_DIALOG(item->data), GTK_RESPONSE_DELETE_EVENT);
		}
	}
	g_list_free(windows);
	if (gtk_main_level() > 0) {
		gtk_main_quit();
	}
	return G_SOURCE_CONTINUE;
}

} // namespace

int run_gui(bool force_onboarding, bool (*stop_requested)()) {
	// The password of the wallet passes through the windows: no core dump holds it, and no other program
	// of the user can read the memory
	prctl(PR_SET_DUMPABLE, 0);

	// The position of the dialogs needs X11, XWayland is fine
	setenv("GDK_BACKEND", "x11", 1);
	if (gtk_init_check(nullptr, nullptr) == FALSE) {
		std::cerr << "Could not open a display\n";
		return 1;
	}

	// The glade files refer to the logos relative to the data directory
	const std::filesystem::path data_dir = howdy::paths::GTK_DATA_DIR;
	if (chdir(howdy::paths::GTK_DATA_DIR) != 0) {
		std::cerr << "Could not enter " << howdy::paths::GTK_DATA_DIR << ", the logos will be missing\n";
	}

	StopCheck stop_check{stop_requested};
	g_timeout_add(STOP_CHECK_INTERVAL, close_when_asked, &stop_check);

	try {
		const std::string onboarding_glade = (data_dir / "onboarding.glade").string();

		// Root gets the window, which says why it has no models
		if (force_onboarding && session_user() != "root") {
			Onboarding onboarding(onboarding_glade);
			gtk_main();
			return onboarding.failed() ? 1 : 0;
		}

		// Only the daemon can tell whether the user has models, the directory is not readable
		// for anybody else. Without models the onboarding replaces the window.
		std::unique_ptr<Onboarding> onboarding;
		MainWindow window((data_dir / "main.glade").string());
		window.set_no_models_handler([&] {
			try {
				onboarding = std::make_unique<Onboarding>(onboarding_glade);
			} catch (const std::exception& exc) {
				std::cerr << exc.what() << "\n";
				gtk_main_quit();
			}
		});
		// The window appears when polkit has allowed to manage the models. Only root gets here with a
		// forced onboarding (everybody else has it above), the window then says why there is none
		window.start({}, force_onboarding);
		gtk_main();
		if (onboarding != nullptr) {
			return onboarding->failed() ? 1 : 0;
		}
	} catch (const std::exception& exc) {
		std::cerr << exc.what() << "\n";
		return 1;
	}
	return 0;
}

} // namespace gtkui
