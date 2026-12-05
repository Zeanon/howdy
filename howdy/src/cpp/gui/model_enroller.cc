#include "model_enroller.hh"

#include <atomic>
#include <chrono>
#include <ctime>
#include <filesystem>
#include <stdexcept>
#include <thread>
#include <utility>

#include <nlohmann/json.hpp>

#include "config.hh"
#include "face_backend.hh"
#include "face_setup.hh"
#include "paths.hh"
#include "process.hh"
#include "video_capture.hh"

namespace gtkui {

namespace {
// How long the opening of the camera by an earlier attempt is waited for
constexpr auto CAMERA_OPEN_WAIT = std::chrono::seconds(10);
} // namespace

// What the thread prepares for the capture
struct ModelEnroller::Job {
	ModelEnroller* enroller;
	std::shared_ptr<bool> alive;
	GtkWindow* parent;
	std::string label;
	Done done;
	std::function<GtkWidget*()> ready;

	// The video capture keeps a reference to the config
	std::unique_ptr<howdy::Config> config;
	std::unique_ptr<howdy::FaceBackend> backend;
	std::unique_ptr<howdy::VideoCapture> camera;
	double dark_threshold = 60;
	std::string error;
	// Set by the main loop, the thread looks at it too
	std::atomic<bool> cancelled = false;
};

ModelEnroller::ModelEnroller(ManagementClient& client, std::string user) : client_(client), user_(std::move(user)) {
}

ModelEnroller::~ModelEnroller() {
	*alive_ = false;
	if (preparing_.empty()) {
		return;
	}
	// The process may end now, for a signal for example, and the main loop does not run any more: a camera
	// that is being opened or was opened would keep the settings of Howdy
	for (Job* job : preparing_) {
		job->cancelled = true;
	}
	const std::unique_lock<std::timed_mutex> lock(*camera_opening_, CAMERA_OPEN_WAIT);
	if (lock.owns_lock()) {
		for (Job* job : preparing_) {
			job->camera.reset();
		}
	}
}

void ModelEnroller::enroll(GtkWindow* parent, const std::string& label, Done done, std::function<GtkWidget*()> ready) {
	auto* job = new Job{this, alive_, parent, label, std::move(done), std::move(ready), {}, {}, {}, 60, ""}; // NOLINT(cppcoreguidelines-owning-memory)
	const std::string user = user_;
	loading_ = job;
	preparing_.push_back(job);

	// Loading the models and opening the camera takes seconds
	std::thread([job, user, camera_opening = camera_opening_] {
		try {
			job->config = std::make_unique<howdy::Config>((std::filesystem::path(howdy::paths::CONFIG_DIR) / "config.ini").string());
			job->dark_threshold = job->config->get_float("video", "dark_threshold");
			job->backend = howdy::create_face_backend(*job->config, user);
			const std::unique_lock<std::timed_mutex> lock(*camera_opening, CAMERA_OPEN_WAIT);
			if (!lock.owns_lock()) {
				throw std::runtime_error(S("The camera does not answer, an earlier attempt is still opening it"));
			}
			if (!job->cancelled) {
				job->camera = std::make_unique<howdy::VideoCapture>(*job->config);
			}
			if (job->cancelled) {
				job->camera.reset();
			}
		} catch (const std::exception& exc) {
			job->error = exc.what();
		}
		g_idle_add(on_prepared, job);
	}).detach();
}

void ModelEnroller::cancel() {
	Job* job = std::exchange(loading_, nullptr);
	if (job == nullptr) {
		return;
	}
	// The thread goes on with the job, on_prepared() throws it away
	job->cancelled = true;
	const Done done = std::move(job->done);
	done(Result{Outcome::Cancelled, ""});
}

gboolean ModelEnroller::on_prepared(gpointer data) {
	std::unique_ptr<Job> job(static_cast<Job*>(data));
	if (!*job->alive) {
		return G_SOURCE_REMOVE;
	}
	ModelEnroller* self = job->enroller;
	std::erase(self->preparing_, job.get());
	if (job->cancelled) {
		return G_SOURCE_REMOVE;
	}
	self->loading_ = nullptr;

	const auto finish = [&job](ModelEnroller::Outcome outcome, const std::string& error = "") {
		Result result;
		result.outcome = outcome;
		result.error = error;
		job->done(result);
	};

	if (!job->error.empty()) {
		finish(Outcome::Failed, job->error);
		return G_SOURCE_REMOVE;
	}

	// The dialog runs its own main loop and returns when it is over
	std::vector<howdy::Encoding> samples;
	try {
		howdy::EnrollSettings settings{*job->backend, *job->camera, job->dark_threshold, [](const std::string&) {}, self->timing_};
		settings.parent = job->parent;
		settings.rotate = static_cast<int>(job->config->get_int("video", "rotate"));
		settings.identical_threshold = job->config->get_float("face_authentication", "identical_threshold") / 100;
		settings.sudden_change_threshold = job->config->get_float("face_authentication", "sudden_change_threshold") / 100;
		// Last: from here on the capture looks after the window
		if (job->ready) {
			settings.notice = job->ready();
		}
		samples = howdy::capture_guided_samples(settings);
	} catch (const howdy::EnrollCancelled&) {
		finish(Outcome::Cancelled);
		return G_SOURCE_REMOVE;
	} catch (const std::exception& exc) {
		finish(Outcome::Failed, exc.what());
		return G_SOURCE_REMOVE;
	}

	// The window may have been closed while the dialog was shown
	if (!*job->alive) {
		return G_SOURCE_REMOVE;
	}

	// The camera is not needed any more
	job->camera.reset();

	if (samples.empty()) {
		finish(Outcome::Failed, "No samples captured, aborting");
		return G_SOURCE_REMOVE;
	}

	const nlohmann::json model = {
		{"time", static_cast<long long>(std::time(nullptr))},
		{"label", job->label},
		{"data", samples},
	};

	// Saved over the connection that is kept open
	auto shared_job = std::shared_ptr<Job>(std::move(job));
	self->client_.add(self->user_, model.dump(), [shared_job](const ManagementResult& saved) {
		if (!*shared_job->alive) {
			return;
		}
		Result result;
		result.outcome = saved.ok ? Outcome::Saved : Outcome::Failed;
		result.error = saved.error;
		shared_job->done(result);
	});
	return G_SOURCE_REMOVE;
}

} // namespace gtkui
