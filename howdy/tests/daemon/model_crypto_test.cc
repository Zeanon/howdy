// Test of the encryption of the face model files: the format, what is refused,
// and the ModelStore with and without the key credential.
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <exception>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <string>

#include <sys/stat.h>

#include "management/model_store.hh"
#include "model_crypto.hh"

namespace fs = std::filesystem;

namespace {

bool failed = false;

void check(const std::string& name, bool ok) {
	failed = failed || !ok;
	std::printf("%s  %s\n", ok ? "PASS" : "FAIL", name.c_str());
}

template <typename F> std::string error_of(F&& call) {
	try {
		call();
	} catch (const std::exception& exc) {
		return exc.what();
	}
	return "";
}

std::string slurp(const fs::path& path) {
	std::ifstream in(path, std::ios::binary);
	std::stringstream out;
	out << in.rdbuf();
	return out.str();
}

void spit(const fs::path& path, const std::string& content) {
	std::ofstream(path, std::ios::binary | std::ios::trunc) << content;
}

} // namespace

int main(int argc, char** argv) {
	if (argc != 2) {
		return 2;
	}
	const fs::path root = argv[1];
	fs::remove_all(root);
	fs::create_directories(root / "models");
	fs::create_directories(root / "creds");
	chmod(root.c_str(), 0700);
	chmod((root / "models").c_str(), 0700);
	chmod((root / "creds").c_str(), 0700);

	const std::string key(32, 'k');
	const std::string plain = R"([{"id":0,"label":"a","time":1,"data":[[1.5,2.5]]}])";

	// The format
	const auto sealed = howdy::encrypt_model_file(key, "alice", plain);
	check("the file is recognized", howdy::is_encrypted_model_file(sealed) && !howdy::is_encrypted_model_file(plain));
	check("no plain text in the file", sealed.find("label") == std::string::npos);
	check("it is decrypted again", howdy::decrypt_model_file(key, "alice", sealed) == plain);
	check("the nonce is new each time", howdy::encrypt_model_file(key, "alice", plain) != sealed);
	check("another user is refused", !error_of([&] { howdy::decrypt_model_file(key, "bob", sealed); }).empty());
	check("another key is refused", !error_of([&] { howdy::decrypt_model_file(std::string(32, 'x'), "alice", sealed); }).empty());
	auto changed = sealed;
	changed[changed.size() - 20] ^= 1;
	check("a changed file is refused", !error_of([&] { howdy::decrypt_model_file(key, "alice", changed); }).empty());
	auto truncated = sealed.substr(0, sealed.size() - 1);
	check("a truncated file is refused", !error_of([&] { howdy::decrypt_model_file(key, "alice", truncated); }).empty());
	auto other_version = sealed;
	other_version[4] = 2;
	check("an unknown version is refused", error_of([&] { howdy::decrypt_model_file(key, "alice", other_version); }).find("version") != std::string::npos);
	check("a short key is refused", !error_of([&] { howdy::encrypt_model_file("short", "alice", plain); }).empty());

	// The store, without a key: the old plain files
	unsetenv("CREDENTIALS_DIRECTORY");
	const howdy::ModelStore store(root / "models");
	const nlohmann::json model = {{"time", 1}, {"label", "a"}, {"data", nlohmann::json::array({nlohmann::json::array({1.5, 2.5})})}};
	store.add("alice", model);
	check("without a key the file is plain", slurp(root / "models/alice.dat").find("\"label\"") != std::string::npos);
	// Names of a Windows domain have a backslash, only a slash leads out of the directory
	store.add("DOMAIN\\carol", model);
	check("a name with a backslash is fine", fs::exists(root / "models/DOMAIN\\carol.dat"));
	check("a name with a slash is not", !error_of([&] { store.add("../carol", model); }).empty() && !fs::exists(root / "carol.dat"));
	store.clear("DOMAIN\\carol");

	// With the key: a plain file is refused until it is encrypted
	spit(root / "creds/models-key", key);
	chmod((root / "creds/models-key").c_str(), 0400);
	setenv("CREDENTIALS_DIRECTORY", (root / "creds").c_str(), 1);
	check("with a key a plain file is refused", error_of([&] { (void)store.list("alice"); }).find("not encrypted") != std::string::npos);
	check(
		"and nothing is added to it",
		!error_of([&] { store.add("alice", model); }).empty() && !howdy::is_encrypted_model_file(slurp(root / "models/alice.dat")));
	check("until it is encrypted", store.encrypt_all().encrypted == 1 && store.list("alice").find("\"label\":\"a\"") != std::string::npos);
	store.add("alice", model);
	const auto stored = slurp(root / "models/alice.dat");
	check("with a key the file is encrypted", howdy::is_encrypted_model_file(stored));
	check("both models are in it", store.list("alice").find("\"id\":1") != std::string::npos);
	store.add("bob", model);
	check("a file of another user is refused", !error_of([&] {
													fs::copy_file(root / "models/bob.dat", root / "models/alice.dat", fs::copy_options::overwrite_existing);
													(void)store.list("alice");
												}).empty());
	spit(root / "models/alice.dat", stored);
	chmod((root / "models/alice.dat").c_str(), 0600);
	store.remove("alice", 0, "a", 1);
	// The other model moved up
	check(
		"remove keeps it encrypted",
		howdy::is_encrypted_model_file(slurp(root / "models/alice.dat")) && store.list("alice").find("\"id\":1") == std::string::npos);

	// The helper command: plain files are converted, the rest is left alone
	spit(root / "models/carol.dat", plain);
	chmod((root / "models/carol.dat").c_str(), 0600);
	spit(root / "models/dave.dat", "not json");
	chmod((root / "models/dave.dat").c_str(), 0600);
	const auto report = store.encrypt_all();
	check("a plain file is encrypted", report.encrypted == 1 && howdy::is_encrypted_model_file(slurp(root / "models/carol.dat")));
	check("an encrypted file is counted", report.already_encrypted == 2);
	check("an invalid file is reported and unchanged", report.failures.size() == 1 && slurp(root / "models/dave.dat") == "not json");
	check("the encrypted file is read as before", store.list("carol").find("\"label\":\"a\"") != std::string::npos);
	check("a second run changes nothing", store.encrypt_all().encrypted == 0);
	fs::remove(root / "models/dave.dat");

	// The comparison of a face, which gives out only the best value and the label
	const howdy::ModelStore faces(root / "faces");
	fs::create_directories(root / "faces");
	chmod((root / "faces").c_str(), 0700);
	faces.add("gina", {{"time", 1}, {"label", "near"}, {"data", {{1.0, 0.0, 0.0, 0.0}, {0.0, 1.0, 0.0, 0.0}}}});
	faces.add("gina", {{"time", 2}, {"label", "far"}, {"data", {{5.0, 5.0, 5.0, 5.0}}}});
	faces.add("gina", {{"time", 3}, {"label", "other backend"}, {"data", {{1.0, 2.0}}}});
	const auto euclid = faces.compare("gina", howdy::Metric::Euclidean, {0.0, 0.9, 0.0, 0.0});
	check("the closest encoding wins", euclid.has_value() && euclid->label == "near" && std::abs(euclid->value - 0.1) < 1e-9);
	const auto dot = faces.compare("gina", howdy::Metric::Dot, {0.0, 0.5, 0.0, 0.0});
	check("with the dot product the largest wins", dot.has_value() && dot->label == "far" && std::abs(dot->value - 2.5) < 1e-9);
	const auto sum = faces.compare("gina", howdy::Metric::Dot, {1.0, 1.0, 1.0, 1.0});
	check("the dot product adds all values", sum.has_value() && sum->label == "far" && std::abs(sum->value - 20.0) < 1e-9);
	check("models of another size are skipped", !faces.compare("gina", howdy::Metric::Euclidean, {1.0, 2.0, 3.0}).has_value());
	check("a user without models has no match", !faces.compare("nobody", howdy::Metric::Euclidean, {1.0}).has_value());
	check("an empty face is refused", !error_of([&] { (void)faces.compare("gina", howdy::Metric::Euclidean, {}); }).empty());

	// The check of a recovery key
	const auto right = store.verify_key(key);
	check("the right key decrypts the files", right.matching == 3 && right.failures.empty());
	const auto wrong = store.verify_key(std::string(32, 'x'));
	check("another key is reported for each file", wrong.matching == 0 && wrong.failures.size() == 3);

	// The key is gone (another TPM): refused, and never read as plain
	unsetenv("CREDENTIALS_DIRECTORY");
	check("without the key an encrypted file is refused", error_of([&] { (void)store.list("alice"); }).find("credential") != std::string::npos);
	setenv("CREDENTIALS_DIRECTORY", (root / "creds").c_str(), 1);
	fs::remove(root / "creds/models-key");
	spit(root / "creds/models-key", "short");
	chmod((root / "creds/models-key").c_str(), 0400);
	check("a key of a wrong size is refused", error_of([&] { (void)store.list("alice"); }).find("32 bytes") != std::string::npos);

	unsetenv("CREDENTIALS_DIRECTORY");
	check("without a key nothing is encrypted", error_of([&] { (void)store.encrypt_all(); }).find("credential") != std::string::npos);

	fs::remove_all(root);
	return failed ? 1 : 0;
}
