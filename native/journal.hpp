#pragma once
#include "manifest.hpp"
#include <concepts>
#include <cstdint>

namespace ark {
// One JSON object, written field by field.
class Fields {
public:
    Fields& add(const char* name, const std::string& value) { return raw(name, jsonString(value)); }
    Fields& add(const char* name, const char* value) { return raw(name, jsonString(value)); }
    Fields& add(const char* name, const std::wstring& value) { return add(name, utf8(value)); }
    Fields& add(const char* name, std::same_as<bool> auto value) { return raw(name, value ? "true" : "false"); }
    template<class T> requires (std::integral<T> && !std::same_as<T, bool>) Fields& add(const char* name, T value) { return raw(name, std::to_string(value)); }
    Fields& raw(const char* name, const std::string& json) {
        body += body.empty() ? "\"" : ",\"";
        body.append(name).append("\":").append(json);
        return *this;
    }
    std::string object() const { return "{" + body + "}"; }
private:
    std::string body;
};
int64_t unixTime();  // milliseconds

// The state file and the log of this session. They lie beside the folder of the bundles, which only
// administrators can open: runtime-status.json and runtime.log. The log of the session before stays as
// runtime.previous.log, the earlier part of a long session as runtime.older.log.
void openJournal(const fs::path& folder);
// Every line is handed to the system at once, so the last one is there after a crash of the game.
void journal(const std::string& line);
// `status` is a JSON object; the file is replaced as a whole.
void writeStatus(const std::string& status);
}
