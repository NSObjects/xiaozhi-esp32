#include "websocket_protocol.h"
#include "device_session_wire.h"
#include "application.h"
#include "board.h"
#include "display.h"
#include "settings.h"
#include "system_info.h"

#include <esp_log.h>
#include <esp_random.h>
#include <freertos/task.h>
#include <new>
#include <arpa/inet.h>
#include <cJSON.h>
#include <algorithm>
#include <cstring>
#include "assets/lang_config.h"

#define TAG "WS"

WebsocketProtocol::WebsocketProtocol() { event_group_handle_ = xEventGroupCreate(); }

WebsocketProtocol::~WebsocketProtocol() {
    CloseTransport(false);
    vEventGroupDelete(event_group_handle_);
}

bool WebsocketProtocol::Start() {
    // Only connect to server when audio channel is needed
    return true;
}

bool WebsocketProtocol::SendAudio(std::unique_ptr<AudioStreamPacket> packet) {
    if (idle_dial_ || waiting_idle_hello_ || websocket_ == nullptr || !websocket_->IsConnected() ||
        (session_.IsV2() && !audio_open_)) {
        return false;
    }

    if (version_ == 2) {
        std::string serialized;
        serialized.resize(sizeof(BinaryProtocol2) + packet->payload.size());
        auto bp2 = (BinaryProtocol2*)serialized.data();
        bp2->version = htons(version_);
        bp2->type = 0;
        bp2->reserved = 0;
        bp2->timestamp = htonl(packet->timestamp);
        bp2->payload_size = htonl(packet->payload.size());
        memcpy(bp2->payload, packet->payload.data(), packet->payload.size());

        return websocket_->Send(serialized.data(), serialized.size(), true);
    } else if (version_ == 3) {
        std::string serialized;
        serialized.resize(sizeof(BinaryProtocol3) + packet->payload.size());
        auto bp3 = (BinaryProtocol3*)serialized.data();
        bp3->type = 0;
        bp3->reserved = 0;
        bp3->payload_size = htons(packet->payload.size());
        memcpy(bp3->payload, packet->payload.data(), packet->payload.size());

        return websocket_->Send(serialized.data(), serialized.size(), true);
    } else {
        return websocket_->Send(packet->payload.data(), packet->payload.size(), true);
    }
}

bool WebsocketProtocol::SendText(const std::string& text) {
    if (idle_dial_ || websocket_ == nullptr || !websocket_->IsConnected()) {
        return false;
    }

    if (!websocket_->Send(text)) {
        ESP_LOGE(TAG, "Failed to send text: %s", text.c_str());
        ReportTransportError(Lang::Strings::SERVER_ERROR);
        return false;
    }

    return true;
}

bool WebsocketProtocol::IsAudioChannelOpened() const {
    return audio_open_ && websocket_ != nullptr && websocket_->IsConnected() &&
           !error_occurred_ && (v2_negotiated_.load() ? voice_allowed_.load() : !IsTimeout());
}

void WebsocketProtocol::CloseAudioChannel(bool send_goodbye) {
    (void)send_goodbye;
    if (session_.IsV2()) {
        EndVoice();
        return;
    }
    CloseTransport(true);
}

void WebsocketProtocol::CloseTransport(bool notify_audio) {
    const bool was_open = audio_open_;
    audio_open_ = false;
    voice_allowed_ = false;
    if (transport_epoch_) {
        transport_epoch_->Close();
    }
#if CONFIG_PERSONAOS_VISION_JPEG
    vision_.Disconnect();
#endif
    // Retire callbacks before reset; reset may synchronously invoke disconnect.
    waiting_idle_hello_ = false;
    websocket_.reset();
    transport_epoch_.reset();
    xEventGroupClearBits(event_group_handle_, WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT |
        WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT | WEBSOCKET_PROTOCOL_CONTROL_EVENT);
    controls_.Reset();
    session_.Reset();
    v2_negotiated_ = false;
    hello_seen_ = hello_echoed_ = hello_requested_ = false;
    session_id_.clear();
    if (notify_audio && was_open && on_audio_channel_closed_) {
        on_audio_channel_closed_();
    }
}

void WebsocketProtocol::ReportTransportError(const std::string& message, const std::string& detail) {
    if (quiet_connect_) {
        error_occurred_ = true;
        return;
    }
    SetError(message, detail);
}

