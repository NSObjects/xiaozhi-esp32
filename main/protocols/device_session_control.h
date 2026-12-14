#pragma once

#include "device_session_state.h"
#include <array>
#include <cstddef>
#include <mutex>
#include <utility>

namespace device_session {

enum class ControlKind { HeartbeatAck, Started, Ended, EndRequested };
enum class ParseResult { Unrelated, Invalid, Valid };
enum class ControlEffect { Ignored, HeartbeatAck, Started, Ended, EndRequested };

struct ServerControl {
    ControlKind kind = ControlKind::HeartbeatAck;
    std::string session;
    std::string request;
    std::string conversation;
    std::string reason;
    uint64_t seq = 0;
};

// cJSON stores numbers as doubles. Restrict wire counters to exact integers
// representable by that format; a 30-second heartbeat never reaches this
// boundary in a real session.
inline constexpr uint64_t kMaxExactJSONInteger = (uint64_t{1} << 53) - 1;

// A transport callback cannot block on the application or write the socket.
// The fixed-capacity inbox owns all strings and preserves arrival order.
// Overflow is a transport failure, never a silent loss of a required ACK.
class ControlInbox {
public:
    static constexpr size_t kCapacity = 8;

    bool Push(ServerControl control) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (failed_ || count_ == kCapacity) {
            failed_ = true;
            return false;
        }
        items_[(head_ + count_) % kCapacity] = std::move(control);
        ++count_;
        return true;
    }

    bool Pop(ServerControl& control) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (failed_ || count_ == 0) {
            return false;
        }
        control = std::move(items_[head_]);
        items_[head_] = {};
        head_ = (head_ + 1) % kCapacity;
        --count_;
        return true;
    }

    bool Failed() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return failed_;
    }

    // Called only after the old transport epoch has been retired.
    void Reset() {
        std::lock_guard<std::mutex> lock(mutex_);
        items_ = {};
        head_ = count_ = 0;
        failed_ = false;
    }

private:
    mutable std::mutex mutex_;
    std::array<ServerControl, kCapacity> items_{};
    size_t head_ = 0;
    size_t count_ = 0;
    bool failed_ = false;
};

// These messages use only identifiers already validated by State. A message
// is empty if the owner tries to send it outside its corresponding phase.
inline std::string EncodeConversation(const State& state) {
    const auto phase = state.phase();
    if ((phase != Phase::Starting && phase != Phase::Ending) ||
        !ValidID(state.session()) || !ValidID(state.request())) {
        return {};
    }
    auto message = std::string("{\"type\":\"conversation\",\"state\":\"") +
        (phase == Phase::Starting ? "start" : "end") + "\",\"session_id\":\"" +
        state.session() + "\",\"request_id\":\"" + state.request() + "\"";
    if (phase == Phase::Ending) {
        if (!ValidID(state.conversation())) {
            return {};
        }
        message += ",\"conversation_id\":\"" + state.conversation() + "\"";
    }
    return message + "}";
}

inline std::string EncodeHeartbeat(const State& state, uint64_t seq) {
    if (!state.IsV2() || !ValidID(state.session()) || seq == 0 || seq > kMaxExactJSONInteger) {
        return {};
    }
    return "{\"type\":\"heartbeat\",\"session_id\":\"" + state.session() +
        "\",\"seq\":" + std::to_string(seq) + "}";
}

// Run on the state owner only. A stale or duplicate ACK cannot produce an
// application event. EndRequested fences voice before the owner clears
// audio queues and sends the resulting explicit end request.
inline ControlEffect ApplyServerControl(State& state, uint64_t generation,
                                        const ServerControl& control, State::Time now) {
    switch (control.kind) {
        case ControlKind::HeartbeatAck:
            return state.AcceptHeartbeat(generation, control.session, control.seq, now)
                ? ControlEffect::HeartbeatAck : ControlEffect::Ignored;
        case ControlKind::Started:
            return state.AcceptStarted(generation, control.session, control.request, control.conversation, now)
                ? ControlEffect::Started : ControlEffect::Ignored;
        case ControlKind::Ended:
            return state.AcceptEnded(generation, control.session, control.request, control.conversation, now)
                ? ControlEffect::Ended : ControlEffect::Ignored;
        case ControlKind::EndRequested:
            return state.AcceptEndRequested(generation, control.session, control.conversation, now)
                ? ControlEffect::EndRequested : ControlEffect::Ignored;
    }
    return ControlEffect::Ignored;
}

}  // namespace device_session
