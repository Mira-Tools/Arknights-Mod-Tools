#pragma once
#include <windows.h>
#include <atomic>
#include <cstring>

namespace ark {
// Two features patch the same import table from their own threads: without the
// lock one would make the page read-only again under the other's write.
inline SRWLOCK importLock = SRWLOCK_INIT;

inline IMAGE_THUNK_DATA* importSlot(HMODULE module, const char* library, const char* function) {
    const auto base = reinterpret_cast<BYTE*>(module);
    const auto dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (!base || dos->e_magic != IMAGE_DOS_SIGNATURE) return nullptr;
    const auto nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return nullptr;
    const auto& directory = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!directory.VirtualAddress) return nullptr;
    for (auto entry = reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR*>(base + directory.VirtualAddress); entry->Name; ++entry) {
        if (_stricmp(reinterpret_cast<const char*>(base + entry->Name), library) || !entry->OriginalFirstThunk) continue;
        auto name = reinterpret_cast<const IMAGE_THUNK_DATA*>(base + entry->OriginalFirstThunk);
        auto slot = reinterpret_cast<IMAGE_THUNK_DATA*>(base + entry->FirstThunk);
        for (; name->u1.AddressOfData; ++name, ++slot) {
            if (IMAGE_SNAP_BY_ORDINAL(name->u1.Ordinal)) continue;
            if (!strcmp(reinterpret_cast<const IMAGE_IMPORT_BY_NAME*>(base + name->u1.AddressOfData)->Name, function)) return slot;
        }
    }
    return nullptr;
}
// Points one USER32 import of a module at the replacement.
template<class T> bool hookImport(HMODULE module, const char* function, T replacement, std::atomic<T>& original) {
    auto slot = importSlot(module, "USER32.dll", function);
    if (!slot) return false;
    AcquireSRWLockExclusive(&importLock);
    const auto current = reinterpret_cast<T>(slot->u1.Function);
    bool hooked = current == replacement;
    DWORD protection = 0;
    if (!hooked && current && VirtualProtect(&slot->u1.Function, sizeof(slot->u1.Function), PAGE_READWRITE, &protection)) {
        // Publish the forward target before any caller can reach the replacement.
        original.store(current);
        InterlockedExchangePointer(reinterpret_cast<void* volatile*>(&slot->u1.Function), reinterpret_cast<void*>(replacement));
        VirtualProtect(&slot->u1.Function, sizeof(slot->u1.Function), protection, &protection);
        hooked = true;
    }
    ReleaseSRWLockExclusive(&importLock);
    return hooked;
}
}