void WebsocketProtocol::SetDeviceSessionNetworkAvailable(bool available) {
    // No background probing unless the OTA server explicitly opted in.
    if (!available) {
        persistent_requested_ = false;
        CloseTransport(true);
        return;
    }
    if (persistent_requested_) {
        return;
    }
    Settings settings("websocket", false);
    if (settings.GetInt(device_session::kOtaHintKey) != 1) {
        return;
    }
    persistent_requested_ = true;
    retry_floor_ms_ = kInitialRetryMs;
    next_reconnect_ = device_session::State::Clock::now();
    ProcessPending();
}

void WebsocketProtocol::LoseTransport() {
    CloseTransport(true);
    if (!persistent_requested_) {
        return;
    }
    // Spread background retries across devices even at the 30 s cap.
    const auto delay_ms = retry_floor_ms_ + esp_random() % (retry_floor_ms_ + 1);
    next_reconnect_ = device_session::State::Clock::now() + std::chrono::milliseconds(delay_ms);
    retry_floor_ms_ = std::min<uint32_t>(retry_floor_ms_ * 2, 15000);
}

bool WebsocketProtocol::StartIdleDial() {
    std::string url;
    if (!PrepareTransport(url)) {
        return false;
    }
    idle_dial_ = std::make_shared<IdleDial>();
    idle_dial_->socket = websocket_;
    idle_dial_->epoch = transport_epoch_;
    idle_dial_->url = std::move(url);
    if (!idle_dial_->done) {
        idle_dial_.reset();
        return false;
    }
    // The driver can block during DNS, TLS and the HTTP upgrade. The owner
    // retains the only writer and sends hello after this task hands off.
    auto* work = new (std::nothrow) std::shared_ptr<IdleDial>(idle_dial_);
    const auto connect = [](void* arg) {
        {
            std::unique_ptr<std::shared_ptr<IdleDial>> handle(
                static_cast<std::shared_ptr<IdleDial>*>(arg));
            auto& dial = **handle;
            dial.connected = dial.epoch->Live() && dial.socket->Connect(dial.url.c_str());
            xEventGroupSetBits(dial.done, 1);
            Application::GetInstance().NotifyProtocolPending();
        }
        vTaskDelete(nullptr);
    };
    if (!work || xTaskCreate(connect, "ws_dial", 8192, work, 2, nullptr) != pdPASS) {
        delete work;
        idle_dial_.reset();
        return false;
    }
    return true;
}

bool WebsocketProtocol::AdvanceIdleDial(bool wait) {
    if (idle_dial_) {
        const auto done = xEventGroupWaitBits(idle_dial_->done, 1, pdFALSE, pdFALSE,
                                              wait ? pdMS_TO_TICKS(10000) : 0);
        if (!(done & 1)) {
            return !wait;
        }
        // Cancellation retires the epoch while the driver still owns the socket.
        auto dial = std::move(idle_dial_);
        if (dial->epoch != transport_epoch_) {
            return !wait;
        }
        if (!dial->connected || !dial->epoch->Live() || !SendText(GetHelloMessage())) {
            return false;
        }
        waiting_idle_hello_ = true;
        hello_deadline_ = device_session::State::Clock::now() + std::chrono::seconds(10);
    }
    const auto bits = xEventGroupWaitBits(
        event_group_handle_,
        WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT | WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT, pdTRUE,
        pdFALSE, wait ? pdMS_TO_TICKS(10000) : 0);
    if (!bits && !wait && device_session::State::Clock::now() < hello_deadline_) {
        return true;
    }
    waiting_idle_hello_ = false;
    if (!AcceptTransport(bits)) {
        return false;
    }
    if (!session_.IsV2()) {
        // Server did not echo V2. Resume on-demand legacy behavior.
        persistent_requested_ = false;
        CloseTransport(false);
    }
    return true;
}

void WebsocketProtocol::ConnectIdle() {
    if (!idle_dial_ && !waiting_idle_hello_) {
        if (!persistent_requested_ || websocket_ ||
            device_session::State::Clock::now() < next_reconnect_) {
            return;
        }
        if (!StartIdleDial()) {
            LoseTransport();
            return;
        }
    }
    quiet_connect_ = true;
    const bool ok = AdvanceIdleDial(false);
    quiet_connect_ = false;
    if (!ok) {
        LoseTransport();
    }
}

