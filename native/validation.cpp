#include "manifest.hpp"
#include <winioctl.h>
#include <algorithm>
#include <atomic>
#include <cstddef>
#include <fstream>
#include <mutex>
#include <stdexcept>
#include <thread>

namespace ark {
namespace {
struct FileHandle {
    HANDLE value;
    ~FileHandle() { if (value != INVALID_HANDLE_VALUE) CloseHandle(value); }
};
struct Stamp { std::string key; uint64_t size; };

// The number of the file's last change in the volume's change journal, or -1 where nothing keeps one.
// NTFS numbers a file at its first change since the journal exists; 0 is one that had none, which says
// as much as long as there is a journal.
USN fileChangeNumber(HANDLE handle) {
    READ_FILE_USN_DATA versions{2, 3};
    struct { USN_RECORD_UNION record; WCHAR name[MAX_PATH]; } result{};
    DWORD bytes = 0;
    if (!DeviceIoControl(handle, FSCTL_READ_FILE_USN_DATA, &versions, sizeof(versions),
        &result, sizeof(result), &bytes, nullptr)) return -1;
    USN number = -1;
    if (bytes >= offsetof(USN_RECORD_V2, FileName) && result.record.Header.MajorVersion == 2) number = result.record.V2.Usn;
    if (bytes >= offsetof(USN_RECORD_V3, FileName) && result.record.Header.MajorVersion == 3) number = result.record.V3.Usn;
    USN_JOURNAL_DATA_V0 journal{};
    if (number == 0 && !DeviceIoControl(handle, FSCTL_QUERY_USN_JOURNAL, nullptr, 0, &journal, sizeof(journal), &bytes, nullptr)) return -1;
    return number;
}

// python/file_hashes.py writes the same text for a file it read.
Stamp stamp(HANDLE handle, const std::string& expected) {
    BY_HANDLE_FILE_INFORMATION info{};
    FILE_BASIC_INFO basic{};
    if (handle == INVALID_HANDLE_VALUE || !GetFileInformationByHandle(handle, &info) ||
        !GetFileInformationByHandleEx(handle, FileBasicInfo, &basic, sizeof(basic)) ||
        (info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DEVICE)))
        throw std::runtime_error("Manifest resource is missing or redirected");
    const auto size = (uint64_t(info.nFileSizeHigh) << 32) | info.nFileSizeLow;
    const auto identity = (uint64_t(info.nFileIndexHigh) << 32) | info.nFileIndexLow;
    // Two writes may share a clock tick, so the times alone do not identify a state.
    const auto usn = fileChangeNumber(handle);
    if (usn < 0) return {{}, size};
    return {expected + '\t' + std::to_string(info.dwVolumeSerialNumber) + ':' +
        std::to_string(identity) + ':' + std::to_string(size) + ':' + std::to_string(basic.LastWriteTime.QuadPart) + ':' +
        std::to_string(basic.ChangeTime.QuadPart) + ':' + std::to_string(basic.CreationTime.QuadPart) + ':' + std::to_string(usn), size};
}
}

Verification verifyFiles(const Manifest& manifest, std::set<std::string>& known) {
    std::vector<std::pair<const fs::path*, const std::string*>> files;
    for (const auto& entry : manifest.entries) {
        files.emplace_back(&entry.source, &entry.sourceHash);
        if (!entry.replacement.empty()) files.emplace_back(&entry.replacement, &entry.replacementHash);
    }
    std::mutex mutex;
    std::set<std::string> current;
    Verification verified;
    std::string failure;
    std::atomic_size_t next = 0;
    std::atomic_bool stop = false;
    const auto work = [&] {
        try {
            for (size_t index; !stop && (index = next++) < files.size();) {
                const auto& [file, expected] = files[index];
                // Keep the inspected file readable but closed to writers and renames
                // until the hash (or the lookup) is complete.
                FileHandle handle{CreateFileW(file->c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT, nullptr)};
                auto [key, size] = stamp(handle.value, *expected);
                const bool read = key.empty() || !known.contains(key);
                if (read && sha256(*file) != *expected) throw std::runtime_error("A game resource or generated bundle changed; prepare Mods again");
                std::lock_guard lock(mutex);
                if (read) { ++verified.files; verified.bytes += size; }
                if (!key.empty()) current.insert(std::move(key));
            }
        } catch (const std::exception& error) {
            stop = true;
            std::lock_guard lock(mutex);
            if (failure.empty()) failure = error.what();
        }
    };
    // Asking the system about a file takes longer than reading its answer.
    std::vector<std::jthread> helpers;
    for (size_t count = std::min<size_t>({files.size() / 32, std::thread::hardware_concurrency(), 8}); count > 1; --count) helpers.emplace_back(work);
    work();
    helpers.clear();
    if (stop) throw std::runtime_error(failure);
    known = std::move(current);
    return verified;
}

static fs::path stampFile(const fs::path& manifest) { return manifest.parent_path() / L".qaqr-verified.tsv"; }
std::set<std::string> readStamps(const fs::path& manifest) {
    if (hasLink(stampFile(manifest))) throw std::runtime_error("Linked verification cache is not supported");
    std::set<std::string> stamps;
    std::ifstream input(stampFile(manifest), std::ios::binary);
    for (std::string line; std::getline(input, line);) stamps.insert(std::move(line));
    return stamps;
}
Verification verifyManifest(const Manifest& manifest, bool full) {
    const auto cache = stampFile(manifest.file);
    if (hasLink(cache)) throw std::runtime_error("Linked verification cache is not supported");
    const auto previous = full ? std::set<std::string>() : readStamps(manifest.file);
    auto known = previous;
    const auto verified = verifyFiles(manifest, known);
    if (known != previous) {
        // A partial/missing cache is harmless: absent entries are hashed again.
        std::ofstream output(cache, std::ios::binary | std::ios::trunc);
        for (const auto& key : known) output << key << '\n';
    }
    return verified;
}
}
