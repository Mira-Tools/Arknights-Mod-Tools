#pragma once
#include "vm.hpp"

namespace ark {
// Lets the game run slower while another window is in front. Only ever lowers what the game chose, and
// gives that back when its window returns; what the game chooses meanwhile counts as its choice.
class BackgroundRate {
public:
    void setLimit(int framesPerSecond) { limit = framesPerSecond; }
    bool enabled() const { return limit > 0; }
    bool active() const { return lowered; }
    // Main thread, about four times a second.
    void step(bool inFront) {
        if (!enabled() || !engine.targetFrameRate || !engine.setTargetFrameRate || !engine.vSyncCount || !engine.setVSyncCount) return;
        const int current = engine.targetFrameRate(), currentSync = engine.vSyncCount();
        if (inFront) {
            if (lowered && current == limit) engine.setTargetFrameRate(rate);
            if (lowered && currentSync == 0) engine.setVSyncCount(sync);
            lowered = away = false;
            return;
        }
        // A window that only passes through the foreground changes nothing.
        if (!away) { away = true; return; }
        if (!lowered && currentSync == 0 && current > 0 && current <= limit) return;
        if (!lowered || current != limit) rate = current;
        if (!lowered || currentSync != 0) sync = currentSync;
        lowered = true;
        // The rate only counts without vertical synchronization.
        if (currentSync != 0) engine.setVSyncCount(0);
        if (current != limit) engine.setTargetFrameRate(limit);
    }
private:
    std::atomic_int limit = 0;
    std::atomic_bool lowered = false;
    bool away = false;
    int rate = -1, sync = 0;
};
}
