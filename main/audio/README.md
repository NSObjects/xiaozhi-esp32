# Audio Service Architecture

`AudioService` owns one input engine and keeps codec I/O, Opus encoding/decoding,
and network queues independent from the chip-specific speech pipeline.

## Input engines

The old `AudioProcessor + WakeWord` combinations have been replaced by a single
`AudioEngine` interface. `AudioInputTask` reads PCM once and feeds exactly one
engine.

| Target | Engine | Wake word | Uplink processing |
| --- | --- | --- | --- |
| ESP32-S3 / ESP32-P4 / ESP32-S31 | `AfeAudioEngine` | WakeNet inside AFE, or MultiNet fed from AFE output | FD AEC + VAD when audio processing is enabled |
| ESP32 / ESP32-C3 / ESP32-C5 / ESP32-C6 | `LiteAudioEngine` | Standalone WakeNet when configured | Raw mono PCM |

`AfeAudioEngine` owns a single FD AFE instance. WakeNet and voice uplink share
that instance, so enabling both no longer creates two AFE pipelines. For custom
MultiNet wake words, AFE fetch output is passed to `CustomWakeWord`; MultiNet is
not created on the smaller targets.

`AudioService::GetWakeWords()` returns the phrases supported by the initialized
engine, independently of the last detected phrase. WakeNet lists only active
models; MultiNet lists the display text of commands with the `wake` action.
After successful startup, the first idle state enables wake-word detection and
shows these phrases in an assistant chat message after idle UI cleanup. The
message is removed after five seconds on OLED and LCD displays. The timeout only
removes the matching hint, preserving newer messages and alerts. Disabled or failed
wake-word detection and startup errors suppress the hint; subsequent idle transitions
do not repeat it.

The AFE configuration uses `FD_LOW_COST` AEC with
`AEC_NLP_LEVEL_VERYAGGR`. Noise suppression is off by default.

### Experimental NSNet2 and VAD timing

For an A/B build with the pinned ESP-SR 2.4.7 component:

- In `idf.py menuconfig`, select ESP Speech Recognition > noise suppression
  model > NSNet2 (`CONFIG_SR_NSN_NSNET2=y`).
- Enable `CONFIG_USE_AFE_NSNET2=y` under the application audio settings.
- The default and custom assets builders bundle NSNet2 into `srmodels.bin`
  when the experiment is enabled. Flash the generated assets with the firmware,
  or deliver the matching assets image through the device's assets update path.
  The application OTA writes the app slot only.
- VAD defaults to WebRTC. Select `CONFIG_SR_VADN_VADNET1_MEDIUM=y` to bundle
  VADNet1 medium in either assets format. You can select VADNet1 medium
  independently of NSNet2. Check the startup pipeline after updating assets. The
  engine warns if the requested VAD model is missing from the loaded assets.
- Optionally enable `CONFIG_AFE_VAD_TUNING=y` and adjust
  `CONFIG_AFE_VAD_MIN_SPEECH_MS` (128),
  `CONFIG_AFE_VAD_MIN_NOISE_MS` (200) and
  `CONFIG_AFE_VAD_DELAY_MS` (128). Values are initial test settings,
  not release defaults.

Startup logs distinguish requested AFE settings from the SDK's instantiated
pipeline. If NSNet2 is absent from the loaded model list, the engine warns
and keeps NS disabled. Check the actual pipeline for NS, AEC and VAD; the
presence of the FD enum and NS fields alone is not hardware validation.
Compare internal RAM/PSRAM before and after AFE creation. Do not release
an enabled profile until wake words, playback, capture, short interruptions
and repeated turns work on the target board.

Enable `CONFIG_AFE_RUNTIME_DIAGNOSTICS=y` for both profiles in the comparison.
During capture the device reports the latest feed call time, maximum fetch wait
since the previous report, VAD transitions, SDK AEC status, free heap and
cumulative encode queue drops, at most once every 10 seconds per report.
Fetch wait includes time spent waiting for audio. VAD and drop counts are
cumulative from initialization. The reports contain timings and counters only.

