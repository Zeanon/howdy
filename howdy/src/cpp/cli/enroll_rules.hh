#pragma once

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <span>
#include <utility>
#include <vector>

#include "face_backend.hh"

// Which frames of an enrollment become samples of the model, see enroll_dialog.cc

namespace howdy {

// After this many frames in a row that are too different from the sample of the step, that sample was the wrong one
inline constexpr int SUDDEN_CHANGES_BEFORE_RESTART = 5;
// The thresholds come from the settings of the authentication, where a value can be far stricter than a head
// that moves a little allows: no model could be added then. They are not taken beyond these
inline constexpr double MIN_DUPLICATE_SIMILARITY = 0.995;
inline constexpr double MAX_SUDDEN_CHANGE_SIMILARITY = 0.95;
// The cosine similarity of two encodings, as the similarity detection of an authentication compares them
inline double similarity(const Encoding& a, const Encoding& b) {
	double dot = 0;
	double norm_a = 0;
	double norm_b = 0;
	for (std::size_t i = 0; i < a.size() && i < b.size(); ++i) {
		dot += a[i] * b[i];
		norm_a += a[i] * a[i];
		norm_b += b[i] * b[i];
	}
	const double norm = std::sqrt(norm_a * norm_b);
	return norm > 0 ? dot / norm : 0;
}

// What became of a frame
enum class Offered : std::uint8_t {
	// The samples have changed: it was added, or the ones of the step were dropped
	Changed,
	// Too like a sample of the step
	Alike,
	// Too different from the sample of the step
	Different,
};

// Takes the samples of one step
class StepSamples {
  public:
	StepSamples(std::vector<Encoding>& samples, double identical_threshold, double sudden_change_threshold)
		: samples_(samples), begin_(samples.size()), identical_(std::max(identical_threshold, MIN_DUPLICATE_SIMILARITY)),
		  sudden_change_(std::min(sudden_change_threshold, MAX_SUDDEN_CHANGE_SIMILARITY)) {
	}

	[[nodiscard]] std::size_t count() const {
		return samples_.size() - begin_;
	}

	Offered offer(Encoding descriptor) {
		const std::span<const Encoding> step = std::span<const Encoding>(samples_).subspan(begin_);
		// Adds nothing to the matcher
		if (std::ranges::any_of(step, [&](const Encoding& other) { return similarity(descriptor, other) >= identical_; })) {
			sudden_changes_ = 0;
			return Offered::Alike;
		}
		if (std::ranges::any_of(step, [&](const Encoding& other) { return similarity(descriptor, other) < sudden_change_; })) {
			if (++sudden_changes_ < SUDDEN_CHANGES_BEFORE_RESTART) {
				return Offered::Different;
			}
			// The step starts again
			samples_.resize(begin_);
		} else {
			samples_.push_back(std::move(descriptor));
		}
		sudden_changes_ = 0;
		return Offered::Changed;
	}

  private:
	std::vector<Encoding>& samples_;
	std::size_t begin_;
	double identical_;
	double sudden_change_;
	int sudden_changes_ = 0;
};

} // namespace howdy