void WebsocketProtocol::ProcessPending() {
    // Called on the application owner, including its periodic tick.
    if (transport_epoch_ && (transport_epoch_->Disconnected() ||
        (session_.IsV2() && error_occurred_))) {
        LoseTransport();
        return;
    }
    if (session_.IsV2()) {
        if (!DrainSessionControls()) {
            LoseTransport();
            return;
        }
        const auto now = device_session::State::Clock::now();
        if (session_.ControlExpired(now) || session_.HeartbeatExpired(now)) {
            LoseTransport();
            return;
        }
        if (const auto seq = session_.NextHeartbeat(now); seq != 0) {
            if (!SendText(device_session::EncodeHeartbeat(session_, seq))) {
                LoseTransport();
                return;
            }
        }
    }
    ConnectIdle();
}

void WebsocketProtocol::StopVoice() {
    // Synchronize with a receive callback already delivering audio before
    // notifying the application. No socket write under the epoch gate.
    if (transport_epoch_) {
        transport_epoch_->Run([this]() { voice_allowed_ = false; });
    }
    voice_allowed_ = false;
    const bool was_open = audio_open_;
    audio_open_ = false;
    if (was_open && on_audio_channel_closed_) {
        on_audio_channel_closed_();
    }
}

void WebsocketProtocol::EndVoice() {
    if (session_.phase() == device_session::Phase::Idle ||
        session_.phase() == device_session::Phase::Ending) {
        return;
    }
    if (!session_.BeginEnd(device_session::State::Clock::now())) {
        LoseTransport();
        return;
    }
    StopVoice();
    if (!SendText(device_session::EncodeConversation(session_))) {
        LoseTransport();
    }
}

bool WebsocketProtocol::DrainSessionControls() {
#if CONFIG_PERSONAOS_VISION_JPEG
    if (auto ack = vision_.TakeAck(); !ack.empty() && !SendText(ack)) {
        return false;
    }
#endif
    if (controls_.Failed()) {
        return false;
    }
    device_session::ServerControl control;
    // Bound work even if a faulty peer floods the mailbox while draining.
    for (size_t i = 0; i < device_session::ControlInbox::kCapacity && controls_.Pop(control); ++i) {
        const bool current_end = control.kind == device_session::ControlKind::EndRequested &&
            session_.CanSendVoice() && control.session == session_.session() &&
            control.conversation == session_.conversation();
        const auto effect = device_session::ApplyServerControl(session_, session_.generation(),
            control, device_session::State::Clock::now());
        if (current_end && effect != device_session::ControlEffect::EndRequested) {
            // The request budget is exhausted. The server already fenced
            // voice, so reconnect rather than remain falsely Active.
            return false;
        }
        if (effect == device_session::ControlEffect::EndRequested) {
            StopVoice();
            if (!SendText(device_session::EncodeConversation(session_))) {
                return false;
            }
        }
    }
    return !controls_.Failed();
}

bool WebsocketProtocol::WaitForConversation(device_session::Phase waiting) {
    while (session_.phase() == waiting) {
        if (!transport_epoch_ || !transport_epoch_->Live() || !DrainSessionControls()) {
            return false;
        }
        if (session_.phase() != waiting) {
            break;
        }
        if (session_.ControlExpired(device_session::State::Clock::now())) {
            return false;
        }
        // Periodically recheck the absolute deadline even if an event bit
        // has been coalesced or a stale control was discarded.
        xEventGroupWaitBits(event_group_handle_, WEBSOCKET_PROTOCOL_CONTROL_EVENT |
            WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT, pdTRUE, pdFALSE, pdMS_TO_TICKS(100));
    }
    return transport_epoch_ && transport_epoch_->Live() &&
        (waiting == device_session::Phase::Starting
            ? session_.phase() == device_session::Phase::Active
            : session_.phase() == device_session::Phase::Idle);
}

bool WebsocketProtocol::OpenAudioChannel() {
    if (IsAudioChannelOpened()) {
        return true;
    }
    // A foreground request may arrive between the background dial and hello.
    // Join that attempt instead of creating a second connection for this device.
    if ((idle_dial_ || waiting_idle_hello_) && !AdvanceIdleDial(true)) {
        LoseTransport();
        return false;
    }
    if (!session_.IsV2()) {
        if (!OpenTransport()) {
            return false;
        }
    }
    if (session_.IsV2()) {
        if (session_.phase() == device_session::Phase::Ending &&
            !WaitForConversation(device_session::Phase::Ending)) {
            LoseTransport();
            return false;
        }
        if (!session_.BeginConversation(device_session::State::Clock::now()) ||
            !SendText(device_session::EncodeConversation(session_)) ||
            !WaitForConversation(device_session::Phase::Starting)) {
            LoseTransport();
            return false;
        }
        voice_allowed_ = true;
    } else {
        persistent_requested_ = false;
    }
    audio_open_ = true;
    if (on_audio_channel_opened_) {
        on_audio_channel_opened_();
    }
    return true;
}

