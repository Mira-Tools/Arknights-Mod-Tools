#pragma once
#include "manifest.hpp"
#include <stdexcept>

// The pipe between the loader and the runtime in the game. A request is one message of UTF-16 text with
// its final zero: empty for the state, `?loaded` or `?loaded assets` for the bundles of this session,
// `?launch` to drop all patches, or the path of a patch manifest. The answer is one JSON message, which the loader confirms with a byte.
namespace ark {
struct WinHandle {
    HANDLE value;
    explicit WinHandle(HANDLE handle) : value(handle) {}
    ~WinHandle() { if (value && value != INVALID_HANDLE_VALUE) CloseHandle(value); }
    WinHandle(const WinHandle&) = delete;
    WinHandle& operator=(const WinHandle&) = delete;
};
inline std::wstring pipeName(DWORD pid) { return L"\\\\.\\pipe\\QAQR-Arknights-Reload-" + std::to_wstring(pid); }
// The result of an overlapped operation. `more` tells that a message goes on.
inline DWORD finishIo(HANDLE pipe, OVERLAPPED& operation, BOOL started, bool* more = nullptr, DWORD timeout = 10000) {
    if (more) *more = false;
    const DWORD error = started ? ERROR_SUCCESS : GetLastError();
    if (!started && error != ERROR_IO_PENDING && error != ERROR_MORE_DATA) throw std::runtime_error("Runtime communication failed");
    if (error == ERROR_IO_PENDING && WaitForSingleObject(operation.hEvent, timeout) != WAIT_OBJECT_0) {
        CancelIoEx(pipe, &operation); WaitForSingleObject(operation.hEvent, INFINITE);
        throw std::runtime_error("Runtime did not respond; restart the game with the updated QAQR loader");
    }
    DWORD count = 0;
    if (!GetOverlappedResult(pipe, &operation, &count, FALSE)) {
        if (!more || GetLastError() != ERROR_MORE_DATA) throw std::runtime_error("Runtime communication failed");
        *more = true;
    }
    return count;
}
inline DWORD pipeRead(HANDLE pipe, void* bytes, DWORD size, bool* more = nullptr) {
    WinHandle event(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    OVERLAPPED operation{}; operation.hEvent = event.value;
    return finishIo(pipe, operation, ReadFile(pipe, bytes, size, nullptr, &operation), more);
}
inline void pipeWrite(HANDLE pipe, const void* bytes, DWORD size) {
    WinHandle event(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    OVERLAPPED operation{}; operation.hEvent = event.value;
    if (finishIo(pipe, operation, WriteFile(pipe, bytes, size, nullptr, &operation)) != size) throw std::runtime_error("Incomplete runtime message");
}
inline HANDLE openPipe(DWORD pid) {
    const auto name = pipeName(pid);
    // Another request may hold the pipe, or take it between the wait and the opening.
    for (const auto start = GetTickCount64(); GetTickCount64() - start < 5000;) {
        if (!WaitNamedPipeW(name.c_str(), 3000)) break;
        const auto pipe = CreateFileW(name.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr, OPEN_EXISTING, FILE_FLAG_OVERLAPPED, nullptr);
        if (pipe != INVALID_HANDLE_VALUE) return pipe;
        if (GetLastError() != ERROR_PIPE_BUSY) break;
    }
    throw std::runtime_error("No live-reload runtime found; restart the game using the updated QAQR loader");
}
inline std::string runtimeRequest(DWORD pid, const std::wstring& request) {
    if (request.size() > 32000) throw std::runtime_error("Runtime request path is too long");
    WinHandle pipe(openPipe(pid));
    ULONG server = 0;
    if (!GetNamedPipeServerProcessId(pipe.value, &server) || server != pid) throw std::runtime_error("Runtime process identity mismatch");
    DWORD mode = PIPE_READMODE_MESSAGE;
    if (!SetNamedPipeHandleState(pipe.value, &mode, nullptr, nullptr)) throw std::runtime_error("Cannot configure runtime communication");
    pipeWrite(pipe.value, request.c_str(), static_cast<DWORD>((request.size() + 1) * sizeof(wchar_t)));
    std::string answer;
    std::vector<char> bytes(65536);
    for (bool more = true; more;) {
        const auto size = pipeRead(pipe.value, bytes.data(), static_cast<DWORD>(bytes.size()), &more);
        answer.append(bytes.data(), size);
    }
    const char received = 1;
    pipeWrite(pipe.value, &received, 1);
    return answer;
}
}
