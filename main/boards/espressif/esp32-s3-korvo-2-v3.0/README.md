# ESP32-S3-Korvo-2 V3.0 Wi-Fi

Use ESP-IDF 6.1 and the existing board pins, flash settings and partition table. Select one build from the repository root.

```sh
# Standard RGB565 QVGA camera
python scripts/build.py espressif/esp32-s3-korvo-2-v3.0 --name esp32s3-korvo2-v3 --language zh-CN

# Experimental PersonaOS OV3660 or OV3640 camera
python scripts/build.py espressif/esp32-s3-korvo-2-v3.0 --name esp32s3-korvo2-v3-vision --language zh-CN
```

Both retain horizontal mirror off and vertical flip on. Only the second selects
`CONFIG_PERSONAOS_VISION_JPEG`. Both sensors use VGA, two PSRAM
framebuffers and GRAB_LATEST. OV3660 uses hardware JPEG at quality 12.
On OV3640 (including raw PID 0x364c) the driver accepted JPEG but timed out
waiting for frames. The vision build reinitializes this sensor in RGB565
and encodes each authorized frame at JPEG quality 65. Camera initialization,
format or PID failure prevents advertising vision. Manual MCP photos use
a half-size preview for hardware JPEG and the RGB preview for OV3640. Background
capture never changes the preview or the character expression.

## Operation

Press REC to toggle the default conversation mode. For a single manual turn,
hold PLAY from standby, wait for the listening indicator, speak and release
PLAY to submit. Releasing during connection cancels the turn. PLAY is ignored
during automatic listening, playback and Wi-Fi setup.

Provision device credentials and a WebSocket endpoint. For local use, set the OTA URL to `http://192.168.1.125:9322/api/device/ota` with your computer’s LAN IPv4 address. A private IPv4 WS endpoint uses HTTP for JPEGs on the same port. See the
[session protocol](../../../../docs/websocket.md#personaos-camera).
The CAM label means the capture worker is enabled, including while backing
off. While active the board keeps Wi-Fi in performance mode and suspends display sleep. Stopping restores the latest audio power request. Check frame age on the server to confirm delivery. Disabling cancels the
authorization immediately. Driver and TLS calls already in progress return on
their own timeouts. The worker discards stale results and removes the label.
The camera driver can still stream into its internal buffers. Neither the
label nor the ACK indicates physical sensor power state.

## Hardware acceptance record

Record source commit and local changes, image SHA-256, IDF version, sensor PID,
available PSRAM, actual decoded dimensions, orientation and preview result.
Verify VGA before considering a lower resolution. Use non-sensitive targets.

* Enable at 1000 ms for 30 minutes. From Vision log lines record elapsed wall
  time, 204 count / attempted frames, effective FPS, byte and capture-plus-upload
  time distributions, minimum free internal RAM, PSRAM and stack margin.
  Status 0 means local capture or indicator failure, -1 means transport failure
  or cancellation. Verify freshness independently in the admin preview.
* Toggle ten times during speech and upload. Check stop, reboot, OTA, network
  loss, credential revocation and reconnect. No upload may resume before a
  fresh session config. Verify frames from the previous revision are rejected.
* Check idle heartbeat for over five minutes, two conversations on the same
  socket, barge-in, MCP photo, expression, voice and supported physical actions.
  Record actual playback and display observations separately from protocol ACKs.

Host tests and image builds cannot confirm any of these hardware measurements.

For a timed run, filter serial output to Vision telemetry locally and pipe it
to the following command. Substitute the measured duration in seconds. Keep
one continuous session per run. The summary rejects sequence gaps and reports
capture and HTTP times separately. Compare both accepted FPS and successful
attempts with the target. Verify the device remained active throughout the
window and inspect memory trends separately.

```sh
python3 scripts/vision_stats.py --seconds 1800 < vision-only.log
```
