#pragma once

#include "device_session_state.h"
#include <cJSON.h>
#include <cmath>
#include <initializer_list>
#include <string>
#include <string_view>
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

inline std::string_view StringField(const cJSON* root, const char* key) {
    const auto* value = cJSON_GetObjectItemCaseSensitive(root, key);
    return cJSON_IsString(value) && value->valuestring != nullptr
        ? std::string_view(value->valuestring) : std::string_view{};
}

inline bool ExactFields(const cJSON* root, std::initializer_list<std::string_view> fields) {
    if (!cJSON_IsObject(root)) {
        return false;
    }
    unsigned seen = 0;
    const cJSON* item = nullptr;
    cJSON_ArrayForEach(item, root) {
        if (item->string == nullptr) {
            return false;
        }
        unsigned index = 0;
        for (auto field : fields) {
            if (field == item->string) {
                break;
            }
            ++index;
        }
        if (index == fields.size() || (seen & (1U << index))) {
            return false;
        }
        seen |= 1U << index;
    }
    return seen == (1U << fields.size()) - 1;
}

inline bool ReadSequence(const cJSON* root, uint64_t& seq) {
    const auto* value = cJSON_GetObjectItemCaseSensitive(root, "seq");
    if (!cJSON_IsNumber(value) || !std::isfinite(value->valuedouble) ||
        value->valuedouble < 1 || value->valuedouble > static_cast<double>(kMaxExactJSONInteger) ||
        std::floor(value->valuedouble) != value->valuedouble) {
        return false;
    }
    seq = static_cast<uint64_t>(value->valuedouble);
    return true;
}

// Recognize only the Device Session voice/heartbeat control plane. Vision,
// MCP, TTS and all existing messages remain owned by their respective paths.
// Copy bounded fields; never retain cJSON pointers from a receive callback.
inline ParseResult ParseServerControl(const cJSON* root, ServerControl& out) {
    const auto type = StringField(root, "type");
    if (type != "heartbeat" && type != "conversation") {
        return ParseResult::Unrelated;
    }
    ServerControl parsed;
    const auto session = StringField(root, "session_id");
    const auto state = StringField(root, "state");
    if (!ValidID(session)) {
        return ParseResult::Invalid;
    }
    parsed.session = session;
    if (type == "heartbeat") {
        if (state != "ack" || !ExactFields(root, {"type", "state", "session_id", "seq"}) ||
            !ReadSequence(root, parsed.seq)) {
            return ParseResult::Invalid;
        }
        parsed.kind = ControlKind::HeartbeatAck;
    } else {
        const auto conversation = StringField(root, "conversation_id");
        if (!ValidID(conversation)) {
            return ParseResult::Invalid;
        }
        parsed.conversation = conversation;
        if (state == "end_requested") {
            const auto reason = StringField(root, "reason");
            if (!ExactFields(root, {"type", "state", "session_id", "conversation_id", "reason"}) ||
                (reason != "idle" && reason != "recognition_failed" && reason != "busy")) {
                return ParseResult::Invalid;
            }
            parsed.kind = ControlKind::EndRequested;
            parsed.reason = reason;
        } else {
            const auto request = StringField(root, "request_id");
            if ((state != "started" && state != "ended") || !ValidID(request) ||
                !ExactFields(root, {"type", "state", "session_id", "request_id", "conversation_id"})) {
                return ParseResult::Invalid;
            }
            parsed.kind = state == "started" ? ControlKind::Started : ControlKind::Ended;
            parsed.request = request;
        }
    }
    out = std::move(parsed);
    return ParseResult::Valid;
}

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
