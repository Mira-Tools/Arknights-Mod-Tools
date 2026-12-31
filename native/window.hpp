#pragma once
#include <windows.h>
#include <filesystem>
#include <string>

namespace ark {
// Attach only from the thread that owns the window.
bool attachWindowResize(HWND window);
// `saved` keeps the size of a scaled window between two starts of the game.
// The calling module has to stay loaded: the engine's imports point into it.
bool startWindowResize(const std::filesystem::path& saved);
void stopWindowResize();
// Points the module's USER32 imports at the scaled view of the game's window.
// Without it dragging the window changes the resolution, as the engine does.
bool scaleModuleWindow(HMODULE module);
// The engine's side of the picture, all of it used on the window's thread.
struct EngineScreen {
    SIZE (*size)() = nullptr;         // the resolution it renders at
    SIZE (*chosen)() = nullptr;       // the one its settings name for a window, empty for none
    void (*choose)(SIZE) = nullptr;
};
void setEngineScreen(const EngineScreen& screen);
// The windowed resolution in the settings the game stores as JSON.
SIZE chosenResolution(const std::string& settings);

struct WindowScaling {
    bool available;
    SIZE render, client;  // render is empty while the window has the size of the picture
};
WindowScaling windowScaling();
}
