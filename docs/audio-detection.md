# Audio-aware AFK detection (design note)

Status: prototype (Linux, opt-in). Tracks
[aw-watcher-afk#41](https://github.com/ActivityWatch/aw-watcher-afk/issues/41)
and [activitywatch#261](https://github.com/ActivityWatch/activitywatch/issues/261).

## Problem

AFK detection is driven purely by keyboard/mouse (and gamepad) input. Two
common cases are therefore mis-recorded:

- **Long calls / media without input.** Sitting in a video call (or watching a
  video) without touching input for `timeout` seconds is logged as AFK, even
  though the user is present.
- **Background media while away.** A browser tab streaming music keeps a
  *different* watcher "active"; a naive audio signal would repeat that mistake
  in the opposite direction.

## Two signals, two strengths

The two must not be conflated:

| Signal | Strength | Effect |
|---|---|---|
| Microphone capture in use | Strong — an active call means the user is present | May extend the not-AFK state |
| Audio output playing | Weak — may be background music while away | Reported only; never overrides AFK by default |

A **confirmed screen lock always wins**: capture may be a background recording,
so a locked session stays AFK even while the mic is in use.

## Per-OS APIs

- **Linux** (this prototype): PulseAudio/PipeWire via
  `pactl list source-outputs` (recording streams) and
  `pactl list sink-inputs` (playback streams), with `LC_ALL=C` so field names
  and yes/no values are stable. Only `Corked: no` streams count; paused streams
  (`Corked: yes`) do not. Missing or unrecognized state is unknown, not active.
  Their numeric device
  indices are resolved through `pactl list short sources` / `sinks`; missing
  device metadata is unknown (including devices disappearing between queries),
  not evidence of microphone activity. Monitor sources/sinks
  (`*.monitor`) are excluded — they are system-audio capture, not user
  activity. PipeWire-only systems without the PulseAudio compat layer
  (`pactl` absent) degrade to a no-op.
- **macOS** (future): CoreAudio
  `kAudioDevicePropertyDeviceIsRunningSomewhere`, or the TCC mic-in-use
  indicator; playback via `IAudioSessionManager2`-equivalent / CoreAudio
  running state.
- **Windows** (future): microphone use from
  `HKCU\...\CapabilityAccessManager\ConsentStore\microphone` `LastUsedTimeStart` /
  `LastUsedTimeStop` (Windows 10 1903+); playback via
  `IAudioSessionManager2` / `IAudioMeterInformation`.

## Privacy

Only stream **metadata** is read: a boolean "is there an active non-monitor
stream". No audio content, no device names beyond what `pactl` already prints on
the user's own machine, and no new OS permission beyond what the platform
already exposes to the user's own session. The feature is **opt-in and off by
default**.

## Configuration

```toml
[aw-watcher-afk]
detect_mic = false            # mic in use extends not-AFK (Linux)
detect_audio_playback = false # report playback state in the log (Linux)
```

Equivalent flags: `--detect-mic`, `--detect-audio-playback`.

## Behavior

- While `detect_mic` is on and a non-monitor source has an active stream, the
  watcher stays not-AFK even past `timeout`. When returning from AFK, the event
  is anchored at the moment capture was first observed, so the whole call is
  counted as present rather than just from the last input event.
- A failed microphone query preserves the previous active state for less than
  one `timeout` since the last successful active reading. At the first poll
  reaching that bound, stale mic evidence is discarded and ordinary input/lock
  detection applies. AFK starts no earlier than the last presence heartbeat;
  expiry does not back-date over the tolerated failure interval. A successful
  active reading refreshes the grace period, and recovery after expiry starts
  a new presence spell. Thus a transient failure need not interrupt a call,
  but a permanently broken `pactl` cannot imply presence indefinitely.
- A gap between polls longer than `timeout` + `poll_time` (e.g. suspend) ends
  the mic spell. If the stream is still open on wake, a new spell starts there,
  so the unobserved interval is never recorded as present.
- Mic-kept presence ends where the call was last seen. A later AFK period
  starts there, not at the (earlier) last input, so the two never overlap.
  Without the mic, not-AFK heartbeats stay zero-length at the last input.
- A locked session ignores the mic signal until unlock; on unlock with the mic
  still in use, presence resumes at unlock time (it must not back-date into the
  locked interval).
- With `detect_audio_playback`, playback transitions are logged only. Wiring
  playback into the event stream (e.g. a `data` flag or a separate bucket) is a
  follow-up, deliberately out of scope for this prototype.

## Known limitations

- Non-monitor virtual microphones (echo-cancel, RNNoise, EasyEffects) are not
  excluded: an uncorked client recording from one can be a legitimate call.
  Persistent uncorked background capture still counts, even when nobody is
  present. The detector does not trace a virtual source's upstream devices or
  infer user intent from its name.
- Stream and device metadata are separate queries, not an atomic snapshot.
  A source index disappearing during hotplug/profile changes is unknown and
  uses the bounded failure grace above. Verbose stream output adds cork state,
  but does not itself eliminate this race or provide a physical source name.
- An app holding the mic open in the background (e.g. a voice assistant) will
  keep the user marked present. This is the same trade-off #41 accepts for the
  "mic = strong signal" direction, and why the feature is opt-in.
- Linux only for now; `pactl` is resolved from `$PATH` and its absence is a
  silent no-op.
