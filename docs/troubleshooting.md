# Troubleshooting

[English](troubleshooting.md) | [简体中文](zh-CN/troubleshooting.md)

Turn on `debug` first (`s` -> Interface & diagnostics -> Debug mode). It writes a
timestamped session log and a separate timestamped per-task log under
`paths.logs`, keeps temp files, and records the resolved UniDL command. Signed
manifest URLs are kept intact so a short-lived manifest can be reproduced. API
requests include redacted request headers, response status/headers and a bounded
response preview. Account passwords, cookies, bearer tokens and similar
credentials are redacted. Content keys remain visible for key troubleshooting;
license challenges and responses are recorded only when a license request fails.

For a mux error, look for `mux.step_failed` in the per-task `.log` or `.jsonl`.
It distinguishes input/output preparation, tool launch or execution, and
publishing the staged file. It includes the tool name, Python call site and OS
error number when known, without recording tool arguments or media URLs.
A failed attempt can still be recovered by a fallback; check the final task
status as well.

## Importing and registering a service package

The package can be copied into the writable `<paths.home>/services` directory,
the active package's `unidl/services` directory, or a source checkout's
`src/unidl/services`. Open **Settings → Services → Register a service** and
select it; registered packages are dimmed, while available packages can be
selected. Restart UniDL after the confirmation. The restart is required because
service code is imported at startup and the persisted registration choice is
applied when the new process builds Home and global search. A single-file
service module is accepted as well as a package directory.

On a minimal distribution with no packages, Home shows the directory path and
the same Settings route. A CDM warning can appear at the same time; it is
independent, and only becomes relevant when a service requests DRM keys.

If the package is **compiled-only**, readiness may show a blue enhancement item
such as `Python ABI cpython-312 is not supported` or `platform windows-x86_64 is
not supported`. This means the service bundle was built for a different Python
ABI or operating system; install the matching native bundle. UniDL deliberately
does not fall back to source code (there may be none), and it keeps the rest of
the application running. See [compiled-only services](compiled-services.md) for
the manifest fields and build matrix.

## Only native services appear on the main screen

Only services that are both loaded and user-registered appear on the main
screen. To inspect the loaded runtime registry, use `unidl services`; this is a
diagnostic list and may include packages that were loaded for the current
process. The TUI Home and global search always apply the persisted registration
and homepage-visibility choices.

## A service says "no credentials"

Open the service and read the Sign in row or identity band; Home has no account
column. If the detail names a slot such as `slot 'us'`, add it under
`credentials.<service>.<slot>` in `unidl.yaml`. Field names are whatever that
service reads — usually `username` and `password`, sometimes cookies or an API
key.

## Entering a service is refused with "needs Java runtime"

A declared helper is missing. Install it, or point at it explicitly:

```yaml
helpers:
  java: /path/to/java
```

Use a portable path in shared configuration, or put Java on `PATH`; do not
commit a machine-specific installation path.

Required helpers are checked when you try to enter the service; the setup
notification contains its install hints. See
[external-helpers.md](external-helpers.md).

## "No CDM device configured" or a wrong-system device

Click the `cdm` chip on Home and choose a device for the active DRM system, or
add one under `cdm.devices` and set `cdm.default`. Verify configured local files:

```bash
unidl cdm --check
```

`missing` means the path is wrong. `unusable (...)` means the file could not be
loaded by the implementation for its extension. Widevine reports its level and
system id; PlayReady reports its level when the library exposes one; MonaLisa
checks the `.mld` and its referenced wasm module.

If the error says the selected file belongs to another system, choose a `.wvd`,
`.prd` or `.mld` matching Widevine, PlayReady or MonaLisa. A remote CDM is
selected by name in the same picker; it is not listed by the current diagnostic
command because that command checks configured local files.

## "License server returned 403" / no keys

In order of likelihood:

1. **The login expired.** Sign out from the service's own menu, or delete its
   file under `paths.tokens`, and let it sign in again. That file is the only
   place a session is read from, so there is no second copy to hunt for.
2. **Wrong CDM level.** 4K generally needs an L1 device. Set
   `cdm.by_service.<service>` to an L1 entry.
3. **Region.** The account or the IP does not have rights to that title. Check
   the service's own region setting and `proxies`.
4. **The service changed its API.** With `debug` on, the log shows the license
   URL and the response body preview.

## Keys come back but the file will not play

The keys were wrong rather than absent. Verify independently instead of trusting
the "Decrypted" message:

