"""Compile the actual queue fence and application event guard."""
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest

from test_startup_wake_word_hint import definition

ROOT = pathlib.Path(__file__).resolve().parents[2]


class ConversationAudioFenceTests(unittest.TestCase):
    def test_audio_and_scheduled_voice_fences(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("conversation audio tests require a host C++ compiler")
        application = (ROOT / "main/application.cc").read_text()
        audio = (ROOT / "main/audio/audio_service.cc").read_text()
        driver = r'''
#include "conversation_audio_fence.h"
#include <atomic>
#include <cassert>
#include <functional>
#include <mutex>
#include <condition_variable>
#include <deque>
#include <utility>
struct AudioService {
    std::mutex audio_queue_mutex_;
    std::condition_variable audio_queue_cv_;
    ConversationAudioFence capture_fence_;
    std::deque<int> audio_send_queue_, audio_encode_queue_, timestamp_queue_;
    bool voice = true;
    int resets = 0;
    void EnableVoiceProcessing(bool enabled) {
        // The gate must be closed during producer shutdown.
        assert(!capture_fence_.enabled());
        voice = enabled;
    }
    void ResetDecoder() { ++resets; }
    void ResetConversationAudio(bool capture_enabled);
};
struct Application {
    std::atomic<uint32_t> voice_event_epoch_{0};
    std::deque<std::function<void()>> tasks;
    void Schedule(std::function<void()>&& callback) { tasks.push_back(std::move(callback)); }
    void ScheduleVoiceEvent(std::function<void()>&& callback);
    void Flush() {
        while (!tasks.empty()) {
            auto task = std::move(tasks.front());
            tasks.pop_front();
            task();
        }
    }
};
''' + definition(audio, "void AudioService::ResetConversationAudio(") + "\n" + definition(
            application, "void Application::ScheduleVoiceEvent(") + r'''
int main() {
    AudioService audio;
    auto old = audio.capture_fence_.generation();
    audio.audio_send_queue_.push_back(1);
    audio.audio_encode_queue_.push_back(2);
    audio.timestamp_queue_.push_back(3);
    audio.ResetConversationAudio(false);
    assert(!audio.capture_fence_.enabled() && !audio.capture_fence_.Accept(old));
    assert(audio.audio_send_queue_.empty() && audio.audio_encode_queue_.empty());
    assert(audio.timestamp_queue_.empty() && !audio.voice && audio.resets == 1);
    audio.ResetConversationAudio(true);
    assert(audio.capture_fence_.enabled() && !audio.capture_fence_.Accept(old));
    auto fresh = audio.capture_fence_.generation();
    assert(audio.capture_fence_.Accept(fresh));
    audio.ResetConversationAudio(false);
    assert(!audio.capture_fence_.Accept(fresh));
    Application app;
    int callbacks = 0;
    app.ScheduleVoiceEvent([&] { callbacks += 100; });
    ++app.voice_event_epoch_;
    app.ScheduleVoiceEvent([&] { ++callbacks; });
    app.Flush();
    assert(callbacks == 1);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "conversation-audio"
            subprocess.run(compiler + ["-std=c++17", "-pthread", "-Wall", "-Wextra", "-Werror",
                "-I" + str(ROOT / "main/audio"), "-x", "c++", "-", "-o", str(binary)],
                input=driver, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)
