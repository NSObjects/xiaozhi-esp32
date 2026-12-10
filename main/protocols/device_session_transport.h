#pragma once

#include <mutex>

namespace device_session {

// One gate per transport, captured by its receive callbacks. Closing the
// gate waits for an in-progress callback before the protocol owner destroys
// the transport or itself. Never hold this gate while destroying or sending
// through a WebSocket: the transport may synchronously run a callback.
class TransportEpoch {
public:
    template<class Fn>
    bool Run(Fn&& fn) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!live_ || disconnected_) {
            return false;
        }
        fn();
        return true;
    }

    template<class Fn>
    bool MarkDisconnected(Fn&& notify) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!live_ || disconnected_) {
            return false;
        }
        disconnected_ = true;
        notify();
        return true;
    }

    bool Disconnected() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return disconnected_;
    }

    bool Live() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return live_ && !disconnected_;
    }

    void Close() {
        std::lock_guard<std::mutex> lock(mutex_);
        live_ = false;
    }

private:
    mutable std::mutex mutex_;
    bool live_ = true;
    bool disconnected_ = false;
};

}  // namespace device_session
