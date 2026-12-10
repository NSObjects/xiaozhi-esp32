"""Exercise the bounded control inbox without ESP-IDF or cJSON."""
import pathlib
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]


class DeviceSessionInboxTests(unittest.TestCase):
    def test_capacity_fifo_and_fail_closed(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("control inbox requires a host C++ compiler")
        source = r'''
#include "device_session_control.h"
#include <cassert>
using namespace device_session;
int main() {
    ControlInbox inbox;
    ServerControl out;
    assert(!inbox.Pop(out));
    for (size_t i = 1; i <= ControlInbox::kCapacity; ++i) {
        ServerControl msg;
        msg.seq = i;
        assert(inbox.Push(msg));
    }
    for (size_t i = 1; i <= ControlInbox::kCapacity; ++i) {
        assert(inbox.Pop(out) && out.seq == i);
    }
    assert(!inbox.Pop(out) && !inbox.Failed());
    for (size_t i = 0; i < ControlInbox::kCapacity; ++i) assert(inbox.Push({}));
    assert(!inbox.Push({}) && inbox.Failed());
    assert(!inbox.Pop(out));
    inbox.Reset();
    assert(!inbox.Failed() && !inbox.Pop(out));
    assert(inbox.Push({}) && inbox.Pop(out));
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "session-inbox"
            subprocess.run(compiler + ["-std=c++17", "-pthread", "-Wall", "-Wextra", "-Werror",
                "-I" + str(ROOT / "main/protocols"), "-x", "c++", "-", "-o", str(binary)],
                input=source, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)
