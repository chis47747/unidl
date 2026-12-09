# Settings

[English](settings.md) | [简体中文](zh-CN/settings.md)

Three tiers, kept apart on purpose. Click Settings or press `ctrl+s` anywhere
to edit them; plain `s` is the shorter form when no text field has focus.
Press `m` on a settings screen or manager group to filter down to modified
settings only, and `r` to reset the highlighted row to its default (or back to
global inheritance on a service override). Text editors warn before discarding
unsaved edits on `Esc` or Cancel. Changes persist immediately and apply to the
next request without a restart.

The experimental Home's **Find settings** mode and enabled Auto setting results
include both ordinary preferences and actions inside settings managers. Search
the name shown on the page (for example **Register a service** or **Release
suffix**), an older name, the stable key or its description. English names work
in other interface languages too. Selecting a result only opens its owning page
and highlights the row; use that page's normal controls to change a value or
perform an action. Back returns to the same Home search. See
[Experimental home](home-interface.md) for ranking and navigation details.

## Content-key verification

**Settings → Download behavior → Verify content keys before download** is off
by default. A service can override it under **License & vaults**. It checks only
final selected encrypted VOD tracks, after key acquisition and before transfer;
live, export-only and command-only operations are skipped. A clear lead does not
count as successful verification. Inconclusive samples warn without rejecting
keys. Failed vault candidates try other enabled sources, then the configured
service/CDM once. See [Content-key verification](key-verification.md) for limits,
fallback rules, standalone commands and vault-write safety.

## Where values are kept

`<paths.home>/settings.json`, one object per scope — `@global` and one per service id.

## Services and homepage visibility

Global Settings → **Services** contains the global **License action**
default, **Dolby Vision hybrid**, **Chapter metadata by service**,
**Title attachments by service**, **Actual video bitrate by service**,
**Register a service**, **Services shown on home**, **Export manifest type**,
**Git service repositories**, and **Firefox cookies**.
UniDL discovers service packages from the active package directory, the source
checkout's `src/unidl/services`, the current project's `services` directory,
the writable `<paths.home>/services` directory, and enabled Git repositories
cloned under `<paths.home>/service_repos/`. It shows already registered
packages as disabled entries. To add a service, copy its completed service
package (or single-file service module) into the writable directory shown on the
home setup notice, open **Settings → Services → Register a service**, and select
it. Registration records the choice and asks you to restart UniDL; the restart
is required for the package to be imported in the new process and for the
registration to take effect on the homepage grid or global search.

- **Git service repositories** opens a TUI manager with clickable buttons and
  keyboard shortcuts to **Add** (`a`), **Edit** (`e` / `Enter`), **Toggle**
  (`Space`), **Delete** (`d`), **Refresh** (`r`), and **Force refresh** (`f`)
  external Git repositories stored in `unidl.yaml` under `service_repos`.
  Repositories clone into `<paths.home>/service_repos/<name>`, respect per-repo
  `ttl_hours` (default `24`), and skip pulls whenever uncommitted local edits
  are detected (dirty-clone guard). You can also trigger updates from the CLI
  with `unidl refresh-services [--force]`.
- **Firefox cookies** opens the TUI Firefox cookie extractor (also reachable
  directly inside any service's **Cookie profile** picker via the **Extract from
  Firefox…** button or `f`). It copies a temporary WAL-safe snapshot of Firefox's
  `cookies.sqlite`, optionally inspects matching `localStorage` entries (both
  legacy `webappsstore.sqlite` and modern LSNG `storage/default/.../ls/data.sqlite`),
  and writes Netscape cookies into `<paths.cookies>/<service>/<profile>.txt`.

If you are unsure which installation is running, open **Settings → Files & naming →
Advanced paths**. **Service directory** shows that installation's actual
service directory. Click the row or press Enter to open it. If you are
running a source checkout with the `unidl` command from another installation,
run `uv sync` (or `python -m pip install -e .`) in that checkout, or set
`UNIDL_SERVICES` to the directory containing the package. Homepage visibility is
a separate checkbox list: an unchecked registered service remains available to
global search but is omitted from the homepage grid. If a previously registered
package is temporarily unavailable during startup, UniDL keeps its registration
and will use it again when the package is discovered.

**Export manifest type** is stored independently in each registered service's
`settings.json` namespace. The legacy/default value is **master manifest**: a
native export retains the original authorized MPD, ISM or HLS entry exactly as
before. When multiple authorized master manifests were merged, it records all
contributing master URLs instead of expanding their complete segment lists.
Import reads exactly those saved URLs, without asking the installed service to
authorize fresh variants. If an original reference cannot be recovered safely
(for example an inline JSON source or a concatenated timeline), a bundle of the
original sources and required track metadata is retained instead. Missing
provenance is an explicit error, never a silently incomplete export.

**All media manifests** stores original MPD/ISM text or the original HLS media
playlists, plus the track metadata needed to interpret them. It does **not**
write parsed segment lists, range tables or generated init bytes into JSON.
Import expands the saved protocol documents through the normal parsers, without
requesting the original master again. A direct media URL or an original JSON
track list remains a source reference; export does not download the media.

Both modes preserve independent API subtitle URLs, including unselected
languages, Normal/SDH/Forced kinds, format, original-language flags and required
request headers. Multiple authorized profiles retain their individual request
and returned-type labels and track associations, even when duplicate tracks
collapse to one picker row. Source labels and subtitle URLs are not the large
playback/API envelopes: those and expanded JSON segment lists remain excluded.
On import, an installed service keeps its custom sidecar hooks; without it,
direct subtitle sources use generic delivery. Expired or missing URLs cannot be
recovered from labels alone; recreate an older export if it omitted them.

The export choice is a third setting boundary, separate from both provider
manifest profile and final track selection. Media export records every parsed
track, not only the tracks selected for that run; the imported title can therefore
be selected again as long as its required content keys and media URLs are still
valid. It does not renew CDN authorization: if the media URLs themselves expire,
the export expires with them. Live manifests are never frozen as a static media
snapshot; even when a service is configured for media export, live playback keeps
its refreshable original manifest and reports that fallback in the log.

