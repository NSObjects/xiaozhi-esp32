"""Compile real application voice callback and uplink reset methods with host stubs."""
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest

from test_startup_wake_word_hint import definition

ROOT = pathlib.Path(__file__).resolve().parents[2]


class DeviceSessionApplicationTests(unittest.TestCase):
    def test_queued_voice_and_uplink_generation(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("application session tests require a host C++ compiler")
        application = (ROOT / "main/application.cc").read_text()
        audio = (ROOT / "main/audio/audio_service.cc").read_text()
        source = r'''
#include <atomic>
#include <cassert>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <mutex>
#include <utility>

struct Application {
    std::atomic<bool> session_voice_{false};
    std::atomic<uint32_t> voice_generation_{0};
    std::deque<std::function<void()>> tasks;
    void Schedule(std::function<void()>&& callback) { tasks.push_back(std::move(callback)); }
    void ScheduleVoice(std::function<void()>&& callback);
    void Flush() {
        while (!tasks.empty()) {
            auto fn = std::move(tasks.front());
            tasks.pop_front();
            fn();
        }
    }
};

struct AudioService {
    std::mutex audio_queue_mutex_;
    std::condition_variable audio_queue_cv_;
    uint32_t uplink_generation_ = 0;
    bool uplink_enabled_ = true;
    bool encode_in_flight_ = false;
    std::deque<int> audio_encode_queue_, audio_send_queue_, timestamp_queue_;
    void ResetVoiceUplink(bool enabled);
    bool WaitForVoiceEncoding(std::chrono::milliseconds timeout);
};
''' + definition(application, "void Application::ScheduleVoice(") + "\n" + definition(
            audio, "void AudioService::ResetVoiceUplink(") + "\n" + definition(
            audio, "bool AudioService::WaitForVoiceEncoding(") + r'''
int main() {
    Application app;
    int calls = 0;
    app.ScheduleVoice([&] { ++calls; });
    app.Flush();
    assert(calls == 1);
    app.session_voice_ = true;
    ++app.voice_generation_;
    app.ScheduleVoice([&] { ++calls; });
    app.session_voice_ = false;
    ++app.voice_generation_;
    app.session_voice_ = true;
    ++app.voice_generation_;
    app.ScheduleVoice([&] { calls += 10; });
    app.Flush();
    assert(calls == 11);
    app.ScheduleVoice([&] { ++calls; });
    app.session_voice_ = false;
    app.Flush();
    assert(calls == 11);

    AudioService audio;
    audio.audio_encode_queue_.push_back(1);
    audio.audio_send_queue_.push_back(2);
    audio.timestamp_queue_.push_back(3);
    auto old = audio.uplink_generation_;
    audio.ResetVoiceUplink(false);
    assert(!audio.uplink_enabled_ && audio.uplink_generation_ != old);
    assert(audio.audio_encode_queue_.empty() && audio.audio_send_queue_.empty() &&
        audio.timestamp_queue_.empty());
    auto stopped = audio.uplink_generation_;
    audio.ResetVoiceUplink(true);
    assert(audio.uplink_enabled_ && audio.uplink_generation_ != stopped);
    assert(audio.WaitForVoiceEncoding(std::chrono::milliseconds(0)));
    audio.encode_in_flight_ = true;
    assert(!audio.WaitForVoiceEncoding(std::chrono::milliseconds(0)));
    audio.encode_in_flight_ = false;
    audio.audio_encode_queue_.push_back(4);
    assert(!audio.WaitForVoiceEncoding(std::chrono::milliseconds(0)));
    audio.ResetVoiceUplink(false);
    assert(audio.WaitForVoiceEncoding(std::chrono::milliseconds(0)));
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "application-session"
            subprocess.run(compiler + ["-std=c++17", "-pthread", "-Wall", "-Wextra", "-Werror",
                "-x", "c++", "-", "-o", str(binary)], input=source, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)

    def test_real_producer_output_fences(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("producer tests require a host C++ compiler")
        afe = (ROOT / "main/audio/engines/afe_audio_engine.cc").read_text()
        lite = (ROOT / "main/audio/engines/lite_audio_engine.cc").read_text()
        source = r'''
#include <atomic>
#include <cassert>
#include <cstdint>
#include <functional>
#include <mutex>
#include <vector>
#include <utility>
using EventBits_t = unsigned;
struct Codec { unsigned input_channels() { return 1; } };
constexpr bool kUseAfeForVoiceProcessing = true;
constexpr int VAD_SPEECH = 1, VAD_SILENCE = 0;
struct afe_fetch_result_t {
    int vad_state;
    int data_size;
    int16_t* data;
};
void xEventGroupSetBits(unsigned* bits, unsigned mask) { *bits |= mask; }
void xEventGroupClearBits(unsigned* bits, unsigned mask) { *bits &= ~mask; }
struct AfeAudioEngine {
    unsigned bits = 0;
    unsigned* event_group_ = &bits;
    static constexpr unsigned kVoiceProcessingEnabled = 1;
    Codec codec;
    Codec* codec_ = &codec;
    int frame_samples_ = 4;
    void* afe_data_ = this;
    std::mutex voice_output_mutex_;
    uint32_t voice_generation_ = 0;
    std::atomic<uint32_t> control_generation_{0};
    std::atomic<bool> reset_pending_{false}, output_reset_pending_{false};
    bool is_speaking_ = false;
    std::vector<int16_t> output_buffer_;
    std::function<void(std::vector<int16_t>&&)> output_callback_;
    std::function<void(bool)> vad_state_change_callback_;
    bool IsVoiceProcessingEnabled() const { return bits & kVoiceProcessingEnabled; }
    // Model a wake detector keeping the AFE active throughout a voice cycle.
    void UpdateActiveState() {}
    void EnableVoiceProcessing(bool enable);
    void HandleVoiceResult(const afe_fetch_result_t* result, uint32_t generation);
    void OutputRawAudio(const std::vector<int16_t>& data, uint32_t generation);
};
struct LiteAudioEngine {
    Codec codec;
    Codec* codec_ = &codec;
    int frame_samples_ = 4;
    std::mutex output_mutex_;
    std::atomic<uint32_t> voice_generation_{0};
    std::atomic<bool> voice_processing_enabled_{false};
    std::vector<int16_t> output_buffer_;
    std::function<void(std::vector<int16_t>&&)> output_callback_;
    void EnableVoiceProcessing(bool enable);
    void OutputRawAudio(const std::vector<int16_t>& data, uint32_t generation);
};
'''
        for signature in ("void AfeAudioEngine::EnableVoiceProcessing(",
                          "void AfeAudioEngine::HandleVoiceResult(",
                          "void AfeAudioEngine::OutputRawAudio("):
            source += definition(afe, signature) + "\n"
        for signature in ("void LiteAudioEngine::EnableVoiceProcessing(",
                          "void LiteAudioEngine::OutputRawAudio("):
            source += definition(lite, signature) + "\n"
        source += r'''
int main() {
    AfeAudioEngine afe;
    std::vector<std::vector<int16_t>> frames;
    afe.output_callback_ = [&](auto&& pcm) { frames.push_back(std::move(pcm)); };
    afe.EnableVoiceProcessing(true);
    auto old = afe.voice_generation_;
    auto previous_fetch = afe.control_generation_.load();
    afe.reset_pending_ = false;
    int16_t old_pcm[] = {1, 1};
    afe_fetch_result_t old_result{VAD_SPEECH, sizeof(old_pcm), old_pcm};
    afe.HandleVoiceResult(&old_result, old);
    assert(frames.empty() && afe.output_buffer_.size() == 2);
    afe.EnableVoiceProcessing(false);
    assert(afe.reset_pending_ && afe.control_generation_ != previous_fetch);
    afe.EnableVoiceProcessing(true);
    auto fresh = afe.voice_generation_;
    assert(fresh != old && afe.output_buffer_.empty());
    afe.HandleVoiceResult(&old_result, old);
    afe.OutputRawAudio({1, 1, 1, 1}, old);
    assert(frames.empty() && afe.output_buffer_.empty());
    int16_t new_pcm[] = {2, 2, 2, 2};
    afe_fetch_result_t new_result{VAD_SPEECH, sizeof(new_pcm), new_pcm};
    afe.HandleVoiceResult(&new_result, fresh);
    assert(frames.size() == 1 && frames.front() == std::vector<int16_t>(4, 2));
    afe.EnableVoiceProcessing(false);
    afe.HandleVoiceResult(&new_result, fresh);
    assert(frames.size() == 1);

    LiteAudioEngine lite;
    frames.clear();
    lite.output_callback_ = [&](auto&& pcm) { frames.push_back(std::move(pcm)); };
    lite.EnableVoiceProcessing(true);
    old = lite.voice_generation_;
    lite.OutputRawAudio({1, 1}, old);
    lite.EnableVoiceProcessing(false);
    lite.EnableVoiceProcessing(true);
    fresh = lite.voice_generation_;
    lite.OutputRawAudio({1, 1, 1, 1}, old);
    assert(frames.empty() && lite.output_buffer_.empty());
    lite.OutputRawAudio({2, 2, 2, 2}, fresh);
    assert(frames.size() == 1 && frames.front() == std::vector<int16_t>(4, 2));
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "producer-session"
            subprocess.run(compiler + ["-std=c++17", "-pthread", "-Wall", "-Wextra", "-Werror",
                "-x", "c++", "-", "-o", str(binary)], input=source, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)
