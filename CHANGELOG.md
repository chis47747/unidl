# Changelog

## [3.0.7] - 2027-01-01

### Networking and sign-in

- Added a bounded background DNS timeout with cancellation checks inside Happy Eyeballs connects so slow OS resolvers can't hold up cancels, and evicted stalled sockets when the in-flight pool fills so remaining IPs still get tried.
- Queued completed PKCE browser sign-in results until the auth modal returns to the top of the screen, and updated the remaining modal copy buttons from `copy_to_clipboard` to `app.copy_text`.

### Exports, imports, and video metadata

- Kept each imported manifest paired with its own CDN headers and DASH `content_periods` (preserving timeline offsets and falling back cleanly if period IDs change) instead of collapsing everything under primary headers.
- Tightened native `mediaexport` v1 checks to one service and `unidl` generator per file, skipped unsupported `crit`-gated entries without failing the rest of an import batch, and required real video or audio track URLs on inline exports.
- Fixed HLG base signaling on `DV+HLG` streams (`db4h` / `arib-std-b67`), kept FFmpeg MP4 and QuickTime caption copy flags strictly on output arguments, and preserved Dolby Vision `dvcC`/`dvvC` boxes after concatenation or repackaging.

### Scheduling and track selection

- Restricted single-season `E01`/`SxxE01` completion matching so multi-season schedules don't skip episodes by mistake, kept in-flight run time or repeat edits made in the UI, added `--strict` exit checks for `unidl schedule run`, and stopped default `-dub` filters from failing downloads when every subtitle is a dubtitle.

### Interface

- Updated the home banner, README, and license copyright notices to `2026-2027`.

## [3.0.6] - 2026-12-30

### Networking

- Added RFC 8305 Happy Eyeballs racing when opening HTTP connections so multi-record CDNs fail over cleanly between IPv6 and IPv4 instead of burning a full connect timeout on each unreachable address.
- Checked active cancellation state while racing parallel sockets and used `poll` on POSIX alongside `select` on Windows so dead routes don't hold up cancels.

### Remote CDM and services

- Added `typed_keys` and `key_types` filtering for remote CDMs (using `get_keys/ALL` with fallback to `get_keys`), allowing services that need non-`CONTENT` key types to ask for them explicitly while still skipping `SIGNING` keys by default.
- Exposed `cdm_parse_key_types` in Remote Service sessions and returned `typed_keys` when requested across local and remote Widevine and PlayReady handlers.

## [3.0.5] - 2026-12-28

### Track selection and subtitles

- Added a **Dubbing subtitles** track setting so you can keep all dubtitles, keep only languages matching your picked audio, or drop dubtitles altogether without breaking downloads.
- Updated subtitle filtering and labels to recognize `dub` and `commentary` tracks cleanly, support `-dub` exclusions in **Subtitle types**, ignore CDN path noise such as `dub001`, and omit duplicate kind tags from track names.

### Exports and interoperability

- Switched UniDL exports to the shared `mediaexport` v1 JSON format with per-track KIDs and structured track rows alongside the lossless `x-unidl` block, while consolidating export readers and writers into `mediaexport.py`.

### DRM, vaults, and decryption

