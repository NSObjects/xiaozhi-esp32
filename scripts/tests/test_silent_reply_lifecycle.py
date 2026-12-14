"""Exercise firmware completion of a recognized auto turn without TTS start."""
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
    def test_terminal_stop_rearms_only_recognized_auto_turn(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or shutil.which(compiler[0]) is None:
            self.skipTest("requires a host C++ compiler")
        application = (ROOT / "main/application.cc").read_text()
        driver = r'''
#include <cassert>
#include <chrono>
enum DeviceState { kDeviceStateIdle, kDeviceStateListening, kDeviceStateSpeaking };
enum ListeningMode { kListeningModeAutoStop, kListeningModeManualStop, kListeningModeRealtime };
struct Protocol {
    bool opened = true;
    bool IsAudioChannelOpened() { return opened; }
};
struct AudioService {
    bool idle = true;
    bool IsPlaybackIdle() { return idle; }
};
struct Application {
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
    void SetDeviceState(DeviceState next) { state = next; }
    void StartListeningAudio() { ++starts; }
    void LogPlaybackDiagnostics(const char*) { ++diagnostics; }
    void HandleTtsStop();
};
''' + definition(application, "void Application::HandleTtsStop()") + r'''
int main() {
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
