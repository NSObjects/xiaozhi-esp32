#pragma once

#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <freertos/task.h>
#include <mutex>
#include "vision_state.h"

namespace vision {
// Owned by WebsocketProtocol. Socket callbacks only replace desired state.
// One low-priority worker exclusively owns the HTTP client, JPEG and badge.
class VisionService {
public:
    ~VisionService();
    void Prepare(const std::string& socket, const std::string& token);
    bool Available();
    void Bind(const std::string& session);
    void Configure(const cJSON* root);
    void Disconnect();
    std::string TakeAck();

private:
    std::mutex mutex_;
    State state_;
    std::string url_, token_, session_;
    TaskHandle_t worker_ = nullptr;
    SemaphoreHandle_t done_ = nullptr;
    bool exit_ = false;
    void Run();
};
}  // namespace vision
