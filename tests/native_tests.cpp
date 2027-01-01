#include "../native/manifest.hpp"
#include <fstream>
#include <iostream>
#include <stdexcept>

int wmain(int argc, wchar_t** argv) {
    try {
        if (argc != 2) throw std::runtime_error("Supply an isolated test directory");
        auto root = ark::fs::absolute(argv[1]);
        if (ark::fs::exists(root)) throw std::runtime_error("Test directory must be new");
        auto game = root / L"game", output = root / L"output";
        ark::fs::create_directories(game / L"Arknights_Data/skinpack"); ark::fs::create_directories(output);
        std::ofstream(game / L"Arknights.exe") << "synthetic fixture, never executed";
        auto original = game / L"Arknights_Data/skinpack/test.ab", replacement = output / L"test.ab";
        std::ofstream(original) << "original"; std::ofstream(replacement) << "replacement";
        auto file = output / L"manifest.tsv";
        auto write = [&](const std::string& destination, const std::string& hash) { std::ofstream(file, std::ios::binary | std::ios::trunc) << "QAQR-ARKNIGHTS-BUNDLES\t1\nGAME\t" << ark::utf8((game / L"Arknights.exe").wstring()) << "\nBUNDLE\tArknights_Data/skinpack/test.ab\t" << destination << "\t" << ark::sha256(original) << "\t" << hash << "\n"; };
        write("test.ab", ark::sha256(replacement));
        auto manifest = ark::readManifest(file);
        if (manifest.entries.size() != 1 || !ark::within(manifest.entries[0].replacement, output)) throw std::runtime_error("Valid manifest rejected");
        if (ark::verifyManifest(manifest, false).files != 2) throw std::runtime_error("Initial hashes were not verified");
        std::ifstream cache(output / L".qaqr-verified.tsv", std::ios::binary);
        size_t cached = 0;
        bool cachedOriginal = false;
        const auto originalPrefix = ark::sha256(original) + '\t';
        for (std::string line; std::getline(cache, line);) {
            ++cached;
            if (line.starts_with(originalPrefix)) cachedOriginal = true;
        }
        cache.close();
        if (cached > 2 || ark::verifyManifest(manifest, false).files != 2 - cached)
            throw std::runtime_error("Unchanged bundles with a change record were not reused");
        if (ark::verifyManifest(manifest, true).files != 2) throw std::runtime_error("Full verification reused the metadata cache");
        const auto modified = ark::fs::last_write_time(replacement);
        std::ofstream(replacement) << "REPLACEMENT";
        ark::fs::last_write_time(replacement, modified);
        bool rejected = false;
        try { ark::verifyManifest(manifest, false); } catch (const std::exception&) { rejected = true; }
        if (!rejected) throw std::runtime_error("Same-size modification with preserved timestamp escaped verification");
        std::ofstream(replacement) << "replacement";
        if (ark::verifyManifest(manifest, false).files != (cachedOriginal ? 1u : 2u))
            throw std::runtime_error("Restored bundle was not rehashed or an unchanged cached source was rehashed");
        auto refuses = [&]() { try { ark::verifyManifest(ark::readManifest(file), true); return false; } catch (...) { return true; } };
        write("../output/test.ab", ark::sha256(replacement)); if (!refuses()) throw std::runtime_error("Traversal was accepted");
        write("test.ab", std::string(64, '0')); if (!refuses()) throw std::runtime_error("Changed output was accepted");
        write("test.ab", ark::sha256(replacement)); std::ofstream(original) << "game update"; if (!refuses()) throw std::runtime_error("Changed game base was accepted");
        write("missing.ab", ark::sha256(replacement)); if (!refuses()) throw std::runtime_error("A missing bundle was accepted");
        if (!ark::readManifest(file, true).entries.empty()) throw std::runtime_error("The game's path alone was asked for");
        if (ark::within(root / L"output-other/file.ab", output)) throw std::runtime_error("Prefix sibling accepted");
        const auto named = [&](const wchar_t* place) { return ark::logicalPath(ark::normalized(game / L"Arknights_Data" / place)); };
        if (named(L"StreamingAssets/AB/Windows/Avg/Characters/avg_1.fb6d92.ab") != L"avg/characters/avg_1.ab" ||
            named(L"PersistentData/Bundles/avg/characters/avg_1.ab") != L"avg/characters/avg_1.ab" || named(L"PersistentData/Bundles/ui/a.nomark.ab") != L"ui/a.nomark.ab")
            throw std::runtime_error("A bundle has no lasting name");
        constexpr int many = 5000;
        {
            std::ofstream bulk(file, std::ios::binary | std::ios::trunc);
            bulk << "QAQR-ARKNIGHTS-BUNDLES\t1\nGAME\t" << ark::utf8((game / L"Arknights.exe").wstring()) << "\n";
            for (int index = 0; index < many; ++index) {
                auto name = "bulk-" + std::to_string(index) + ".ab";
                auto input = game / L"Arknights_Data/skinpack" / name;
                std::ofstream(input) << "fixture";
                bulk << "BUNDLE\tArknights_Data/skinpack/" << name << "\ttest.ab\t" << ark::sha256(input) << "\t" << ark::sha256(replacement) << "\n";
            }
        }
        manifest = ark::readManifest(file);
        if (manifest.entries.size() != many) throw std::runtime_error("Large valid manifest rejected");
        ark::verifyManifest(manifest, false);
        if (cached == 2 && ark::verifyManifest(manifest, false).files) throw std::runtime_error("A large unchanged library was read again");
        std::cout << "Manifest boundaries, source/replacement hashes, and relative paths verified; no game executed.\n";
        return 0;
    } catch (const std::exception& error) { std::cerr << error.what(); return 1; }
}
