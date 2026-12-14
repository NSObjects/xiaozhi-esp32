#pragma once

#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <memory>

namespace vision {
// Never borrow the driver's framebuffer across network I/O. The allocator
// must return free-compatible memory (PSRAM on Korvo2).
struct OwnedJpeg {
    std::unique_ptr<uint8_t, decltype(&free)> data{nullptr, free};
    size_t size = 0;

    static bool Valid(const uint8_t* src, size_t len, size_t width, size_t height) {
        return src && len >= 4 && len <= 512 * 1024 && width && height && width <= 640 &&
               height <= 480 && src[0] == 0xff && src[1] == 0xd8 && src[len - 2] == 0xff &&
               src[len - 1] == 0xd9;
    }

    static OwnedJpeg Copy(const uint8_t* src, size_t len, size_t width, size_t height,
                          void* (*allocate)(size_t)) {
        if (!Valid(src, len, width, height)) {
            return {};
        }
        OwnedJpeg frame;
        frame.data.reset(static_cast<uint8_t*>(allocate(len)));
        if (frame.data) {
            memcpy(frame.data.get(), src, len);
            frame.size = len;
        }
        return frame;
    }
};
}  // namespace vision
