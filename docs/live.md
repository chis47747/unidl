# Live channels

[English](live.md) | [简体中文](zh-CN/live.md)

A live stream is the only job here that does not end on its own. Everything below
follows from that.

## Recording is confirmed after track selection

`live_record` on the main screen is the saved default for whether a live channel
is *recorded* or only *resolved*. In the interactive TUI the question is asked
after the final tracks have been selected and before a recorder starts:

| `live_record` | what happens to a live channel |
|---|---|
| off (default) | preselect **Save the command only** |
| on | preselect **Record it now** |

The user may change that answer for this run without rewriting the saved default.
In a headless run the stored value remains authoritative. Off is the default
because the failure modes are not symmetric. A live job left
running fills a disk and holds a session for as long as its limit allows; a live
job that was not started costs one keypress to start again. The delivery screen
says which of the two happened rather than quietly doing nothing:

```
live     not recording, saving the command instead
!  live recording was not selected; saving the command
```

## Length is per service

`live_record_limit` lives in each service's own settings as the default, because
it is a property of what is being recorded: a football match, a rolling news
channel and a radio station want three different numbers. After tracks are final
and **Record it now** was chosen, the TUI asks for this run's length only when
**Record from the live edge** is selected. Replay/DVR choices derive their finite
range from the detected window, while starting at its beginning and continuing
live remains unlimited until stopped. Changing it does not rewrite the saved
service default. It accepts `HH:MM:SS`, plain
seconds, or `1h20m` — whatever native delivery core accepts. The default shown in
the prompt is `00:00:00`, which means **no length limit**: recording continues
until the user presses Stop, Back or Esc. A non-zero value is the explicit safety
limit for unattended/headless recording.

Back is local to this sequence. From the duration field it returns to the
live-edge/replay source choice; from replay inspection it returns to that source
choice; from the replay-mode choice it returns to source choice; and from an
offset field it returns to the replay-mode choice. Back on the first record-vs-command choice
reveals the track picker that preceded it when interactive track selection is
enabled.

Live settings only exist on services that declare `SUPPORTS_LIVE`. A recording
length on a service with no live channels would be a setting that can be changed
and never read.

## The replay window

Most live manifests publish more than the live edge: a stretch of the recent past
that can still be rewound into — a replay, or DVR, window. `live_replay` (per
service, off by default) preselects whether the post-track question starts at the
live edge or offers to inspect that window.

With it **off**, **Record from the live edge** is preselected. Only this path asks
for a recording duration; `00:00:00` means unlimited recording.

With it **on**, **Detect the live replay / DVR window** is preselected. Only after
that explicit choice does UniDL fetch the selected media playlists to measure the
window; if a usable window exists, the delivery screen offers exactly three choices:

| choice | native delivery core | ends when |
|---|---|---|
| the replay window as it stands | `--live-perform-as-vod` | near the current live edge |
| from the window beginning, then continue live | `--live-dvr-from-start` | when the user stops it |
| a chosen range inside the window | `--live-dvr-start-at`, `--live-dvr-end-at` | the end offset |

The first and third choices are finite, so no length limit is imposed on them. The
second starts at the beginning of the measured window and continues past the live
edge until stopped. A stretch is typed as one field:
`00:15:00-00:40:00` means 45 minutes before through 20 minutes before a one-hour
live edge, measured from the window's start. An unparseable answer starts at the
replay window beginning and says so rather than passing nonsense on.

### Why it is a question and not a setting

How much replay exists is a property of the stream at the moment it is opened,
not of the service. A 32-second buffer and a six-hour catch-up window are both
"live", and the useful answer differs. So the setting is a remembered default and
the actual choice is asked after the manifest and final selected tracks are known.

Measuring it costs a second parse. The normal one stops at the master playlist —
everything the track picker needs is described there — and without the child
playlists nothing knows the window length, or even that the stream is live:
`is_live` comes back False and `duration` empty. So the measurement is taken only
when the answer is about to be used, and only when replay inspection is selected.
Anything under two minutes is treated as buffer rather than a window: BBC live radio
publishes 32 seconds, and a broadcaster's catch-up window is measured in hours.

## Live recording container (`live_mux_format`)

**Settings → Download behavior → Live recording container** (`live_mux_format`,
default `ts`) sets the app-wide output container for live recordings, and each
service can also override it under **Tracks and output → Live recording container**
right below **VOD container** (`mux_format`, which still applies to VOD and DVR
downloaded as VOD):

| `live_mux_format` | behavior |
|---|---|
| `ts` (default) | Streamed directly into a growing MPEG-TS file during recording; resilient to interruption, does not embed chapters |
| `mkv` | Streamed directly into a growing Matroska file during recording |
| `mp4` | With `live_pipe_mux` on, records to a growing MKV first and automatically remuxes losslessly (`-c copy`) into MP4 on a normal stop; if finalization fails, the recorded MKV is preserved |

On a normal stop, pipe muxing drains each selected input to its own end. A final
AAC packet can extend past the last video frame; it is kept. An input that has
already stopped does not hold up the other tracks. Quit still cancels pending work.

When `live_pipe_mux` is turned off (or unavailable for the selected tracks),
tracks are recorded separately and muxed into the chosen container after
recording stops.

## Real-time MKV and embedded AAC

Real-time pipe muxing stays enabled for HLS TS inputs with embedded AAC, including
media URLs without a file extension. For these inputs UniDL omits FFmpeg's
Matroska `-live 1` container flag so the first audio packets can supply the AAC
configuration and the muxer can update the output header. This does not switch
to recording tracks first or remuxing the whole recording after it ends.

The output remains a growing, visible file in the download directory, with
one-second/64 KiB cluster limits and packet flushing. Normal stop closes the
recording and writes its trailer/indexes. Audio/video are stream-copied without
transcoding; fragmented MP4, other input types and Back/Quit behavior are
unchanged.

## Checking it

Use a local playlist with no `ENDLIST` or a deterministic fake refresh loop, then
run the project test suite:

```bash
python -m pytest -q
```

Live fixtures should be local and redacted. Never commit credentials, signed
manifests or content keys.