bool WebsocketProtocol::PrepareTransport(std::string& url) {
    CloseTransport(false);
    Settings settings("websocket", false);
    url = settings.GetString("url");
    std::string token = settings.GetString("token");
    int version = settings.GetInt("version");
    if (version != 0) {
        version_ = version;
    }

    error_occurred_ = false;
    session_.BeginConnection();
    hello_requested_ = persistent_requested_ && version_ == 1;

    auto network = Board::GetInstance().GetNetwork();
    websocket_ = network->CreateWebSocket(1);
    if (websocket_ == nullptr) {
        ESP_LOGE(TAG, "Failed to create websocket");
        CloseTransport(false);
        return false;
    }

    if (!token.empty()) {
        // If token not has a space, add "Bearer " prefix
        if (token.find(" ") == std::string::npos) {
            token = "Bearer " + token;
        }
        websocket_->SetHeader("Authorization", token.c_str());
    }
    websocket_->SetHeader("Protocol-Version", std::to_string(version_).c_str());
    websocket_->SetHeader("Device-Id", SystemInfo::GetMacAddress().c_str());
    websocket_->SetHeader("Client-Id", Board::GetInstance().GetUuid().c_str());
#if CONFIG_PERSONAOS_VISION_JPEG
    if (hello_requested_) {
        vision_.Prepare(url, token);
    }
#endif

    auto epoch = std::make_shared<device_session::TransportEpoch>();
    transport_epoch_ = epoch;
    websocket_->OnData([this, epoch](const char* data, size_t len, bool binary) {
        epoch->Run([&]() { HandleData(data, len, binary); });
    });

    // Callbacks run on the receive task. Only the owner sends the Pong,
    // and a retired connection must not send it on behalf of a new one.
    std::weak_ptr<WebSocket> weak_websocket = websocket_;
    websocket_->OnPing([epoch, weak_websocket](const char* data, size_t len) {
        epoch->Run([&]() {
            Application::GetInstance().Schedule([epoch, weak_websocket, payload = std::string(data, len)]() {
                if (!epoch->Live()) {
                    return;
                }
                if (auto websocket = weak_websocket.lock()) {
                    websocket->SendPong(payload.data(), payload.size());
                }
            });
        });
    });

    const auto events = event_group_handle_;
#if CONFIG_PERSONAOS_VISION_JPEG
    auto* vision_service = &vision_;
#endif
    websocket_->OnDisconnected([=]() {
        // Keep event-group access within the epoch's lifetime fence. A
        // disconnect during hello must wake the waiting owner as well.
        epoch->MarkDisconnected([&]() {
#if CONFIG_PERSONAOS_VISION_JPEG
            vision_service->Disconnect();
#endif
            xEventGroupSetBits(events, WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT);
            Application::GetInstance().NotifyProtocolPending();
        });
    });

    ESP_LOGI(TAG, "Connecting to websocket server: %s with version: %d", url.c_str(), version_);
    return true;
}

bool WebsocketProtocol::OpenTransport() {
    std::string url;
    if (!PrepareTransport(url)) {
        return false;
    }
    if (auto connected = websocket_->Connect(url.c_str()); !connected) {
        ESP_LOGE(TAG, "Failed to connect to websocket server: %s",
                 connected.error().ToString().c_str());
        CloseTransport(false);
        ReportTransportError(Lang::Strings::SERVER_NOT_CONNECTED, url);
        return false;
    }

    if (!SendText(GetHelloMessage())) {
        CloseTransport(false);
        return false;
    }

    EventBits_t bits =
        xEventGroupWaitBits(event_group_handle_, WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT |
                            WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT, pdTRUE, pdFALSE, pdMS_TO_TICKS(10000));
    return AcceptTransport(bits);
}

bool WebsocketProtocol::AcceptTransport(EventBits_t bits) {
    if (!(bits & WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT) ||
        (bits & WEBSOCKET_PROTOCOL_DISCONNECTED_EVENT) || !transport_epoch_->Live() || !websocket_->IsConnected()) {
        ESP_LOGE(TAG, "Failed to receive server hello");
        CloseTransport(false);
        ReportTransportError(Lang::Strings::SERVER_TIMEOUT);
        return false;
    }
    if (!session_.AcceptHello(session_.generation(), hello_requested_, hello_echoed_,
            session_id_, device_session::State::Clock::now())) {
        CloseTransport(false);
        ReportTransportError(Lang::Strings::SERVER_ERROR);
        return false;
    }
    retry_floor_ms_ = kInitialRetryMs;
    v2_negotiated_ = session_.IsV2();

    return true;
}

