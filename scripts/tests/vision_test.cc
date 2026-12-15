#include <cassert>
#include "../boards/common/camera_jpeg.h"
#include "vision_state.h"

namespace {
void CheckConfig() {
    auto url = vision::UploadURL("wss://example.org:444/a/api/device/ws");
    assert(url == "https://example.org:444/a/api/device/vision/frame");
    assert(vision::UploadURL("ws://192.168.1.125:9322/api/device/ws") ==
           "http://192.168.1.125:9322/api/device/vision/frame");
    for (auto host : {"10.0.0.1", "172.16.0.1", "172.31.255.254", "127.0.0.1"}) {
        assert(vision::UploadURL(std::string("ws://") + host + "/device/ws") ==
               std::string("http://") + host + "/device/vision/frame");
    }
    for (auto socket : {"ws://172.32.0.1/device/ws", "ws://172.15.0.1/device/ws",
                        "ws://192.168.1.1.example/device/ws", "ws://10.0.0.1:0/device/ws",
                        "ws://10.0.0.1:65536/device/ws", "ws://10.0.0.1@host/device/ws",
                        "ws://10.0.0.1/../device/ws", "ws://10.0.0.1/device/ws?q",
                        "ws://example.org/device/ws", "wss://user@host/device/ws",
                        "wss://h/device/ws?q", "wss:///device/ws", "wss://h/../device/ws"}) {
        assert(vision::UploadURL(socket).empty());
    }
    auto root = cJSON_Parse(
        R"({"type":"vision","state":"config","session_id":"s","revision":2,"enabled":true,"interval_ms":500,"upload_url":"https://example.org:444/a/api/device/vision/frame"})");
    vision::Config cfg;
    assert(vision::ParseConfig(root, "s", url, cfg));
    assert(cfg.enabled && cfg.revision == 2 && cfg.interval_ms == 500);
    assert(!vision::ParseConfig(root, "s", "https://other/device/vision/frame", cfg));
    assert(!vision::ParseConfig(root, "x", url, cfg));
    auto interval = cJSON_GetObjectItem(root, "interval_ms");
    for (auto value : {499., 500.1, 5001.}) {
        cJSON_SetNumberValue(interval, value);
        assert(!vision::ParseConfig(root, "s", url, cfg));
    }
    cJSON_SetNumberValue(interval, 5000);
    assert(vision::ParseConfig(root, "s", url, cfg));
    cJSON_AddBoolToObject(root, "enabled", false);
    assert(!vision::ParseConfig(root, "s", url, cfg));
    cJSON_Delete(root);
}

void CheckWorker() {
    vision::State state;
    assert(state.Apply({2, 1000, true}));
    auto ticket = state.Ticket();
    assert(state.TakeAck("s").empty());
    assert(state.Started(ticket));
    auto ack = state.TakeAck("s");
    assert(ack ==
           R"({"type":"vision","state":"ack","session_id":"s","revision":2,"status":"running"})");
    assert(!state.Apply({1, 1000, false}));
    assert(!state.Apply({2, 1000, false}));
    assert(state.Apply({2, 1000, true}));
    assert(state.Ticket() == ticket && state.TakeAck("s") == ack);
    assert(state.NextFrame(ticket) == 1);
    assert(state.Complete(ticket, 429) == 2000);
    assert(state.Complete(ticket, 503) == 4000);
    for (int i = 0; i < 10; i++)
        assert(state.Complete(ticket, -1) <= 30000);
    assert(state.Complete(ticket, 204) == 1000);
    assert(state.Complete(ticket, -1) == 2000);
    assert(vision::NextWaitMs(204, 1000, 350) == 650);
    assert(vision::NextWaitMs(204, 1000, 1000) == 1);
    assert(vision::NextWaitMs(204, 1000, 1350) == 1);
    assert(vision::NextWaitMs(429, 2000, 1350) == 2000);
    uint8_t data[5000]{};
    int count = 0;
    assert(vision::WriteAll(
        data, sizeof(data),
        [&](const char* p, size_t size) {
            assert(size <= 4096 && p == reinterpret_cast<const char*>(data) + count);
            auto n = std::min<size_t>(size, 103);
            count += n;
            return int(n);
        },
        [] { return true; }));
    assert(count == 5000);
    for (int n : {0, -1, 5001}) {
        assert(!vision::WriteAll(
            data, sizeof(data), [n](const char*, size_t) { return n; }, [] { return true; }));
    }
    assert(!vision::WriteAll(
        data, sizeof(data),
        [&](const char*, size_t n) {
            assert(state.Apply({3, 1000, false}));
            return int(n);
        },
        [&] { return state.Active(ticket); }));
    assert(state.Complete(ticket, 204) == 0 && !state.Started(ticket));
    assert(state.TakeAck("s").find("stopped") != std::string::npos);
    uint64_t revision = 3, seq = 1;
    for (int code : {401, 403, 409, 0}) {
        assert(state.Apply({++revision, 500, true}));
        ticket = state.Ticket();
        assert(state.NextFrame(ticket) == ++seq);
        assert(state.Complete(ticket, code) == 0);
        assert(state.Apply({revision, 500, true}));
        assert(state.TakeAck("s").find("error") != std::string::npos);
        assert(!state.Active(ticket));
    }
    assert(state.Apply({++revision, 500, true}));
    ticket = state.Ticket();
    state.Reset();
    assert(!state.Active(ticket) && state.TakeAck("new").empty());
    assert(state.Apply({1, 500, true}));
    assert(state.NextFrame(state.Ticket()) == 1);
    assert(!state.Complete(ticket, 401));
}

void CheckCapture() {
    uint8_t bytes[] = {0xff, 0xd8, 1, 0xff, 0xd9};
    auto frame = vision::OwnedJpeg::Copy(bytes, 5, 640, 480, malloc);
    assert(frame.size == 5 && frame.data.get() != bytes);
    bytes[2] = 2;
    assert(frame.data.get()[2] == 1);
    assert(!vision::OwnedJpeg::Copy(bytes, 5, 641, 480, malloc).data);
    assert(!vision::OwnedJpeg::Copy(bytes, 524289, 640, 480, malloc).data);
    assert(
        !vision::OwnedJpeg::Copy(bytes, 5, 640, 480, [](size_t) -> void* { return nullptr; }).data);
    bytes[4] = 0;
    assert(!vision::OwnedJpeg::Copy(bytes, 5, 640, 480, malloc).data);
}
}  // namespace
int main() {
    CheckConfig();
    CheckWorker();
    CheckCapture();
}
