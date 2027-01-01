#include "journal.hpp"
#include <chrono>
#include <fstream>
#include <mutex>

namespace ark {
namespace {
std::mutex journalMutex;
fs::path statusFile, logFile;
std::ofstream log;
size_t lines = 0;
constexpr size_t lineLimit = 20'000;
}
int64_t unixTime() {
    using namespace std::chrono;
    return duration_cast<milliseconds>(system_clock::now().time_since_epoch()).count();
}
void openJournal(const fs::path& folder) {
    std::lock_guard lock(journalMutex);
    statusFile = folder / L"runtime-status.json";
    logFile = folder / L"runtime.log";
    std::error_code ignored;
    if (hasLink(logFile) || hasLink(statusFile)) { statusFile.clear(); return; }
    fs::remove(folder / L"runtime.older.log", ignored);
    fs::rename(logFile, folder / L"runtime.previous.log", ignored);
    log.open(logFile, std::ios::binary | std::ios::trunc);
}
void journal(const std::string& line) {
    std::lock_guard lock(journalMutex);
    if (!log.is_open()) return;
    if (++lines > lineLimit) {
        lines = 0;
        std::error_code ignored;
        log.close();
        fs::rename(logFile, logFile.parent_path() / L"runtime.older.log", ignored);
        log.open(logFile, std::ios::binary | std::ios::trunc);
    }
    SYSTEMTIME now; GetLocalTime(&now);
    char time[32]; sprintf_s(time, "%02d:%02d:%02d.%03d ", now.wHour, now.wMinute, now.wSecond, now.wMilliseconds);
    log << time << line << '\n' << std::flush;
}
void writeStatus(const std::string& status) {
    std::lock_guard lock(journalMutex);
    if (statusFile.empty()) return;
    auto temporary = statusFile;
    temporary += L".new";
    { std::ofstream stream(temporary, std::ios::binary | std::ios::trunc); stream << status; if (!stream.flush()) return; }
    MoveFileExW(temporary.c_str(), statusFile.c_str(), MOVEFILE_REPLACE_EXISTING);
}
}
