#pragma once
#include <windows.h>
#include <filesystem>
#include <map>
#include <set>
#include <string>
#include <vector>

namespace ark {
namespace fs = std::filesystem;
constexpr size_t bundleLimit = 65536;
// `key` is the normalized path of the original, the spelling bundles are compared in.
struct Entry { fs::path source, replacement; std::wstring key; std::string sourceHash, replacementHash; };
struct Manifest { fs::path file, game; std::vector<Entry> entries; bool partial = false; };
std::wstring normalized(const fs::path& file);
// The name a bundle keeps when the game moves or changes it, as in `chararts/char_002_amiya.ab`, of a
// normalized path. A path outside the game's bundle folders is returned as it is.
std::wstring logicalPath(const std::wstring& key);
bool within(const fs::path& file, const fs::path& root);
bool hasLink(const fs::path& file);
std::string sha256(const fs::path& file);
// Checks the form of a manifest and the folders it names. Its bundles are not looked at: that is up to
// verifyManifest or verifyFiles.
Manifest readManifest(const fs::path& file, bool headerOnly = false);
struct Verification { size_t files = 0; uint64_t bytes = 0; };
// Every bundle of the manifest is there, no link, and has the contents the manifest names. Files whose
// stamp is among `known` are not read. `known` then holds the stamps of these files.
Verification verifyFiles(const Manifest& manifest, std::set<std::string>& known);
// The stamps kept beside a manifest by verifyManifest.
std::set<std::string> readStamps(const fs::path& manifest);
// The same with those stamps. `full` reads every file.
Verification verifyManifest(const Manifest& manifest, bool full);
std::string jsonString(const std::string& value);
std::string utf8(const std::wstring& value);
std::wstring wide(const std::string& value);
}