- Handled both standard and byte-swapped PlayReady KID forms across vault lookups, init-data matching, and fMP4 fragment decryption so cached keys match cleanly without extra license requests.
- Checked active key vaults before service-managed FairPlay and custom-remote license calls (after verifying master HLS playlists aren't legacy sample-AES), merged cached keys with fresh license keys, and saved acquired keys automatically.

### Networking and services

- Fell back from `rnet` to system-DNS transport whenever `rnet`'s DNS resolver fails before connecting, remembering the workaround per proxy route.
- Scoped ORF TV-login Bearer auth strictly to ORF account/userinfo endpoints so regular catalog calls stay on Basic auth without triggering false 401 refresh loops.

## [3.0.4] - 2026-12-27

### Scheduled downloads and Radar

- Allowed scheduled jobs and Upcoming Radar to run directly against Remote Services, complete with `(Remote)` badges, release-hour matching, and periodic remote catalog refreshes in the schedule daemon.
- Kept background job runs from overwriting edits, pauses, deletions, or dry-run tests made in the UI while a run was already underway.
- Preserved unreadable rows in `schedules.json` with a warning instead of dropping them, caught explicit auth and service failures during partial episode batches, and avoided re-downloading episodes already marked done.
- Opened URL-only services from JustWatch and Radar in URL mode without clobbering custom URLs when switching services in the schedule editor.

### Browser sign-in

- Tightened temporary custom-scheme OAuth handling on macOS, Windows, and Linux so cleanup only restores or removes handlers UniDL itself registered, and moved setup onto the background polling thread.
- Reset PKCE verifiers and the local loopback listener cleanly whenever you reopen or retry the Remote UniDL browser login prompt.

### Downloads, audio, and key vault

- Mapped packed `.es` HLS audio files and normalized codec names (`AC-3`, `E-AC-3`, `HE-AAC`) consistently across standard downloads, live streams, and SAMPLE-AES decryption.
- Fixed explicit-language audio picking so a `default` flag no longer outranks higher-bitrate or Atmos tracks, while still honoring `default` in Auto mode and keeping muxed video/audio entries separate.
- Kept exported keys for same-named releases from overwriting each other when their title ID, episode, edition, or air date differs, and added around 60 more streaming platforms to the Add Keys service picker.

## [3.0.3] - 2026-12-26

### Browser sign-in

- Added temporary OS URL-scheme registration on macOS, Windows, and Linux so custom app OAuth redirects from desktop browsers return straight to UniDL and clean up after themselves.
- Held off launching the browser until the custom-scheme handler is ready, showed a short preparing notice in the prompt, and sped up callback polling.

### Remote services and networking

- Loaded remote services' bundled README notes inside the Help (`?`) screen instead of showing connection details alone.
- Released active remote playback sessions reliably after key resolution, even when a step fails or gets cancelled.
- Unwrapped NAT64 (`64:ff9b::/96`) addresses during remote service endpoint checks so connections work smoothly on IPv6-only and DNS64 mobile networks.

### Documentation

- Linked the new online user manual at `docs.unidl.net` from both README guides.

## [3.0.2] - 2026-12-25

### Key vault

- Added support for pushing keys directly to Remote UniDL Vault from the Add Keys screen on eligible accounts, even when automatic background submission is turned off.
- Included remote services in the Add Keys service list and prefilled the real service name when you open Add Keys from a remote service screen.
- Showed Remote UniDL under its proper name in the destination picker and fixed the "All" toggle so disabled vaults no longer interfere with explicit selections.

### JustWatch lookup

- Matched JustWatch listings against both local and remote services using your priority preference, labeled remote matches in the results, and refreshed the list automatically once remote catalogs finish syncing.
- Expanded JustWatch provider aliases so more streaming services match properly across differing local and remote service IDs.
- Allowed URL-only services to open directly from their JustWatch offer link when search is unsupported, kept scheduled downloads on local services, and skipped disc listings.

### Downloads and playback

- Supported inline HLS/DASH manifests and refreshed keys when renewing an expired remote VOD source, and stopped child playlist loading from rewriting full CDN URLs.
- Sped up CBCS fMP4 decryption by caching parsed keys, copying clear segments directly, and validating just a 60-frame video sample with FFmpeg instead of decoding the entire file.

## [3.0.1] - 2026-12-24

### Muxing and external tools

- Probed `mkvmerge --ui-language` with `en_US` and `en` before muxing and cached the supported option per binary instead of assuming every build includes translation files.
- Added automatic fallback retries without `--ui-language` when an `mkvmerge` binary rejects the flag with exit status 2 during standard muxing, Dolby Vision hybrid remuxing, or live-pipe finalization.
- Preserved non-fatal `mkvmerge` warning-exit checks and refreshed output signature verification when retrying without `--ui-language`.

## [3.0.0] - 2026-12-24

### Remote services and accounts

- Stored remote service login sessions in cross-platform `tokens/remote_<service>/` directories with automatic migration from legacy `_ursp` folders and read-only path visibility in Storage Manager.
- Guarded Remote UniDL account refreshes, key management, password and two-factor actions, and sign-out flows against stale background responses, while keeping valid local sessions intact when global sign-out fails.
- Wrapped Remote UniDL gate buttons cleanly across two rows, closed temporary HTTP probe sessions promptly, tightened device-code polling intervals and timeouts, and allowed per-request diagnostic trace opt-out.

### Browser sign-in and callbacks

- Added optional in-app polling hooks and improved custom URL-scheme matching for automatic browser callback capture.

### Playback and downloads

- Improved per-segment BBTS detection so unencrypted segments in mixed manifests stay untouched, and tightened query-range validation and plain-GET fallback handling.
- Standardized `mkvmerge` CLI output to English and accepted non-fatal warning exits when muxing finishes cleanly with a valid non-empty output file, recording warning summaries in diagnostics.

### Interface and packaging

- Freed vertical space for queued batch track pickers by hiding stale delivery headers, elapsed timers, and progress frames during active prompts, and compacted the log drawer on small terminals.
- Updated interface translations, pointed `README.md` project artwork to the public repository, and enforced exact asset packaging rules for the bundled logo and Channel 5 certificate.

## [2.9.9] - 2026-12-22

### Security and reliability

- Improved certificate, proxy, redirect, vault, CDM, and key-verification handling.
- Added safer browser callbacks and clearer diagnostics for remote operations.

### Playback and downloads

- Improved MP4 sample decryption, muxed media handling, JSON manifest parsing, and download progress.
- Preserved track and metadata behavior across playback and export flows.

### Interface and services

- Improved Remote UniDL account screens, scheduling controls, and user-facing status messages.

## [2.9.8] - 2026-12-21

### Playback and metadata

- Improved DASH and Smooth Streaming timing, HDR initialization, and MP4 metadata handling.
- Preserved media and track metadata through download, session, and export flows.

### Downloads and networking

- Improved HTTP redirect handling, range requests, proxy behavior, and download progress.
- Added safer scheduling and clearer remote-account error handling.

### Services and interface

- Updated Netflix, NBC, and Hulu Japan integrations.
- Refined Remote UniDL account screens and the current project branding.

## [2.9.7] - 2026-12-19

### Remote UniDL accounts

- Added browser sign-in with a one-time code fallback for SSH and terminals without a local callback.
- Added an Account tab for viewing quota and managing API keys, invites, passwords, two-factor authentication, and sign-out.
- Added Discord linking and trial activation for eligible accounts.
- Kept account sessions separate from API key profiles and restricted account requests to the official portal.

### Remote services

- Improved compatibility with SmartDNS and clarified blocked-address errors.

### Rust crypto kernel

- Included the unchanged Rust 0.1.1 binaries for six platforms in the GitHub Release, along with their SHA-256 checksums.

## [2.9.6] - 2026-12-19

### Tracks and downloads

- Preserved the selected source and audio roles across profile merges, playback renewal and master or media exports.
- Kept Atmos and accessibility tracks distinct and stopped renewal when a named audio track changed.

### Remote services

- Added local HLS metadata probes with explicit failure and truncation reporting. Kept track filters and optional metadata preferences in effect during follow-up requests.
- Improved HTTP profile selection, WebSocket cleanup and batch delivery.

### Accounts and settings

- Made saved account data more tolerant of malformed counters and rejected duplicate credentials during edits and non-finite timeout values.

## [2.9.5] - 2026-12-18

### Remote services

- Added permission-gated, client-local secure WebSocket snapshots and sessions, rejecting handshake redirects.
- Hardened provider HTTP redirects, response-size limits, and byte-range validation, and scoped local probe caches to the playback and profile.
- Improved remote session cleanup, playback variant validation, and compatibility with servers that reject compressed requests.
- Displayed server reference numbers in remote service and remote DRM errors to help troubleshoot failures.

### Tracks and downloads

- Preserved distinct tracks until remote annotations are applied, then deduplicated the annotated inventory.
- Kept corrected track names, languages, and roles across JSON export/import and playback source renewal.
- Improved local lyric timing and ordering.

### Rust crypto kernel

- Included the unchanged Rust 0.1.1 binaries for macOS, Linux, and Windows on x86-64 and ARM64, with a SHA-256 checksum manifest, in the GitHub Release.

## [2.9.4] - 2026-12-18

### Remote services

- Added playback variants, track annotations, and JSON source renewal that checks the asset identity.
- Added local fetching for lyrics, DRM service certificates, and encrypted-track initialization data, including SABR and direct-media FairPlay.
- Kept credentials on the original host when local media probes followed redirects.
- Applied service-declared license scopes without changing the selected download tracks.
- Compressed large protocol requests, with a fallback for servers that don't accept gzip, and improved session cleanup.
- Isolated locally stored settings and cookies by custom server and account. Preserved the last usable cloud catalogue when a refresh returned invalid entries.

### Downloads

- Fixed encrypted download resume so that restored files aren't transformed twice and changes to encryption parameters invalidate cached data.
- Preserved the original file when transport decryption didn't produce recognizable media, and made EC-3 extension handling consistent.

### Rust crypto kernel

- Included the unchanged Rust 0.1.1 binaries for macOS, Linux, and Windows on x86-64 and ARM64, with a SHA-256 checksum manifest, in the GitHub Release.

## [2.9.3] - 2026-12-18

### Remote services

- Added multi-select settings and recognized sign-in from local tokens or cookies for hybrid remote services.
- Improved playback compatibility by passing selected-track and license metadata through the remote service client.

### Downloads

- Added support for media streams that advertise standard AES-CTR transport encryption.
- Removed leading ID3 tags when assembling packed HLS audio and standardized the EC-3 output extension as `.eac3`.

### Rust crypto kernel

- Included the unchanged Rust 0.1.1 binaries for macOS, Linux, and Windows on x86-64 and ARM64, with a SHA-256 checksum manifest, in the GitHub Release.

## [2.9.2] - 2026-12-17

### Remote services

- Added Remote Services on Home, with background catalogue refresh, local/remote filtering, and a configurable priority when both sources matched.
- Added management of authorized services in Remote UniDL and connections to self-hosted URSP and custom remote DRM servers.
- Documented the UniDL Remote Service Protocol in English and Simplified Chinese.

### Playback, exports, and delivery

- Improved FairPlay and SAMPLE-CBC compatibility for HLS and fragmented MP4, and preserved the associated decryption metadata in JSON exports.
- Kept finished media available for recovery when final publication to the destination failed.

### Rust crypto kernel

- Included the optional Rust 0.1.1 binaries for macOS, Linux, and Windows on x86-64 and ARM64, with a SHA-256 checksum manifest, in the GitHub Release.

## [2.9.1] - 2026-12-17

### Service help

- Added an in-app Markdown help viewer for services that ship a README, with a help button and the `?` shortcut.
- Included ABC iView as the first bundled service with in-app help.
- Documented how to bundle user-facing help with source and compiled services.

### Downloads and storage

- Used the configured temporary directory for VOD staging and published finished cross-volume outputs only after copying completed.
- Moved local key vault discovery to the background so the interface stayed responsive.

### Remote UniDL

- Showed saved API keys masked in the editor and required a new key when changing the endpoint.
- Avoided duplicate vault writes when the Remote UniDL CDM had already stored the keys.

### Rust crypto kernel

- Included the optional Rust 0.1.1 binaries for macOS, Linux, and Windows on x86-64 and ARM64, with a SHA-256 checksum list, in the GitHub Release.

## [2.9.0] - 2026-12-15

### Remote UniDL

- Added a Remote UniDL manager in Settings with multiple API-key profiles, server verification, active key selection, and quota indicators.
- Added controls for remote CDM tiers, vault lookup priority, local backfill, and opt-in key submission.
- Distinguished Chrome L3 and Android L3 in the CDM picker when the device exposes its scheme.

### Credentials and logs

- Blocked credential-bearing redirects for Remote UniDL and API vaults, and restricted redirects for standard remote CDMs.
- Made shared log reports redact credentials and sensitive URLs, and required confirmation before copying the original log.

### Rust crypto kernel

- Included the optional Rust 0.1.1 kernel for macOS, Linux, and Windows on x86-64 and ARM64, with SHA-256 checksums, in the GitHub Release.

## [2.8.9] - 2026-12-15

### Home and setup

- Added a Service list view option to interface settings and kept keyboard focus when pinning or unpinning a service.
- Fixed service selection when one platform appeared in multiple DRM groups.
- Stabilized the External tool setup dialog while it checked which tools were installed.

### HLS and live recording

- Added HLS playlist variable support during initial loading, child-playlist refreshes, and manifest export.
- Skipped declared live HLS gaps and aligned matching audio and video intervals.
- Kept live-edge recovery within the configured retry budget.

### Mux diagnostics

- Added debug events that identified the failing mux stage, tool, call site, and OS error number without logging tool arguments or media URLs.

### Rust crypto kernel

- Included the optional Rust 0.1.1 kernel for macOS, Linux, and Windows on x86-64 and ARM64, with SHA-256 checksums, in the GitHub Release.

## [2.8.8] - 2026-12-13

### Home and service views

- Added a DRM view on Home (`ctrl+g` / `v`) that groups platforms by declared DRM system (such as Widevine, PlayReady, or FairPlay) without changing the active DRM or CDM.
- Displayed multi-DRM services under each matching section with a single shared jump number and kept pinned services visible alongside DRM groups.
- Shaped Home section headings for right-to-left locales and scrolled number jumps to the first matching entry.

### Rust crypto kernel and setup

- Moved the default `_unidl_crypto` install and lookup folder to UniDL's `binaries/` directory alongside `ffmpeg`, `mkvmerge`, and `dovi_tool`.
- Supported dropping unrenamed prebuilt platform files (such as `unidl_crypto-windows-amd64.pyd` or `unidl_crypto-macos-arm64.abi3.so`) directly into `binaries/`, while keeping legacy OS user-data directories as a fallback.
- Updated Readiness hints and requirements documentation with the `binaries/` manual drop-in path.

## [2.8.7] - 2026-12-12

### Settings

- Unified settings search on Home and in Settings. Results opened the matching control directly, including notification and storage settings.
- Kept the previous settings when saving failed and showed an error instead of reporting success.

### Downloads and live recording

- Respected a retry limit of zero and kept parallel and serial recovery attempts within the configured download retry budget.
- Made aria2c validate downloaded parts before assembly, skip declared HLS gaps, and restart only interrupted parts.

## [2.8.6] - 2026-12-09

### Settings

- Reorganized settings into tabs and sections, with search and a detail panel.
- Added per-service control of segment-count verification while retaining the app-wide default.

### Remote CDM and key vaults

- Added Decrypt Labs KeyXtractor support alongside standard remote CDMs.
- Added read-only Decrypt Labs KeyVault lookups and improved service-name mapping.
- Prevented the new integrations from following redirects with API credentials and masked reflected API keys in errors.

### Network compatibility

- Added opt-in recovery for incomplete TLS certificate chains without sending service credentials to certificate issuers.

## [2.8.5] - 2026-12-07

### Live recording and downloads

- Added per-service live container and subtitle-output overrides while keeping app-wide defaults.
- Drained each live input independently on a normal stop so the last audio packets are retained.
- Improved byte-range and response-length checks, kept sensitive headers out of cross-origin media redirects, and isolated download caches by task.
- Improved detection of HDR metadata in fragmented MP4 and selection of original, DRC, and Voice Boost audio.

### Interface and output

- Fixed terminal input handling on macOS and Linux when stray invalid UTF-8 bytes arrived.
- Improved theme defaults, transfer history, disk cleanup, and notification settings.
- Improved release-name parsing and NFO artwork handling, and displayed the configuration file path in Readiness.

## [2.8.4] - 2026-12-05

### Live recording

- Added a live recording container setting for TS, MKV, or MP4, independent of the VOD container setting.
- Finalized live MP4 without re-encoding on a normal stop and preserved the intermediate MKV if finalization failed.
- Kept compatible subtitles as sidecar files when the live container could not embed them, and respected separate-track output when starting live pipe mux.

### Naming and metadata

- Added a dedicated naming template and preview for extras and clips, preserving season information and avoiding repeated title prefixes.
- Kept episode and extra details in import labels and used the full extra or event title in NFO metadata.

## [2.8.3] - 2026-12-05

### Transfers and notifications

- Added Transfers & history with active downloads, persistent history, and actions to open the output folder, copy its path, or inspect media information.
- Added configurable remote alerts for Telegram, Discord, Bark, ntfy, and HTTPS webhooks.
- Added live speed controls for active downloads and quick actions for common errors.

### Tracks, files, and storage

- Added reusable track presets, estimated selection sizes, and keyboard jumps between video, audio, and subtitles.
- Added configurable naming for sports events and live recordings, plus an optional frame-rate tag.
- Added optional media-library NFO and artwork exports, a disk-space warning, and cleanup for idle download caches.

### Home and appearance

- Added service pinning and improved the layouts of transfer, settings, and notification screens.

## [2.8.2] - 2026-12-04

### HLS downloads and JSON manifests

- Resolved the main asset from a child HLS playlist or a manifest hint when the original URL did not identify it.
- Kept explicitly selected post-roll segments on video tracks without changing audio or subtitle selection.
- Preserved HLS asset hints when exporting and re-importing JSON manifests.

### Playback cleanup

- Made terminal and scheduled delivery report completion, cancellation, or failure to service cleanup hooks.
- Treated a canceled transfer as a cancellation in the scheduler, even when the scheduler itself did not request the stop.

## [2.8.1] - 2026-12-03

### Downloads and playback

- Required a matching strong ETag before appending to an interrupted native HTTP transfer.
- Stopped HDR sample requests when a download was canceled.
- Fixed background download switching so the active view is parked before another task is restored.

### Setup and reliability

- Kept Firefox container and partitioned sessions out of ordinary cookie and local storage imports.
- Preserved the Windows scheduler launcher when Task Scheduler did not confirm deletion of the registered task.
- Added wheel and source archive checks that reject bundled test files.

## [2.8.0] - 2026-12-02

### Background downloads and scheduling

- Kept minimized downloads separate from new service sessions and corrected navigation when minimizing an imported download.
- Improved Upcoming Radar connection cleanup and documented provider URL prefilling and scheduled download progress.
- Improved scheduler launch commands on Windows and Linux, including paths with spaces.

### Setup and downloads

- Improved Firefox cookie import, VPN error reporting, and external service repository validation.
- Required HTTPS for remote Rust kernel downloads and kept the existing Rust 0.1.1 kernel.
- Improved post-download hook argument handling on Windows and refined HDR probing and live download cleanup.

## [2.7.9] - 2026-12-01

### Downloads and Rust

- Hardened CENC/CBCS decryption against invalid sample ranges and improved handling of fragmented MP4 data.
- Updated the optional Rust kernel to 0.1.1 and verified that replacement kernels load and expose a compatible API before installation.
- Validated HTTP byte-range responses and made interrupted transfers report cancellation instead of retryable failure.

### Scheduling, hooks, and setup

- Kept scheduler dry runs from changing run history or recovering interrupted jobs, and improved recovery from unreadable schedule files.
- Redacted signed URLs and sensitive values from errors passed to post-download hooks.
- Improved Rust installation status and restart guidance in Readiness.

## [2.7.8] - 2026-11-30

### Optional Rust decryption acceleration

- Added a Decrypter choice in Download behavior (`python` or `rust`) and a `--decrypter rust` CLI option powered by the optional `_unidl_crypto` PyO3/Rayon kernel for CENC/CBCS and BBTS decryption while keeping container and streaming orchestration in Python.
- Added Rust kernel status checks to Readiness and one-click installation in Tools & setup that downloads and SHA-256 verifies prebuilt 6-platform `abi3` binaries from GitHub Releases, falling back to local Cargo builds when source is available.

### Compiled services

- Added `abi3-py311` / `cp311-abi3` matching to the compiled-only service loader across standard CPython 3.11+ runtimes while rejecting incompatible free-threaded and non-CPython builds.
- Preferred exact ABI variants over `abi3` fallbacks when both are present and tightened extension suffix matching.

### Security, repositories, and interface

- Isolated post-download hook execution to a minimal non-secret environment so credentials, tokens, cookies, and DRM content keys are not inherited.
- Hardened external service repository URL redaction, error handling, and service discovery validation.
- Stabilized help and preview heights across Settings, Proxy Manager, and Service Manager screens to prevent vertical shifting while navigating.
- Updated interface translations and English and Simplified Chinese documentation.

## [2.7.7] - 2026-11-28

### Setup and connectivity

- Added Firefox cookie import, Git service repository management, and an external tool installer in Readiness.
- Added Proton VPN and Gluetun proxy options and an exit IP and timezone check.
- Strengthened validation for service packages, proxies, vaults, and configuration.

### Downloads and interface

- Added optional HDR probing and post-processing, post-download hooks, and more controls for track selection and output naming.
- Improved batch episode selection, resume paths, and settings screens.
- Updated themes, interface translations, and English and Simplified Chinese documentation.

### Service updates

- Added ABC iView API subtitles to the track picker and prepared selected captions for download.

## [2.7.6] - 2026-11-26

### Scheduled downloads

- Added one-time and recurring jobs by URL, content ID, or in-service search, with lookup dry runs, episode tracking, and retry windows for late releases.
- Added Upcoming Radar with configurable release calendars, poster previews, and scheduling from JustWatch results.
- Added optional `launchd`, `systemd --user`, and Windows Task Scheduler hosting for due jobs when the TUI is closed.

### Background downloads

- Added a background dock to minimize, monitor, and restore active downloads while continuing to browse.
- Queued scheduled jobs during foreground work and prevented the TUI and the OS scheduler from starting the same job twice.

### Fixes and documentation

- Strengthened resume validation when a media source changes.
- Refined interface navigation, layouts, and settings, and added a Simplified Chinese documentation set.

## [2.7.5] - 2026-11-25

### Startup and interface

- Improved startup validation when discovering and registering services.
- Fixed track selection in narrow windows and reduced unnecessary refreshes in large lists.
- Added a contextual shortcut guide and progress indicators for compatible terminals.
- Added more themes, compact layout controls, and colorblind-friendly status colors.

### Imports and batch queues

- Fixed multilingual titles and kept the selected import tied to the correct export file.
- Fixed reordering in long download queues and removed duplicate batch confirmation prompts.

### Authorization and downloads

- Added in-download reauthorization for live recordings and on-demand downloads in services that opt in, without returning to the service menu.
- Verified the selected tracks and media continuity before switching to a renewed source. Reused completed parts only when they still matched.
- Fixed resume validation for changed initialization segments and prevented muxing from overwriting a file created by another job.

## [2.7.4] - 2026-11-24

### Interface

- Fixed navigation, dialog layout, and shortcut conflicts, including shortcuts firing while typing into filters.
- Fixed pausing, resuming, and retrying downloads without discarding the remaining batch queue.
- Added confirmation before discarding unsaved edits or a nonempty import queue.

### Arabic on macOS

- Fixed Arabic text ordering and alignment in macOS Terminal so right-to-left text stayed inside buttons and borders.

### Live recording

- Fixed HLS live recording when the video input listed audio first or used a separate audio rendition.
- Fixed MKV recording when AAC codec information arrived in the first audio packets rather than in the playlist.

## [2.7.3] - 2026-11-24

### Interface and themes

- Fixed additional focus, sizing, redraw, navigation, input, and settings issues across the TUI.
- Added selectable theme accent colors and carried the choice through the interface and settings screens.

### Arabic interface

- Added Arabic UI localization with right-to-left-aware text layout and terminal rendering.

## [2.7.2] - 2026-11-23

### Interface

- Refined terminal layout, cell measurement, Unicode and right-to-left rendering, clipboard handling, Windows input, navigation, settings, overlays, logs, and status views.
- Fixed a range of focus, sizing, redraw, and interaction errors across the TUI.

### SABR/UMP delivery

- Improved stateful VOD continuation, media-range tracking, retries, redirects, session context, and completion checks for SABR/UMP streams.
- Preserved the existing live and legacy SABR paths while rejecting incomplete or ambiguous VOD responses clearly.

### Exports and settings

- Improved portable manifest/export handling, translated UI strings, and selection behavior for the updated interface.

## [2.7.1] - 2026-11-23

### JSON manifests

- Improved JSON manifest handling so typed track manifests are preserved through parsing, caching, and playback setup.

### Download behavior

- Moved Subtitle output into the Download behavior settings so subtitle embedding, sidecars, and skipping are configured together.

### MP4Box packaging

- Fixed MP4Box packaging and temporary-space handling for ordinary and 3D outputs while preserving selected track metadata.

### Services

- Updated the published GoPlay and SBS service integrations.

## [2.7.0] - 2026-11-21

### Audio/video sync

- Fixed cumulative audio drift on multi-period DASH sources that declare bounded AAC sections. Trimmed each section to its declared playback window without re-encoding so preroll and padding no longer shifted the next period.
- Kept the existing behavior for unmarked streams, live recordings, and partial segment downloads.

## [2.6.9] - 2026-11-21

### Multi-period DASH

- Fixed continuous tracks being split when floating-point rounding put a period boundary just outside the one-millisecond tolerance. Kept real gaps and overlaps separate.

### Subtitles

- Aligned fragmented WebVTT and TTML cues to each DASH period's timing and bounds, even when earlier periods were filtered out.
- Prevented duplicate subtitle offsets during muxing and preserved subtitle alignment when resuming a download.

## [2.6.8] - 2026-11-20

### Storage paths

- Fixed default file locations on Windows. When there was no local configuration, the public package resolved bundled defaults relative to the expected local configuration rather than the installation directory.
- Made Home and Readiness show the effective download destination and configuration path. Kept existing local settings and files in place.

### Cookie diagnostics

- Reported malformed Netscape cookie exports with specific reasons and line numbers where possible, without exposing cookie values.

### Services

- Added ARD Mediathek and ZDF Mediathek.
- Updated france.tv, mewatch, ORF ON, TF1+, and VRT MAX.

## [2.6.7] - 2026-11-18

### Shutdown and interface

- Fixed terminal exit leaving UniDL running when downloads or service requests were stalled. Interrupted active reads during cancellation and gave workers a bounded cleanup window.
- Fixed a crash when an input was removed before it received focus.
- Isolated missing dependencies and broken manifests from application startup. Prevented damaged compiled services from falling back to adjacent source files.

### Download networking

- Made native downloads use the configured proxy and connect directly when download proxying was disabled.
- Isolated connection pools per task so finishing one download no longer interrupted another.
- Dropped credentials and custom sensitive headers on cross-origin redirects while retaining standard headers such as Range.

### Services

- Added 7plus, 9Now, and ICI TOU.TV to the public release.
- Updated BBC iPlayer and CBC Gem sign-in, browsing, and playback handling.

### Packaging

- Built and audited the wheel and source distribution from an exact Git release tag.
- Kept the working configuration out of Git and packages and added a separate `unidl.example.yaml`.

## [2.6.6] - 2026-11-18

### Embedded captions

- Added text extraction for CEA-608 CC1 carried in AVC/HEVC SEI when a separate c608 track was unavailable. Kept the selected channel and original timing without decoding video frames or substituting another caption service.
- Fixed embedded-caption progress to show waiting for video, extraction, completion, or a skipped track without counting the carrier video transfer twice.

### Services

- Added MUBI, TVNZ+, Tubi, and SBS On Demand.
- Updated Channel 4, Channel 5, and ITV with TV-code sign-in and playback changes. Added PlayReady and selectable external subtitles for Channel 4.
- Updated Channel 5 to its Android TV catalogue and refreshed live channel schedules and episode links.
- Refreshed The CW, france.tv, GoPlay, U, and VRT MAX integrations.

## [2.6.5] - 2026-11-17

### HLS key detection

- Used KIDs from the selected HLS media playlist for key checks and retained the master-playlist KID only as a fallback when the encrypted rendition did not declare its own.

### Proxy isolation

- Scoped downloader proxy settings to the current operation and its workers and subprocesses, without changing the application's environment.

### External subtitles

- Skipped media KID and size probes for clear subtitle tracks, stopped interpreting subtitle text as a redirect, and excluded subtitle inputs from VVC muxer detection.

### CEA-708 captions

- Added extraction of selected CEA-708 services from AVC/HEVC video on demand using CCExtractor, FFmpeg, and ffprobe. Preserved other successful tracks when a selected caption service produced no cues.
- Documented tool requirements and the limits on live and original-track output.

### HLS disk usage

- Reduced temporary disk usage for multi-section HLS fMP4 video on demand by avoiding a redundant full-track copy and cleaning up temporary decryption and timestamp files.
- Preserved the original sections for retry or resume and retained explicitly requested temporary files.

## [2.6.4] - 2026-11-17

### Subtitle output choices

- Added Subtitle output globally and per service, with choices to embed selected subtitles, keep external sidecars beside muxed audio/video, or skip subtitles; retained embedded output as the default.
- Carried the choice through download policies, saved commands and portable exports/imports, including service inheritance and playback overrides.
- Kept external subtitle files out of the audio/video mux and protected them during normal cleanup; applied the setting to downloaded subtitle tracks and service-provided imports.

### Service updates

- Updated existing ABC iView, Channel 4, Channel 5, The CW, france.tv, GoPlay, ITV, JustWatch TV, mewatch, NRK, ORF, TF1, U and VRT MAX integrations.
- Improved service-owned catalogue navigation and return paths, and carried available chapters and artwork into the shared metadata and attachment workflow.
- Expanded ABC iView catalogue and sign-in handling while preserving the existing public service identifiers.

## [2.6.3] - 2026-11-14

### Audio metadata

- Carried the selected audio language and name into standalone files created from muxed A/V sources.
- Used ISO-639-2 language codes for MP4/M4A-family outputs and normalized BCP-47 tags for other containers, falling back to und when the source does not provide a recognized language.
- Kept source-container metadata out of projected audio files so the extracted track receives the selected Core metadata rather than the parent video metadata.

### Shared manifest logs

- Preserved complete signed manifest URLs when copying a diagnostic log, including URLs wrapped across terminal rows, while continuing to mask credentials on non-manifest lines.
- Joined visual line wraps back into one logical log entry during selection so copied manifests do not contain inserted newlines or trailing layout spaces.
- Updated the share notification and documentation to describe the retained manifest URL and masked credential behavior.

## [2.6.2] - 2026-11-12

### MP4Box muxer

- Added MP4Box (MP4) to the muxer setting and command-line choices for ordinary video, audio and subtitle delivery, with optional dependency guidance and an early missing-tool check.
- Preserved selected tracks, language/name metadata, default audio/subtitle choices, forced subtitles and chapters; converted standalone VTT/ASS/TTML subtitles to MP4-compatible text without modifying source files.

### Correct 3D output

- Routed selected 3D VOD to MP4Box and MP4 to retain native MV-HEVC stereo metadata, while keeping No mux authoritative and live pipe recording on FFmpeg.
- Joined fragmented stereo sections with their original mono/stereo sample descriptions, remapped fragment indexes and relative offsets, and streamed media payloads unchanged after existing decryption and timing corrections.
- Validated associated stereo and Dolby Vision configurations before publishing the final output and reported unsupported layouts or incomplete old track checkpoints explicitly instead of silently falling back to 2D.

### Safe output handling

- Used MP4Box's preserving flat ISO import and same-filesystem temporary outputs to avoid a full-sized interleaving copy, keep source tracks intact and preserve existing outputs on failure.
- Documented GPAC/MP4Box and FFprobe requirements, compatible 3D playback and flat MP4's non-fast-start layout.

## [2.6.1] - 2026-11-12

### 3D track recognition

- Recognized explicit HLS stereoscopic layouts and Dolby Vision Profile 20 declarations, and accepted an explicit 3D flag from services and JSON video tracks without guessing from titles, URLs, frame rates or stereo audio.
- Kept 3D independent from HDR and Dolby Vision, retained distinct 2D/3D presentations during track merging and selection, and prevented audio projections from inheriting the video badge.

### Track display and exports

- Added a separately colored 3D badge to the track picker and download details, and included it in actual-video and progress labels across light and dark themes.
- Preserved the 3D flag and video layout through exports, imports and media-playlist snapshots without expanding segment tables or adding media probes.

### Release naming

- Added the optional three_d release-template field and appended 3D after the picture-range tag in the default layout, including saved copies of the previous default.
- Based the tag on the final selected video tracks while preserving custom template placement or omission, and documented the metadata and naming behavior.

## [2.6.0] - 2026-11-11

### Live-recording audio

- Fixed real-time MKV recording of HLS transport streams with embedded AAC, including extensionless media URLs, by allowing the audio configuration to update the container header.
- Kept real-time pipe muxing, short clusters, packet flushing and stream-copy output without switching to a separate post-recording remux; preserved existing behavior for fragmented MP4 and other formats.

### Episode folder naming

- Added a series-level release year for episode folder templates so seasons spanning calendar years stayed under one series directory, with the episode year retained as a fallback.
- Preserved the series year in exports and imports without changing episode filename year fields, and documented the service and folder-template contract.

### BBTS decryption performance

- Accelerated BBTS postprocessing with native byte searches, bounded 64 KiB counter-mask batches, batched AES/XOR and adjacent TS packet writes.
- Preserved reference-compatible sparse cipher scheduling, final blocks, NAL boundaries, clear lead and per-PES key changes, including the cryptography-only fallback, without changing other decryption paths.

## [2.5.9] - 2026-11-04

### Embedded HLS closed captions

- Recognized HLS CLOSED-CAPTIONS declarations without a subtitle URI and exposed them as CC · Embedded tracks with their declared language and channel, using the shared subtitle selector without probing video segments while listing tracks.
- Bound selected captions to a video from the same master/caption group, reusing the selected video or a lowest-bandwidth temporary carrier and keeping carrier licensing scoped to that dependency rather than the entire ladder.
- Added FFmpeg/ffprobe-based extraction for VOD MP4 c608 CC1 and CC3, with explicit unsupported errors for other channels, CEA-708 services, live recording and captions carried only in video SEI/TS.

### Caption delivery and exports

- Preserved caption tracks and their timescales through section finalization, decryption and repacking, using caption-only temporary containers and normalized empty c608 placeholders without decoding video or allocating a video-sized conversion buffer.
- Applied normal subtitle format/default selection, kept subtitle-only downloads free of temporary video outputs and avoided duplicate embedded subtitles in the final mux; No mux retained original captions in a caption-only MOV rather than decoded single-channel text.
- Retained caption declarations and carrier relationships in reference/media-playlist exports without expanded segment lists, and included channel/carrier identity in resume checkpoints to prevent incorrect output reuse.

## [2.5.8] - 2026-11-04

### Dynamic-range tags and naming

- Added EDR and HDRVivid release-name tags and normalized explicit HDR Vivid/CUVA HDR labels across DASH, HLS, ISM and JSON manifests.
- Added HDR Vivid to dynamic-range selection without treating it as ordinary HDR10, HLG or SDR, while retaining other explicitly identified HDR formats.
- Stopped inferring AAC or another audio codec from a muxed-audio flag alone; embedded audio naming used only recognized declared codecs.

### Multi-period DASH continuity

- Matched compatible tracks across consecutive static DASH periods even when adaptation and representation IDs changed, while retaining language variants, roles, labels, accessibility, audio properties and video format distinctions.
- Aligned same-format quality ladders by bitrate rank rather than XML order, preserved same-period duplicates and kept incompatible tracks, changed ladder sizes, missing middle periods and explicit timing gaps separate.
- Inferred omitted static period timing and retained every included initialization segment, timeline, clear/encrypted transition and rotated KID without changing live identity or adding media probes.

### Selected-track DRM scope

- Retained each merged DASH track's period-local adaptation and representation identities for selected-track Widevine and PlayReady initialization-data extraction.
- Kept later selected periods in scope without including unrelated renditions merely because they shared a KID, and preserved existing missing-key validation.

## [2.5.7] - 2026-11-01

### Redesigned Add keys

- Rebuilt the Add keys layout with side-by-side service/title fields on wide terminals, stacked fields on narrow terminals and a scrollable editor while keeping destination and action controls available.
- Collapsed selected-service suggestions, fitted service labels to terminal width and brought validation/conflict details into view, preserving explicit review and replacement confirmation.

### Cross-file import queue

- Added a Mixed download queue entry to Import for selecting titles across export files, services and media types, reviewing their order and moving or removing items before serial download.
- Preserved each source's keys, manifests, settings, selection and delivery context, retaining installed-service hooks for native exports and generic delivery for unmatched or third-party sources without merging export files.
- Kept per-title failures and retry contexts separate, returned Back to the queue builder with its order intact and added responsive controls, localized labels and workflow documentation.

### Audio and subtitle language tags

- Normalized provider language labels and legacy aliases at the mux metadata boundary, including Mandarin and Cantonese labels, while preserving valid regional, script, variant and private-use tags.
- Applied the same handling to downloaded and imported audio/subtitles, default-track metadata and FFmpeg output without changing source labels, exports or automatic selection.
- Used und for unknown or malformed output labels and retried only language options explicitly rejected by mkvmerge's registry, without hiding other mux failures, switching muxers or redownloading media.

## [2.5.6] - 2026-10-31

### Download memory usage

- Replaced whole-file Python buffers in MP4 timestamp/section finalization and timing/KID probes with read-only mappings and small edited metadata pages, avoiding file-sized copy-on-write reservations on Windows.
- Published metadata edits through bounded 8 MiB copies and atomic temporary outputs, preserving media payloads, linked checkpoints and existing destinations on failure and skipping unchanged in-place rewrites.
- Kept timing calculations and decryption policy unchanged and documented operating-system file caching, metadata-dependent working memory and hard-linked disk usage.

### HLS audio/video alignment

- Matched Apple-hosted VOD video, audio and subtitles to an explicit, unambiguous playback asset identity instead of relying on programme numbers that differ between localized renditions, preventing unrelated bumpers or assets from shifting alignment.
- Applied matching to populated and imported segment lists before checkpoint lookup, refreshed duration, size and complete KID inventories, and preserved complete initialization groups and same-asset localized credits without extra requests or artificial timing offsets.
- Prevented asset-filtered tracks from adopting older URL-only numbered-fragment caches with shifted indexes, while preserving existing cache files, unmatched tracks, legacy programme matching and live-recording behavior.

## [2.5.5] - 2026-10-30

### Track language selection

- Matched primary language requests across their variants while keeping explicit regions, scripts and provider suffixes exact, with case, underscore and ISO-639 alias normalization.
- Ranked each requested audio or subtitle variant separately for Best selection and retained full language tags for original-track groups and subtitle selection without a language filter, without falling back to an unrequested region.

### HLS section decryption

- Passed each HLS initialization section its own playlist KIDs so zero-default initialization metadata could use an unambiguous section key instead of the whole track's key list.
- Preserved real initialization and fragment KIDs, missing-key validation and retry reuse, without extra media or licence requests or changes to single-init, DASH/ISM and live decryption paths.

### MP4 section finalization

- Normalized only validated all-zero clear c608 caption placeholders into same-size padding before section concatenation, leaving protected captions and audio/video payloads unchanged.
- Excluded only confirmed incompatible, same-asset trailing Apple HLS credit sections after checking actual codec, dimensions and available colour metadata, while retaining compatible, unknown and ordinary programme sections.
- Made section concatenation reject fatal demuxing errors and publish only a successful nonempty temporary output, preserving existing finished files and removing partial output on failure.

## [2.5.4] - 2026-10-29

### Download retries and recovery

- Applied each request's timeout to reused HTTP/1 sockets as well as connection objects, preventing short probes from imposing their deadline on later media transfers and discarding closed pooled sockets safely.
- Prevented a cohort of in-flight failures from repeatedly reducing the same origin's concurrency, used milder bounded backoff for transport interruptions and stronger backoff for HTTP 429/retryable server errors, and restored concurrency progressively within the configured worker budget.
- Kept stale successes from cancelling a newer cooldown, retained cancellation while waiting for host slots, and left authentication and rejected-Range errors outside host-wide adaptive throttling.
- Added optional task-log diagnostics for origin-level limits, failure classes, backoff and recovery without signed paths, queries, headers, raw error payloads or extra network probes.

### Smooth Streaming Atmos

- Recognized explicit HasAtmos=true/1 declarations on E-AC-3 ISM audio, honoring QualityLevel overrides of StreamIndex defaults, including false/0 overrides.
- Carried Atmos identification into track display, audio-profile selection, release naming and native source replay without fetching media fragments or guessing from bitrate, channel count or track names.

## [2.5.3] - 2026-10-28

### Windows clipboard

- Fixed copying Unicode text on Windows through native clipboard APIs with pointer-sized handles, an owned clipboard window and bounded retries, without requiring PowerShell or terminal clipboard support.
- Unified copy-result handling across mouse selection, commands, paths, keys, links and logs; showed success only after a confirmed native write and warned when terminal-only copying could not be confirmed.
- Preserved the application-local clipboard fallback and native macOS/Linux clipboard tools, without crashing the interface on copy failures.

### Temporary disk usage

- Removed redundant VOD download parts before whole-file decryption when later processing no longer needed them, reducing temporary storage carried into decryption and muxing.
- Validated the assembled track and atomically removed its checkpoint's fragment dependencies before cleanup, preserving retries without redownloading after decryption failure and reducing older checkpoints on retry.
- Retained inputs needed for fragment decryption, section/timestamp processing and live recording, honored temporary-file retention settings, and documented filesystem and processing conditions that could still require additional space.

### Service subtitles and episodes

- Added Fawesome TV and FilmRise API subtitles to the shared track picker and selected-sidecar download/mux flow, retaining subtitle format metadata.
- Added bounded, deduplicated season-episode pagination for both services so longer seasons no longer stopped at the first page.

## [2.5.2] - 2026-10-27

### Muxed audio/video separation

- Added service-opted-in separation of finite muxed sources into independently selectable video and audio tracks, using lossless extraction after a shared source download and preserving source identities and per-output resume checkpoints.
- Kept the policy off by default and retained it in commands and exports without expanded segment lists; supported clear and HLS AES-128 VOD while leaving live recording unchanged and explicitly rejecting unsupported sample-encrypted separation.

### Vault write targets

- Fixed All available write targets being treated as disabled, including live key rotation, while preserving remote safety switches, explicit empty selections and disabled/read-only exclusions.
- Preserved verification policy and avoided uploading cached or historical keys merely because write targets changed.

### Home search and return navigation

- Added explicit service-search candidates when title keywords were prefixed or suffixed with a registered searchable service's complete name, ID, alias or tag, preserving keyword case and requiring candidate confirmation.
- Preferred the longest matching service name and kept ambiguous candidates separate, without changing explicit-mode routing, automatic URL/export/key precedence or remembered service scopes.
- Preserved known readiness/import status and same-query local search results during background refreshes, avoided rebuilding unchanged lists, and discarded stale results after query or source changes.

## [2.5.1] - 2026-10-26

### Scrollable panels

- Added a small, clickable ▼ to track selection, selected-track details, batch queues and logs when more content remained below, without reserving another content row or changing selections.
- Hid the control at the end of each panel; clicking it in a log cleared only that log's text selection and resumed following new messages.

### API subtitle progress

- Opened the download frame before selected API subtitle preparation and retained completed subtitle rows alongside native video/audio progress.
- Displayed active, unknown progress for legacy subtitle hooks and measured byte progress for services using the optional prepare_download_with_progress hook, without adding requests or replacing existing transport and conversion behavior.
- Marked subtitles complete only after a nonempty prepared file was registered for muxing, kept failed or cancelled preparation from appearing successful, and left command, list and export modes free of sidecar downloads.

### Home settings search

- Included manager-owned actions and settings in the search-first Home, using page labels, aliases, descriptions and stable keys with localized and English-name matching and no duplicate results.
- Ranked exact names and keys ahead of description-only matches, and opened the owning manager with the matching row highlighted without executing its action; Back preserved the Home query, mode and selection.

### Windows process cleanup

- Fixed the missing signal.SIGKILL error on Windows by using native subprocess termination and kill operations while preserving POSIX process-group signals.
- Kept timeout, cancellation and interrupted probe/mux errors intact during bounded child cleanup, and retained ownership of children that still needed a shutdown retry.

## [2.5.0] - 2026-10-25

### New search-first Home

- Introduced an optional new Home with one search bar, Auto routing and explicit modes for services, export files, local vault keys, settings, JustWatch, service searches and links. Enabled it through Settings → Interface & diagnostics → Beta interface while retaining the classic service-list Home as the default.
- Added slash commands, independent service scopes for search and direct opening, and configurable Auto result categories without disabling explicit modes.
- Kept typing local with background export indexing and debounced vault lookup; remote searches, service requests, key writes and downloads still required explicit actions, and ambiguous links or services required a choice.
- Added localized, theme-aware category labels, responsive search alignment, fitted mouse/keyboard selectors and input clearing, while preserving modes, queries and result selections on Back.
- Documented the new Home, its result-category controls, export imports, key search and navigation workflows.

### Export filenames

- Named batch exports for the series and timestamp instead of the first episode, promoted automatically named single exports when a batch formed, and preserved each entry's release name and explicit custom paths.
- Avoided same-second filename collisions and kept the original export intact if batch promotion failed.

### Vault lookup reporting

- Reported complete and partial hits, misses and lookup failures separately for each queried local or remote vault, using counts of the keys still missing at that step.
- Named only vaults that actually supplied keys in all-cached summaries, without adding requests or changing lookup order, backfill or licence fallback.

## [2.4.9] - 2026-10-24

### Original-track output

- Added No mux (original tracks) to save selected tracks as separate final files after normal segment joining and decryption, preserving source audio codecs and subtitle formats and styling.
- Integrated original-track output with batches, live recording and saved commands, including selected API subtitles and prepared local sidecars, while bypassing conversions, repacking, Hybrid assembly and final-container metadata.
- Preserved raw AAC, AC-3 and E-AC-3 filename extensions and kept default Auto output and the older --no-mux flag unchanged.

### Resource management

- Fixed the confirmation-dialog crash when deleting vault or remote CDM definitions while preserving confirmation and cancellation behavior.

## [2.4.8] - 2026-10-23

### Content-key verification

- Added optional, default-off content-key verification before downloading final selected encrypted VOD tracks, with global settings, per-service overrides and a standalone --verify-keys option.
- Used bounded encrypted samples and actual decoding, skipped live and export/command-only operations, and treated unsupported or inconclusive samples as warnings rather than invalid keys.
- Tried alternative enabled vault candidates after confirmed failures, then used the configured service/CDM once without repeated licensing or changing the playback profile.
- Deferred verification-mode vault writes and local backfill until successful checks, preserving write policies without deleting records or synchronizing vaults.

### Portable export filenames

- Rebuilt imported release names from final selected quality, codecs, audio channels and dynamic range instead of retaining the export's original track suffix.
- Preserved the exact title base in new exports for custom naming templates while keeping older conventional names compatible.

## [2.4.7] - 2026-10-22

### MP4 encryption detection

- Read encryption metadata at actual ISO-BMFF box boundaries and container hierarchies instead of matching box names inside media, codec configuration or unknown leaf payloads.
- Corrected stale encrypted-audio metadata only when a complete fragmented MP4 explicitly proved the audio was clear, removing stale track and segment KIDs and skipping unnecessary decryption without extra network requests or media copies.
- Preserved genuine encryption checks and treated missing KIDs, null placeholders and incomplete or unsupported metadata as insufficient evidence of clear audio.

## [2.4.6] - 2026-10-20

### Striped audio and filenames

- Added complete-file BF_CBC_STRIPE decoding and routed JSON audio through transport decoding instead of MP4 sample decryption.
- Preserved FLAC extensions in output filenames and naming templates.

### Compressed MP4 initialization

- Expanded validated gzip-compressed standalone MP4 initialization headers during assembly while preserving media segments and original download parts.
- Normalized older completed audio checkpoints for mux retries without downloading them again, with bounded expansion and temporary-file cleanup.

### Back navigation

- Restored one-press Back from the service home after earlier job failures while retaining their outcomes and logs.

## [2.4.5] - 2026-10-19

### KID extraction

- Ignored all-zero placeholder KIDs in protected MP4 initialization metadata so they no longer created an extra content-key requirement.
- Preserved validation and errors for genuinely missing content keys.

## [2.4.4] - 2026-10-19

### License policy

- Added an explicit License action choice for Before, After and service-declared Custom workflows, preserving legacy settings and global/service override precedence.
- Scoped post-selection licensing to selected encrypted tracks across DASH, HLS and ISM, improved distinct Widevine PSSH coverage and PlayReady representation matching, and kept license transport service-owned.
- Added explicit Custom-license declarations for compiled service manifests without inferring support from filenames or hook overrides.

### Back navigation

- Forwarded answers and navigation exceptions through shared search flows so Back restored the immediate parent page and closed child flows correctly.
- Documented one-level return behavior for results, failures, batches and overlays.

### Track languages

- Displayed full language names with explicit country or region names using offline data, while preserving original tags and filtering behavior.
- Added additive original-language audio and subtitle selection, including mixed rules such as original,en without duplicate language-group selection.

### Interface language

- Added German (Deutsch), including regional system-locale aliases, settings labels and application messages.

## [2.4.3] - 2026-10-17

### Track information

- Highlighted the Original badge on audio and subtitle rows consistently in track selection and download details, with separate dark and light theme colours.
- Displayed full country or region names alongside explicit language tags and unambiguous matching locale metadata, without changing language filters, mux metadata or filenames.

### Portable exports

- Preserved requested and returned profile labels, source associations and the complete independent subtitle inventory, including unselected languages, subtitle kinds, original flags and request headers.
- Restored portable subtitle sources for generic imports while allowing installed services to retain their custom sidecar hooks without duplicate tracks.
- Fixed JSON source detection when a generated document contained embedded manifest markup.

### Download progress

- Distinguished completed transfers from completed processing and displayed audio transcoding or remuxing progress with processed time, speed and available percentage and ETA.
- Kept processing status visible ahead of long filenames and hid the audio artwork rail in narrow download windows to preserve progress space.

## [2.4.2] - 2026-10-16

### Advanced paths

- Displayed full read-only runtime paths and the running installation's service directory, with folder-opening actions that left configuration and existing files unchanged.

### Back navigation

- Fixed returning from saved commands, exports and track-only results so the preceding prompt was restored without racing screen teardown or replaying completed work.

### Batch downloads

- Added clickable details for completed, active, failed and queued titles, with selected tracks, output paths, timing and explicit retry controls.
- Prevented preparation and licence failures from leaving a batch waiting on a hidden question, and made cancellation dismiss pending download prompts without dismissing service or login prompts.
- Stabilized queue rows and kept track-selection space available when the terminal was resized or a later title refreshed its details.

### Attachments

- Separated attachment previews and metadata from automatic attachment-file downloads with a default-on output setting, and kept attachment failures from failing completed media downloads.

## [2.4.1] - 2026-10-16

### Track selection

- Preferred ordinary dialogue audio before bitrate ranking within the selected language and codec filters, while keeping enhanced dialogue, commentary and audio description available through explicit selection and All mode.
- Applied the same ordinary-audio preference when choosing the default mux audio track.

### Manifest and export size

- Reduced generated JSON manifest and export sizes by preserving original source manifests and request context instead of expanded segment snapshots.
- Added export format 3 with backward-compatible reading of formats 1 and 2, including merged source profiles and legacy imports.
- Added bounded JSON generation and atomic export writes that reported oversized or incomplete sources without silently dropping tracks or replacing a valid export.

### Documentation

- Clarified audio-role selection, source-based manifests, export compatibility and file-size limits.

## [2.4.0] - 2026-10-15

### Subtitles

- Improved ASS/SSA input detection, preserved subtitle extensions and styles, and handled valid empty subtitle documents without unnecessary conversion warnings.

### macOS audio

- Added a validated AudioToolbox decoder path for xHE-AAC transcoding on macOS while leaving stream-copy output and other platforms unchanged.

### Decryption performance

- Accelerated fragmented MP4 audio/video decryption range lookups and added progress reporting for whole-file CENC processing.

### Resume and file cleanup

- Added verified checkpoints for completed download, decryption and processing stages so retries could reuse prepared tracks after cancellation or mux failure.
- Kept valid resume checkpoints separate from failed intermediate files and deferred cache cleanup until successful output commit.

## [2.3.9] - 2026-10-14

### QR sign-in

- Improved QR image clarity, preserved provider-supplied codes and added an image-opening fallback for compact terminals.

### Live recording

- Made Back finish and save live recordings normally, while Quit and failed finalization preserved already captured media without starting extra processing.

### PlayReady licensing

- Restricted License after final track selection to selected encrypted DASH tracks for both local and remote PlayReady CDMs, without changing full-manifest mode.

### Video bitrate

- Added independent per-service actual video bitrate controls with global inheritance and selected-track probing.

### Batch cancellation

- Fixed paused batch cancellation stalls by releasing pause state and moving socket and process cleanup off the interface thread.

## [2.3.8] - 2026-10-13

### Download reliability

- Isolated each title's intermediate files and cleaned failed or cancelled outputs without removing resumable segment caches.
- Added optional episode-folder layouts under the service download directory while preserving the existing flat layout by default.

### Track selection and search

- Made rebuilt and equivalent tracks map one-to-one during automatic selection and manual track-picker recovery.
- Aligned Search page status information with its heading while keeping the home status row centered.

### Services

- Added ITVX, Channel 4, Channel 5, Eternal Family, KVIFF.TV and DAFilms to the public service set.

## [2.3.7] - 2026-10-11

### Batch downloads

- Added optional fixed or random delays between automatically queued titles, with responsive pause, resume and cancellation controls.

### Metadata windows

- Added clickable Previous/Next controls to attachment, chapter and lyrics windows alongside keyboard navigation, including compact layouts for short terminals.

### Default subtitles

- Added a default subtitle language preference for muxed output, including selected-track matching, sidecar subtitles, fallback notices and import/export persistence.

## [2.3.6] - 2026-10-09

### BBC playback

- Expanded BBC iPlayer playback and search to cover BBC Sounds audio, radio and podcast sources under the unified BBC service.

### Track selection and metadata

- Improved automatic track selection and back-navigation behavior while preserving the final selection constraints.
- Validated missing video colour metadata with a bounded init-segment probe and kept chapters, attachments and lyrics positioning aligned during delivery.

### File naming

- Updated filename generation to apply corrected media metadata consistently after probing and selection.

## [2.3.5] - 2026-10-08

### Interface language

- Added Italian (`it`), Japanese (`ja`), Korean (`ko`) and Russian (`ru`) as shipped interface catalogues alongside English, Chinese, Spanish, French and Portuguese.
- Language names in the interface-language picker now follow the current interface language.

### Local key vault

- Accepted both canonical and little-endian PlayReady KID spellings during local vault lookup while keeping service-scoped matches preferred.

### Bitrate metadata

- Improved actual video bitrate sampling by distributing probes across the presentation and rejecting unreliable measurements.

## [2.3.4] - 2026-10-08

### Default audio

- Added a separate default-audio preference for muxed output, including language and original-audio matching, batch-safe fallback, export persistence and container capability reporting.

### Subtitle conversion

- Improved subtitle conversion for SRT, WebVTT, ASS and TTML/fragmented-MP4 sources while preserving supported cue positioning, styling and document metadata.

## [2.3.3] - 2026-10-07

### Windows progress

- Fixed download progress cards that could remain empty in narrow Windows terminals, including Python 3.14 environments.

### Track selection

- Added detailed language, codec, audio-profile, channel, subtitle-type and quality selection controls with safe manual picker recovery.
- Documented the track-selection filters, ranking behavior and manual fallback in the new track-selection guide.

## [2.3.2] - 2026-10-06

### Windows paths

- Hardened nested temporary, resume, decryption, subtitle, live-pipe and post-processing paths so derived filenames stay within the Windows legacy path limit.

### Windows live recording

- Added native Windows named-pipe support for real-time FFmpeg audio/video muxing while preserving the existing POSIX FIFO path on macOS and Linux.

### Track selection

- Added hard audio codec/profile/channel, subtitle-kind, language and best/worst quality filters, with manual Track Picker recovery when no automatic combination matches.

## [2.3.1] - 2026-10-05

### Windows paths

- Shortened Windows output and temporary paths when legacy path limits would otherwise cause `WinError 206` during download, post-processing, or cleanup.

### Service diagnostics

- Allowed service authors to disable persisted Debug/API diagnostics with `DEBUG_LOGGING = False` while keeping the user-visible TUI notice.

### Service registration

- Preserved registered services across temporary discovery failures and recovered registrations cleared by older startup logic.

### Terminal status

- Centered the status information row across the available terminal width.

## [2.3.0] - 2026-10-04

### Service discovery

- Discovered service code installed through pip, source checkouts, and user service folders so registered services are available without an extra `uv sync` step.

### Track metadata

- Kept clear DASH/ISM audio tracks from being marked as encrypted when only the video requires DRM.

### Terminal layout

- Corrected terminal cell widths for Thai and other combining characters so translated labels and track details remain aligned.

## [2.2.9] - 2026-10-03

### Windows input and paste

- Fixed Windows Terminal account-field paste events so copied credentials are
  inserted into the focused field.
- Preserved printable Unicode characters such as `@` while ignoring modifier
  and synthetic control records that could incorrectly open Settings.

### Filename formats

- Added selectable dot, space and hyphen filename styles under **Files & naming**
  while keeping custom title and release templates available.

## [2.2.8] - 2026-10-02

### Batch track selection

- Expanded queued video track pickers into the available terminal space and hid
  stale delivery panels, keeping later batches selectable in short windows.

### Windows console input

- Stabilized Windows console input mode and mouse reporting, including recovery
  when the host resets the mode and cleanup of pending reports on exit.

### Selected-track KIDs

- Reported KIDs from the selected rendition and initialization data so Core,
  the delivery screen and the native downloader show the same key identity.

### Windows temporary paths

- Bounded temporary directory and section names to avoid legacy Windows path
  length failures while retaining resume identity through stable digests.

## [2.2.7] - 2026-10-01

### CDM identity

- Displayed the selected CDM's authoritative security level and Widevine system
  ID in the service identity row when the device provides those values.

### Windows Terminal compatibility

- Disabled incompatible Kitty keyboard negotiation on Windows and kept the TUI
  on a reliable 256-colour path, restoring mouse input and Ctrl+S settings access
  on affected Windows Terminal and Python 3.14 installations.

## [2.2.6] - 2026-09-30

### Live recording

- Fixed Pluto TV live Matroska recording when independent HLS AAC audio needs
  to be probed before FFmpeg writes the output header.

### HDR metadata

- Detected HDR10+ and related video-range markers from DASH media BaseURL
  metadata when adaptation-level fields are absent.

### BBC iPlayer and dependencies

- Kept BBC iPlayer subtitle sidecars in their provider format without requiring
  the optional external subtitle helper.
- Updated the MonaLisa DRM and HTTP SOCKS dependency metadata and lockfile.

## [2.2.5] - 2026-09-29

### HLS audio decryption

- Corrected clear Apple HLS audio fragments that contain ordinary `roll`
  sample groups, while retaining strict handling for encrypted CBCS/CENC data.

### Subtitle handling

- Treated valid empty WebVTT, TTML and SRT sidecars as tracks with no cues
  instead of reporting a misleading ffmpeg conversion failure.

### Local binaries

- Added project-level `binaries/` lookup as a fallback after the operating
  system `PATH`, without overriding system-installed tools.

## [2.2.4] - 2026-09-28

### Audio and clear-track metadata

- Preserved Amazon E-AC-3/AC-3 5.1 channel metadata when a generic MP4 init
  field reports stereo.
- Prevented clear audio tracks with provider bookkeeping KIDs from being
  labelled as encrypted CENC tracks.

### Export and vault handling

- Reduced native export size by omitting unused service-private title payloads
  while keeping older exports readable.
- Queried remote key vaults using both canonical and PlayReady byte-order KID
  aliases.

### Dependencies

- Updated the public dependency and lock metadata for the current service
  integrations.

## [2.2.3] - 2026-09-27

### BBC iPlayer playback

- Updated BBC source profiles to UHD, FHD and HD while preserving compatibility
  with existing resolution settings.
- Added multi-source VOD selection, chapter metadata and shared subtitle
  references for BBC playback.

### DASH and HLS delivery

- Preserved the selected HLS rendition KID in exported downloader commands by
  requesting the matching media playlists when needed.
- Accepted explicitly clear fragmented MP4 tracks even when a provider marks
  their adaptation set as encrypted, while retaining strict CENC/CBCS handling
  for encrypted media.

## [2.2.2] - 2026-09-27

### Compiled service loading

- Improved source-free compiled service loading by discovering sibling native
  extensions and preserving canonical package namespaces for relative imports.

### DRM key vault matching

- Corrected vault key inventory handling when services declare authoritative KIDs
  even when selected stream rows are not marked encrypted.
- Allowed explicitly selected PSSH metadata to participate in selected-track
  licensing without reintroducing unrelated manifest KIDs.

## [2.2.1] - 2026-09-26

### Shared subtitle sidecars

- Added the generic `augment_tracks()` service hook for subtitle inventories
  returned by separate provider APIs.
- Added service-owned subtitle sidecars to the shared track picker and applied
  the shared `sub_langs` selection before `prepare_download()` fetches files for
  muxing.
- Included selected sidecar subtitle rows in command records and documented
  the service integration contract.

## [2.2.0] - 2026-09-26

### Fragmented media postprocessing

- Corrected timestamp restamping when one HLS/CMAF segment contains multiple
  MP4 fragments, preventing accumulated audio/video drift.

### Windows state storage

- Made settings, service registration, token, cookie and cache writes work on
  Windows where `os.fchmod` is unavailable.

## [2.1.9] - 2026-09-25

### Playback metadata

- Added optional actual video bitrate sampling for the selected video tracks.
- Corrected audio channel metadata from the selected MP4 initialization segment
  when a manifest reports a stale channel count.
- Refreshed the download details view after the metadata probes complete.

### Remote CDM and live recording

- Fixed PlayReady remote CDMs being omitted from service-level CDM choices when
  older configuration entries still declared `system: widevine`.
- Showed a stored-value hint when editing remote CDM and vault secrets without
  rendering the credentials themselves.
- Reduced live recording finalization space usage by releasing each full-size
  intermediate as soon as the next stage is verified, with recovery of the
  raw recording or a valid MP4 fallback when finalization fails.

## [2.1.8] - 2026-09-25

### Title attachments

- Added per-service poster, thumbnail and artwork attachments with optional TUI previews.
- Preserved attachment aspect ratios in native terminal image widgets with letterboxed rendering.
- Downloaded enabled attachments as separate files without muxing them into media.
- Added attachment metadata to native exports and imports.

## [2.1.7] - 2026-09-24

### Compiled-only service compatibility

- Added ABI- and platform-aware selection for services that ship several
  compiled-only variants in one package.
- Load the selected native service and API extensions under their canonical
  service namespace, preserving normal relative imports and isolating
  incompatible variants without blocking other services.
- Expanded compiled-service documentation with multi-variant packaging and
  compatibility guidance.

## [2.1.6] - 2026-09-24

### DRM and chapter compatibility

- Added a PlayReady KID-only PSSH fallback that builds the minimal WRMHEADER
  needed by licence services when a manifest omits a full PRO payload.
- Added `chapters_file` support to audio conversion, so chapter metadata can be
  embedded in MP3, M4A, FLAC and ALAC output as well as video containers.
- Kept chapter validation and automatic mux decisions consistent for selected
  audio and video tracks.

### Service loading and packaging

- Added ABI/platform-aware compiled-only service registration and readiness
  reporting without requiring private service source code in the release.
- Standardized the public release-note format and kept package metadata and
  documentation aligned with the shipped feature set.

## [2.1.5] - 2026-09-23

### Diagnostics and safer batch handling

- Added timestamped session and per-task debug diagnostics with task IDs,
  request/response metadata, bounded response previews and full tracebacks.
- Redact credentials, cookies and bearer tokens in diagnostics while retaining
  signed manifest URLs and content keys; record licence challenge/response
  payloads only when a licence exchange fails.
- Keep debug logging active when the TUI replaces the normal log callback and
  when downloads run concurrently.
- Opening a multi-title export from the Home input now opens the title chooser
  instead of silently starting the first entry.
- Document the debug log layout and sensitive-data policy.

## [2.1.4] - 2026-09-22

### Public readiness and documentation

- Classify readiness gaps as core (red), global capability (yellow), or
  optional enhancement (blue); fully ready installations are green.
- Include CDM devices and Dolby Vision Hybrid tools in the readiness report,
  with status translations in all six interface languages.
- Document the dependency tiers and explain which capabilities are required
  for the base application, DRM playback, or optional enhancements.
- Replace unpublished service implementation examples, internal service
  names, and device-specific paths with public-package references and portable
  placeholders.
- Refresh the public installation, configuration, vault, troubleshooting, and
  downloader documentation to match the released package.

## [2.1.3] - 2026-09-22

### Shared exports and public downloader scope

- Added the shared mediaexport v1 reader and generic third-party import path.
- Kept imported exports isolated from service sessions, licence transports and
  service-specific authentication.
- Improved manifest URL, header and key validation during export import.
- Reject conflicting content keys and unsupported critical extensions without
  silently falling back to another source. Shared HLS AES URI records and frozen
  segment extensions remain deferred pending the format agreement.
- Preserve HLS MAP key scope, recognize script-based manifest endpoints and
  encode URL spaces without rebuilding signed query parameters.
- Add native legacy TS/AAC SAMPLE-AES handling and optional Dolby Vision + HDR10
  hybrid output with global/per-service controls and source compatibility checks.
- Removed unshipped service-specific decryption and live transport bindings.
- Retained generic export compatibility and common DASH/HLS/ISM download paths;
  format compatibility does not imply that a provider service is bundled.

## [2.1.2] - 2026-09-18

### First launch and download locations

- Show the effective download folder on Home with a direct link to Files & naming.
  Reviewing that screen dismisses the introduction; the folder remains editable
  under Settings at any time. No YAML file or manual path entry is required.
- Bound and scroll first-run hints so short terminals retain a usable service list.
- Distinguish built-in download defaults from explicit YAML paths in Settings.
  Downloads default to ~/unidl_downloads, grouped by service; paths.home does
  not relocate finished media. Clarified Windows startup and custom --config usage.

### Global defaults and per-service overrides

- Service vault permissions and lookup/write destinations inherit the global
  Vault policy until explicitly overridden. Display the effective value and
  inheritance source; press r to remove a service override.
- Restore the global License after final track selection default under Services.
  Explicit service choices, including off and empty destinations, are preserved.
- Keep third-party export imports isolated from service licence and vault calls.

### Native subtitle muxing

- Convert external XML/TTML/DFXP subtitles to temporary SRT before FFmpeg or
  mkvmerge, fixing BBC XML subtitle mux failures without requiring subby.
- Preserve original subtitles and input metadata, shorten temporary paths for
  Windows, and clean up temporary files after success, failure or cancellation.
- Refresh the in-app release notes in all six interface languages.

## [2.1.1] - 2026-09-17

### Per-service chapters, licensing and vaults

- Added independent **Fetch chapter metadata** controls in each service's
  settings and under **Settings → Services → Chapter metadata by service**.
  Existing global chapter preferences remain the default until a service saves
  its own choice; chapter embedding remains a separate output setting.
- Moved **License after final track selection** into each service's settings.
- Added a **License and vaults** section before **Tracks and output** for
  service-specific local/remote lookup, automatic storage and vault destinations.
  Home-screen search and manual key-entry permissions remain global.
- Fixed selected-track vault lookup expanding to unrelated manifest KIDs.
  A complete cache hit for the selected encrypted tracks avoids an unnecessary
  licence request, while licence transport remains service-owned.
- Enabled the common local-vault lookup path for service-owned DRM as well as
  opt-in remote lookup.

### Settings layout and native downloads

- Aligned translated setting labels and values using terminal-cell-aware columns,
  with independent wrapping for long labels, CJK text and values.
- Kept settings descriptions inside the window, including narrow/short terminals.
- Fixed the malformed first frame when opening settings by calculating row
  wrapping at render time, without delayed full-list rebuilds.
- Fixed first-download resume-cache directory handling on Python 3.11/3.12,
  including the missing-path error reported on Windows.
- Updated the in-app release notes in all six supported interface languages.

## [2.1.0] - 2026-09-16

### Per-service export policy

- Added **Settings → Services → Export manifest type** for every registered
  service, with the existing refreshable master manifest kept as the default.
- Added **All media manifests** export for short-lived master URLs. It stores the
  complete parsed video, audio and subtitle inventory instead of only the tracks
  selected for the current run.
- Preserved portable HLS, DASH and ISM delivery details, including segment URLs,
  byte ranges, encryption metadata, inline initialization data, timelines and
  discontinuities.
- Kept live exports on their refreshable master manifest instead of freezing an
  incomplete static snapshot.

### Import and documentation

- Native imports now always enter download delivery and no longer inherit the
  service-only **after picking → save an export file** action.
- Media-manifest imports restore their saved track semantics without reopening
  an expired master manifest or hydrating HLS child playlists.
- Documented the separate boundaries between provider manifest profiles, final
  track selection and export representation.

## [2.0.9] - 2026-09-15

This release adds safe generic imports for third-party exports while preserving
the service-owned licensing boundary.

### Third-party exports

- Added Unshackle v2 and legacy track/series export adapters under
  `core/third_party_exports.py`.
- Third-party imports always use the generic delivery path; source service
  sessions, cookies, helpers and licence transports are never loaded.
- Preserved exported alternate manifests, KID:key pairs, chapters and direct
  sidecars without re-authorizing them.
- Added lazy HLS child-playlist hydration so large subtitle inventories open
  promptly and only selected playlists are fetched during download.
- Normalized EC3/Atmos metadata without changing native service JSON-manifest
  parsing.

### Documentation and maintenance

- Documented the third-party export boundary and generic-delivery workflow.
- Kept remote vault lookup/store/search operation gates and destination policy
  explicit and independent.
- Updated all supported interface locales and the release version to 2.0.9.

## [2.0.8] - 2026-09-15

This release completes the remote key-vault policy workflow and hardens the
native delivery engine.

### Remote key vaults

- Added independent controls for Home-screen remote KID search, manual remote
  key entry, post-license key storage, and pre-license remote lookup.
- Added per-operation vault destinations for automatic lookup, acquired-key
  storage, and explicit search.
- Kept local lookup first and remote lookup second; complete remote hits can
  avoid a service license request, while partial hits are merged with the
  service response.
- Isolated remote write failures so one unavailable destination warns and does
  not fail a download.
- Extended the same vault opportunity to service-owned DRM flows without
  replacing a service's own license transport.

### Vault policy and resource UI

- Fixed policy controls being clipped by two-row bordered containers; all
  Remote operations and Destinations controls remain visible in compact
  terminals.
- Fixed mouse selection of a remote vault changing its enabled state. Clicking
  selects; Edit and Toggle remain separate actions.
- Added regression coverage for policy visibility, persistence, and passive
  remote-vault selection.

### Native downloader and playback

- Added bounded-memory, memory-mapped CENC decryption for large fragmented MP4
  files.
- Correctly handles explicitly clear CENC samples in encrypted tracks.
- Added in-process HLS AES-128/AES-ECB decryption with the existing OpenSSL
  fallback.
- Preserved additional KIDs from multiple Widevine PSSH values and service
  playback inventories before license resolution.
- Preserved DVR metadata and the additional EC-3/5.1 audio profile mapping.
- Kept transfer speed visible in narrow structured progress rows.

### Documentation and localization

- Documented the distinction between safety gates, remote operations, and
  destinations, including local-first lookup and failure-safe multi-vault
  writes.
- Updated release notes in English, Simplified Chinese, Traditional Chinese,
  Spanish, French, and Portuguese.

The public package contains only the release-build changes. Runtime
configuration, credentials, devices, databases, and internal-only service
changes are not included.
