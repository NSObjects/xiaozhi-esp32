#pragma once

#include <chrono>
#include <cstdint>
#include <cstring>
#include <string>
#include <string_view>

namespace device_session {

inline constexpr char kOtaHintKey[] = "session_v2";
inline constexpr char kHelloFeature[] = "device_session_v2";
inline constexpr auto kHeartbeatInterval = std::chrono::seconds(30);
inline constexpr auto kHeartbeatTimeout = std::chrono::seconds(90);
inline constexpr auto kControlTimeout = std::chrono::seconds(3);
inline constexpr uint32_t kMaxRequests = 1024;

inline bool IsNvsKey(const char* key) {
    return key != nullptr && *key != '\0' && std::strlen(key) <= 15;
}

inline bool ValidID(std::string_view id) {
    if (id.empty() || id.size() > 128) {
        return false;
    }
    for (char c : id) {
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
              (c >= '0' && c <= '9') || c == '-' || c == '_')) {
            return false;
        }
    }
    return true;
}

enum class Phase { Disconnected, Handshaking, Legacy, Idle, Starting, Active, Ending };

// Transport-independent state. All operations must be serialized by the
// owning protocol worker; receive callbacks will post generation-tagged
// messages rather than mutate this object directly.
class State {
public:
    using Clock = std::chrono::steady_clock;
    using Time = Clock::time_point;

    uint64_t BeginConnection() {
        Reset();
        phase_ = Phase::Handshaking;
        return generation_;
    }

    void Reset() {
        ++generation_;
        phase_ = Phase::Disconnected;
        session_.clear();
        conversation_.clear();
        request_.clear();
        requests_ = 0;
        sent_ = 0;
        acked_ = 0;
        last_ack_ = {};
        next_heartbeat_ = {};
        control_deadline_ = {};
    }

    bool AcceptHello(uint64_t generation, bool requested, bool echoed, std::string_view session, Time now) {
        if (generation != generation_ || phase_ != Phase::Handshaking) {
            return false;
        }
        if (!requested || !echoed) {
            phase_ = Phase::Legacy;
            return true;
        }
        if (!ValidID(session)) {
            return false;
        }
        session_ = session;
        phase_ = Phase::Idle;
        last_ack_ = now;
        next_heartbeat_ = now + kHeartbeatInterval;
        return true;
    }

    bool BeginConversation(Time now) {
        if (phase_ != Phase::Idle || !NewRequest(now)) {
            return false;
        }
        phase_ = Phase::Starting;
        return true;
    }

    bool AcceptStarted(uint64_t generation, std::string_view session, std::string_view request,
                       std::string_view conversation, Time now) {
        if (!Matches(generation, session) || phase_ != Phase::Starting || ControlExpired(now) ||
            request != request_ || !ValidID(conversation)) {
            return false;
        }
        conversation_ = conversation;
        request_.clear();
        phase_ = Phase::Active;
        return true;
    }

    bool BeginEnd(Time now) {
        if (phase_ != Phase::Active || !NewRequest(now)) {
            return false;
        }
        phase_ = Phase::Ending;  // Fence all voice traffic before sending end.
        return true;
    }

    bool AcceptEndRequested(uint64_t generation, std::string_view session, std::string_view conversation,
                            Time now) {
        return Matches(generation, session) && phase_ == Phase::Active &&
               conversation == conversation_ && BeginEnd(now);
    }

    bool AcceptEnded(uint64_t generation, std::string_view session, std::string_view request,
                     std::string_view conversation, Time now) {
        if (!Matches(generation, session) || phase_ != Phase::Ending || ControlExpired(now) ||
            request != request_ || conversation != conversation_) {
            return false;
        }
        request_.clear();
        conversation_.clear();
        phase_ = Phase::Idle;
        return true;
    }

    // Returns zero if not due. The owner sends the returned sequence once.
    // A failed send is a transport failure; never reuse its sequence.
    uint64_t NextHeartbeat(Time now) {
        if (!IsV2() || HeartbeatExpired(now) || now < next_heartbeat_) {
            return 0;
        }
        next_heartbeat_ = now + kHeartbeatInterval;
        return ++sent_;
    }

    bool AcceptHeartbeat(uint64_t generation, std::string_view session, uint64_t seq, Time now) {
        if (!Matches(generation, session) || HeartbeatExpired(now) || seq <= acked_ || seq > sent_) {
            return false;
        }
        acked_ = seq;
        last_ack_ = now;
        return true;
    }

    bool HeartbeatExpired(Time now) const {
        return IsV2() && now - last_ack_ >= kHeartbeatTimeout;
    }

    bool ControlExpired(Time now) const {
        return (phase_ == Phase::Starting || phase_ == Phase::Ending) && now >= control_deadline_;
    }

    bool IsV2() const {
        return phase_ == Phase::Idle || phase_ == Phase::Starting ||
               phase_ == Phase::Active || phase_ == Phase::Ending;
    }
    bool CanSendVoice() const { return phase_ == Phase::Active; }
    Phase phase() const { return phase_; }
    uint64_t generation() const { return generation_; }
    const std::string& session() const { return session_; }
    const std::string& conversation() const { return conversation_; }
    const std::string& request() const { return request_; }

private:
    bool Matches(uint64_t generation, std::string_view session) const {
        return IsV2() && generation == generation_ && session == session_;
    }

    bool NewRequest(Time now) {
        if (requests_ >= kMaxRequests) {
            return false;  // Owner reconnects before issuing another request.
        }
        request_ = std::to_string(++requests_);
        control_deadline_ = now + kControlTimeout;
        return true;
    }

    Phase phase_ = Phase::Disconnected;
    uint64_t generation_ = 0;
    uint64_t sent_ = 0;
    uint64_t acked_ = 0;
    uint32_t requests_ = 0;
    std::string session_;
    std::string conversation_;
    std::string request_;
    Time last_ack_{};
    Time next_heartbeat_{};
    Time control_deadline_{};
};

}  // namespace device_session
