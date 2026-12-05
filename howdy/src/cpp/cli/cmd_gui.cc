// howdy gui: the configuration window, also started as howdy-gtk

#include "cli.hh"

#ifdef HOWDY_WITH_GUI
#include "gui.hh"
#endif

namespace howdy::cli {

int run_gui(const Options& options) {
#ifdef HOWDY_WITH_GUI
	// A signal closes the windows, so that a camera in use gets its settings back
	const DeferredTermination termination;
	return gtkui::run_gui(options.force_onboarding, DeferredTermination::requested);
#else
	(void)options;
	throw CliError("howdy was built without the graphical interface");
#endif
}

} // namespace howdy::cli
