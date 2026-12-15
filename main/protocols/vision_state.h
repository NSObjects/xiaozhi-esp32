#pragma once

#include <arpa/inet.h>
#include <sys/socket.h>
#include <algorithm>
#include <charconv>
#include <cstdint>
#include <string>
#include "device_session_wire.h"

namespace vision {
constexpr char kFeature[] = "vision_jpeg";

// Plain uploads are limited to literal LAN or loopback IPv4 addresses. Check
// the canonical spelling as lwIP can also accept abbreviated or octal hosts.
inline bool LocalEndpoint(std::string_view authority) {
    const auto colon = authority.find(':');
    if (colon != std::string_view::npos) {
        auto port = authority.substr(colon + 1);
        uint16_t value = 0;
        auto end = port.data() + port.size();
        auto result = std::from_chars(port.data(), end, value);
        if (result.ec != std::errc{} || result.ptr != end || value == 0)
            return false;
    }
    const std::string host(authority.substr(0, colon));
    in_addr addr{};
    char canonical[INET_ADDRSTRLEN]{};
    if (inet_pton(AF_INET, host.c_str(), &addr) != 1 ||
        !inet_ntop(AF_INET, &addr, canonical, sizeof(canonical)) || host != canonical)
        return false;
    const auto ip = ntohl(addr.s_addr);
    return (ip >> 24) == 10 || (ip >> 24) == 127 || (ip >> 16) == 0xc0a8 || (ip >> 20) == 0xac1;
}

// A bearer token can only go to the exact sibling of the provisioned socket.
inline std::string UploadURL(std::string_view socket) {
    constexpr std::string_view suffix = "/device/ws";
    const bool secure = socket.substr(0, 6) == "wss://";
    if (socket.size() > 512 || (!secure && socket.substr(0, 5) != "ws://") ||
        socket.find_first_of("@?#%\\\r\n\t ") != std::string_view::npos ||
        socket.find("/../") != std::string_view::npos) {
        return {};
    }
    socket.remove_prefix(secure ? 6 : 5);
    const auto slash = socket.find('/');
    if (slash == 0 || socket.size() <= suffix.size() ||
        socket.substr(socket.size() - suffix.size()) != suffix ||
        (!secure && !LocalEndpoint(socket.substr(0, slash)))) {
        return {};
    }
    socket.remove_suffix(suffix.size());
    return (secure ? "https://" : "http://") + std::string(socket) + "/device/vision/frame";
}

struct Config {
    uint64_t revision = 0;
    int interval_ms = 0;
    bool enabled = false;
};

inline bool ParseConfig(const cJSON* root, const std::string& session, const std::string& url,
                        Config& out) {
    using namespace device_session;
    if (!ValidID(session) || url.empty() ||
        !ExactFields(root, {"type", "state", "session_id", "revision", "enabled", "interval_ms",
                            "upload_url"}) ||
        StringField(root, "type") != "vision" || StringField(root, "state") != "config" ||
        StringField(root, "session_id") != session || StringField(root, "upload_url") != url) {
        return false;
    }
    auto rev = cJSON_GetObjectItemCaseSensitive(root, "revision");
    auto interval = cJSON_GetObjectItemCaseSensitive(root, "interval_ms");
    auto enabled = cJSON_GetObjectItemCaseSensitive(root, "enabled");
    if (!cJSON_IsBool(enabled) || !cJSON_IsNumber(rev) || !std::isfinite(rev->valuedouble) ||
        rev->valuedouble < 1 || rev->valuedouble > static_cast<double>(kMaxExactJSONInteger) ||
        std::floor(rev->valuedouble) != rev->valuedouble || !cJSON_IsNumber(interval) ||
        interval->valueint < 500 || interval->valueint > 5000 ||
        interval->valuedouble != interval->valueint) {
        return false;
    }
    out = {static_cast<uint64_t>(rev->valuedouble), interval->valueint, cJSON_IsTrue(enabled) != 0};
    return true;
}

enum class Status { Stopped, Starting, Running, Error };

// Synchronized externally by VisionService. A ticket identifies an authorization,
// not a frame: an obsolete upload must not change the new session's status.
class State {
public:
    void Reset() {
        ++ticket_;
        config_ = {};
        sequence_ = 0;
        backoff_ = 0;
        status_ = Status::Stopped;
        pending_ = false;
    }
    bool Apply(Config next) {
        if (next.revision == 0 || next.revision < config_.revision)
            return false;
        if (next.revision == config_.revision) {
            if (next.enabled != config_.enabled || next.interval_ms != config_.interval_ms)
                return false;
            pending_ = status_ != Status::Starting;
            return true;
        }
        ++ticket_;
        config_ = next;
        backoff_ = 0;
        status_ = next.enabled ? Status::Starting : Status::Stopped;
        pending_ = !next.enabled;
        return true;
    }
    uint64_t Ticket() const { return ticket_; }
    bool Active(uint64_t ticket) const {
        return ticket == ticket_ && (status_ == Status::Starting || status_ == Status::Running);
    }
    uint64_t NextFrame(uint64_t ticket) {
        if (!Active(ticket) || sequence_ == UINT64_MAX)
            return 0;
        return ++sequence_;
    }
    uint64_t Revision() const { return config_.revision; }
    bool Started(uint64_t ticket) {
        if (!Active(ticket))
            return false;
        if (status_ == Status::Starting) {
            status_ = Status::Running;
            pending_ = true;
        }
        return true;
    }
    // Return the delay until the next NEW capture. Never retry an old JPEG.
    int Complete(uint64_t ticket, int code) {
        if (!Active(ticket))
            return 0;
        if (code == 401 || code == 403 || code == 409 || code == 0) {
            status_ = Status::Error;
            pending_ = true;
            return 0;
        }
        if (code == 204) {
            backoff_ = 0;
            return config_.interval_ms;
        }
        backoff_ = std::min(30000, 2 * std::max(config_.interval_ms, backoff_));
        return backoff_;
    }
    std::string TakeAck(const std::string& session) {
        if (!pending_ || !device_session::ValidID(session))
            return {};
        pending_ = false;
        auto status = status_ == Status::Stopped   ? "stopped"
                      : status_ == Status::Running ? "running"
                                                   : "error";
        return "{\"type\":\"vision\",\"state\":\"ack\",\"session_id\":\"" + session +
               "\",\"revision\":" + std::to_string(config_.revision) + ",\"status\":\"" + status +
               "\"}";
    }

private:
    Config config_;
    uint64_t ticket_ = 0, sequence_ = 0;
    int backoff_ = 0;
    Status status_ = Status::Stopped;
    bool pending_ = false;
};

// Apply the interval between starts. A slow success has already consumed
// its interval. Never queue missed frames or shorten a retry backoff.
inline int NextWaitMs(int code, int delay, int64_t elapsed) {
    if (code != 204 || delay <= 0)
        return delay;
    return elapsed >= delay ? 1 : delay - static_cast<int>(elapsed);
}

template <class Write, class Live>
bool WriteAll(const uint8_t* bytes, size_t size, Write write, Live live) {
    while (size > 0 && live()) {
        auto n = std::min<size_t>(size, 4096);
        int sent = write(reinterpret_cast<const char*>(bytes), n);
        if (sent <= 0 || static_cast<size_t>(sent) > n)
            return false;
        bytes += sent;
        size -= sent;
    }
    return size == 0 && live();
}
}  // namespace vision