Import recalculates the release suffix from the final selected tracks. Choosing
1080p SDR and stereo AAC from a 2160p HDR/DDP export therefore writes
`1080p.DEMO.WEB-DL.AAC2.0` followed by the selected video codec, with no HDR tag
(where `DEMO` represents the source's release tag).
New exports retain the exact title portion separately so custom release
templates can also be rebuilt. Older conventional dot, space and hyphen names
remain supported without editing the original export.

Native exports use format version 3. New JSON manifests and exports store source
documents, not expanded downloader state. Raw MPD/HLS/ISM text naturally contains
its own segment syntax; UniDL does not duplicate that syntax as JSON segment
objects. Expanded segments belong only to runtime parsing and resume caches.
Version-1 and version-2 exports remain readable from their existing files;
their segment snapshots are not copied into new files. Keep the original file
when replaying such an import. Older readers reject version 3 explicitly.

An episode batch is saved in one JSON file named for the series and export time,
for example `Survivor_20261021_181310.json`, without the first episode number,
episode title or per-episode release suffix. Declared batches use this name from
their first exported entry. If a run becomes a batch only when another title
arrives, its automatically generated filename is updated while retaining the
original timestamp. Each entry still retains its full individual release name,
episode metadata, tracks and keys. Single-title export names and custom output
paths are unchanged. Mixed-title batches use a service-level `Batch` name;
same-second exports receive a numbered suffix instead of overwriting a file.

Each export file, including an entire batch, is limited to **32 MiB**.
Smaller documents remain indented; a large source bundle may
use compact JSON spacing to fit the limit. If it still exceeds the limit, export
fails explicitly before replacing or creating the file. An existing batch file
remains intact. Use smaller batches or Master mode; UniDL does not truncate
tracks, discard titles or switch modes silently to force the file to fit.

If you installed a minimal distribution with no service packages, the home
screen shows the same import path and links to Settings. Copy a service into the
directory shown there, register it, then restart UniDL. The CDM setup notice is
independent: a service can be registered without a CDM, but DRM playback still
needs a matching `.wvd` or `.prd` device.
Every change is written the moment it is made, and written so that it survives the
process not coming back:

- **atomically.** A temporary file is replaced into place, so being killed
  mid-write cannot leave half a file. It used to truncate the real one, and an
  unreadable file was answered by starting from an empty dict — which reads as
  "every setting went back to default".
- **with a fallback.** The previous file is kept as `settings.json.bak` and used
  when the current one cannot be read. The damaged file is never copied over it.
- **locked and merged.** A cross-process lock covers the final read, delta merge,
  backup and replace, so a second unidl - or a check script - writing the same
  file does not have its values erased.
- **owner-only.** The current file, backup, temporary file and lock are all `0600`.

A write that fails - read-only home, full disk - is recorded rather than raised,
so it can be reported instead of looking like a setting that would not stick.

```
Global                seven concise managers: Download behavior, Services, DRM & vaults, Files & naming, Proxy & VPN, JustWatch search, and Interface & diagnostics
<Service>             that service's own vocabulary
Tracks and output     the shared quality vocabulary
```

Every native service also keeps its own CDM-device rows in its service section:
one `Widevine CDM`, `PlayReady CDM` (or another registered system) per system it
declares. An empty row means “use the app-wide choice”; a named row affects that
service only. **Settings → DRM & vaults** manages the local files and remote CDM
definitions themselves, but it does not replace these per-service selections.

Static things — CDM paths, credentials, directories — are **not** settings. They
live in `unidl.yaml`. See [configuration.md](configuration.md).

## Why service settings and track settings are separate

They act at different moments.

**Service settings apply before the request** and usually change *which manifest
you get*. A service may expose one profile or a multi-select when each selected
profile maps to a verified API request. Core parses those service-authorized
manifests independently, merges their track ladders and removes duplicate
representations by their displayed media properties (not by short-lived signed
URLs or provider-specific representation IDs); it never invents profile names or
derives URLs from shared track preferences. The example service has `hd/uhd`
manifest profiles; BBC has `auto/uhd/fhd/hd`. Other service packages may
declare platform, region or local-market choices. These vocabularies do not
automatically translate into each other, so each
service declares its own and they only appear while that service is active.

**Track settings apply after parsing**, against the real ladder, and are one
shared vocabulary for every service. `1080` means the same thing everywhere
because it is matched against actual resolutions.

### Manifest profile is not track selection

These are two different choices and must never be represented by the same setting:

1. **Getting a manifest profile** happens before the MPD or playlist is opened.
   A service-owned setting chooses the provider's source profile or URL, such as
   its resolution, codec, dynamic range, platform, or API capability family.
2. **Choosing tracks from the manifest** happens after that manifest has been
   parsed. The shared `video_quality`, `video_codec`, `video_range`, audio and
   subtitle settings choose representations from the ladder that was actually
   returned. They do not choose another source URL.

For example, a service may expose `manifest_resolution`, `manifest_codec` and
`manifest_color` for the source manifest. Its shared `video_quality`,
`video_codec` and `video_range` settings remain available for the final tracks
inside that manifest. A 4K Dolby Vision source manifest and 1080p SDR output
tracks are therefore a valid, intentional combination. A service port must not
read a shared track setting to decide which provider manifest to fetch when a
service-level source setting exists.

The same boundary applies when a provider returns media assets beside the
manifest. A provider-specific audio playlist is selected and fetched by that
service's source/API contract. For subtitles returned by a separate subtitle
API, the service exposes the complete inventory as Core sidecar track rows via
`augment_tracks`; they appear beside manifest subtitles in the normal picker,
and shared `sub_langs` selects them. `prepare_download` fetches the selected
sidecars and passes local files to native delivery through `Playback.mux_imports`.
The shared setting never decides which subtitle API request is made.

Selected API subtitles also appear in the actual download progress frame.
The frame opens before service sidecar preparation and retains completed
subtitle rows while native video/audio transfer continues. Byte-progress-aware
services report measured bytes and percentages; legacy one-shot APIs display
an active state with an unknown percentage until the prepared subtitle file is
available. Failed or skipped preparation is not marked as downloaded. This does
not add subtitle requests or change a service's existing conversion/mux path.

This is also why neither a service API option nor a command-line default can
truthfully choose a final bitrate before the returned ladder has been parsed.

A provider may return its full authorized ladder without exposing a separate
source-resolution setting. The parsed manifest, not a catalogue quality badge,
is the authority for the resolution actually delivered. Shared
`video_quality=best` preselects the highest matching representation;
`track_mode=auto` accepts that selection without opening the track picker.
Provider entitlement and CDM requirements remain independent constraints.

If playback creates a provider-side session, that service must own its renewal
and close it after delivery or cancellation. See
[Playback lifecycle](playback-lifecycle.md); no particular session endpoint or
heartbeat interval is part of the shared settings contract.

## Global

| Setting | Values | Default | Notes |
|---------|--------|---------|-------|
| `download_manager` | manager screen | — | Opens **Download behavior**, which owns `after_resolve`, live defaults, batch confirmation, HDR bitstream/VUI/HDR10+→DV post-processing, post-download hooks, and native transfer options. Licence timing defaults are configured under **Services** and may be overridden per service. |
| `services_manager` | manager screen | — | Opens **Services**, including registration, homepage visibility, chapters, attachments, actual video bitrate, licence defaults, Dolby Vision hybrid, export manifest type, Git service repositories, and Firefox cookie extraction. Metadata and bitrate switches can be set independently for each service. |
| `resource_manager` | manager screen | — | Opens **DRM & vaults**, the single place to choose the app-wide DRM/CDM, edit CDM rules, add/edit/delete remote CDMs and vaults (with masked saved tokens and a **Show** toggle), enable/disable backends, choose local vaults, and open vault policy. |
| `storage_manager` | manager screen | — | Opens **Files & naming**, the single place to edit ordinary output folders and file-name templates, preview a sample release name, and inspect sensitive runtime paths without moving them. |
| `proxy_manager` | manager screen | — | Opens **Proxy & VPN**, where the default route, segment-download routing, named endpoints, proxy providers (including Proton VPN and Gluetun), and live **Check IP** (`i`) exit-IP/timezone diagnostics are managed together. |
| `justwatch_manager` | manager screen | — | Opens **Search & scheduled downloads**, where the title-catalogue country, availability-country list, Upcoming Radar data sources, optional masked TMDB API key, and scheduled-download preferences are edited together. Each underlying value remains independent. |
| `interface_manager` | manager screen | — | Opens **Interface & diagnostics**, which owns `theme`, `accent_color`, `title_color`, `layout_density`, `semantic_colors`, `completion_alert`, `poster_preview`, `interface_locale`, `beta_interface`, `beta_auto_results` and `debug`. |
| `after_resolve` | `download` / `command` / `list` / `export` / `ask` | `download` | Compatibility key controlled by **Download behavior**. `command` writes a reproducible command file; `list` prints the parsed ladder without licensing; `export` writes a portable JSON bundle. The Home shortcut `d` cycles all five modes. |
| `fetch_actual_bitrate` | on / off | **on** | Controlled by **Settings → Services → Actual video bitrate by service** or the individual service's settings. Unconfigured services inherit the global default; saved service overrides are independent. Press `r` on a service row to resume inheritance. Existing global preferences are preserved. After the final video tracks are selected and the download details screen is visible, UniDL samples distributed media segments to show an actual bitrate beside the manifest estimate. During that same probe it may read the selected video's bounded MP4 initialization metadata to correct a missing HLG/HDR label before final naming. A probe is accepted only when the complete segment size is known; unreliable CDN responses are omitted. Off skips all of this and keeps manifest metadata only. |
| `drm_system` | registered DRM systems | first registered system | Compatibility key controlled by **DRM & vaults → DRM system**. A service that declares exactly one system pins that system; a multi-system service may expose its own override. |
| `cdm_rules` | resolution-to-device rules | empty | Compatibility key controlled by **DRM & vaults → CDM rules**. Rules choose the app-wide CDM by output resolution and never replace a service's own CDM setting. |
| `theme` | `dark` / `light` / `tokyo_night` / `catppuccin` / `nord` / `gruvbox` / `high_contrast` | `dark` | Controlled by **Interface & diagnostics → Theme**. Supports live real-time preview while navigating choices (`Enter` / **Apply** saves; `Esc` restores). `ctrl+t` cycles dark and light; changes repaint immediately. |
| `accent_color` | `default` / `violet` / `colorful` / `blue` / `cyan` / `green` / `amber` / `orange` / `rose` / `mono` | `default` | Controlled by **Interface & diagnostics → System color** (`default` follows the active theme's native accent; `violet` and other presets override it with live real-time preview). |
| `title_color` | `accent` / `rainbow` / `aurora` / `sunset` / `ocean` / `violet` / `blue` / `cyan` / `green` / `amber` / `orange` / `rose` / `mono` | `accent` | Controlled by **Interface & diagnostics → Home title color** with live real-time preview; `accent` follows the system accent color. |
| `layout_density` | `auto` / `comfortable` / `compact` | `auto` | Controlled by **Interface & diagnostics → Layout density** with live real-time preview. `auto` adapts spacing to terminal height; `compact` tightens spacing on tall windows too. |
| `semantic_colors` | `default` / `colorblind` | `default` | Controlled by **Interface & diagnostics → Status colors** with live preview. `colorblind` uses an Okabe–Ito high-distinction status palette for OK/warning/error indicators. |
| `completion_alert` | `off` / `auto` / `bell` | `off` | Controlled by **Interface & diagnostics → Completion alert**. `auto` sends a desktop notification when a download finishes; `bell` rings the terminal bell. |
| `poster_preview` | `auto` / `always` / `off` | `auto` | Controlled by **Interface & diagnostics → Poster preview** (and **Scheduled downloads → Settings**). `auto` enables native Kitty/Sixel posters on supported terminals (`>= 104×20`) and hides them with zero HTTP fetches on macOS `Terminal.app` or narrow windows; `always` adds text-cell/solid-cell fallback; `off` disables posters everywhere. |
| `beta_interface` | on / off | **off** | **Interface & diagnostics → Beta interface** enables the experimental search-first home. Applies on returning home without interrupting active sessions; off retains the classic service list. See [Experimental home](home-interface.md). |
| `beta_auto_results` | multiple selection: `services`, `exports`, `vault`, `settings`, `justwatch`, `catalog`, `url` | **all selected** | **Interface & diagnostics → Beta home Auto result types** controls automatic searches, results and action rows in the experimental home's Auto mode. Unchecked types remain available through explicit modes and slash commands. An empty selection disables all Auto results; it does not restore defaults. Hidden Vault and export sources are not automatically queried. Remote vault lookup remains explicit. |
| `interface_locale` | `system` / `en` / `zh-Hans` / `zh-Hant` / `es` / `fr` / `pt` / `it` / `ja` / `ko` / `ru` / `de` / `ar` | `system` | Compatibility key controlled by **Interface & diagnostics**. Language of UniDL's own labels and settings (12 shipped catalogues, including RTL Arabic `ar` and German shown as `Deutsch`). Service names, titles, URLs and API locales are not translated. |
| `local_vault` | on / off | on | Global **DRM & vaults → Vault policy** value, inherited by each service until explicitly overridden under **License and vaults**. It governs automatic local lookup; it is not a duplicate backend-enable switch. |
| `remote_vault` | on / off | off | Global **DRM & vaults → Vault policy** value, inherited by each service until explicitly overridden. It remains the master network/write safety gate for remote-vault operations. |
| `remote_vault_home_search` | on / off | on | Compatibility key controlled by **Vault policy → Remote operations**. Offers an explicit remote KID search row on the Home/search screen; it never searches while typing and requires a selected searchable backend. This explicit action is independent from the automatic playback/write `remote_vault` gate. |
| `remote_vault_manual_add` | on / off | on | Compatibility key controlled by **Vault policy → Remote operations**. Allows the Home/search **Add keys** editor to send manually entered pairs to selected remote writable vaults. Local manual writes are unaffected. |
| `remote_vault_auto_store` | on / off | on | Global vault-policy value inherited by services until overridden. After this service's licence succeeds, writes acquired pairs to selected remote writable vaults. |
| `remote_vault_auto_lookup` | on / off | on | Global vault-policy value inherited by services until overridden. Queries selected remote vaults immediately before this service's licence request; complete hits skip that request and partial hits are merged with the service response. |
| `vault_read_targets` | multi-select configured vaults | all | Global **Automatic playback lookup** destinations inherited by services until overridden under **License and vaults**. |
| `vault_search_targets` | multi-select search-capable vaults | local vaults | Compatibility key controlled by **Vault policy → Home-screen key search**. Remote search remains explicit from the search result. |
| `vault_write_targets` | multi-select writable vaults | all writable | Global **Store acquired keys** destinations inherited by services until overridden. `no_push` backends are omitted. |
| `live_record` | on / off | **off** | Compatibility key controlled by **Download behavior**. In the TUI this preselects the record-vs-command question asked after final track selection; headless runs use it directly. A recording then uses the service's `live_record_limit` default unless the user changes it for that run; `00:00:00` means unlimited until stopped. See [live.md](live.md). |
| `license_action` | `before` / `after` / `custom` | **before**, or **custom** for supporting services | Global Before/After default under **Settings → Services**; per-service override under **License and vaults**. Custom appears only for explicitly supporting services. Legacy `license_after_tracks` true/false remains readable as After/Before. See [License action](drm.md#license-action). |
| `dolby_vision_hybrid` | on / off | **off** | Global default under **Settings → Services**. Services inherit it until overridden under **License and vaults**. For VOD only, a selected HDR10/HDR10+ base is combined with the lowest-resolution available DV layer from the same manifest or merged profile ladder using `dovi_tool` (with automatic L5 active-area crop detection and L6 `MaxCLL`/`MaxFALL` luminance metadata). |
| `probe_hdr_metadata` | on / off | **off** | Controlled by **Download behavior**. Before track selection, inspects clear HEVC HDR samples for SMPTE ST 2094-40 HDR10+ SEI and Dolby Vision RPU NAL units to upgrade stream dynamic-range labels. |
| `generate_dv_from_hdr10p` | on / off | **off** | Controlled by **Download behavior**. When an HDR10+ track has no matching Dolby Vision donor, synthesizes Dolby Vision Profile 8.1 RPU metadata using `hdr10plus_tool` and `dovi_tool`. |
| `normalize_vui` | on / off | **off** | Controlled by **Download behavior**. Losslessly patches missing or mismatched BT.2020 PQ/HLG VUI colour tags on downloaded HDR video bitstreams using FFmpeg bitstream filters. |
| `post_download_hook` | command template | empty | Controlled by **Download behavior**. Optional command executed after a delivery finishes. Tokenized with `shlex.split` before `{variable}` expansion (no `shell=True`); safe metadata is also exposed via `UNIDL_*` environment variables. |
| `post_download_hook_on_failure` | on / off | **off** | Controlled by **Download behavior**. Also runs `post_download_hook` when a download fails (never on cancel). |
| `download_dir` | a path | empty | Compatibility key controlled by **Files & naming → Output locations**. Where downloads and live recordings land. Empty uses the configured or default folder, grouped by service. No YAML editing is required; `~` is expanded and the folder is created if it does not exist. |
| `episode_folder_template` | relative template | empty | Compatibility key controlled by **Files & naming → Naming templates**. Adds optional folders below `downloads/<service>/` for episode titles only. Empty preserves the flat layout. Use `{series}`, `{season}`, `{season_number}`, `{year}`, `{season_episode}` and `{service}`; `{series}/{season}` is a typical choice. In episode folders, `{year}` prefers the service-supplied series premiere/release year and falls back to the episode year. Movies, live titles and audio remain in the service folder. |
| `name_template_extra` | template | `{title}.{season_episode?}.{episode_name?}` | Compatibility key controlled by **Files & naming → Naming templates**. Filename prefix for extras, featurettes and clips (`TitleKind.EXTRA`, `TitleKind.CLIP`). Preserves positive season numbers (`S04` for season extras without an episode number), deduplicates parent-title prefixes on punctuation boundaries, and falls back to film/year naming when no extra subtitle or season/date detail is present. |
| `name_template_sports` | template | `{league?}.{date?}.{title}.{session?}` | Compatibility key controlled by **Files & naming → Naming templates**. Filename prefix for sports and event VODs (`TitleKind.EVENT`). Available fields: `{league}`, `{date}`, `{year}`, `{title}`, `{session}`, `{round}`, `{season_episode}`, `{edition}` and `{service}`. Deduplicates repeated league/date/year tokens automatically. |
| `sports_folder_template` | relative template | empty | Compatibility key controlled by **Files & naming → Naming templates**. Optional subfolders below `downloads/<service>/` for sports events (`TitleKind.EVENT`) only. Empty preserves the flat layout; examples: `{league}/{year}`. Available fields: `{league}`, `{year}`, `{date}`, `{title}`, `{season}` and `{service}`. |
| `name_template_live` | template | `{channel?}.{title?}.{date}.{time}` | Compatibility key controlled by **Files & naming → Naming templates**. Filename prefix for live channels, programs and stations (`CHANNEL`, `PROGRAM`, `STATION`). Available fields: `{channel}`, `{title}`, `{date}`, `{time}`, `{time_sec}`, `{datetime}`, `{mode}` (`LIVE`/`DVR`) and `{service}`. Deduplicates identical channel and title values. |
| `live_release_suffix` | on / off | **off** | Controlled by **Files & naming → Naming templates**. When enabled, appends the configured `release_template` suffix to live recordings using `LIVE` (or `DVR` for replay/catchup windows) as `{source}`. |
| `filename_style` | `dot` / `space` / `hyphen` | `dot` | Compatibility key controlled by **Files & naming → Naming templates**. Chooses separators for the final title and release name while preserving the selected template fields. |
| `unicode_filenames` | on / off | **on** | Controlled by **Files & naming → Naming templates**. On preserves accents and non-ASCII scripts; off transliterates filenames to ASCII. |
| `repack_tag` | on / off | **off** | Controlled by **Files & naming → Naming templates**. Appends `REPACK` to generated release suffixes for films and episodes. |
| `audio_lang_tag` | `off` / `auto` / `multi_only` | `off` | Controlled by **Files & naming → Naming templates**. Automatically appends `DUAL` (2 distinct audio languages) or `MULTI` (3+, or 2+ under `multi_only`) to release filenames based on the final selected audio tracks. |
| `debug` | on / off | off | Compatibility key controlled by **Interface & diagnostics**. Verbose logging, full URLs, keeps temp files, writes stream metadata and a per-task log. A service may explicitly set `DEBUG_LOGGING = False` in its service class to suppress diagnostic files for that service; the TUI reports the opt-out. Also enables the Home screen's explicit `ctrl+r` service-code reload; there is no automatic watcher. |
| `confirm_batch` | on / off | off | Compatibility key controlled by **Download behavior**. Ask once before processing a multi-episode selection. |
| `retries` | integer | `5` | Compatibility key controlled by **Download behavior**. Segment retry count for the native engine. |
| `http_timeout` | seconds | `30` | Compatibility key controlled by **Download behavior**. HTTP timeout for native segment requests. |
| `max_speed` | e.g. `15M` | empty | Compatibility key controlled by **Download behavior**. Empty means unlimited. |
| `title_delay` | `off`, `30`, or `20-40` | `off` | Compatibility key controlled by **Download behavior**. Adds a random or fixed delay between automatically queued VOD titles. It does not delay tracks within one title or live recording segments. |
| `muxer` | `auto` / `ffmpeg` / `mkvmerge` / `mp4box` / `none` | `auto` | Controlled by **Download behavior → Muxer**. Choose **MP4Box (MP4)** for MP4 output, or **No mux (original tracks)** to save joined, decrypted tracks separately, without audio/subtitle conversion or Hybrid processing. 3D VOD selects MP4Box automatically. Otherwise per-service **VOD container** (`mux_format`) chooses MKV or MP4 (live recordings use **Live recording container**, `live_mux_format`). |
| `segment_downloader` | `python` / `aria2c` | `python` | Compatibility key controlled by **Download behavior**. `aria2c` is used only when chosen and installed. |
| `decrypter` | `python` / `rust` | `python` | Controlled by **Download behavior → Decrypter**. Choose built-in **Pure Python** (`python`) or **Python + Rust (accelerated)** (`rust`), which uses the optional `_unidl_crypto` PyO3/Rayon kernel (for CENC/CBCS and BBTS) while keeping container and streaming orchestration in Python. Build/inspect `_unidl_crypto` from **Readiness → Install tools** (`i`). |
| `resume_parts` | on / off | on | Compatibility key controlled by **Download behavior**. Reuse verified segments and completed track-stage checkpoints after failure or cancellation. Off starts fresh. |
| `check_segments_count` | on / off | on | **Download behavior → Verify segment count** (app-wide default; can also be overridden per service in **Output & performance**). Fail a track whose downloaded part count does not match the manifest. |
| `keep_temp` | on / off | off | Compatibility key controlled by **Download behavior**. Debug mode also keeps temp files. |
| `keep_failed_intermediates` | on / off | off | Compatibility key controlled by **Download behavior**. Keeps failed VOD track/mux staging for debugging. Valid resume checkpoints are separate and follow `resume_parts`; `keep_temp` controls retention after success. Captured live recordings are preserved on Quit or failure regardless of this setting. |
| `delete_temp_after_done` | on / off | on | Compatibility key controlled by **Download behavior**. Remove temp directories after a successful title. |
| `auto_subtitle_fix` | on / off | on | Compatibility key controlled by **Download behavior**. Tidy converted subtitle cues. |
| `live_real_time_merge` | on / off | on | Compatibility key controlled by **Download behavior**. Append live segments while recording. |
| `live_keep_segments` | on / off | off | Compatibility key controlled by **Download behavior**. Keep per-segment live files. |
| `live_pipe_mux` | on / off | on | Compatibility key controlled by **Download behavior**. Mux compatible live audio/video while recording into a visible, growing file in the download directory. When unavailable/disabled, tracks are muxed after recording stops normally. Audio conversion may disable pipe mux. |
| `live_mux_format` | `ts` / `mkv` / `mp4` | `ts` | **Download behavior → Live recording container** (app-wide default; can also be overridden per service in **Tracks and output**). TS and MKV can be written directly during recording. With MP4 selected, live pipe mux writes a growing MKV, then remuxes it to MP4 without re-encoding on a normal stop; if finalization fails, the recording is kept. VOD and DVR downloaded as VOD still use `mux_format`. TS does not embed chapters. |
| `fetch_chapters` | on / off | on | Legacy global default for services without an explicit chapter policy. Edit each service under **Services → Chapter metadata by service**, or in its own settings. Acquisition and **Embed chapters in the final file** are independent. |
| `justwatch_search_region` | one ISO country code | first built-in region | Compatibility key controlled by **JustWatch search → Title catalogue**. The JustWatch search screen and Upcoming Radar also use it. |
| `justwatch_regions` | comma-separated ISO country codes | built-in region list | Availability lookup order. Each region is a separate request; edit it from Settings or the region picker. See [availability.md](availability.md). |
| `upcoming_sources` | multi-select: `justwatch`, `tvmaze`, `anilist`, `tmdb` | `justwatch, tvmaze, anilist` | Controlled by **JustWatch search → Upcoming release sources** and **Scheduled downloads → Settings**. Supports multi-select (`space`) or single-select (`o`). Selecting `tmdb` without a key immediately prompts for one. |
| `tmdb_api_key` | string (v3 API key or v4 Bearer token) | empty | Controlled by **JustWatch search → TMDB API key** and **Scheduled downloads → Settings**. Stored privately (`0600`) in `settings.json` and masked/redacted in UI, logs, and readiness diagnostics. |

### Ending a live recording

- **Back** ends capture like reaching the duration limit. It completes the
  current segment batch, closes the real-time mux or runs the post-recording
  mux, saves the final file, then returns. A paused recording is unpaused for
  this finish; repeated Back does not cancel finalization.
  If a rotated-key prompt is open, Back finishes the already captured portion
  and excludes the pending batch whose key is unavailable.
- **Quit** uses fast cancellation. It does not start extra mux, decryption or
  transcoding passes. Already-written recordings are kept, but an interrupted
  container may be incomplete and raw tracks may still require processing.
- A real-time mux file is visible directly in the download directory during
  recording. Separate tracks live in `<name>.recording/`. Successful normal
  completion removes superseded tracks only after the final file is committed,
  respecting the existing retention settings. Quit, failed mux or failed
  commit preserves captured media there; a failed finish stays on screen for
  inspection/retry. Only empty owned recording directories/files are removed.
- Ordinary VOD cancellation and live replay taken **as VOD** keep their existing
  cancellation/resume behaviour.

### Search & scheduled downloads

The **Search & scheduled downloads** manager (previously **JustWatch search**)
groups discovery and scheduling preferences together:

- **Title catalogue** (`justwatch_search_region`) is one country. It decides which
  catalogue supplies title matches, localized names, and regional Upcoming Radar
  streaming availability.
- **Availability regions** (`justwatch_regions`) is a list. JustWatch makes one
  offer lookup per country to answer where the selected title is available.
- **Upcoming release sources** (`upcoming_sources`) chooses one or more sources
  (`JustWatch`, `TVMaze`, `AniList`, `TMDB`) for the Upcoming Radar tab inside
  **Scheduled downloads**.
- **TMDB API key** (`tmdb_api_key`) stores an optional masked TMDB v3 API key or
  v4 Read Access Token (masked with dots when edited, with a **Show** toggle).

The JustWatch search and availability screens keep their own `Ctrl+R` region
pickers, and **Scheduled downloads → Settings** exposes the radar sources, TMDB
key, region, and poster preview controls in one place.

The first-level Global Settings menu deliberately contains only these seven
managers: **Download behavior**, **Services**, **DRM & vaults**, **Files &
naming**, **Proxy & VPN**, **Search & scheduled downloads**, and **Interface &
diagnostics**.
The rows below them in the table above are persisted compatibility keys and are
not duplicated on the top-level menu.

### Firefox import and interrupted downloads

Firefox import uses the selected Firefox profile's ordinary (unpartitioned)
session only. Cookies and local storage from containers and partitioned sites
are not merged into the service account.

For native HTTP transfers an interrupted part can be appended only if the new
range response confirms the original strong ETag. Legacy partials and responses
with missing, weak or changed validators restart that part from zero.

### Post-download hooks

Under **Settings → Download behavior**, set **Post-download hook command**
(`post_download_hook`) to run a local command or script after a delivery
finishes (and optionally **Run post-download hook on failure**,
`post_download_hook_on_failure`, which never runs on user cancellation):

- **Safe execution**: UniDL tokenizes the command template with `shlex.split`
  *before* expanding `{variable}` placeholders and runs with `shell=False`
  (default timeout `120s`), so spaces or shell metacharacters in titles or
  filenames cannot inject shell syntax.
- **Available placeholders & `UNIDL_*` env vars**: `{status}`, `{exit_code}`,
  `{service}`, `{title}`, `{title_kind}`, `{episode_name}`, `{season}`,
  `{episode}`, `{year}`, `{air_date}`, `{edition}`, `{save_name}`, `{quality}`,
  `{output_dir}`, `{output_file}`, `{output_path}`, `{artifacts_json}`,
  `{artifact_count}`, and `{failure}` (each also exported as `UNIDL_<NAME>`).
- **Secret isolation**: credentials, tokens, cookies, and DRM content keys are
  deliberately never passed to hook commands. Hooks receive a small portable
  environment (`PATH`, locale, terminal and standard home/temp variables),
  plus the documented `UNIDL_*` delivery metadata; unrelated variables from
  UniDL's parent process are not inherited.

### Files & naming

The global Settings list shows one **Files & naming** row rather than six
separate path/template rows. Its tabs are:

- **Output locations** — the `download_dir` setting plus `paths.subtitles`,
  `paths.commands` and `paths.exports`. Saving a path creates the directory but
  never moves existing files. Resetting one removes that override and returns to
  the configured/default location.
- **Naming templates** — `name_template_episode`, `name_template_movie`,
  `name_template_extra`, `episode_folder_template`, `name_template_sports`,
  `sports_folder_template`, `name_template_live`, `live_release_suffix`,
  `release_template` and `release_tag`, with context-aware episode, film,
  extras, sports, live and folder previews that update as you move across rows. These remain ordinary
  `settings.json` keys; the manager is only their coherent UI.
  `episode_folder_template` and `sports_folder_template` are edited in the same
  tab and control optional episode or sports (`TitleKind.EVENT`) folders below
  the service directory; they do not change the file name or move existing
  downloads. Sports/event VODs (`TitleKind.EVENT`) use `name_template_sports`
  (default `{league?}.{date?}.{title}.{session?}`) plus the standard release
  suffix. Live channels, programs and stations use `name_template_live` (default
  `{channel?}.{title?}.{date}.{time}`), and optionally append the release suffix
  with `{source}` set to `LIVE` or `DVR` when `live_release_suffix` is enabled.
  **Filename format** is the quick preset above those templates: **Dots (scene)**
  keeps the traditional `Real.Time.With.Bill.Maher.S24E29.720p...` form,
  **Spaces** uses `Real Time With Bill Maher S24E29 720p...`, and
  **Hyphens between sections** uses `Real Time With Bill Maher-S24E29-720p...`.
  The choice changes separators only; the templates still control which title,
  quality, audio, video and tag fields are present.
  Additional naming controls in this tab include **Preserve Unicode characters
  in filenames** (`unicode_filenames`, default on; off transliterates to ASCII),
  **Append REPACK release tag** (`repack_tag`), and **Multi-audio language tag**
  (`audio_lang_tag`: `off`, `auto` for `DUAL`/`MULTI`, or `multi_only`).
  Title templates also support `{air_date}` (normalized `YYYY-MM-DD`, used
  automatically for dated episodes without season/episode numbers) and
  `{edition}`; the release template supports `fps` (e.g. `50fps`, `60fps` from
  the selected video track), `edition`, `repack`, `lang_tag`, `audio`,
  `audio_channels`, `audio_full`, `atmos` and `video`. `{three_d?}`
  adds `3D` for an explicitly identified stereoscopic
  video track; the default places it after the picture-range tag, for example
  `H.265.DV.3D`. It is independent of DV/HDR and uses only the final selected
  video tracks. Custom templates can place or omit it. The other default fields
  produce names such as `AAC2.0`, `DDP5.1.Atmos` and
  `H.265`. These values are calculated only after the output picker is
  confirmed, from the tracks the user actually leaves selected—not from its
  automatic initial checkmarks or from the complete manifest inventory.
- **Advanced paths** — the running installation's **Service directory**,
  `home`, cache/temp/logs, tokens, cookies, helpers, CDMs and the default
  local vault. Paths remain read-only: click a row or press Enter to open its
  folder in the system file manager. The vault row opens its containing folder,
  not the database. Existing files are never moved and no path setting is changed.
  Viewing or opening paths creates nothing; missing directories are reported
  without creating them. Without a desktop opener, UniDL shows the full path
  instead.

The installed service path is derived from the running package, not guessed from
the working directory, so source, pip, virtual-environment and uv installations
show their own location. Copy a completed service package there, register it
under **Settings → Services → Register a service**, then restart UniDL. This
read-only row does not add a `paths.services` configuration key; existing
user-service, custom `UNIDL_SERVICES` and project discovery paths continue to
work as before.

The hidden compatibility keys remain available to code, existing settings files
and verification scripts. No service setting or Track output selection setting
is moved into this manager.

### Proxy & VPN

The global Settings list exposes one **Proxy & VPN** row. Its Routing tab accepts
an empty value (direct), a full `http(s)://`/`socks` URI, a name under `proxies`, or
a provider query such as `expressvpn:us`, `nordvpn:us`, `surfshark:gb`,
`windscribe:ca:toronto`, `proton:us` (`proton:us:new_york`, `proton:us12`), or
`gluetun` / `gluetun:jp`.
`proxy_downloads` separately controls whether native delivery core's segment requests use the
resolved route; UniDL's own API, manifest and licence requests remain on it.

The manager supports static HTTP/HTTPS/SOCKS endpoint pools and proxy providers:

- **ExpressVPN**: uses an explicit OAuth device-authorization screen (`l` on its
  provider row); rotating tokens are written owner-only under
  `<paths.tokens>/vpn/expressvpn_tokens.json` and refreshed headlessly later.
- **NordVPN, Surfshark, Windscribe**: use manual-setup service credentials
  stored in `unidl.yaml`.
- **Proton VPN**: selects logical servers by country (`proton:us`), city
  (`proton:us:new_york`), or server number (`proton:us12`), with optional
  `server_map` aliases and credentials from `unidl.yaml` or cached
  `<paths.tokens>/vpn/protonvpn_tokens.json`.
- **Gluetun**: connects to a Docker Gluetun HTTP proxy (`url` or `host`/`port`,
  or per-region `instances` map) and optionally verifies the active exit country
  via Gluetun's Control Server `/v1/publicip/ip` when `verify_region: true`
  (with optional `api_key`).
- **Live exit IP & timezone check**: click **Check IP** or press `i` inside
  **Proxy & VPN** (works for both direct and proxied routes) to inspect the
  resolved exit IP, city/region/country, timezone, ASN/ISP, and lookup source
  (`ipinfo.io` with optional `ipinfo_token` in `unidl.yaml`, plus automatic
  fallback), with clickable **Copy** (`c`) and **Close** (`Esc`/`Enter`) actions.

Providers are resolved only when selected and do not change the computer's
system VPN/default route. Hola still requires an external process and is not a
silent URI fallback. A service-level Proxy setting remains available and
overrides the app-wide route when non-empty.

### Remote notifications

Open **Settings → Remote notifications** (or via `ctrl+p`) to configure remote
push alerts for **Telegram Bot**, **Discord Webhook**, **Bark**, **ntfy**, or a
**Generic HTTPS Webhook** (`https://` required for remote hosts; loopback
`http://` permitted for local relays). You can toggle notifications independently
for `done`, `failed`, `needs_auth`, and `waiting_release`, and verify channels
immediately with **Send test** (`t`). Channel secrets are persisted inside
`settings.json` (`0600`) and redacted from logs and error messages.

### Media library metadata, Disk guard, and Track presets

- **Download behavior** includes three opt-in/protective controls:
  - `write_media_nfo` (default off): writes UTF-8 Kodi / Jellyfin / Emby / Plex
    `.nfo` files beside completed videos. A folder layout containing `{series}`
    also gets a `tvshow.nfo` in the series folder. Flat layouts never share show metadata.
  - `save_media_artwork` (default off): saves `<filename>-poster.<ext>` and episode
    thumbnails beside completed videos. Explicit series folders use `poster.<ext>`.
    Artwork reuses the preview cache before making a credential-free request.
  - `disk_warn_gb` (default `5 GB`): warns before a download starts when free
    space on the output filesystem falls below the threshold.
- **Files & naming → Disk & cache**: displays live free/used disk space for
  downloads and temp filesystems. Cleanup skips active sessions and only removes recognized
  VOD caches idle for at least 24 hours after acquiring their download lock. Live capture
  data and unrelated files are left alone. A separate action clears the poster
  cache.
- **Track presets** (`P` inside a service or download screen): switch between
  built-in profiles (`Archival 4K`, `Compact 1080p`, `Subtitles only`, `Audio
  only (Best)`) or save/delete your own reusable track-rule presets.

Two things happen on **every** run regardless of these settings:

- the UniDL command is written to `<paths.commands>/<service>/<name>_<timestamp>.txt`
- acquired `KID:key` pairs are stored in the key vault with the service and title

## Tracks and output

Each service page places a **License and vaults** section immediately before
this shared section. It controls licence timing and that service's local/remote
vault lookup, storage, and target lists. These settings are independent per
service when explicitly overridden; otherwise they inherit the values from the
global **DRM & vaults → Vault policy** and **Services** settings. Home-screen
remote search and manual key-add permissions remain global. Press `r` on a
service policy row to clear its override and return to the global value. Rows
display the effective value and mark whether it follows global settings or is a
service override. Explicit off and explicit empty destination selections are
overrides, not missing values. Opening an editor never saves inherited defaults.

With **License action → License after final track selection**, only the final selected
encrypted tracks contribute KIDs/PSSH values to vault lookup and licensing.
Unselected manifest renditions are not queried or licensed.

**Dolby Vision hybrid output** is a separate post-download transformation, not a
manifest profile and not a replacement for final track selection. When enabled,
Core adds the matching DV/HDR10 ingredient to the selected ladder so both
ingredients receive normal service-owned licence/vault handling. After both
decrypted files finish, `ffmpeg`, `dovi_tool` and `mkvmerge` inject the DV RPU
into the HDR10 base and pass one hybrid video to the final mux. It is disabled
by default, ignored for live/replay streams, and safely leaves the original
tracks alone when one layer, compatible frame rate, duration, frame count or
HEVC data is missing. The DV input is the lowest-resolution available DV layer;
its resolution need not match the HDR base. `dovi_tool` must be installed and available on `PATH` (or
selected with `UNIDL_DOVI_TOOL`). The pipeline normalizes the RPU with dovi mode 3,
runs bounded `ffmpeg cropdetect` to compute L5 active-area crop offsets, and
reads base-layer `MaxCLL`/`MaxFALL` luminance values into L6 via `dovi_tool --edit-config`.
When `generate_dv_from_hdr10p` is enabled and an HDR10+ stream has no matching DV donor,
UniDL can additionally synthesize Dolby Vision Profile 8.1 RPU metadata using
`hdr10plus_tool` (`UNIDL_HDR10PLUS_TOOL`) and `dovi_tool`.

This section is **Track output selection**. Its settings answer which parsed
tracks native delivery core will download, keep and mux into the result. By
themselves they are not a licence-track picker and must never silently decide a
service's PSSH seed, requested KIDs or licence profile/API route.

That boundary applies to every setting in the table below. In particular,
`video_quality`, `video_codec`, `video_range`, the audio/subtitle settings and the
interactive checkboxes select output only. Changing the output from 720p to 4K,
AAC to Atmos, or one language to another does not implicitly rewrite a service's
licence plan.

If a platform has a configurable licence-track rule, it appears separately in
that platform's own service section, with an explicit name such as
`license_tracks`, `license_profile` or `pssh_video_profile`. The two settings may
offer similar-looking qualities or track classes, but they remain separate even
when their defaults happen to match. By default licence acquisition finishes
before the interactive output picker, so the later output representation is not
runtime input to a licence request.

**License action → After** is the explicit exception: it waits for the final
picker and hands Core only those encrypted tracks for vault/licence resolution.
**Before** uses the normal pre-selection inventory. **Custom** lets a supporting
service choose its own plan and is not offered by undeclared services. This
does not let services read shared quality/language settings to choose a provider
API request. See [License action](drm.md#license-action) for precedence,
compatibility and DASH/HLS/ISM scope.

| Setting | Values | Default |
|---------|--------|---------|
| `track_mode` | `interactive` / `auto` | `interactive` |
| `output_scope` | `package` / `video` / `audio` / `subtitle` / `custom` | `package` |
| `output_types` | comma separated `video`, `audio`, `subtitle` (Custom only) | `video,audio,subtitle` |
| `video_selection` | `best` / `all` | `best` |
| `video_quality` | `best` / `2160` / `1440` / `1080` / `720` / `480` / `worst` | `best` |
| `video_codec` | `any` / `h264` / `h265` / `h266` / `av1` / `vp9` | `any` |
| `video_range` | `any` / `sdr` / `hdr10` / `hdr10+` / `hlg` / `dv` | `any` |
| `audio_codec` | `any` / `aac` / `ac3` / `eac3` / `ac4` / `opus` / `flac` / `alac` / `mp3` | `any` |
| `audio_profile` | `any` / `atmos` / `main` / `description` / `commentary` / `dialog` | `any` |
| `audio_quality` | `best` / `worst` | `best` |
| `audio_channels` | `any` / `2` / `6` / `8` | `any` |
| `audio_langs` | comma separated BCP-47/ISO tags, empty = best language | empty |
| `default_audio` | `auto` / `original` / one language tag; only final selected audio participates | `auto` |
| `default_subtitle` | `auto` / `original` / one language tag; only final selected subtitles participate | `auto` |
| `subtitle_output` | `muxed` / `external` / `none` | `muxed` |
| `audio_selection` | `best` / `all` | `best` |
| `sub_langs` | comma separated, `all`, or empty to skip | `all` |
| `subtitle_kinds` | comma separated `normal`, `forced`, `sdh`, `commentary`, `audio_description`, or `all` | `normal,forced` |
| `subtitle_selection` | `all` / `best` | `all` |
| `audio_codec_priority` | comma-separated codecs (e.g. `atmos,eac3,ac3,aac`) | empty |
| `subtitle_type_priority` | comma-separated kinds (e.g. `normal,forced,sdh`) | empty |
| `merge_video` | on / off | off |
| `require_video` | on / off | off |
| `require_audio` | on / off | off |
| `require_subtitles` | on / off | off |
| `drop_video` | regex | boundary-aware `trick` / `trickplay` / `thumbnail` / `image` |
| `sub_format` | `srt` / `vtt` / `ass` / `raw` | `srt` |
| `mux_format` | `mkv` / `mp4` | `mkv` |
| `live_mux_format` | `""` (app-wide) / `ts` / `mkv` / `mp4` | inherits global (`ts`) |
| `embed_chapters` | `on` / `off` | `on` |
| `download_attachments` | `on` / `off` | `on` |
| `audio_format` | `source` plus `mp3`, `flac`, and `alac` when supported | `mp3` when supported, otherwise `source` |
| `workers` | integer | `16` |
| `concurrent_tracks` | on / off | on |
| `check_segments_count` | on / off | inherits global (`on`) |

`track_mode` decides whether the ladder is shown for confirmation or applied
silently. In `interactive` mode the picker arrives with the automatic selection
already checked, so `enter` accepts it. Those checkboxes still control only the
tracks handed to native delivery core for output. In the default DRM order they
appear after key acquisition. With the explicit compatibility switch on, Core
also uses the resulting track objects to locate their own KIDs/init data, without
turning any checkbox into a service profile choice.

`output_scope` controls the media types that automatic selection is allowed to
choose. `package` is the compatibility default and selects video, audio and
subtitle tracks as before. `video`, `audio`, and `subtitle` are useful for batch
jobs such as collecting every episode's subtitles without opening the picker.
`custom` reads the comma-separated `output_types` value. `video_selection` and
the existing `audio_selection`/`subtitle_selection` then choose either the best
matching track(s) or all tracks that pass the filters. Narrow scopes disable
automatic muxing so each selected track remains an independent output with a
track-aware filename.

The selected scope and Best/All rules are written into saved command metadata
and native exports. Re-running a command uses its exact selected indexes; an
imported native export restores its saved output scope before automatic
selection.

When an automatic rule has no match, a single title is offered the normal manual
picker. Any matching media types remain checked and the unmatched type is left
unchecked, so the user can repair only the part that needs attention. In a
batch, the title is recorded as skipped and the remaining titles continue; the
batch never pauses waiting for a picker that cannot share one answer across
episodes.

Automatic selection treats language, codec, profile, channels and subtitle type
as hard filters combined with AND. `best` or `worst` only ranks tracks remaining
after those filters; it never widens them. If no track matches, UniDL reports the
conditions and opens the normal Track Picker so the user can choose manually
without cancelling the delivery. `Atmos` is an audio profile, not a codec;
`audio_codec=atmos` remains accepted as a legacy alias for `audio_profile=atmos`.
Language matching accepts exact BCP-47 tags and their primary language (so
`es-419` matches `es`), while `und` and unknown provider tags are not guessed.

Subtitle conversion preserves each cue's positioning during timing repair and
deduplication. Choose **ASS + MKV** to retain common top/bottom positions, cue
coordinates and basic emphasis. SRT retains the common `{\an8}` top-alignment
extension, whose support depends on the player; it cannot express full layouts.
WebVTT preserves cue settings, STYLE/REGION blocks and markup. Original keeps the
downloaded subtitle unchanged. MP4 requires compatible `mov_text` subtitles and
may lose positioning when muxed. See
[track-selection.md](track-selection.md#subtitle-format-and-positioning).

`audio_format` applies to audio-only titles and Audio-only output scope. Its choices are discovered
from native delivery core at runtime, so the settings panel never advertises an encoder the
installed engine cannot provide. See [audio.md](audio.md).

`default_audio` controls the default playback audio in a muxed MKV/MP4, separately
from `audio_langs`, which controls downloading. Choose Auto, Original, or one
language. Missing preferences warn and fall back to Auto; they never add tracks
or cancel a download. Each batch title resolves the preference after its final
selection. Exports and saved commands preserve it. See
[track-selection.md](track-selection.md#default-audio-in-the-muxed-file) for
priority, regional matching, live recording, and container limitations.

`default_subtitle` is the corresponding muxed-subtitle setting. It is separate
from `sub_langs` and `subtitle_kinds`: those settings choose what is downloaded,
while this setting only marks one already-selected subtitle as the container
default. It supports Auto, Original, and one language tag, including service
sidecar subtitles; missing matches fall back to the selected original subtitle
or leave the default flag unset with a warning. See
[track-selection.md](track-selection.md#default-subtitle-in-the-muxed-file).

`subtitle_output` controls where the selected subtitles go: `muxed` embeds
them in the final container, `external` keeps them as sidecar files beside the
audio/video output while muxing only audio and video, and `none` skips subtitle
downloads entirely. The service-level value may inherit the app-wide choice.

### Do not remove `drop_video` without reading this

Trick-play and thumbnail ladders are video tracks with tall dimensions. A real
example: a `1280x1440` thumbnail track can beat the genuine `1920x1080`
video when "best" was decided on height. The default regex keeps them out of
quality selection. Its terms are bounded so a normal title such as `Strickland`
is not mistaken for a `trick` track. Existing settings containing the original
`trick|thumbnail|image` default are upgraded at runtime. The legacy scripts
passed `-dv 'trick|thumbnail'` for the same reason.

## Chapter metadata

**Fetch chapter metadata** is independently configurable for each service, either
in its own settings or under **Settings → Services → Chapter metadata by service**.
Both editors save the same service-scoped value. Services without an explicit
choice inherit the legacy global value (on for a new install), so upgrading does
not silently re-enable previously disabled chapter requests. Turning it
off skips chapter endpoints and optional chapter fields before playback is
created; `embed_chapters` remains a separate per-service output choice that
controls only container muxing. Chapter metadata is best effort: a missing,
malformed or temporarily unavailable response is reduced to no chapters (with a
warning where the service can report one) and never prevents playback, licence
acquisition, downloading or muxing.

## Actual video bitrate

Open **Settings → Services → Actual video bitrate by service** to change the
global default (on for a new install) or toggle individual registered services.
The same **Fetch actual video bitrate** switch is available in each service's
settings. Both editors save the same service-scoped `fetch_actual_bitrate`
value. A service without an override follows the global default; changing the
global row does not overwrite service choices. Press `r` on a service row to
remove its override, or on the global row to restore the on default. Existing
global preferences survive this move from **Download behavior**.

Measurement still runs only after final video selection, with the download
details screen already visible. It samples selected video tracks, not the full
manifest inventory, and may correct their colour-range labels and final naming
using the same probe. It adds no probing to the initial manifest/track listing.
Off skips this probe entirely and retains the manifest bitrate and colour
metadata. Live recording is not probed, and unavailable or unreliable samples
are omitted without failing the download.

## Title attachments

**Fetch title attachments** is independently configurable for each service in
its own settings or under **Settings → Services → Title attachments by service**.
Services should check `fetch_attachments_enabled()` before requesting optional
posters, thumbnails or artwork, then place them in `Playback.attachments`.
UniDL previews attachments beside Chapters and Lyrics.

**Download title attachments** is a separate per-service switch under
**Tracks and output** (`download_attachments`, on by default to preserve existing
behavior). It saves available attachments under a separate
`<save name>.attachments` directory only after the media download succeeds.
Turn fetching on and downloading off to retain attachment counts, previews,
saved-command metadata and exports without automatically saving attachment
files. The download switch does not enable metadata fetching, remove existing
files, or affect explicitly opening a preview. Attachments are auxiliary: a failed
attachment never fails an otherwise successful media download, and attachments
are never muxed into media.

## Declaring service settings

```python
from ...core.settings import Option, Setting

SETTINGS = [
    Setting(
        key="dma",
        label="Live market (DMA)",
        kind="choice",
        options=[Option("auto", "Auto from account"), Option("501", "New York (501)")],
        default="auto",
        help="Which local station feed to request for live TV.",
    ),
]
```

`kind` is `choice`, `bool`, `text` or `int`. `resets_session=True` marks a
setting that invalidates the login; the panel labels it `(signs out)` and core
calls `logout()` when it changes. A platform, API-version, region, manifest or
delivery selector is not an authentication invalidation: it must leave every
other variant's token and cookie untouched and therefore must keep
`resets_session=False`. Only an explicit user sign-out (or a provider response
that definitively invalidates that selected session) may clear authentication
state.

Declare only settings that the service genuinely supports. `platform`, `region`
and `dma`, when present, are routing/profile selectors rather than output
resolution settings. Switching them must preserve each route's independent
token and cookie cache. Account versus TV-provider login belongs to the
service-home `Sign in` action.

The public example service declares `manifest_profile` with `hd` and `uhd`
values. This chooses a provider source before playback authorization; it does
not replace the shared `video_quality`, `video_codec` or `video_range` settings
used after parsing the returned manifest.

## Reading

```python
self.settings.get("dma")            # your own
self.settings.get("video_quality")  # shared
self.settings.get("debug")          # global, resolved through the parent scope
```

One object, three scopes, resolved by fallback. Most service settings shadow a
global key when a service declares the same name. Shared policy keys
(`fetch_chapters`, `fetch_actual_bitrate`, `license_action`, vault gates, and vault target lists)
instead inherit the global value until a service explicitly saves an override.
An explicit `false` or empty target list is still an override. Press `r` on an
inherited service-policy row to remove that override and resume global fallback.

## Storage

`<paths.home>/settings.json`, keyed by service id, with `@global` reserved for the
global tier. Overrides passed in code (used by the verification scripts) apply
for one run and are not written.
