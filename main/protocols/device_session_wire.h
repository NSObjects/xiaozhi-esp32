#pragma once

#include "device_session_control.h"
#include <cJSON.h>
#include <cmath>
#include <initializer_list>
#include <string>
#include <string_view>
#include <utility>

namespace device_session {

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

}  // namespace device_session
