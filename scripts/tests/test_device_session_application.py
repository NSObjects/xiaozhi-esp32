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
