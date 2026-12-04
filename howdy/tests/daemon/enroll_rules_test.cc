// Which frames of an enrollment become samples, see src/cpp/cli/enroll_rules.hh.
// Prints PASS or FAIL per check.
#include <iostream>
#include <string>
#include <vector>

#include "enroll_rules.hh"

namespace {

using howdy::Encoding;

const Encoding BASE{1, 0, 0};
const Encoding FIRST{1, 0.2, 0};
const Encoding SECOND{1, 0.2, 0.2};
// Nothing like the others
const Encoding OTHER{0, 0, 1};
// Like the face of the start, but not like FIRST
const Encoding ODD{1, -0.4, 0};
// Less like the start than sudden_change_threshold
const Encoding TURNED{1, 0.65, 0};
const Encoding TURNED_MORE{1, 0.65, 0.2};

// The samples after one step that is offered these frames
std::vector<Encoding> step(const std::vector<Encoding>& frames, double identical = 0.9975, double sudden = 0.9) {
	std::vector<Encoding> samples{BASE};
	howdy::StepSamples taken(samples, identical, sudden);
	for (const auto& frame : frames) {
		if (taken.count() >= 2) {
			break;
		}
		taken.offer(frame);
	}
	return samples;
}

void check(const std::string& what, bool ok) {
	std::cout << (ok ? "PASS  " : "FAIL  ") << what << "\n";
}

} // namespace

int main() {
	const std::vector<Encoding> good{BASE, FIRST, SECOND};
	check("the same frame again is not a sample", step({FIRST, FIRST, SECOND}) == good);
	check("a duplicate of an earlier step is one", step({BASE, SECOND}) == std::vector<Encoding>{BASE, BASE, SECOND});
	check("a frame unlike the sample of the step is not taken", step({FIRST, OTHER, SECOND}) == good);
	check("an odd sample stays for four frames that differ", step({ODD, FIRST, FIRST, FIRST, FIRST}) == std::vector<Encoding>{BASE, ODD});
	check("and is dropped with the fifth", step({ODD, FIRST, FIRST, FIRST, FIRST, FIRST, FIRST, SECOND}) == good);
	check("a low identical_threshold is not taken that low", step({FIRST, SECOND}, 0.5) == good);
	check("nor a high sudden_change_threshold that high", step({FIRST, SECOND}, 0.9975, 0.999) == good);
	check("a turned head is taken", step({TURNED, TURNED_MORE}) == std::vector<Encoding>{BASE, TURNED, TURNED_MORE});

	std::vector<Encoding> samples{BASE};
	howdy::StepSamples taken(samples, 0.9975, 0.9);
	check("a sample is a change", taken.offer(FIRST) == howdy::Offered::Changed);
	check("the same again is alike", taken.offer(FIRST) == howdy::Offered::Alike);
	check("an unlike one is different", taken.offer(OTHER) == howdy::Offered::Different);
}