void WebsocketProtocol::HandleData(const char* data, size_t len, bool binary) {
    if (binary) {
        if (hello_requested_ && hello_echoed_ && !voice_allowed_) {
            return;
        }
        if (on_incoming_audio_ != nullptr) {
            if (version_ == 2) {
                if (len < sizeof(BinaryProtocol2)) {
                    return;
                }
                BinaryProtocol2* bp2 = (BinaryProtocol2*)data;
                bp2->version = ntohs(bp2->version);
                bp2->type = ntohs(bp2->type);
                bp2->timestamp = ntohl(bp2->timestamp);
                bp2->payload_size = ntohl(bp2->payload_size);
                if (bp2->payload_size > len - sizeof(BinaryProtocol2)) {
                    return;
                }
                auto payload = (uint8_t*)bp2->payload;
                on_incoming_audio_(std::make_unique<AudioStreamPacket>(AudioStreamPacket{
                    .sample_rate = server_sample_rate_,
                    .frame_duration = server_frame_duration_,
                    .timestamp = bp2->timestamp,
                    .payload = std::vector<uint8_t>(payload, payload + bp2->payload_size)}));
            } else if (version_ == 3) {
                if (len < sizeof(BinaryProtocol3)) {
                    return;
                }
                BinaryProtocol3* bp3 = (BinaryProtocol3*)data;
                bp3->payload_size = ntohs(bp3->payload_size);
                if (bp3->payload_size > len - sizeof(BinaryProtocol3)) {
                    return;
                }
                auto payload = (uint8_t*)bp3->payload;
                on_incoming_audio_(std::make_unique<AudioStreamPacket>(AudioStreamPacket{
                    .sample_rate = server_sample_rate_,
                    .frame_duration = server_frame_duration_,
                    .timestamp = 0,
                    .payload = std::vector<uint8_t>(payload, payload + bp3->payload_size)}));
            } else {
                on_incoming_audio_(std::make_unique<AudioStreamPacket>(AudioStreamPacket{
                    .sample_rate = server_sample_rate_,
                    .frame_duration = server_frame_duration_,
                    .timestamp = 0,
                    .payload = std::vector<uint8_t>((uint8_t*)data, (uint8_t*)data + len)}));
            }
        }
    } else {
        // Parse JSON data
        auto root = cJSON_ParseWithLength(data, len);
        auto type = cJSON_GetObjectItem(root, "type");
        if (cJSON_IsString(type)) {
            if (strcmp(type->valuestring, "hello") == 0) {
                ParseServerHello(root);
#if CONFIG_PERSONAOS_VISION_JPEG
            } else if (strcmp(type->valuestring, "vision") == 0) {
                if (hello_echoed_ && len <= 4096) {
                    vision_.Configure(root);
                }
#endif
            } else if (hello_requested_ && hello_echoed_) {
                device_session::ServerControl control;
                const auto parsed = device_session::ParseServerControl(root, control);
                if (parsed == device_session::ParseResult::Valid) {
                    controls_.Push(std::move(control));
                    xEventGroupSetBits(event_group_handle_, WEBSOCKET_PROTOCOL_CONTROL_EVENT);
                    Application::GetInstance().NotifyProtocolPending();
                } else if (parsed == device_session::ParseResult::Unrelated) {
                    const std::string_view kind(type->valuestring);
                    const bool voice = kind == "tts" || kind == "stt" || kind == "llm";
                    if ((!voice || voice_allowed_) && on_incoming_json_) {
                        on_incoming_json_(root);
                    }
                }
            } else if (on_incoming_json_) {
                on_incoming_json_(root);
            }
        } else {
            ESP_LOGE(TAG, "Missing message type, data: %s", std::string(data, len).c_str());
        }
        cJSON_Delete(root);
    }
    last_incoming_time_ = std::chrono::steady_clock::now();
}