```bash
ffprobe -v error -show_entries stream=codec_name,codec_type,width,height \
  -of csv=p=0 "output.mkv"
ffmpeg -v error -i "output.mkv" -t 5 -f null -
```

The second command decoding without errors is the real proof. If it reports
corrupt frames, the key did not match the track.

## "best" quality picked something odd

Almost always a trick-play or thumbnail ladder winning on height — a real case
had a `1280x1440` thumbnail track beat genuine `1920x1080` video. The
`drop_video` track setting uses boundary-aware `trick`, `trickplay`, `thumbnail`
and `image` terms to prevent it without matching those letters inside a title
such as `Strickland`. If a service uses different wording, extend the regex.

## The track picker is empty or missing tracks

- HLS masters are parsed shallowly by default for speed. Native delivery core's `--details`
  equivalent is not yet exposed as a setting; the manifest may need it.
- `drop_video` may be filtering too aggressively. Check the regex.
- Some CDNs need the manifest's query parameters copied onto child playlists.
  Native delivery core does this automatically for hosts it recognises.

## Downloads stall near the end

CDN throttling under concurrency. Lower `workers` in the track settings. The
segment cache under `paths.temp` is reused, so restarting the same title and
track resumes rather than re-downloading. This includes completed HLS/DASH
parts, and direct-file prefixes when the CDN advertises working HTTP Range
support. Keep `resume_parts` enabled. UniDL also normalizes rotating signed URL
parameters and can find a prior cache directory when a refreshed manifest has a
different exact segment list; changing the title, track, output path, or service
identity intentionally does not reuse another task's parts.

After pressing `Ctrl+C`, the native runtime closes active sockets and downloader
children before the TUI exits. The stop is handled as a cancellation (not an
error traceback), while already completed parts remain on disk for the next
attempt. A currently open network request may lose only its in-flight chunk; the
next attempt resumes from the last safe temporary boundary.

## Esc does not quit

By design — it needs a second press within 1.5 seconds, so a stray keystroke
cannot end a session with work in flight. A notification says so after the first
press.

## Plain letter shortcuts do not work while typing

Also by design. A focused text input consumes printable keys, so `s`, `d` and
`b` type instead of triggering. Move focus out of the input, or use the click
targets in the top bar.

## Scheduled job stops with `needs_auth` or `needs_review`

- **`needs_auth`**: scheduled runs are headless and never block on an
  interactive sign-in prompt. Open that service in the TUI, sign in again, then
  select **Run now** (or `unidl schedule run --id <job-id> --force`).
- **`needs_review`**: in-service search found multiple close candidates and
  refused to guess. Edit the job to add a release year or switch **Lookup
  mode** to **Direct URL / ID**, then test with **Test lookup (Dry-run)** or
  `unidl schedule run --id <job-id> --dry-run`.
- To inspect whether the OS background host is active, open **Scheduled
  downloads → Settings → Background host scheduler** or run
  `unidl schedule host status`.

## Posters do not appear in macOS Terminal.app

By design. macOS's built-in `Terminal.app` does not support Kitty Graphics
Protocol or Sixel, so `poster_preview = auto` hides the poster panel with zero
image requests. Use Ghostty, Kitty, iTerm2, or WezTerm for native crisp
posters, or switch **Poster preview** to **Always** (or press `p` on screen) to
enable solid-cell colour previews.

## Where things are

| | |
|---|---|
| config | Checkout-root `unidl.yaml`, current-directory `unidl.yaml` for a packaged install, or the explicit `--config PATH` |
| settings | `<paths.home>/settings.json` |
| schedules | `<paths.home>/schedules.json` (and lock `<paths.home>/schedules.lock`) |
| tokens | `<paths.tokens>/<service>/` |
| key vault | `paths.keys_db` |
| exported commands | `<paths.commands>/<service>/` |
| task logs | `paths.logs` |
| segment cache | `paths.temp` |
| poster cache | `<paths.cache>/posters/` |
| finished media | The effective download folder, shown in Readiness, with one folder per service. The bundled configuration defaults to project-relative `downloads/`. |

## Reproducing outside the interface

Reproduce a failure with the same service and configuration in a clean terminal,
then run the project checks:

```bash
python -m pytest -q
python -m ruff check src tests
python -m compileall -q src
```

## Filing something as a bug

Include: the service, `debug` log output, `unidl cdm --check`, and whether
`ffmpeg -f null -` decodes the output. "It did not work" without the decode
result cannot be distinguished from a wrong key.
