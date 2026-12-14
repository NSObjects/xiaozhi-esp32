#include "vision_service.h"
#include <esp_crt_bundle.h>
#include <esp_heap_caps.h>
#include <esp_http_client.h>
#include <esp_log.h>
#include <esp_timer.h>
#include <lvgl.h>
#include "application.h"
#include "board.h"
#include "camera.h"
#include "display.h"
#include "system_info.h"

namespace vision {
namespace {
constexpr char kTag[] = "Vision";

bool Badge(lv_obj_t*& label, bool visible) {
    if (visible == (label != nullptr))
        return true;
    auto* display = Board::GetInstance().GetDisplay();
    if (!display)
        return false;
    DisplayLockGuard lock(display, 100);
    if (!lock)
        return false;
    if (visible) {
        label = lv_label_create(lv_layer_top());
        if (!label)
            return false;
        lv_label_set_text(label, "CAM");
        lv_obj_set_style_bg_color(label, lv_palette_main(LV_PALETTE_RED), 0);
        lv_obj_set_style_bg_opa(label, LV_OPA_COVER, 0);
        lv_obj_set_style_text_color(label, lv_color_white(), 0);
        lv_obj_align(label, LV_ALIGN_TOP_LEFT, 2, 2);
    } else {
        lv_obj_delete(label);
        label = nullptr;
    }
    return true;
}

struct Request {
    std::string url, token, session;
    uint64_t revision, sequence;
};

class Uploader {
public:
    ~Uploader() { Close(); }
    void Close() {
        if (client_) {
            esp_http_client_cleanup(client_);
            client_ = nullptr;
        }
    }

