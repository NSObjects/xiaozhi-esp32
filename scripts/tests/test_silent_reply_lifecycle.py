"""Exercise automatic capture recovery and manual expression lifetime on terminal stop."""
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_startup_wake_word_hint import definition

ROOT = Path(__file__).resolve().parents[2]


class SilentReplyLifecycleTest(unittest.TestCase):
    def test_terminal_stop_and_silent_expression_lifetime(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or shutil.which(compiler[0]) is None:
            self.skipTest("requires a host C++ compiler")
        application = (ROOT / "main/application.cc").read_text()
        header = (ROOT / "main/application.h").read_text()
        emotion = definition(header, "enum class ManualEmotion")
        render = definition(application, "[this, display, emotion_str =")
        state = definition(application, "void Application::HandleStateChangedEvent()")
        tts = application[application.index('if (strcmp(state->valuestring, "start")'):]
        arm = definition(tts, "if (session_voice_)")
        start = definition(tts, "[this]()")
        receive = definition(application, "[this](std::unique_ptr<AudioStreamPacket> packet)")
        downlink = definition(application, "void Application::QueueDownlink(")
        downlink += definition(application, "void Application::FinishDownlinkStart(")
        speaking = state[state.index("case kDeviceStateSpeaking:"):state.index("case kDeviceStateNotifying:")]
        idle = next(line for line in state.splitlines() if "std::exchange(manual_emotion_" in line)
        idle += definition(state, "if (last_error_message_.empty())")
        driver = r'''
#include <atomic>
#include <cassert>
#include <memory>
#include <mutex>
#include <vector>
using AudioStreamPacket = int;
#include <chrono>
#include <string>
#include <utility>
namespace Lang::Strings { const char* STANDBY = "idle"; const char* SPEAKING = "speaking"; }
struct Display {
    std::string current = "neutral";
    int clears = 0;
    void SetStatus(const char*) {}
    void ClearChatMessages() { ++clears; }
    bool SetEmotion(const char* value) {
        if (std::string(value) == "missing") return false;
        current = value;
        return true;
    }
};
enum DeviceState { kDeviceStateIdle, kDeviceStateListening, kDeviceStateSpeaking };
enum ListeningMode { kListeningModeAutoStop, kListeningModeManualStop, kListeningModeRealtime };
struct Protocol {
    bool opened = true;
    bool IsAudioChannelOpened() { return opened; }
};
struct AudioService {
    std::vector<int> decoded;
    bool PushPacketToDecodeQueue(std::unique_ptr<AudioStreamPacket> packet) {
        decoded.push_back(*packet);
        return true;
    }
    int packets = 1;
    int resets = 0;
    void ResetDecoder() { packets = 0; ++resets; }
    void EnableVoiceProcessing(bool) {}
    void EnableWakeWordDetection(bool) {}
    bool IsAfeWakeWord() { return false; }
    bool idle = true;
    bool IsPlaybackIdle() { return idle; }
};
struct Application {
    ''' + emotion + r''';
    ManualEmotion manual_emotion_ = ManualEmotion::None;
    Display screen;
    std::string last_error_message_;
    void Render(const char* value) {
        struct { const char* valuestring; } input{value};
        auto emotion = &input;
        auto display = &screen;
        (''' + render + r''')();
    }
    void Idle() {
        auto display = &screen;
        ''' + idle + r'''
    }
    struct {
        bool allowed = true;
        bool CanTransitionTo(DeviceState) { return allowed; }
    } state_machine_;
    std::mutex downlink_mutex_;
    bool tts_start_pending_ = false;
    std::vector<std::unique_ptr<AudioStreamPacket>> early_downlink_;
    std::atomic<unsigned> downlink_state_dropped_{0}, downlink_received_{0}, downlink_queue_rejected_{0};
    void QueueDownlink(std::unique_ptr<AudioStreamPacket> packet);
    void FinishDownlinkStart(bool play);
    void Receive(int value) { (''' + receive + r''')(std::make_unique<int>(value)); }
    void Arm() { ''' + arm + r''' }
    bool aborted_ = false;
    void Start() { (''' + start + r''')(); }
    void UpdateSpeakingUI() {
        auto display = &screen;
        switch (state) {
            ''' + speaking + r'''
            default: break;
        }
    }
    DeviceState state = kDeviceStateListening;
    ListeningMode listening_mode_ = kListeningModeAutoStop;
    Protocol protocol;
    Protocol* protocol_ = &protocol;
    AudioService audio_service_;
    bool auto_reply_pending_ = true;
    bool pending_listening_start_ = false;
    bool session_voice_ = false;
    bool manual_reply_pending_ = false;
    bool manual_end_after_drain_ = false;
    std::chrono::steady_clock::time_point manual_reply_deadline_{};
    int finished = 0;
    void FinishManualConversation() { ++finished; manual_end_after_drain_ = false; }
    int starts = 0;
    int diagnostics = 0;
    DeviceState GetDeviceState() { return state; }
    void SetDeviceState(DeviceState next) {
        state = next;
        // Deliver a packet at the earliest possible moment after state publication.
        if (next == kDeviceStateSpeaking) ++audio_service_.packets;
    }
    void StartListeningAudio() { ++starts; }
    void LogPlaybackDiagnostics(const char*) { ++diagnostics; }
    void HandleTtsStop();
};
''' + downlink + definition(application, "void Application::HandleTtsStop()") + r'''
int main() {
    {
        Application app;
        app.session_voice_ = true;
        app.Receive(0);
        app.Arm();
        app.Receive(1);
        app.FinishDownlinkStart(false); // Conversation closed before the scheduled start.
        assert(app.downlink_state_dropped_ == 2 && app.audio_service_.decoded.empty());
        app.Arm();
        for (int i = 2; i <= 6; ++i) app.Receive(i);
        assert(app.downlink_queue_rejected_ == 1 && app.audio_service_.decoded.empty());
        app.Start();
        app.Receive(7);
        assert((app.audio_service_.decoded == std::vector<int>{2, 3, 4, 5, 7}));
    }
    for (auto mode : {kListeningModeAutoStop, kListeningModeManualStop, kListeningModeRealtime}) {
        Application app;
        app.listening_mode_ = mode;
        app.state_machine_.allowed = false;
        app.Start();
        assert(app.audio_service_.resets == 0 && app.state == kDeviceStateListening);
        app.state_machine_.allowed = true;
        app.Start();
        app.UpdateSpeakingUI();
        app.Start(); // A duplicate start must not flush an active stream.
        assert(app.state == kDeviceStateSpeaking);
        assert(app.audio_service_.resets == 1 && app.audio_service_.packets == 1);
    }
    for (auto scenario : {"silent", "interrupted", "spoken", "missing", "draining"}) {
        Application app;
        app.session_voice_ = true;
        app.listening_mode_ = kListeningModeManualStop;
        app.manual_reply_pending_ = true;
        const std::string name = scenario;
        app.Render(name == "missing" ? "missing" : "happy");
        if (name == "spoken") app.state = kDeviceStateSpeaking;
        if (name == "draining") app.audio_service_.idle = false;
        if (name != "interrupted") app.HandleTtsStop();
        if (name == "draining") {
            assert(app.manual_end_after_drain_ && app.finished == 0);
            app.FinishManualConversation();
        }
        app.Idle();
        assert(app.screen.clears == 1);
        const bool keep = name == "silent" || name == "draining";
        assert(app.screen.current == (keep ? "happy" : "neutral"));
        app.Idle();
        assert(app.screen.current == "neutral");
    }
    {
        Application app;
        app.HandleTtsStop();
        assert(app.starts == 1 && app.state == kDeviceStateListening);
        assert(!app.auto_reply_pending_ && !app.pending_listening_start_);
        app.HandleTtsStop();
        assert(app.starts == 1 && app.diagnostics == 2);
    }
    {
        Application app;
        app.audio_service_.idle = false;
        app.HandleTtsStop();
        assert(app.starts == 0 && app.pending_listening_start_);
        assert(!app.auto_reply_pending_);
    }
    {
        Application app;
        app.auto_reply_pending_ = false;
        app.HandleTtsStop();
        assert(app.starts == 0 && !app.pending_listening_start_);
    }
    {
        Application app;
        app.protocol.opened = false;
        app.HandleTtsStop();
        assert(app.starts == 0 && !app.auto_reply_pending_);
    }
    {
        Application app;
        app.protocol_ = nullptr;
        app.HandleTtsStop();
        assert(app.starts == 0);
    }
    {
        Application app;
        app.state = kDeviceStateIdle;
        app.HandleTtsStop();
        assert(app.starts == 0 && app.state == kDeviceStateIdle);
    }
    for (auto mode : {kListeningModeAutoStop, kListeningModeManualStop, kListeningModeRealtime}) {
        Application app;
        app.listening_mode_ = mode;
        app.state = kDeviceStateSpeaking;
        app.HandleTtsStop();
        assert(app.starts == 0 && !app.auto_reply_pending_);
        assert(app.state == (mode == kListeningModeManualStop ? kDeviceStateIdle : kDeviceStateListening));
    }
    {
        Application app;
        app.session_voice_ = true;
        app.listening_mode_ = kListeningModeManualStop;
        app.manual_reply_pending_ = true;
        app.HandleTtsStop();
        assert(app.finished == 1 && app.starts == 0);
    }
    {
        Application app;
        app.session_voice_ = true;
        app.listening_mode_ = kListeningModeManualStop;
        app.manual_reply_pending_ = true;
        app.audio_service_.idle = false;
        app.state = kDeviceStateSpeaking;
        app.HandleTtsStop();
        assert(!app.manual_reply_pending_ && app.manual_end_after_drain_ && app.finished == 0);
    }
    for (auto mode : {kListeningModeManualStop, kListeningModeRealtime}) {
        Application app;
        app.listening_mode_ = mode;
        app.HandleTtsStop();
        assert(app.starts == 0 && app.state == kDeviceStateListening);
    }
}
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "silent_reply.cc"
            binary = Path(directory) / "silent_reply"
            source.write_text("#include <initializer_list>\n" + driver)
            build = subprocess.run(compiler + ["-std=c++17", str(source), "-o", str(binary)],
                                   capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            run = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
