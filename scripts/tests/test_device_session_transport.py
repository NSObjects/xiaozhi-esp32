"""Compile the real transport epoch and exercise close/disconnect fencing."""
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]


class DeviceSessionTransportTests(unittest.TestCase):
    def test_transport_epoch(self):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            self.fail("transport epoch requires a host C++ compiler")
        driver = r'''
#include "device_session_transport.h"
#include <atomic>
#include <cassert>
#include <future>
#include <memory>
#include <thread>
using namespace device_session;
using namespace std::chrono_literals;

int main() {
    auto old = std::make_shared<TransportEpoch>();
    int callbacks = 0;
    assert(old->Run([&] { ++callbacks; }));
    assert(old->MarkDisconnected([&] { ++callbacks; }));
    assert(!old->MarkDisconnected([&] { ++callbacks; }));
    assert(!old->Run([&] { ++callbacks; }));
    assert(old->Disconnected() && !old->Live() && callbacks == 2);
    old->Close();
    auto fresh = std::make_shared<TransportEpoch>();
    assert(!old->Run([&] { ++callbacks; }));
    assert(fresh->Run([&] { ++callbacks; }));
    assert(callbacks == 3 && fresh->Live());
    std::promise<void> entered, release, closing;
    auto entered_future = entered.get_future();
    auto release_future = release.get_future();
    auto closing_future = closing.get_future();
    std::atomic<bool> closed{false};
    std::thread receive([&] {
        assert(fresh->Run([&] {
            entered.set_value();
            release_future.wait();
        }));
    });
    entered_future.wait();
    std::thread owner([&] {
        closing.set_value();
        fresh->Close();
        closed = true;
    });
    closing_future.wait();
    // Close must not finish while the receive callback owns the epoch.
    assert(!closed.load());
    release.set_value();
    receive.join();
    owner.join();
    assert(closed && !fresh->Live());
    assert(!fresh->MarkDisconnected([&] { ++callbacks; }));
    assert(!fresh->Run([&] { ++callbacks; }));
    assert(callbacks == 3);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "transport-epoch"
            subprocess.run(compiler + ["-std=c++17", "-pthread", "-Wall", "-Wextra", "-Werror",
                "-I" + str(ROOT / "main/protocols"), "-x", "c++", "-", "-o", str(binary)],
                input=driver, text=True, check=True)
            subprocess.run([str(binary)], check=True, timeout=10)