    template <class Live>
    int Send(const Request& req, const OwnedJpeg& frame, Live live) {
        if (!live())
            return -1;
        if (!client_) {
            esp_http_client_config_t options{};
            options.url = req.url.c_str();
            options.method = HTTP_METHOD_POST;
            options.timeout_ms = 2000;
            options.disable_auto_redirect = true;
            options.crt_bundle_attach = esp_crt_bundle_attach;
            client_ = esp_http_client_init(&options);
            if (!client_)
                return -1;
        }
        auto header = [this](const char* key, const std::string& value) {
            return esp_http_client_set_header(client_, key, value.c_str()) == ESP_OK;
        };
        // Positive write_len emits Content-Length. Never follow a Location or
        // replay an old payload on a broken keep-alive connection.
        if (!header("Content-Type", "image/jpeg") ||
            !header("Device-Id", SystemInfo::GetMacAddress()) ||
            !header("Client-Id", Board::GetInstance().GetUuid()) ||
            !header("Authorization", req.token) || !header("X-Device-Session-Id", req.session) ||
            !header("X-Vision-Revision", std::to_string(req.revision)) ||
            !header("X-Frame-Sequence", std::to_string(req.sequence)) || !live() ||
            esp_http_client_open(client_, frame.size) != ESP_OK ||
            !WriteAll(
                frame.data.get(), frame.size,
                [this](const char* data, size_t n) {
                    return esp_http_client_write(client_, data, n);
                },
                live) ||
            esp_http_client_fetch_headers(client_) < 0 || !live()) {
            return -1;
        }
        return esp_http_client_get_status_code(client_);
    }

private:
    esp_http_client_handle_t client_ = nullptr;
};
}  // namespace

VisionService::~VisionService() {
    Disconnect();
    if (worker_) {
        {
            std::lock_guard lock(mutex_);
            exit_ = true;
            xTaskNotifyGive(worker_);
        }
        xSemaphoreTake(done_, portMAX_DELAY);
    }
    if (done_)
        vSemaphoreDelete(done_);
}

void VisionService::Prepare(const std::string& socket, const std::string& token) {
    Disconnect();
    auto url = UploadURL(socket);
    auto* camera = Board::GetInstance().GetCamera();
    if (url.empty() || !camera || !camera->SupportsJpeg() || token.size() <= 7 ||
        token.compare(0, 7, "Bearer ") || token.find_first_of("\r\n \t", 7) != std::string::npos)
        return;
    std::lock_guard lock(mutex_);
    if (!done_)
        done_ = xSemaphoreCreateBinary();
    if (!done_)
        return;
    if (!worker_ && xTaskCreate(
                        [](void* ctx) {
                            auto* service = static_cast<VisionService*>(ctx);
                            service->Run();
                            xSemaphoreGive(service->done_);
                            vTaskDelete(nullptr);
                        },
                        "vision", 12288, this, 1, &worker_) != pdPASS) {
        worker_ = nullptr;
        return;
    }
    url_ = std::move(url);
    token_ = token;
}

bool VisionService::Available() {
    std::lock_guard lock(mutex_);
    return !url_.empty();
}

void VisionService::Bind(const std::string& session) {
    std::lock_guard lock(mutex_);
    if (!url_.empty() && device_session::ValidID(session))
        session_ = session;
}

void VisionService::Configure(const cJSON* root) {
    std::lock_guard lock(mutex_);
    Config config;
    auto ticket = state_.Ticket();
    if (!ParseConfig(root, session_, url_, config) || !state_.Apply(config))
        return;
    if (ticket != state_.Ticket())
        xTaskNotifyGive(worker_);
    Application::GetInstance().NotifyProtocolPending();
}

void VisionService::Disconnect() {
    std::lock_guard lock(mutex_);
    state_.Reset();
    session_.clear();
    url_.clear();
    token_.clear();
    if (worker_)
        xTaskNotifyGive(worker_);
}

std::string VisionService::TakeAck() {
    std::lock_guard lock(mutex_);
    return state_.TakeAck(session_);
}

void VisionService::Run() {
    Uploader uploader;
    lv_obj_t* badge = nullptr;
    TickType_t wait = portMAX_DELAY;
    uint64_t previous = 0;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, wait);
        wait = portMAX_DELAY;
        std::unique_lock lock(mutex_);
        auto ticket = state_.Ticket();
        if (!state_.Active(ticket)) {
            bool quit = exit_;
            lock.unlock();
            uploader.Close();
            Board::GetInstance().SetVisionActive(false);
            if (!Badge(badge, false))
                wait = pdMS_TO_TICKS(100);
            if (quit)
                return;
            continue;
        }
        Request request{url_, token_, session_, state_.Revision(), state_.NextFrame(ticket)};
        lock.unlock();
        if (ticket != previous)
            uploader.Close();
        previous = ticket;
        auto start = esp_timer_get_time();
        auto live = [&] {
            std::lock_guard guard(mutex_);
            return state_.Active(ticket) && esp_timer_get_time() - start < 5000000;
        };
        int code = 0;
        size_t bytes = 0;
        int64_t capture_ms = 0, http_ms = 0;
        Board::GetInstance().SetVisionActive(true);
        if (request.sequence && Badge(badge, true)) {
            lock.lock();
            bool started = state_.Started(ticket);
            lock.unlock();
            if (!started)
                continue;
            Application::GetInstance().NotifyProtocolPending();
            const auto capture_start = esp_timer_get_time();
            auto frame = Board::GetInstance().GetCamera()->CaptureJpeg();
            const auto captured = esp_timer_get_time();
            capture_ms = (captured - capture_start) / 1000;
            bytes = frame.size;
            if (frame.data) {
                code = uploader.Send(request, frame, live);
                http_ms = (esp_timer_get_time() - captured) / 1000;
            }
        }
        auto elapsed = (esp_timer_get_time() - start) / 1000;
        lock.lock();
        auto delay = state_.Complete(ticket, code);
        lock.unlock();
        if (code != 204 || !delay)
            uploader.Close();
        if (!delay) {
            Board::GetInstance().SetVisionActive(false);
            if (!Badge(badge, false))
                wait = pdMS_TO_TICKS(100);
            Application::GetInstance().NotifyProtocolPending();
        } else {
            // Target start-to-start cadence. Drop missed slots, never catch up.
            wait = std::max<TickType_t>(1, pdMS_TO_TICKS(NextWaitMs(code, delay, elapsed)));
        }
        ESP_LOGI(kTag,
                 "seq=%llu status=%d bytes=%u ms=%lld capture_ms=%lld http_ms=%lld heap=%u "
                 "psram=%u stack=%u",
                 (unsigned long long)request.sequence, code, unsigned(bytes), (long long)elapsed,
                 (long long)capture_ms, (long long)http_ms,
                 unsigned(heap_caps_get_free_size(MALLOC_CAP_INTERNAL)),
                 unsigned(heap_caps_get_free_size(MALLOC_CAP_SPIRAM)),
                 unsigned(uxTaskGetStackHighWaterMark(nullptr)));
    }
}
}  // namespace vision
