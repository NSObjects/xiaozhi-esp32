"""Exercise actual firmware control codec against PersonaOS wire messages."""
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]


class DeviceSessionWireTests(unittest.TestCase):
    def test_vision(self):
        self.compile_and_run(pathlib.Path(__file__).with_name("vision_test.cc").read_text())

    def compile_and_run(self, source):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("Device Session wire tests require a host compiler")
        flags = shlex.split(os.environ.get("MCP_CJSON_CFLAGS", "-I/usr/include/cjson"))
        libs = shlex.split(os.environ.get("MCP_CJSON_LIBS", "-lcjson"))
        probe = subprocess.run(compiler + ["-std=c++17", *flags, "-x", "c++", "-", *libs, "-o", os.devnull],
            input="#include <cJSON.h>\nint main(){cJSON_Delete(cJSON_CreateObject());}\n", text=True, capture_output=True)
        if probe.returncode:
            if os.environ.get("DEVICE_SESSION_WIRE_REQUIRED") == "1":
                self.fail(probe.stderr)
            self.skipTest("requires host cJSON headers and library")
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "session-wire"
            subprocess.run(compiler + ["-std=c++17", "-Wall", "-Wextra", "-Werror",
                "-I" + str(ROOT / "main/protocols"), *flags, "-x", "c++", "-", *libs, "-o", str(binary)],
                input=source, text=True, check=True)
            subprocess.run([str(binary)], check=True)

    def test_control_codec(self):
        source = r'''
#include "device_session_wire.h"
#include <cassert>
using namespace device_session;
using namespace std::chrono_literals;

ParseResult Parse(const char* json, ServerControl& control) {
    auto* root = cJSON_Parse(json);
    assert(root);
    auto result = ParseServerControl(root, control);
    cJSON_Delete(root);
    return result;
}

void ExpectFields(const std::string& json, const char* expected) {
    auto* actual = cJSON_Parse(json.c_str());
    auto* wanted = cJSON_Parse(expected);
    assert(actual && wanted && cJSON_Compare(actual, wanted, true));
    cJSON_Delete(actual);
    cJSON_Delete(wanted);
}

int main() {
    State state;
    State::Time now{};
    auto g = state.BeginConnection();
    assert(state.AcceptHello(g, true, true, "sid", now));
    assert(EncodeConversation(state).empty());
    assert(state.BeginConversation(now));
    ExpectFields(EncodeConversation(state),
        R"({"type":"conversation","state":"start","session_id":"sid","request_id":"1"})");
    ServerControl control;
    assert(Parse(R"({"type":"tts","state":"start"})", control) == ParseResult::Unrelated);
    assert(Parse(R"({"type":"vision","state":"config"})", control) == ParseResult::Unrelated);
    assert(Parse(R"({"type":"conversation","state":"started","session_id":"sid","request_id":"1","conversation_id":"cid"})", control) == ParseResult::Valid);
    assert(ApplyServerControl(state, g - 1, control, now) == ControlEffect::Ignored);
    assert(ApplyServerControl(state, g, control, now + 3s) == ControlEffect::Ignored);
    assert(ApplyServerControl(state, g, control, now) == ControlEffect::Started);
    assert(ApplyServerControl(state, g, control, now) == ControlEffect::Ignored);
    assert(state.CanSendVoice());
    assert(Parse(R"({"type":"conversation","state":"end_requested","session_id":"sid","conversation_id":"old","reason":"idle"})", control) == ParseResult::Valid);
    assert(ApplyServerControl(state, g, control, now) == ControlEffect::Ignored);
    assert(Parse(R"({"type":"conversation","state":"end_requested","session_id":"sid","conversation_id":"cid","reason":"idle"})", control) == ParseResult::Valid);
    assert(ApplyServerControl(state, g, control, now) == ControlEffect::EndRequested);
    assert(!state.CanSendVoice());
    ExpectFields(EncodeConversation(state),
        R"({"type":"conversation","state":"end","session_id":"sid","request_id":"2","conversation_id":"cid"})");
    assert(Parse(R"({"type":"conversation","state":"ended","session_id":"sid","request_id":"2","conversation_id":"cid"})", control) == ParseResult::Valid);
    assert(ApplyServerControl(state, g, control, now) == ControlEffect::Ended);
    assert(state.phase() == Phase::Idle);
    const auto seq = state.NextHeartbeat(now + 30s);
    ExpectFields(EncodeHeartbeat(state, seq), R"({"type":"heartbeat","session_id":"sid","seq":1})");
    assert(Parse(R"({"type":"heartbeat","state":"ack","session_id":"sid","seq":1})", control) == ParseResult::Valid);
    assert(ApplyServerControl(state, g, control, now + 31s) == ControlEffect::HeartbeatAck);
    assert(ApplyServerControl(state, g, control, now + 32s) == ControlEffect::Ignored);
    for (const char* bad : {
        R"({"type":"heartbeat","state":"ack","session_id":"sid","seq":0})",
        R"({"type":"heartbeat","state":"ack","session_id":"sid","seq":1.5})",
        R"({"type":"heartbeat","state":"ack","session_id":"sid","seq":"1"})",
        R"({"type":"heartbeat","state":"ack","session_id":"sid","seq":9007199254740992})",
        R"({"type":"heartbeat","state":"ack","session_id":"sid","seq":1,"seq":2})",
        R"({"type":"heartbeat","state":"ack","session_id":"bad/id","seq":1})",
        R"({"type":"heartbeat","state":"ack","session_id":"sid","seq":1,"extra":true})",
        R"({"type":"conversation","state":"started","session_id":"sid","request_id":"1"})",
        R"({"type":"conversation","state":"end_requested","session_id":"sid","conversation_id":"cid","reason":"unknown"})",
        R"({"type":"conversation","state":"end_requested","session_id":"sid","conversation_id":"cid","reason":"idle","request_id":"3"})"
    }) {
        assert(Parse(bad, control) == ParseResult::Invalid);
    }
    assert(EncodeHeartbeat(state, 0).empty());
    assert(EncodeHeartbeat(state, kMaxExactJSONInteger + 1).empty());
    state.Reset();
    assert(EncodeHeartbeat(state, 2).empty());
}
'''
        self.compile_and_run(source)