The VAD timing overrides do not gate PCM output or change the ASR endpoint.
Do not append VAD cache audio to the existing continuous uplink. Avoid
introducing `reset_vad()` on ESP-SR 2.4.7 due to the reported ESP32-S3
heap overwrite (espressif/esp-sr#232); retain the existing reset-buffer
path. Test with speech, fan noise, keyboard noise and TTS playback.
Other people's speech is not guaranteed to be removed by NSNet2.

When wake-word audio upload is enabled, the most recent two seconds of PCM are
stored in a single 64 KB PSRAM ring buffer. WakeNet and MultiNet share the same
cache implementation, and the encoder reads it one Opus frame at a time. This
avoids the previous per-chunk internal-SRAM allocations and temporary PCM
concatenation buffer.

## Input data flow

### Board input layouts

Built-in boards default to one microphone: `M` without a playback reference, or
`MR` when the codec supplies a playback reference. `R` must contain playback
reference samples, not a second microphone. The channel declaration must match
the interleaved PCM returned by the codec.

Multiple-microphone input remains available for developer experiments; the AFE
still derives its format from the codec's microphone and reference counts.
For Box Lite, the final `BoxAudioCodecLite` constructor parameter is
`microphone_channels`, defaulting to `1`. Pass `2` explicitly to test `MMR`
with reference enabled, or `MM` without it. `EnableInput()` and `Read()` use this
count for capture and interleaving. On ESP32-S31-Korvo-1, developers can change
the board's `AUDIO_INPUT_CHANNELS` from `1` to `2` to test `MM`; its codec has no
playback reference. Neither experimental layout is enabled in default builds.

Single-microphone defaults do not imply that ESP-SR FD lacks dual-microphone
support, or guarantee hardware operation. Validate capture, playback, wake/VAD,
interruption, reconnect, and applicable AEC modes on the affected board before
releasing a change. Box Lite's software playback reference also needs timing
and concurrency validation.

```mermaid
flowchart LR
    Mic[Microphone] --> Codec[AudioCodec]
    Codec --> Input[AudioInputTask]
    Input --> Engine[One AudioEngine]
    Engine --> Wake[Wake-word event]
    Engine --> PCM[16 kHz mono PCM]
    PCM --> EncodeQueue[audio_encode_queue_]
    EncodeQueue --> Opus[OpusCodecTask]
    Opus --> SendQueue[audio_send_queue_]
    SendQueue --> App[Application / network]
```

Wake-word detection and voice processing are independent runtime states on the
same engine. On AFE targets, AEC stays active while wake-word detection is active
so playback reference remains available for wake-up during device playback. It
also stays active during voice processing when device AEC is requested.

## Output data flow

```mermaid
flowchart LR
    App[Application / network] --> DecodeQueue[audio_decode_queue_]
    DecodeQueue --> Opus[OpusCodecTask]
    Opus --> PlaybackQueue[audio_playback_queue_]
    PlaybackQueue --> Output[AudioOutputTask]
    Output --> Codec[AudioCodec]
    Codec --> Speaker[Speaker]
```

## Tasks and power management

- `AudioInputTask` reads codec input and feeds the selected engine.
- `AudioOutputTask` drains decoded PCM to the codec output.
- `OpusCodecTask` encodes uplink PCM and decodes downlink packets.
- `AfeAudioEngine` has its own AFE fetch task on S3/P4/S31.

The audio power timer still enables and disables codec ADC/DAC channels based on
activity; the engine refactor does not change that policy.

## Queue and allocation policy

The service queues use compile-time fixed-capacity storage. Their existing drop,
wait, and playback-drain policies remain unchanged, but queue growth no longer
allocates deque nodes. `AudioTask` values are stored directly, and Opus encoding
writes into the packet payload instead of allocating a second temporary output
buffer. Packet and PCM buffer pools should only be added after target-side heap
and latency measurements justify their additional ownership complexity.
