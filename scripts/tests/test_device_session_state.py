"""Compile and run the actual transport-independent Device Session state."""
import pathlib
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]


class DeviceSessionStateTests(unittest.TestCase):
    def test_state_and_fences(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("Device Session tests require a host C++ compiler")
        source = r'''
#include "device_session_state.h"
#include <cassert>
using namespace device_session;
using namespace std::chrono_literals;

int main() {
    static_assert(sizeof(kOtaHintKey) - 1 <= 15);
    assert(IsNvsKey(kOtaHintKey));
    assert(!IsNvsKey(kHelloFeature));
    assert(!IsNvsKey(nullptr) && !IsNvsKey(""));
    State s;
    State::Time now{};
    auto old = s.BeginConnection();
    assert(s.AcceptHello(old, true, false, "", now));
    assert(s.phase() == Phase::Legacy && !s.IsV2());
    auto g = s.BeginConnection();
    assert(!s.AcceptHello(old, true, true, "s1", now));
    assert(!s.AcceptHello(g, true, true, "bad/id", now));
    assert(s.AcceptHello(g, true, true, "s1", now));
    assert(!s.CanSendVoice() && !s.BeginEnd(now));
    assert(s.BeginConversation(now));
    auto r1 = s.request();
    assert(!s.BeginConversation(now) && !s.CanSendVoice());
    assert(!s.AcceptStarted(old, "s1", r1, "c1", now));
    assert(!s.AcceptStarted(g, "other", r1, "c1", now));
    assert(!s.AcceptStarted(g, "s1", "wrong", "c1", now));
    assert(s.ControlExpired(now + 3s));
    assert(!s.AcceptStarted(g, "s1", r1, "c1", now + 3s));
    assert(s.AcceptStarted(g, "s1", r1, "c1", now));
    assert(s.CanSendVoice());
    assert(!s.AcceptEndRequested(g, "s1", "old-c", now));
    assert(s.AcceptEndRequested(g, "s1", "c1", now));
    auto r2 = s.request();
    assert(r1 != r2 && !s.CanSendVoice() && !s.BeginConversation(now));
    assert(!s.AcceptEnded(g, "s1", r2, "old-c", now));
    assert(!s.AcceptEnded(g, "s1", r2, "c1", now + 3s));
    assert(s.AcceptEnded(g, "s1", r2, "c1", now));
    assert(s.phase() == Phase::Idle && s.conversation().empty());
    assert(s.BeginConversation(now));
    assert(s.AcceptStarted(g, "s1", s.request(), "c2", now));
    assert(!s.AcceptEndRequested(g, "s1", "c1", now));
    assert(!s.AcceptEnded(g, "s1", r2, "c1", now));
    assert(s.CanSendVoice());
    assert(s.NextHeartbeat(now + 29s) == 0);
    assert(s.NextHeartbeat(now + 30s) == 1);
    assert(s.NextHeartbeat(now + 30s) == 0);
    assert(!s.AcceptHeartbeat(g, "s1", 2, now + 31s));
    assert(s.AcceptHeartbeat(g, "s1", 1, now + 31s));
    assert(!s.AcceptHeartbeat(g, "s1", 1, now + 59s));
    assert(s.NextHeartbeat(now + 60s) == 2);
    assert(!s.HeartbeatExpired(now + 120s));
    assert(s.HeartbeatExpired(now + 121s));
    assert(!s.AcceptHeartbeat(g, "s1", 2, now + 121s));
    assert(s.NextHeartbeat(now + 121s) == 0);
    s.Reset();
    assert(!s.IsV2() && !s.CanSendVoice() && s.session().empty());
    assert(!s.AcceptStarted(g, "s1", r1, "c1", now));
    g = s.BeginConnection();
    assert(s.AcceptHello(g, true, true, "s2", now));
    for (unsigned i = 0; i < kMaxRequests / 2; ++i) {
        assert(s.BeginConversation(now));
        assert(s.AcceptStarted(g, "s2", s.request(), "c", now));
        assert(s.BeginEnd(now));
        assert(s.AcceptEnded(g, "s2", s.request(), "c", now));
    }
    assert(!s.BeginConversation(now));
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "session-state"
            subprocess.run(compiler + ["-std=c++17", "-Wall", "-Wextra", "-Werror",
                "-I" + str(ROOT / "main/protocols"), "-x", "c++", "-", "-o", str(binary)],
                input=source, text=True, check=True)
            subprocess.run([str(binary)], check=True)
