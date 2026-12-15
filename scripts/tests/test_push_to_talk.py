"""Exercise the application button path across the delayed channel handshake."""
import os
import pathlib
import shlex
import subprocess
import tempfile
import unittest

from test_startup_wake_word_hint import definition

ROOT = pathlib.Path(__file__).resolve().parents[2]


class PushToTalkTests(unittest.TestCase):
    def test_release_fences_queued_press_and_capture(self):
        application = (ROOT / 'main/application.cc').read_text()
        source = r'''
#include <atomic>
#include <cassert>
#include <cstdint>
#include <deque>
#include <functional>
#include <optional>
#include <utility>
#define ESP_LOGI(...)
enum DeviceState { kDeviceStateIdle, kDeviceStateConnecting, kDeviceStateListening,
                   kDeviceStateSpeaking, kDeviceStateWifiConfiguring };
enum ListeningMode { kListeningModeAutoStop, kListeningModeManualStop };
enum class PowerSaveLevel { PERFORMANCE };
struct Board {
    static Board& GetInstance() { static Board board; return board; }
    void SetPowerSaveLevel(PowerSaveLevel) {}
};
namespace Lang::Sounds { constexpr int OGG_POPUP = 1; }
struct Protocol {
    bool opened = false, success = true;
    int opens = 0, closes = 0, starts = 0;
    std::function<void()> during_open;
    bool IsAudioChannelOpened() { return opened; }
    bool OpenAudioChannel() {
        ++opens;
        if (during_open) during_open();
        opened = success;
        return opened;
    }
    void CloseAudioChannel() { ++closes; opened = false; }
    void SendStartListening(ListeningMode mode) {
        assert(mode == kListeningModeManualStop);
        ++starts;
    }
};
struct Audio {
    int enables = 0;
    void ResetVoiceUplink(bool) {}
    void EnableVoiceProcessing(bool on) { if (on) ++enables; }
    void PlaySound(int) {}
};
struct Application {
    Protocol transport;
    Protocol* protocol_ = &transport;
    bool protocol_ready_ = true, session_voice_ = true, manual_reply_pending_ = false;
    bool manual_end_after_drain_ = false, auto_reply_pending_ = false;
    bool play_popup_on_listening_ = false;
    Audio audio_service_;
    DeviceState state = kDeviceStateIdle;
    ListeningMode listening_mode_ = kListeningModeAutoStop;
    std::atomic<uint32_t> push_to_talk_epoch_{0};
    std::optional<uint32_t> push_to_talk_turn_;
    int stops = 0;
    std::deque<std::function<void()>> tasks;
    void Schedule(std::function<void()> cb) { tasks.push_back(std::move(cb)); }
    void Flush() {
        auto batch = std::exchange(tasks, {});
        for (auto& task : batch) task();
    }
    DeviceState GetDeviceState() { return state; }
    bool SetDeviceState(DeviceState next) { state = next; return true; }
    void HandleStopListeningEvent() { ++stops; }
    void ConfigureWakeWordForListening() {}
    void SetPushToTalk(bool);
    void ContinueOpenAudioChannel(ListeningMode);
    void SetListeningMode(ListeningMode);
    void StartListeningAudio();
};
'''
        for name in ('SetPushToTalk', 'ContinueOpenAudioChannel', 'SetListeningMode',
                     'StartListeningAudio'):
            source += definition(application, 'void Application::' + name + '(') + '\n'
        source += r'''
int main() {
    Application app;
    auto& wire = app.transport;
    app.SetPushToTalk(true);
    app.SetPushToTalk(false);
    app.Flush();
    assert(wire.opens == 0 && app.stops == 0);
    for (auto state : {kDeviceStateWifiConfiguring, kDeviceStateSpeaking, kDeviceStateListening}) {
        app.state = state;
        app.SetPushToTalk(true);
        app.SetPushToTalk(false);
        app.Flush();
        assert(app.state == state && app.stops == 0 && wire.opens == 0);
    }
    app.state = kDeviceStateIdle;
    app.SetPushToTalk(true);
    app.SetListeningMode(kListeningModeAutoStop);
    app.Flush();
    app.SetPushToTalk(false);
    app.Flush();
    assert(app.stops == 0 && wire.opens == 0);
    app.state = kDeviceStateIdle;
    wire.during_open = [&] { app.SetPushToTalk(false); };
    app.SetPushToTalk(true);
    app.Flush();
    app.StartListeningAudio();
    app.Flush();
    assert(wire.opens == 1 && wire.closes == 1 && app.state == kDeviceStateIdle);
    assert(app.audio_service_.enables == 0 && wire.starts == 0 && app.stops == 0);
    wire.during_open = {};
    wire.success = false;
    app.SetPushToTalk(true);
    app.Flush();
    app.SetPushToTalk(false);
    app.Flush();
    assert(app.state == kDeviceStateIdle && app.stops == 0);
    wire.success = true;
    app.SetPushToTalk(true);
    app.Flush();
    app.StartListeningAudio();
    app.SetPushToTalk(false);
    app.SetPushToTalk(false);
    app.Flush();
    assert(app.audio_service_.enables == 1 && wire.starts == 1 && app.stops == 1);
    app.state = kDeviceStateIdle;
    app.SetPushToTalk(true);
    app.Flush();
    app.SetListeningMode(kListeningModeAutoStop);
    app.SetPushToTalk(false);
    app.Flush();
    assert(app.stops == 1 && app.listening_mode_ == kListeningModeAutoStop);
}
'''
        compiler = shlex.split(os.environ.get('CXX', 'c++'))
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / 'push-to-talk'
            subprocess.run(compiler + ['-std=c++17', '-Wall', '-Wextra', '-Werror', '-x',
                                       'c++', '-', '-o', str(binary)],
                           input=source, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)