// Match the server's bounded optional capability list. Do not advertise
// invalid asset names or guess support from the board type.
static void AddExpressionCapabilities(cJSON* root, Display* display) {
    if (display == nullptr) {
        return;
    }
    auto names = display->GetSupportedEmotions();
    auto list = cJSON_CreateArray();
    if (list == nullptr) {
        return;
    }
    for (const auto& name : names) {
        if (name.empty() || name.size() > 64 || cJSON_GetArraySize(list) >= 32) {
            continue;
        }
        bool valid = true;
        for (size_t i = 0; i < name.size(); ++i) {
            const char ch = name[i];
            if (!((ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') ||
                  (i > 0 && (ch == '_' || ch == '-')))) {
                valid = false;
                break;
            }
        }
        if (!valid) {
            continue;
        }
        bool duplicate = false;
        const cJSON* item = nullptr;
        cJSON_ArrayForEach(item, list) {
            if (name == item->valuestring) {
                duplicate = true;
                break;
            }
        }
        if (!duplicate) {
            auto value = cJSON_CreateString(name.c_str());
            if (value != nullptr && !cJSON_AddItemToArray(list, value)) {
                cJSON_Delete(value);
            }
        }
    }
    if (cJSON_GetArraySize(list) == 0 || !cJSON_AddItemToObject(root, "expressions", list)) {
        cJSON_Delete(list);
    }
}

std::string WebsocketProtocol::GetHelloMessage() {
    // keys: message type, version, audio_params (format, sample_rate, channels)
    cJSON* root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "type", "hello");
    cJSON_AddNumberToObject(root, "version", version_);
    AddClientCapabilities(root);
    if (hello_requested_) {
        auto features = cJSON_GetObjectItemCaseSensitive(root, "features");
        if (cJSON_IsObject(features)) {
            cJSON_AddBoolToObject(features, device_session::kHelloFeature, true);
#if CONFIG_PERSONAOS_VISION_JPEG
            if (vision_.Available()) {
                cJSON_AddBoolToObject(features, vision::kFeature, true);
            }
#endif
        }
    }
    AddExpressionCapabilities(root, Board::GetInstance().GetDisplay());
    cJSON_AddStringToObject(root, "transport", "websocket");
    cJSON* audio_params = cJSON_CreateObject();
    cJSON_AddStringToObject(audio_params, "format", "opus");
    cJSON_AddNumberToObject(audio_params, "sample_rate", 16000);
    cJSON_AddNumberToObject(audio_params, "channels", 1);
    cJSON_AddNumberToObject(audio_params, "frame_duration", OPUS_FRAME_DURATION_MS);
    cJSON_AddItemToObject(root, "audio_params", audio_params);
    auto json_str = cJSON_PrintUnformatted(root);
    std::string message(json_str);
    cJSON_free(json_str);
    cJSON_Delete(root);
    return message;
}

void WebsocketProtocol::ParseServerHello(const cJSON* root) {
    if (hello_seen_) {
        return;  // An established session cannot be replaced by another hello.
    }
    auto transport = cJSON_GetObjectItem(root, "transport");
    if (!cJSON_IsString(transport)) {
        ESP_LOGE(TAG, "Missing or non-string transport in server hello");
        return;
    }
    if (strcmp(transport->valuestring, "websocket") != 0) {
        ESP_LOGE(TAG, "Unsupported transport: %s", transport->valuestring);
        return;
    }

    auto session_id = cJSON_GetObjectItem(root, "session_id");
    if (cJSON_IsString(session_id)) {
        session_id_ = session_id->valuestring;
        ESP_LOGI(TAG, "Session ID: %s", session_id_.c_str());
    }

    auto audio_params = cJSON_GetObjectItem(root, "audio_params");
    if (cJSON_IsObject(audio_params)) {
        auto sample_rate = cJSON_GetObjectItem(audio_params, "sample_rate");
        if (cJSON_IsNumber(sample_rate)) {
            server_sample_rate_ = sample_rate->valueint;
        }
        auto frame_duration = cJSON_GetObjectItem(audio_params, "frame_duration");
        if (cJSON_IsNumber(frame_duration)) {
            server_frame_duration_ = frame_duration->valueint;
        }
    }

    auto features = cJSON_GetObjectItemCaseSensitive(root, "features");
    hello_echoed_ = hello_requested_ && cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(features,
        device_session::kHelloFeature));
#if CONFIG_PERSONAOS_VISION_JPEG
    if (hello_echoed_ && cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(features, vision::kFeature))) {
        vision_.Bind(session_id_);
    }
#endif
    hello_seen_ = true;
    xEventGroupSetBits(event_group_handle_, WEBSOCKET_PROTOCOL_SERVER_HELLO_EVENT);
    Application::GetInstance().NotifyProtocolPending();
}
