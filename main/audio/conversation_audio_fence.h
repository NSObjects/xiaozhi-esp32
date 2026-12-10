#pragma once

#include <cstdint>

// Owned by audio_queue_mutex_. A generation is captured when PCM is
// admitted, not when the asynchronous encoder finishes.
class ConversationAudioFence {
public:
    uint64_t generation() const { return generation_; }
    bool enabled() const { return enabled_; }
    void Reset(bool enabled) {
        ++generation_;
        enabled_ = enabled;
    }
    bool Accept(uint64_t generation) const {
        return enabled_ && generation == generation_;
    }
private:
    uint64_t generation_ = 0;
    bool enabled_ = true; // preserve existing on-demand protocol behavior
};
