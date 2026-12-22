#include "authenticator.hh"

#include <algorithm>
#include <array>
#include <cmath>
#include <condition_variable>
#include <cstdlib>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <future>
#include <initializer_list>
#include <iterator>
#include <limits>
#include <malloc.h>
#include <map>
#include <memory>
#include <numeric>
#include <stdexcept>
#include <string_view>
#include <system_error>
#include <thread>
#include <tuple>
#include <utility>

#include <unistd.h>

#include <opencv2/imgproc.hpp>
#include <opencv2/videoio.hpp>

#include "paths.hh"
#include "rotation.hh"
#include "rubberstamps/rubberstamps.hh"
#include "snapshot.hh"
#include "user_models.hh"
#include "util.hh"

namespace howdy {

const char* to_string(Status status) noexcept {
	switch (status) {
		case Status::Running: return "RUNNING";
		case Status::Success: return "SUCCESS";
		case Status::NoMatch: return "NO_MATCH";
		case Status::NoEnrolledFaces: return "NO_ENROLLED_FACE";
		case Status::Timeout: return "TIMEOUT";
		case Status::TooDark: return "TOO_DARK";
		case Status::Cancelled: return "CANCELLED";
		case Status::Cancelling: return "CANCELLING";
		case Status::Error: return "ERROR";
		case Status::NotInitialized: return "NOT_INITIALIZED";
		case Status::NoDevice: return "NO_DEVICE";
		case Status::KeepAliveTimeout: return "KEEPALIVE_TIMEOUT";
	}
	return "ERROR";
}

namespace {

// The sizes of the stored encodings, see FaceBackend::encoding_size()
constexpr std::size_t DLIB_ENCODING_SIZE = 128;
constexpr std::size_t OPENVINO_ENCODING_SIZE = 256;

// How long the config file must stay the same before it is loaded, and how often that is waited for
constexpr auto CONFIG_SETTLE_TIME = std::chrono::milliseconds(50);
constexpr int CONFIG_ATTEMPTS = 10;

// How often it is looked whether the request that waits for a load is still wanted
constexpr auto CAMERA_WATCH_STEP = std::chrono::milliseconds(50);

// The longest timeout a caller without privileges can ask for, if the config does not allow more
constexpr double UNPRIVILEGED_MAX_TIMEOUT = 60;

bool starts_with(const std::string& value, const char* prefix, std::string& rest) {
	const std::string_view view(prefix);
	if (!value.starts_with(view)) {
		return false;
	}
	rest = value.substr(view.size());
	return true;
}

double round_to(double value, int digits) {
	const double factor = std::pow(10.0, digits);
	return std::nearbyint(value * factor) / factor;
}

// Save the first frames of the scan with some metadata, see [snapshots] in config.ini.
// A snapshot that can't be saved must never change the result of the authentication.
void make_snapshot(
	const std::vector<cv::Mat>& frames, const std::string& type, double scan_time, long frame_count, double lowest_certainty,
	const SnapshotRetention& retention) {
	try {
		const std::time_t now = std::time(nullptr);
		std::tm utc{};
		gmtime_r(&now, &utc);
		std::array<char, 32> date{};
		std::strftime(date.data(), date.size(), "%Y/%m/%d %H:%M:%S UTC", &utc);

		std::array<char, 256> hostname{};
		gethostname(hostname.data(), hostname.size() - 1);

		generate_snapshot(
			frames, {
						type + S(" LOGIN"),
						std::string(S("Date: ")) + date.data(),
						std::string(S("Scan time: ")) + format_double(round_to(scan_time, 2)) + "s",
						std::string(S("Frames: ")) + std::to_string(frame_count) + " (" +
							format_double(round_to(static_cast<double>(frame_count) / std::max(scan_time, 1e-9), 2)) + "FPS)",
						std::string(S("Hostname: ")) + hostname.data(),
						std::string(S("Best certainty value: ")) + format_double(round_to(lowest_certainty * 10, 1)),
					});
		prune_snapshots(retention);
	} catch (const std::exception& exc) {
		log(LOG_ERR, std::string("Could not save the snapshot: ") + exc.what());
	}
}

// std::nullopt if the file can not be read
std::optional<std::string> file_text(const std::string& path) {
	std::ifstream file(path, std::ios::binary);
	if (!file) {
		return std::nullopt;
	}
	return std::string(std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>());
}

// The config file and what it says, once it is there as a whole: an editor that writes it in place
// leaves it empty or half written for a moment. std::nullopt if it does not become so.
std::optional<std::pair<std::string, Config>> settled_config(const std::string& path) {
	for (int attempt = 0; attempt < CONFIG_ATTEMPTS; ++attempt) {
		const auto before = file_text(path);
		std::this_thread::sleep_for(CONFIG_SETTLE_TIME);
		const Config config(path);
		if (before.has_value() && !before->empty() && before == file_text(path)) {
			return std::make_pair(*before, config);
		}
	}
	return std::nullopt;
}

// Whether the user has a model with encodings of one of these sizes. True if that can not be said,
// the authentication then reports what is wrong.
bool has_encodings(const std::string& username, std::initializer_list<std::size_t> sizes) {
	try {
		return std::ranges::any_of(sizes, [&username](std::size_t size) {
			const auto loaded = load_user_encodings(username, size);
			return loaded.has_value() && !loaded->empty();
		});
	} catch (const std::exception&) {
		return true;
	}
}

} // namespace

namespace {

// systemd keeps the directory of the unit over a restart and removes it at the next boot: without the file in it
// this is the first start since then. The file is made before the models are loaded, a start that does not get
// through that is not repeated with them
bool first_start_since_boot() {
	const char* directory = std::getenv("RUNTIME_DIRECTORY"); // NOLINT(concurrency-mt-unsafe): nothing changes the environment
	if (directory == nullptr) {
		return false;
	}
	const auto marker = std::filesystem::path(directory) / "started";
	std::error_code ec;
	if (std::filesystem::exists(marker, ec) || ec) {
		return false;
	}
	// Without the file every restart would be taken for the first start
	return std::ofstream(marker).good();
}

} // namespace

Authenticator::Authenticator(PopupSink& popup)
	: popup_(popup), config_path_((std::filesystem::path(paths::CONFIG_DIR) / "config.ini").string()),
	  // Read before it is parsed, so that a change in between is seen at the next request
	  config_text_(file_text(config_path_)), config_(config_path_) {
	first_start_ = first_start_since_boot();
	load_settings(true);
}

void Authenticator::load_settings(bool at_start) {
	if (config_.parse_error() != 0) {
		log(LOG_WARNING, "Could not parse the config file completely, error at line " + std::to_string(config_.parse_error()));
	}
	read_config();
	// Old snapshots go away even if no new ones are saved any more
	try {
		prune_snapshots(snapshot_retention_);
	} catch (const std::exception& exc) {
		log(LOG_WARNING, std::string("Could not delete the old snapshots: ") + exc.what());
	}

	// The nod rubber stamp needs the landmarks too
	const bool landmarks = use_micromotion_detection_ || config_.get_bool("rubberstamps", "enabled");
	const ModelOptions options{use_openvino_, use_cnn_, openvino_device_, use_anti_spoof_, use_damo_flir_, landmarks};
	// Models that are not kept loaded anyway are left to the first authentication, without them
	// preview() has to know the size all the same
	const auto leave_models_to_first_use = [this] {
		encoding_size_ = use_openvino_ ? OPENVINO_ENCODING_SIZE : DLIB_ENCODING_SIZE;
		unloaded_ = true;
	};
	if (at_start && unload_delay_.count() >= 0 && !preload_always_ && !(first_start_ && preload_at_boot_)) {
		leave_models_to_first_use();
	} else if (model_options_ != options) {
		model_options_.reset();
		try {
			initialize_models(landmarks);
			model_options_ = options;
			encoding_size_ = backend_->encoding_size();
			unloaded_ = false;
			if (at_start && preload_for_.has_value()) {
				preload_until_ = preload_for_->count() < 0 ? Clock::time_point::max() : Clock::now() + *preload_for_;
			}
		} catch (const std::exception& exc) {
			// Only a preload does without the models, what is kept loaded has to be there
			if (!at_start || unload_delay_.count() < 0) {
				throw;
			}
			log(LOG_WARNING, std::string("Preloading the models failed, the first authentication tries again: ") + exc.what());
			drop_models();
			leave_models_to_first_use();
		}
	}

	similarity_detector_.reset();
	if (use_similarity_detection_) {
		similarity_detector_.emplace();
	}
}

bool Authenticator::load_if_needed(bool changed) {
	// Without models the last try has failed
	if (backend_ && !changed) {
		return true;
	}
	const std::lock_guard<std::mutex> lock(models_mutex_);
	// Not loaded yet or dropped to save memory: they are loaded with the settings in use, the file is not read for that
	std::optional<std::pair<std::string, Config>> settled;
	if (!unloaded_ || changed) {
		settled = settled_config(config_path_);
		if (!settled.has_value()) {
			log(LOG_WARNING, "The config file is empty, can not be read or is still being written");
			// The settings in use stay, without models there are none
			if (!unloaded_) {
				return backend_ != nullptr;
			}
		}
	}

	if (settled.has_value()) {
		log(LOG_INFO, changed ? "Loading the changed config" : "Loading the config and the models anew");
	}
	try {
		if (settled.has_value()) {
			config_ = std::move(settled->second);
		}
		load_settings();
		if (settled.has_value()) {
			config_text_ = std::move(settled->first);
		}
	} catch (const std::exception& exc) {
		log(LOG_ERR, std::string(settled.has_value() ? "Could not load the changed config: " : "Could not load the models: ") + exc.what());
		// Nothing is authenticated with half of it, the next request tries again. With OpenVINO the context goes
		// too: it only knows the devices that were there when it was made, not one whose driver was loaded since
		drop_models();
		unloaded_ = false;
		return false;
	}
	return true;
}

void Authenticator::read_config() {
	const std::string fa = "face_authentication";

	use_cnn_ = config_.get_bool(fa, "use_cnn");
	use_openvino_ = config_.get_bool(fa, "use_openvino");
	// A year is as good as never, far more would overflow the time it is waited for
	unload_delay_ = std::chrono::seconds(std::clamp(str_to_seconds(config_.get_non_empty(fa, "unload_models_after")), -1LL, 365LL * 24 * 3600));
	const auto preload = to_upper(config_.get(fa, "preload_models"));
	preload_at_boot_ = preload != "NEVER";
	preload_always_ = preload == "ALWAYS";
	const auto preload_for = config_.get(fa, "preload_for");
	preload_for_.reset();
	// -1 alone is until the first authentication, another negative time is a mistake and counts as none
	// A time that can not be read is one too: the option is only about the preload, it does not stop the daemon
	if (!preload_for.empty()) {
		try {
			if (const long long seconds = str_to_seconds(preload_for); seconds >= -1) {
				preload_for_ = std::chrono::seconds(std::min(seconds, 365LL * 24 * 3600));
			}
		} catch (const std::exception& exc) {
			log(LOG_WARNING, std::string("preload_for is ignored: ") + exc.what());
		}
	}
	timeout_ = static_cast<double>(str_to_seconds(config_.get_non_empty(fa, "timeout")));
	start_cooldown_ = std::chrono::seconds(std::max(0LL, str_to_seconds(config_.get_non_empty(fa, "start_cooldown"))));
	const double certainty = config_.get_float(fa, "certainty");
	// The setup of an older version has written values of another scale (2.2 to 4.2)
	if (certainty < 50) {
		log(LOG_WARNING, "The certainty of " + format_double(certainty) +
							 " in [face_authentication] is very low, faces of other people may be accepted. It is a percentage, the default is 75");
	}
	certainty_ = round_to(probability_to_certainty(certainty), 5);
	// Invert certainty if we use openvino as for openvino 1 equals full match,
	// while for dlib 0 equals full match
	if (use_openvino_) {
		certainty_ = 1 - certainty_;
	}
	confirmations_ = std::max(1, static_cast<int>(config_.get_int(fa, "confirmations")));

	use_anti_spoof_ = config_.get_bool(fa, "use_anti_spoof");
	anti_spoof_threshold_ = 1 - (config_.get_float(fa, "anti_spoof_threshold") / 100);
	use_damo_flir_ = config_.get_bool(fa, "use_damo_flir");
	damo_flir_threshold_ = config_.get_float(fa, "damo_flir_threshold") / 100;

	use_micromotion_detection_ = config_.get_bool(fa, "micromotion_detection");
	micromotion_detection_buffer_size_ = static_cast<int>(config_.get_int(fa, "micromotion_detection_buffer_size"));
	micromotion_threshold_ = config_.get_float(fa, "micromotion_threshold");

	use_texture_detection_ = config_.get_bool(fa, "texture_detection");
	texture_detection_buffer_size_ = static_cast<int>(config_.get_int(fa, "texture_detection_buffer_size"));
	texture_threshold_ = config_.get_float(fa, "texture_threshold");

	use_similarity_detection_ = config_.get_bool(fa, "similarity_detection");
	similarity_detection_buffer_size_ = static_cast<int>(config_.get_int(fa, "similarity_detection_buffer_size"));
	identical_threshold_ = config_.get_float(fa, "identical_threshold") / 100;
	sudden_change_threshold_ = config_.get_float(fa, "sudden_change_threshold") / 100;

	auth_popup_ = config_.get_bool(fa, "show_auth_popup");
	save_failed_ = config_.get_bool("snapshots", "save_failed");
	save_successful_ = config_.get_bool("snapshots", "save_successful");
	try {
		snapshot_retention_.max_age = std::chrono::seconds(std::max(0LL, str_to_seconds(config_.get("snapshots", "retention"))));
	} catch (const std::logic_error& exc) {
		// Nothing is deleted for its age on a guess
		log(LOG_WARNING, std::string("No snapshot is deleted for its age, retention can not be read: ") + exc.what());
		snapshot_retention_.max_age = std::chrono::seconds(0);
	}
	snapshot_retention_.max_count = static_cast<std::size_t>(std::max(0L, config_.get_int("snapshots", "max_snapshots")));
	dark_threshold_ = config_.get_float("video", "dark_threshold");
	max_height_ = config_.get_float("video", "max_height");
	rotate_ = static_cast<int>(config_.get_int("video", "rotate"));
	openvino_device_ = openvino_device(config_);
}

void Authenticator::initialize_models(bool landmarks) {
	const auto started = Clock::now();
	// The old ones go first, both at once could be too much for a GPU
	backend_.reset();
#ifdef HOWDY_WITH_OPENVINO
	spoof_detector_.reset();
	spoof_detector_flir_.reset();
#else
	static_cast<void>(landmarks);
#endif

	if (use_openvino_) {
#ifdef HOWDY_WITH_OPENVINO
		try {
			// The checks are loaded while the face models are: they do not depend on each other. A model that
			// fails is the error of the whole, the others are waited for when the futures are left.
			std::future<std::unique_ptr<SpoofDetector>> spoof;
			if (use_anti_spoof_) {
				spoof = std::async(std::launch::async, [this] { return std::make_unique<SpoofDetector>(openvino_device_); });
			}
			std::future<std::unique_ptr<SpoofDetectorFlir>> flir;
			if (use_damo_flir_) {
				flir = std::async(std::launch::async, [this] { return std::make_unique<SpoofDetectorFlir>(openvino_device_); });
			}
			backend_ = create_openvino_backend(openvino_device_, landmarks, first_model_loaded_);
			if (spoof.valid()) {
				spoof_detector_ = spoof.get();
			}
			if (flir.valid()) {
				spoof_detector_flir_ = flir.get();
			}
		} catch (const ModelException& exc) {
			log(LOG_ERR, std::string("OpenVINO init failed: '") + exc.what() + "'");
			log(LOG_ERR, S("OpenVINO data files have not been downloaded, please run the following commands:"));
			log(LOG_ERR, std::string("\tcd ") + paths::OPENVINO_DATA_DIR);
			log(LOG_ERR, "\tsudo ./install.sh");
			throw;
		} catch (const std::exception& exc) {
			log(LOG_ERR, std::string("OpenVINO init failed: ") + exc.what());
			throw;
		}
#else
		throw std::runtime_error("use_openvino is enabled, but howdy was built without OpenVINO support");
#endif
	} else {
		try {
			backend_ = create_dlib_backend(use_cnn_, first_model_loaded_);
		} catch (const ModelException& exc) {
			log(LOG_ERR, exc.what());
			log(LOG_ERR, S("DLIB data files have not been downloaded, please run the following commands:"));
			log(LOG_ERR, std::string("\tcd ") + paths::DLIB_DATA_DIR);
			log(LOG_ERR, "\tsudo ./install.sh");
			throw;
		}
	}
	// Only reached when they are all there
	log(LOG_INFO, std::format(
					  "Loading the models took {:.2f}s ({})", std::chrono::duration<double>(Clock::now() - started).count(),
					  use_openvino_ ? "OpenVINO, device " + openvino_device_ : std::string(use_cnn_ ? "dlib CNN" : "dlib HOG")));
}

Authenticator::Args Authenticator::parse_args(const std::vector<std::string>& args, bool limit_timeout) const {
	Args result{auth_popup_, timeout_};

	std::string value;
	for (const auto& arg : args) {
		if (arg == "show-auth-popup") {
			result.auth_popup = true;
		} else if (starts_with(arg, "timeout=", value)) {
			result.timeout = static_cast<double>(str_to_seconds(value));
		} else if (starts_with(arg, "show-auth-popup=", value)) {
			result.auth_popup = str_to_bool(value);
		} else {
			// The thresholds and the other settings come from the config file only
			log(LOG_WARNING, "Ignoring the unknown argument '" + arg + "'");
		}
	}

	// A caller without privileges can not keep the camera for longer than the config says (or a minute,
	// for a PAM configuration that asks for more than that): others get Busy meanwhile
	if (limit_timeout && timeout_ >= 1) {
		const double longest = std::max(timeout_, UNPRIVILEGED_MAX_TIMEOUT);
		if (result.timeout < 1 || result.timeout > longest) {
			log(LOG_WARNING, "The requested timeout is too long for this caller, using " + format_double(longest) + "s");
			result.timeout = longest;
		}
	}

	// A timeout below 1 means no timeout
	if (result.timeout < 1) {
		result.timeout = std::numeric_limits<double>::infinity();
	}
	return result;
}

Status Authenticator::authenticate(const std::string& username, const std::vector<std::string>& args, const RequestControl& control) {
	// Only one instance can use the camera at the same time.
	const std::lock_guard<std::mutex> lock(camera_lock_);
	if (control.cancelled()) {
		return Status::Cancelled;
	}
	std::optional<Args> parsed;
	// Release the camera and close the popup, however this function is left
	const ScopeExit cleanup_on_exit([this] { cleanup(); });
	// Shows the popup and opens the camera on a thread of its own, once
	const auto start_camera = [&] { open_camera(username, args, control.limit_timeout, parsed); };

	// Whatever changed the config, howdy set or an editor, it counts from now on
	bool loaded = false;
	{
		// A load takes its time and the camera does too: it is opened as soon as the first model is there,
		// which says that the models can be loaded at all
		std::optional<std::jthread> load_watch;
		first_model_loaded_ = [&] {
			try {
				if (!control.cancelled() && !control.keepalive_expired() &&
					has_encodings(username, {use_openvino_ ? OPENVINO_ENCODING_SIZE : DLIB_ENCODING_SIZE})) {
					start_camera();
					load_watch.emplace(watch_load(control));
				}
			} catch (const std::exception& exc) {
				// The scan tries again after the load
				log(LOG_WARNING, std::string("Opening the camera during the load failed: ") + exc.what());
			}
		};
		const ScopeExit loading_done([this] { first_model_loaded_ = nullptr; });
		loaded = load_if_needed(control.config_changed);
	}
	if (!loaded) {
		return Status::NotInitialized;
	}
	// Loading takes its time: nobody may want the result any more
	if (control.cancelled()) {
		return Status::Cancelled;
	}
	if (control.keepalive_expired()) {
		return Status::KeepAliveTimeout;
	}

	// Nothing to look for, neither the popup nor the camera are needed. preview() could not say that
	// for a config that was not loaded yet
	if (!has_encodings(username, {backend_->encoding_size()})) {
		return Status::NoEnrolledFaces;
	}

	Status status = Status::Error;
	models_used_ = false;
	try {
		if (similarity_detector_) {
			similarity_detector_->init(similarity_detection_buffer_size_);
		}

		start_camera();
		try {
			video_capture_ = camera_.get();
		} catch (const NoDeviceException& exc) {
			log(LOG_ERR, exc.what());
			return Status::NoDevice;
		}
		control.camera_open.store(true);
		// preload_for = -1: that was the authentication the models were kept for
		if (preload_until_ == Clock::time_point::max()) {
			preload_until_ = {};
		}

		status = run(username, *parsed, control);
	} catch (const std::exception& exc) {
		log(LOG_ERR, std::string("Howdy authentication failed with exception: ") + exc.what());
		status = Status::Error;
		discard_failed_models();
	} catch (...) {
		log(LOG_ERR, "Howdy authentication failed with an unknown exception");
		status = Status::Error;
		discard_failed_models();
	}

	return status;
}

void Authenticator::open_camera(const std::string& username, const std::vector<std::string>& args, bool limit_timeout, std::optional<Args>& parsed) {
	if (camera_.valid()) {
		return;
	}
	parsed = parse_args(args, limit_timeout);
	if (parsed->auth_popup) {
		ui_uid_ = lookup_uid(username);
		if (ui_uid_.has_value()) {
			// popup_.show(*ui_uid_, S("Starting up..."));
			popup_.show(*ui_uid_, S("Face authentication..."));
		} else {
			log(LOG_ERR, "Howdy authentication popup could not be created");
		}
	}
	camera_ = std::async(std::launch::async, [this] {
		auto capture = std::make_unique<VideoCapture>(config_);
		log(LOG_INFO, "The camera is open");
		return capture;
	});
}

std::jthread Authenticator::watch_load(const RequestControl& control) {
	return std::jthread([this, &control](const std::stop_token& stop) {
		std::mutex mutex;
		std::condition_variable_any stopped;
		std::unique_lock<std::mutex> lock(mutex);
		while (!stop.stop_requested()) {
			// Ends at once when the load is over
			stopped.wait_for(lock, stop, CAMERA_WATCH_STEP, [] { return false; });
			const bool unwanted = control.cancelled() || control.keepalive_expired();
			// Not while it is still being opened
			if (!stop.stop_requested() && unwanted && camera_.wait_for(std::chrono::seconds(0)) == std::future_status::ready) {
				release_camera();
				return;
			}
		}
	});
}

void Authenticator::reload_models() {
	if (!use_openvino_) {
		return;
	}
	// Nothing to make anew, the next authentication does. Unless the models of the start are still to be kept
	if (unload_delay_.count() >= 0 && Clock::now() >= preload_until_) {
		unload_models();
		return;
	}
	const auto started = Clock::now();
	{
		const std::lock_guard<std::mutex> lock(models_mutex_);
		log(LOG_INFO, "The computer has woken up, the OpenVINO context and the models are loaded anew");
		drop_models();
	}
	// Without models the last try has failed, so this loads them. If it fails the next request tries again
	if (load_if_needed(false)) {
		log(LOG_INFO, std::format("The models are ready again after {:.2f}s", std::chrono::duration<double>(Clock::now() - started).count()));
	} else {
		log(LOG_WARNING, "The models could not be loaded anew, the next request tries again");
	}
}

void Authenticator::unload_models() {
	if (unload_delay_.count() < 0 || unloaded_) {
		return;
	}
	// Before the lock: preview() must not find it taken without the flag
	unloading_ = true;
	const ScopeExit unloading_done([this] { unloading_ = false; });
	const std::lock_guard<std::mutex> lock(models_mutex_);
	// After a load that has failed there are none, the next request reads the config file then
	const bool loaded = backend_ != nullptr;
	drop_models();
	unloaded_ = loaded;
	// What was freed goes back to the system, otherwise the process keeps most of it
	malloc_trim(0);
	if (loaded) {
		log(LOG_INFO, "The models are unloaded");
	}
}

void Authenticator::drop_models() {
	backend_.reset();
#ifdef HOWDY_WITH_OPENVINO
	spoof_detector_.reset();
	spoof_detector_flir_.reset();
	// Only now: no model is alive any more
	reset_openvino_core();
#endif
	model_options_.reset();
}

void Authenticator::discard_failed_models() {
	if (!models_used_) {
		return;
	}
	// A GPU can lose what was loaded onto it, while the computer sleeps for example, and the daemon goes
	// on running then
	log(LOG_WARNING, "The models are loaded anew for the next authentication");
	const std::lock_guard<std::mutex> lock(models_mutex_);
	backend_.reset();
	model_options_.reset();
}

void Authenticator::cleanup() {
	if (similarity_detector_) {
		similarity_detector_->reset();
	}
	release_camera();
}

void Authenticator::release_camera() {
	// It was opened while the models were loaded and the scan did not come to it
	if (camera_.valid()) {
		try {
			video_capture_ = camera_.get();
		} catch (const std::exception& exc) {
			log(LOG_WARNING, std::string("Opening the camera failed: ") + exc.what());
		}
	}

	// Release the camera if we opened one
	if (video_capture_) {
		try {
			video_capture_->release();
		} catch (const std::exception& exc) {
			log(LOG_WARNING, std::string("Releasing the camera failed: ") + exc.what());
		}
		video_capture_.reset();
		log(LOG_INFO, "The camera is released");
	}

	// Close the auth ui if there is one
	if (ui_uid_.has_value()) {
		popup_.close(*ui_uid_);
		ui_uid_.reset();
	}
}

Preview Authenticator::preview(const std::string& username) const {
	Preview result;
	try {
		std::unique_lock<std::mutex> lock(models_mutex_, std::try_to_lock);
		// Unloading is short and changes nothing of the config: waited for, not taken for a change of it
		if (!lock.owns_lock()) {
			if (unloading_) {
				lock.lock();
			} else {
				// An unload may have ended between the two looks
				static_cast<void>(lock.try_lock());
			}
		}
		if (lock.owns_lock()) {
			const auto text = file_text(config_path_);
			result.config_changed = text.has_value() && text != config_text_;
		} else {
			// It is loaded right now, the authentication looks again
			result.config_changed = true;
		}
		if (lock.owns_lock() && !result.config_changed && (backend_ || unloaded_)) {
			result.has_face_model = has_encodings(username, {encoding_size_});
		} else {
			// Which detector the authentication takes is not known yet, a model of either one counts
			result.has_face_model = has_encodings(username, {DLIB_ENCODING_SIZE, OPENVINO_ENCODING_SIZE});
		}
	} catch (const std::exception&) {
		result.has_face_model = true;
	}
	return result;
}

Status Authenticator::run(const std::string& username, const Args& args, const RequestControl& control) { // NOLINT(readability-function-cognitive-complexity)
	// Amount of ignored dark frames
	int dark_tries = 0;
	double dark_running_total = 0;
	// Total amount of frames captured
	long frames = 0;
	int valid_frames = 0;
	// Frames whose best match already fell inside the threshold. One frame under
	// the bar is a weak signal: a scan produces dozens of independent looks, so
	// the frame that decides authentication is the *minimum* of many draws, and a
	// single blurred or oddly lit outlier can carry a stranger through. Demanding
	// several agreeing frames removes that outlier without moving the threshold.
	int confirmations_seen = 0;
	// The first frames of the scan for the snapshot, if enabled
	std::vector<cv::Mat> snapframes;
	// The lowest certainty value (distance) of all frames, for the snapshot
	double lowest_certainty = 10;
	// What the checks measure over several frames, for each way the frames are turned: a face has
	// another place and shape in a turned frame
	struct Tracked {
		dlib::rectangle place;
		std::optional<MicroMotionTracker> micromotion;
		std::optional<TextureDetector> texture;
	};
	std::map<int, Tracked> tracked;

	const auto send_to_ui = [&](const char* message, bool frame_counter) {
		// Only if the popup was requested
		if (!ui_uid_.has_value()) {
			return;
		}
		if (message != nullptr) {
			popup_.update_message(*ui_uid_, message);
		}
		if (frame_counter) {
			// Let the user know we're real busy
			std::string subtext = "Scanned " + std::to_string(valid_frames - dark_tries) + " frames";
			if (dark_tries > 1) {
				subtext += " (skipped " + std::to_string(dark_tries) + " dark frames)";
			}
			popup_.update_subtext(*ui_uid_, subtext);
		}
	};

	// Load the face model of the user
	const auto loaded = load_user_encodings(username, backend_->encoding_size());
	if (!loaded.has_value() || loaded->empty()) {
		return Status::NoEnrolledFaces;
	}
	const std::vector<Encoding>& encodings = *loaded;

	// Get the height of the image (which would be the width if screen is portrait oriented)
	double height = video_capture_->get(rotation_is_portrait(rotate_) ? cv::CAP_PROP_FRAME_WIDTH : cv::CAP_PROP_FRAME_HEIGHT);
	if (height == 0) {
		height = 1;
	}
	// Calculate the amount the image has to shrink
	double scaling_factor = max_height_ / height;
	if (scaling_factor == 0) {
		scaling_factor = 1;
	}

	// Initiate histogram equalization
	const auto clahe = cv::createCLAHE(2.0, cv::Size(8, 8));

	// Let the ui know that we're ready
	// send_to_ui(S("Face authentication..."), false);

	const auto start_time = Clock::now();
	while (!control.keepalive_expired()) {
		if (control.process_ended()) {
			log(LOG_INFO, "Process gone: the program that has asked for the authentication has ended, the scan is cancelled");
			return Status::Cancelled;
		}
		if (control.cancel.load()) {
			return Status::Cancelled;
		}

		// Increment the frame count every loop
		++frames;

		send_to_ui(nullptr, true);
		if (ui_uid_.has_value()) {
			// Also when the text stays the same, with black frames for example
			popup_.keep_alive(*ui_uid_);
		}

		// Stop if we've exceeded the time limit
		if (std::chrono::duration<double>(Clock::now() - start_time).count() > args.timeout) {
			// Create a timeout snapshot if enabled
			if (save_failed_) {
				make_snapshot(
					snapframes, S("FAILED"), std::chrono::duration<double>(Clock::now() - start_time).count(), frames, lowest_certainty, snapshot_retention_);
			}
			if (dark_tries == valid_frames) {
				log(LOG_ERR, std::string(S("All frames were too dark, please check dark_threshold in config\n")) + "Average darkness: " +
								 std::to_string(dark_running_total / std::max(1, valid_frames)) + ", Threshold: " + std::to_string(dark_threshold_));
				return Status::TooDark;
			}
			return Status::Timeout;
		}

		// Grab a single frame of video
		cv::Mat frame;
		cv::Mat gsframe;
		try {
			std::tie(frame, gsframe) = video_capture_->read_frame();
		} catch (const NoDeviceException& exc) {
			log(LOG_ERR, exc.what());
			return Status::Error;
		}

		// If snapshots have been turned on, start capturing frames for the snapshot
		if ((save_failed_ || save_successful_) && snapframes.size() < 3) {
			snapframes.push_back(frame.clone());
		}

		clahe->apply(gsframe, gsframe);

		// Create a histogram of the image with 8 values
		cv::Mat hist;
		const int channels = 0;
		const int hist_size = 8;
		const std::array<float, 2> range{0, 256};
		const float* ranges = range.data();
		cv::calcHist(&gsframe, 1, &channels, cv::Mat(), hist, 1, &hist_size, &ranges);
		// All values combined for percentage calculation
		const double hist_total = cv::sum(hist)[0];

		// If the image is fully black due to a bad camera read, skip to the next frame
		if (hist_total == 0) {
			continue;
		}

		// Calculate frame darkness
		const double darkness = hist.at<float>(0) / hist_total * 100;
		if (darkness == 100) {
			continue;
		}

		dark_running_total += darkness;
		++valid_frames;

		// If the image exceeds darkness threshold due to subject distance, skip to the next frame
		if (darkness > dark_threshold_) {
			++dark_tries;
			continue;
		}

		// If the height is too high
		if (scaling_factor != 1) {
			cv::resize(frame, frame, cv::Size(), scaling_factor, scaling_factor, cv::INTER_AREA);
			cv::resize(gsframe, gsframe, cv::Size(), scaling_factor, scaling_factor, cv::INTER_AREA);
		}

		// Check portrait in addition to landscape (1), portrait only (2) or
		// turn the frame by a fixed amount (3, 4)
		rotate_frame(frame, rotate_, static_cast<int>(frames));
		rotate_frame(gsframe, rotate_, static_cast<int>(frames));

		models_used_ = true;
#ifdef HOWDY_WITH_OPENVINO
		if (spoof_detector_ && (*spoof_detector_)(frame) > anti_spoof_threshold_) {
			continue;
		}
#endif

		// Get all faces from that frame, upsampled once
		const auto face_locations = backend_->detect(gsframe);

		// The distance of a face to the closest model, with OpenVINO the similarity to the most similar one
		const auto best_match = [&](const Encoding& face) {
			if (use_openvino_) {
				double best = -std::numeric_limits<double>::infinity();
				for (const auto& encoding : encodings) {
					best = std::max(best, std::inner_product(encoding.begin(), encoding.end(), face.begin(), 0.0));
				}
				return best;
			}
			double best = std::numeric_limits<double>::infinity();
			for (const auto& encoding : encodings) {
				double sum = 0;
				for (std::size_t i = 0; i < encoding.size(); ++i) {
					const double d = encoding[i] - face[i];
					sum += d * d;
				}
				best = std::min(best, std::sqrt(sum));
			}
			return best;
		};

		// One face per frame, the one that is most like the models: the liveness checks compare a frame
		// with the ones before, which only says something about one and the same person
		if (face_locations.empty()) {
			continue;
		}
		std::size_t chosen = 0;
		// Only computed here if there is a choice to make, the checks may reject the face before
		std::optional<Encoding> face_encoding;
		if (face_locations.size() > 1) {
			double chosen_value = 0;
			for (std::size_t i = 0; i < face_locations.size(); ++i) {
				auto candidate = backend_->encode(frame, face_locations[i]);
				if (!candidate.has_value()) {
					continue;
				}
				const double value = best_match(*candidate);
				if (!face_encoding.has_value() || (use_openvino_ ? value > chosen_value : value < chosen_value)) {
					chosen = i;
					chosen_value = value;
					face_encoding = std::move(candidate);
				}
			}
			if (!face_encoding.has_value()) {
				continue;
			}
		}
		const auto& fl = face_locations[chosen];

		const auto [entry, first_look] = tracked.try_emplace(applied_rotation(rotate_, static_cast<int>(frames)));
		Tracked& seen = entry->second;
		// Another place is another face, like a second picture next to the first one: the jump is no
		// movement, and what was measured is not about this one
		if (first_look || !seen.place.contains(dlib::center(fl))) {
			seen = Tracked{};
			if (use_micromotion_detection_) {
				seen.micromotion.emplace().init(micromotion_detection_buffer_size_);
			}
			if (use_texture_detection_) {
				seen.texture.emplace().init(texture_detection_buffer_size_);
			}
		}
		seen.place = fl;

#ifdef HOWDY_WITH_OPENVINO
		if (spoof_detector_flir_ && (*spoof_detector_flir_)(frame, fl) < damo_flir_threshold_) {
			continue;
		}
#endif

		if (seen.texture) {
			// No value means the face is outside of the frame, reject it
			const auto texture = (*seen.texture)(gsframe, fl);
			if (!texture.has_value() || *texture < texture_threshold_) {
				continue;
			}
		}

		if (seen.micromotion && seen.micromotion->calculate_displacement(backend_->motion_landmarks(frame, fl)) < micromotion_threshold_) {
			continue;
		}

		if (!face_encoding.has_value()) {
			face_encoding = backend_->encode(frame, fl);
			if (!face_encoding.has_value()) {
				continue;
			}
		}

		// It has a value here, clang-tidy 18 does not see it
		// NOLINTNEXTLINE(bugprone-unchecked-optional-access)
		const double best = best_match(*face_encoding);
		// OpenVINO matches are a similarity, the lowest certainty is a distance
		lowest_certainty = std::min(lowest_certainty, use_openvino_ ? 1 - best : best);
		const bool accept = use_openvino_ ? certainty_ < best && best < 1 : 0 < best && best < certainty_;

		if (similarity_detector_) {
			// NOLINTNEXTLINE(bugprone-unchecked-optional-access)
			const auto [similarity, stale] = (*similarity_detector_)(*face_encoding, identical_threshold_);
			if (stale || similarity < sudden_change_threshold_) {
				continue;
			}
		}

		// Check if a match that's confident enough
		if (accept) {
			++confirmations_seen;
			if (confirmations_seen < confirmations_) {
				// Keep scanning until enough separate frames agree
				continue;
			}

			// Resend the frame info once more before we terminate
			send_to_ui(nullptr, true);

			// Make snapshot if enabled
			if (save_successful_) {
				make_snapshot(
					snapframes, S("SUCCESSFUL"), std::chrono::duration<double>(Clock::now() - start_time).count(), frames, lowest_certainty,
					snapshot_retention_);
			}

			// Run the rubber stamps if enabled, they can still deny the authentication
			if (config_.get_bool("rubberstamps", "enabled")) {
				if (ui_uid_.has_value()) {
					popup_.update_subtext(*ui_uid_, "");
				}
				const StampContext stamp_context{
					config_,
					*video_capture_,
					*backend_,
					clahe,
					scaling_factor,
					applied_rotation(rotate_, static_cast<int>(frames)),
					control.cancel,
					[&](const std::string& message) {
						if (ui_uid_.has_value()) {
							popup_.update_message(*ui_uid_, message);
						}
					},
					[&](const std::string& subtext) {
						if (ui_uid_.has_value()) {
							popup_.update_subtext(*ui_uid_, subtext);
						}
					},
					[&] {
						if (ui_uid_.has_value()) {
							popup_.keep_alive(*ui_uid_);
						}
					},
					// The client has gone, nobody waits for the result any more
					[&] { return control.keepalive_expired() || control.process_ended(); },
				};
				switch (run_rubberstamps(stamp_context)) {
					case StampResult::Denied: return Status::NoMatch;
					case StampResult::Cancelled: return control.cancelled() ? Status::Cancelled : Status::KeepAliveTimeout;
					case StampResult::Passed: break;
				}
			}

			return Status::Success;
		}
	}
	return Status::KeepAliveTimeout;
}

} // namespace howdy
