#ifndef _WEBSOCKET_PROTOCOL_H_
#define _WEBSOCKET_PROTOCOL_H_


#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#endif
#if CONFIG_PERSONAOS_VISION_JPEG
#include "vision_service.h"
#endif
#include "protocol.h"
#include "device_session_transport.h"
#include "device_session_control.h"

#include <atomic>

#include <memory>

#include <web_socket.h>
#include <freertos/FreeRTOS.h>
#include <freertos/event_groups.h>

#define WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT (1 << 0)
#define WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT (1 << 1)
#define WEBSOCKET_PROTOCOL_CONTROL_EVENT (1 << 2)

class WebsocketProtocol : public Protocol {
public:
    WebsocketProtocol();
    ~WebsocketProtocol();

    bool Start() override;
    bool SendAudio(std::unique_ptr<AudioStreamPacket> packet) override;
    bool OpenAudioChannel() override;
    void CloseAudioChannel(bool send_goodbye = true) override;
    bool IsAudioChannelOpened() const override;
    void ProcessPending() override;
    void SetDeviceSessionNetworkAvailable(bool available) override;
    bool UsesDeviceSessionV2() const override { return v2_negotiated_.load(); }
    bool KeepsDeviceAwake() const override { return persistent_requested_.load(); }

private:
#if CONFIG_PERSONAOS_VISION_JPEG
    vision::VisionService vision_;
#endif
    EventGroupHandle_t event_group_handle_;
    std::shared_ptr<WebSocket> websocket_;
    int version_ = 1;
    std::shared_ptr<device_session::TransportEpoch> transport_epoch_;
    std::atomic<bool> audio_open_{false};

    // Only the application owner mutates State or initiates a transport write.
    // The receive callback publishes hello once and copies bounded controls.
    device_session::State session_;
    device_session::ControlInbox controls_;
    std::atomic<bool> persistent_requested_{false};
    bool hello_requested_ = false;
    bool hello_seen_ = false;
    bool hello_echoed_ = false;
    // A cancelled dial keeps its socket alive until the network driver returns.
    // Only its own event group is shared with the worker, never the protocol.
    struct IdleDial {
        std::shared_ptr<WebSocket> socket;
        std::shared_ptr<device_session::TransportEpoch> epoch;
        std::string url;
        EventGroupHandle_t done = xEventGroupCreate();
        bool connected = false;
        ~IdleDial() {
            if (done) {
                vEventGroupDelete(done);
            }
        }
    };
    std::shared_ptr<IdleDial> idle_dial_;
    device_session::State::Time hello_deadline_{};
    bool waiting_idle_hello_ = false;
    bool quiet_connect_ = false;
    std::atomic<bool> voice_allowed_{false};
    std::atomic<bool> v2_negotiated_{false};
    static constexpr uint32_t kInitialRetryMs = 2000;
    uint32_t retry_floor_ms_ = kInitialRetryMs;
    device_session::State::Time next_reconnect_{};

    bool DrainSessionControls();
    bool WaitForConversation(device_session::Phase waiting);
    void StopVoice();
    void EndVoice();
    void LoseTransport();
    void ConnectIdle();
    void ReportTransportError(const std::string& message, const std::string& detail = "");

    bool PrepareTransport(std::string& url);
    bool StartIdleDial();
    bool AdvanceIdleDial(bool wait);
    bool AcceptTransport(EventBits_t bits);
    bool OpenTransport();
    void CloseTransport(bool notify_audio);
    void HandleData(const char* data, size_t len, bool binary);

    void ParseServerHello(const cJSON* root);
    bool SendText(const std::string& text) override;
    std::string GetHelloMessage();
};

#endif
