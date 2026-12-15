"""Compile the real transport epoch and exercise close/disconnect fencing."""
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest

from test_startup_wake_word_hint import definition

ROOT = pathlib.Path(__file__).resolve().parents[2]


class DeviceSessionTransportTests(unittest.TestCase):
    def test_transport_epoch(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("transport epoch requires a host C++ compiler")
        driver = r'''
#include "device_session_transport.h"
#include <atomic>
#include <cassert>
#include <future>
#include <memory>
#include <thread>
using namespace device_session;
using namespace std::chrono_literals;

int main() {
    auto old = std::make_shared<TransportEpoch>();
    int callbacks = 0;
    assert(old->Run([&] { ++callbacks; }));
    assert(old->MarkDisconnected([&] { ++callbacks; }));
    assert(!old->MarkDisconnected([&] { ++callbacks; }));
    assert(!old->Run([&] { ++callbacks; }));
    assert(old->Disconnected() && !old->Live() && callbacks == 2);
    old->Close();
    auto fresh = std::make_shared<TransportEpoch>();
    assert(!old->Run([&] { ++callbacks; }));
    assert(fresh->Run([&] { ++callbacks; }));
    assert(callbacks == 3 && fresh->Live());
    std::promise<void> entered, release, closing;
    auto entered_future = entered.get_future();
    auto release_future = release.get_future();
    auto closing_future = closing.get_future();
    std::atomic<bool> closed{false};
    std::thread receive([&] {
        assert(fresh->Run([&] {
            entered.set_value();
            release_future.wait();
        }));
    });
    entered_future.wait();
    std::thread owner([&] {
        closing.set_value();
        fresh->Close();
        closed = true;
    });
    closing_future.wait();
    // Close must not finish while the receive callback owns the epoch.
    assert(!closed.load());
    release.set_value();
    receive.join();
    owner.join();
    assert(closed && !fresh->Live());
    assert(!fresh->MarkDisconnected([&] { ++callbacks; }));
    assert(!fresh->Run([&] { ++callbacks; }));
    assert(callbacks == 3);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "transport-epoch"
            subprocess.run(compiler + ["-std=c++17", "-pthread", "-Wall", "-Wextra", "-Werror",
                "-I" + str(ROOT / "main/protocols"), "-x", "c++", "-", "-o", str(binary)],
                input=driver, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)

    def test_real_websocket_transport_lifecycle(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("transport lifecycle requires a host C++ compiler")
        source = (ROOT / "main/protocols/websocket_protocol.cc").read_text()
        header = (ROOT / "main/protocols/websocket_protocol.h").read_text()
        declaration = header[header.index("class WebsocketProtocol"):header.rindex("#endif")]
        driver = r'''
#include "device_session_transport.h"
#include "device_session_control.h"
#include <atomic>
#include <cassert>
#include <functional>
#include <memory>
#include <string>
#include <vector>
#include <utility>
#include <cstdint>
#define WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT (1 << 0)
#define WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT (1 << 1)
#define WEBSOCKET_PROTOCOL_CONTROL_EVENT (1 << 2)
#define pdTRUE true
#define pdFALSE false
#define pdMS_TO_TICKS(ms) (ms)
#define ESP_LOGE(...)
#define ESP_LOGI(...)
constexpr int pdPASS = 1;
bool hold_dial = false, fail_task = false;
std::function<void()> run_dial;
int xTaskCreate(void (*entry)(void*), const char*, int, void* arg, int, void*) {
    if (fail_task) return 0;
    if (hold_dial) {
        assert(!run_dial);
        run_dial = [=] { entry(arg); };
    } else {
        entry(arg);
    }
    return pdPASS;
}
void vTaskDelete(void*) {}
bool forbid_wait = false;
using EventBits_t = unsigned;
using EventGroupHandle_t = unsigned*;
EventGroupHandle_t xEventGroupCreate() { return new unsigned(0); }
void vEventGroupDelete(EventGroupHandle_t e) { delete e; }
void xEventGroupClearBits(EventGroupHandle_t e, unsigned mask) { *e &= ~mask; }
void xEventGroupSetBits(EventGroupHandle_t e, unsigned bits) { *e |= bits; }
unsigned xEventGroupWaitBits(EventGroupHandle_t e, unsigned mask, bool clear, bool, int delay) {
    assert(!forbid_wait || delay == 0);
    auto bits = *e & mask;
    if (clear) *e &= ~mask;
    return bits;
}
using namespace std::chrono_literals;
device_session::State::Time test_now{};
uint32_t jitter = 0;
uint32_t esp_random() { return jitter; }
struct cJSON {};
struct AudioStreamPacket {};
struct Protocol {
    virtual ~Protocol() = default;
    virtual bool Start() = 0;
    virtual bool SendAudio(std::unique_ptr<AudioStreamPacket>) = 0;
    virtual bool OpenAudioChannel() = 0;
    virtual void CloseAudioChannel(bool = true) = 0;
    virtual bool IsAudioChannelOpened() const = 0;
    virtual void ProcessPending() {}
    virtual void SetDeviceSessionNetworkAvailable(bool) {}
    virtual bool UsesDeviceSessionV2() const { return false; }
    virtual bool KeepsDeviceAwake() const { return false; }
    virtual bool SendText(const std::string&) = 0;
    bool error_occurred_ = false;
    std::string session_id_;
    std::function<void()> on_audio_channel_opened_, on_audio_channel_closed_;
    void SetError(const std::string&, const std::string& = "") { error_occurred_ = true; }
    bool IsTimeout() const { return false; }
};
namespace Lang::Strings {
    const char* SERVER_ERROR = "server";
    const char* SERVER_TIMEOUT = "timeout";
    const char* SERVER_NOT_CONNECTED = "disconnected";
}
struct Application {
    static Application& GetInstance() { static Application app; return app; }
    std::vector<std::function<void()>> tasks;
    int pending = 0;
    void Schedule(std::function<void()> callback) { tasks.push_back(std::move(callback)); }
    void NotifyProtocolPending() { ++pending; }
    void Flush() {
        auto queued = std::move(tasks);
        tasks.clear();
        for (auto& task : queued) task();
    }
};
enum class Mode { Success, ConnectFail, SendFail, NoHello, DisconnectDuringHello };
bool echo_v2 = false;
bool ota_hint = false;
struct ConnectResult {
    bool ok;
    explicit operator bool() const { return ok; }
    ConnectResult error() const { return *this; }
    std::string ToString() const { return "failure"; }
};
struct WebSocket {
    explicit WebSocket(Mode m) : mode(m) {}
    Mode mode;
    bool connected = false;
    int pongs = 0;
    std::vector<std::string> messages;
    std::function<void(const char*, size_t, bool)> data;
    std::function<void(const char*, size_t)> ping;
    std::function<void()> disconnect;
    void SetHeader(const char*, const char*) {}
    void OnData(decltype(data) f) { data = std::move(f); }
    void OnPing(decltype(ping) f) { ping = std::move(f); }
    void OnDisconnected(decltype(disconnect) f) { disconnect = std::move(f); }
    ConnectResult Connect(const char*) { connected = mode != Mode::ConnectFail; return {connected}; }
    bool IsConnected() const { return connected; }
    bool Send(const std::string& message) {
        messages.push_back(message);
        if (mode == Mode::SendFail) return false;
        if (mode == Mode::Success) {
            if (message == "hello") data("hello", 5, false);
            else if (message.find("\"state\":\"start\"") != std::string::npos) data("started", 7, false);
            else if (message.find("\"state\":\"end\"") != std::string::npos) data("ended", 5, false);
        }
        if (mode == Mode::DisconnectDuringHello) { connected = false; disconnect(); }
        return true;
    }
    void SendPong(const char*, size_t) { ++pongs; }
};
struct Network {
    Mode mode = Mode::Success;
    std::shared_ptr<WebSocket> latest;
    std::shared_ptr<WebSocket> CreateWebSocket(int) {
        latest = std::make_shared<WebSocket>(mode);
        return latest;
    }
};
struct Board {
    Network network;
    static Board& GetInstance() { static Board b; return b; }
    Network* GetNetwork() { return &network; }
    std::string GetUuid() { return "client"; }
};
struct Settings {
    Settings(const char*, bool) {}
    std::string GetString(const char*) { return "fixture"; }
    int GetInt(const char* key) { return std::string_view(key) == device_session::kOtaHintKey ? ota_hint : 1; }
};
struct SystemInfo {
    static std::string GetMacAddress() { return "fixture"; }
};
''' + declaration + "\n"
        for signature in (
            "WebsocketProtocol::WebsocketProtocol()",
            "WebsocketProtocol::~WebsocketProtocol()",
            "bool WebsocketProtocol::Start()",
            "bool WebsocketProtocol::SendText(",
            "bool WebsocketProtocol::IsAudioChannelOpened()",
            "void WebsocketProtocol::CloseAudioChannel(",
            "void WebsocketProtocol::CloseTransport(",
            "void WebsocketProtocol::ReportTransportError(",
            "void WebsocketProtocol::SetDeviceSessionNetworkAvailable(",
            "void WebsocketProtocol::LoseTransport()",
            "bool WebsocketProtocol::StartIdleDial()",
            "bool WebsocketProtocol::AdvanceIdleDial(",
            "void WebsocketProtocol::ConnectIdle()",
            "void WebsocketProtocol::ProcessPending()",
            "void WebsocketProtocol::StopVoice()",
            "void WebsocketProtocol::EndVoice()",
            "bool WebsocketProtocol::DrainSessionControls()",
            "bool WebsocketProtocol::WaitForConversation(",
            "bool WebsocketProtocol::OpenAudioChannel()",
            "bool WebsocketProtocol::PrepareTransport(",
            "bool WebsocketProtocol::OpenTransport()",
            "bool WebsocketProtocol::AcceptTransport(",
        ):
            driver += definition(source, signature).replace(
                "device_session::State::Clock::now()", "test_now"
            ) + "\n"
        driver += r'''
// Stub only the data decoder and hello builder; the actual connection,
// callback installation, waiting and teardown methods above are exercised.
bool WebsocketProtocol::SendAudio(std::unique_ptr<AudioStreamPacket>) { return true; }
std::string WebsocketProtocol::GetHelloMessage() { return "hello"; }
void WebsocketProtocol::HandleData(const char* raw, size_t len, bool) {
    const std::string_view message(raw, len);
    if (message == "hello") {
        if (!hello_seen_) {
            session_id_ = "session";
            hello_echoed_ = hello_requested_ && echo_v2;
            hello_seen_ = true;
            xEventGroupSetBits(event_group_handle_, WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT);
        }
        return;
    }
    device_session::ServerControl control;
    control.session = "session";
    control.conversation = "conversation";
    // Fixture sends matching ACKs for first start/end and second start.
    auto& messages = Board::GetInstance().network.latest->messages;
    size_t requests = 0;
    for (auto& sent : messages) if (sent.find("request_id") != std::string::npos) ++requests;
    control.request = std::to_string(requests);
    if (message == "started") control.kind = device_session::ControlKind::Started;
    else if (message == "ended") control.kind = device_session::ControlKind::Ended;
    else if (message == "end_requested") control.kind = device_session::ControlKind::EndRequested;
    else return;
    controls_.Push(std::move(control));
    xEventGroupSetBits(event_group_handle_, WEBSOCKET_PROTOCOL_CONTROL_EVENT);
}
int main() {
    auto& net = Board::GetInstance().network;
    auto& app = Application::GetInstance();
    std::shared_ptr<WebSocket> retired;
    int opened = 0, closed = 0;
    {
        WebsocketProtocol ws;
        ws.on_audio_channel_opened_ = [&] { ++opened; };
        ws.on_audio_channel_closed_ = [&] { ++closed; };
        assert(ws.Start() && !ws.IsAudioChannelOpened() && !net.latest);
        for (auto mode : {Mode::ConnectFail, Mode::SendFail, Mode::NoHello, Mode::DisconnectDuringHello}) {
            net.mode = mode;
            assert(!ws.OpenAudioChannel() && !ws.IsAudioChannelOpened());
            ws.ProcessPending();
            assert(opened == 0 && closed == 0);
        }
        net.mode = Mode::Success;
        assert(ws.OpenAudioChannel() && ws.IsAudioChannelOpened() && opened == 1);
        retired = net.latest;
        retired->ping("x", 1);
        ws.CloseAudioChannel();
        assert(!ws.IsAudioChannelOpened() && closed == 1);
        retired->disconnect();
        ws.ProcessPending();
        assert(closed == 1);
        assert(ws.OpenAudioChannel() && opened == 2);
        auto fresh = net.latest;
        assert(ws.OpenAudioChannel() && opened == 2 && net.latest == fresh);
        retired->data("hello", 5, false);
        retired->disconnect();
        app.Flush();
        ws.ProcessPending();
        assert(retired->pongs == 0 && ws.IsAudioChannelOpened() && closed == 1);
        fresh->ping("x", 1);
        app.Flush();
        assert(fresh->pongs == 1);
        fresh->connected = false;
        fresh->disconnect();
        ws.ProcessPending();
        ws.ProcessPending();
        assert(!ws.IsAudioChannelOpened() && closed == 2);
        assert(ws.OpenAudioChannel() && opened == 3);
        retired = net.latest;
    }
    // A retained fake callback can run after destruction without touching
    // the old protocol or deleted event group.
    auto pending = app.pending;
    retired->disconnect();
    retired->data("hello", 5, false);
    retired->ping("x", 1);
    app.Flush();
    assert(app.pending == pending && closed == 2 && retired->pongs == 0);

    ota_hint = echo_v2 = true;
    forbid_wait = true;
    {
        WebsocketProtocol ws;
        hold_dial = true;
        net.mode = Mode::Success;
        ws.SetDeviceSessionNetworkAvailable(true);
        auto slow = net.latest;
        assert(run_dial && !slow->connected && !ws.UsesDeviceSessionV2());
        ws.ProcessPending();
        ws.SetDeviceSessionNetworkAvailable(false);
        ws.SetDeviceSessionNetworkAvailable(true);
        assert(net.latest == slow);
        std::exchange(run_dial, {})();
        hold_dial = false;
        ws.ProcessPending();
        ws.ProcessPending();
        assert(!slow->connected && slow->messages.empty());
        assert(net.latest != slow && ws.UsesDeviceSessionV2());
    }
    {
        WebsocketProtocol ws;
        net.mode = Mode::NoHello;
        ws.SetDeviceSessionNetworkAvailable(true);
        auto waiting = net.latest;
        assert(waiting->messages.size() == 1 && !ws.UsesDeviceSessionV2());
        test_now += 9s;
        ws.ProcessPending();
        waiting->data("hello", 5, false);
        ws.ProcessPending();
        assert(ws.UsesDeviceSessionV2() && net.latest == waiting);
    }
    {
        WebsocketProtocol ws;
        net.mode = Mode::NoHello;
        ws.SetDeviceSessionNetworkAvailable(true);
        auto expired = net.latest;
        test_now += 10s;
        ws.ProcessPending();
        expired->data("hello", 5, false);
        net.mode = Mode::Success;
        fail_task = true;
        test_now += 2s;
        ws.ProcessPending();
        assert(!ws.UsesDeviceSessionV2() && !net.latest->connected);
        fail_task = false;
        test_now += 4s;
        ws.ProcessPending();
        assert(net.latest != expired && ws.UsesDeviceSessionV2());
    }
    {
        hold_dial = true;
        { WebsocketProtocol ws; ws.SetDeviceSessionNetworkAvailable(true); }
        std::exchange(run_dial, {})();
        assert(!net.latest->connected);
        hold_dial = false;
    }
    forbid_wait = false;
    {
        WebsocketProtocol ws;
        hold_dial = true;
        ws.SetDeviceSessionNetworkAvailable(true);
        auto joining = net.latest;
        std::exchange(run_dial, {})();
        hold_dial = false;
        assert(ws.OpenAudioChannel() && ws.UsesDeviceSessionV2() && net.latest == joining);
    }
    {
        WebsocketProtocol ws;
        net.mode = Mode::ConnectFail;
        ws.SetDeviceSessionNetworkAvailable(true);
        // Duplicate network notifications and ticks must respect the same deadline.
        auto retry_after = [&](auto delay) {
            auto previous = net.latest;
            test_now += delay - 1ms;
            ws.SetDeviceSessionNetworkAvailable(true);
            ws.ProcessPending();
            assert(net.latest == previous);
            test_now += 1ms;
            ws.ProcessPending();
            assert(net.latest != previous);
        };
        jitter = 4000;
        retry_after(2s);
        jitter = 0;
        retry_after(8s);
        retry_after(8s);
        jitter = 15000;
        retry_after(15s);
        net.mode = Mode::Success;
        jitter = 0;
        retry_after(30s);
        assert(ws.UsesDeviceSessionV2() && !ws.IsAudioChannelOpened());
        net.latest->disconnect();
        ws.ProcessPending();
        retry_after(2s);
        assert(ws.UsesDeviceSessionV2() && !ws.IsAudioChannelOpened());
        ws.SetDeviceSessionNetworkAvailable(false);
        auto offline = net.latest;
        test_now += 1min;
        ws.ProcessPending();
        assert(net.latest == offline);
        ws.SetDeviceSessionNetworkAvailable(true);
        assert(net.latest != offline && ws.UsesDeviceSessionV2());
    }
    opened = closed = 0;
    {
        WebsocketProtocol ws;
        ws.on_audio_channel_opened_ = [&] { ++opened; };
        ws.on_audio_channel_closed_ = [&] { ++closed; };
        ws.SetDeviceSessionNetworkAvailable(true);
        auto connection = net.latest;
        assert(connection->connected && !ws.IsAudioChannelOpened());
        assert(opened == 0 && closed == 0);
        assert(ws.OpenAudioChannel() && opened == 1 && net.latest == connection);
        ws.CloseAudioChannel();
        assert(!ws.IsAudioChannelOpened() && closed == 1 && net.latest == connection);
        ws.ProcessPending();
        assert(ws.OpenAudioChannel() && opened == 2 && net.latest == connection);
        connection->data("end_requested", 13, false);
        ws.ProcessPending();
        assert(!ws.IsAudioChannelOpened() && closed == 2);
        ws.ProcessPending();
        assert(ws.OpenAudioChannel() && opened == 3 && net.latest == connection);
        ws.SetDeviceSessionNetworkAvailable(false);
        assert(!ws.IsAudioChannelOpened() && closed == 3);
        connection->disconnect();
        ws.ProcessPending();
        assert(closed == 3);
    }
    echo_v2 = false;
    {
        WebsocketProtocol ws;
        ws.SetDeviceSessionNetworkAvailable(true);
        auto probe = net.latest;
        assert(!ws.IsAudioChannelOpened());
        ws.ProcessPending();
        assert(net.latest == probe);
        assert(ws.OpenAudioChannel() && net.latest != probe);
    }
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "transport-lifecycle"
            subprocess.run(compiler + ["-std=c++17", "-pthread", "-Wall", "-Wextra", "-Werror",
                "-I" + str(ROOT / "main/protocols"), "-x", "c++", "-", "-o", str(binary)],
                input=driver, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)
