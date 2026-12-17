# Configuration

[English](configuration.md) | [简体中文](zh-CN/configuration.md)

## First launch: no YAML required

After installation, run `unidl` (or `python -m unidl`). A missing YAML file
does not prevent startup. On first launch, Home shows the actual download
directory with a clickable link to review or change it.

If there is no local configuration, the bundled, credential-free `unidl.yaml`
supplies project-relative defaults: `downloads/<service>/`, `download_commands/`,
`exports/`, and runtime state beside the expected local file. For example,
starting a packaged install from `D:\unidl` uses `D:\unidl\downloads`. An
explicit `UNIDL_HOME` still redirects runtime state when no local file is loaded.
Use **Settings → Files & naming → Output locations → Finished downloads** to
change the destination without editing YAML.

The saved **Finished downloads** preference wins over YAML `paths.downloads`.
An existing local YAML keeps its path behavior, including the home-directory
fallback for omitted entries. Setting `paths.home` changes runtime state, not
the finished-media directory. Existing files are not moved.

Use `--config PATH` only to choose a specific file. For example,
`unidl --config ./unidl.private.yaml` does not read `unidl.yaml`; editing the
latter will not change that run. Keep using the same explicit path on later
launches. Source installs normally use their checkout's `unidl.yaml`; packaged
installs use `unidl.yaml` in the current directory if it exists. If the expected
file is missing, bundled relative paths use that same directory as their base,
not the package installation directory. On Home, **Config** can create the
local file. **Readiness → Where things are kept** reports the config path
(including when it was not found), runtime home, and effective download folder.

UniDL has two configuration tiers:

- unidl.yaml stores paths, device definitions, credentials, helpers, proxies and
  service-owned static values.
- settings.json under paths.home stores interactive preferences such as quality,
  output tracks, theme, locale, vault policy and the selected CDM.

If you choose to use a custom YAML, pass it explicitly when starting UniDL:

~~~console
python -m unidl --config ./unidl.yaml
~~~

Relative paths are resolved from the directory containing that YAML, not from the
process working directory. This keeps a checkout portable. Absolute paths and
environment variables are supported for private installations.

## Minimal YAML

~~~yaml
paths:
  home: .
  commands: ./download_commands
  exports: ./exports
  keys_db: ./db/keys.db
  downloads: ./downloads
  helpers: ./helpers
  cdm: ./cdm
  cookies: ./cookies
  tokens: ./tokens

cdm:
  default: widevine-test
  devices:
    widevine-test: ./cdm/widevine/device.wvd
    playready-test: ./cdm/playready/device.prd
    monalisa-test: ./cdm/monalisa/device.mld

credentials: {}
helpers: {}
proxies: {}
services: {}
~~~

The exact service settings and credential fields are declared by each service.
Unknown path keys are ignored so a typo cannot silently redirect runtime state.

## Paths and runtime state

**Settings → Files & naming → Advanced paths → Service directory** shows the
services folder of the running installation, alongside runtime paths. Click a
row or press Enter to open its folder (the containing folder for the key vault),
without editing its path or moving existing files. Viewing or opening paths
creates nothing; missing directories are reported without creating them. The
service row does not add a YAML path override. See
[Files & naming](settings.md#files--naming).

paths.home is the root for disposable and account-bearing state. Most runtime
directories below are derived from it; finished downloads are the exception:

| Path | Purpose |
|---|---|
| downloads | Finished media, grouped by service. Bundled defaults use `./downloads`; this is not derived from paths.home. |
| commands | Saved command/export text, grouped by service. |
| exports | Re-importable resolved-title JSON documents. |
| cache / temp | Manifest, segment and transient working data. |
| logs | Timestamped session and per-task debug logs. |
| tokens | Service login and refresh state. |
| cookies | Browser cookie profiles, grouped by service. |
| cdm | Local device files, grouped by DRM system. |
| keys_db | Local SQLite content-key vault. |
| subtitles | Service-fetched subtitle sidecars. |
| helpers | Service helper assets and modules. |

### Finished-file layout and failed tasks

Finished media is grouped under `downloads/<service>/`. The optional
`episode_folder_template` setting adds another relative folder layer for
episode titles only; movies, live programs and audio titles stay directly in
the service folder. For example, `{series}/{season}` produces
`downloads/<service>/<series>/Season 01/<file>`. Available fields are
`{series}`, `{season}`, `{season_number}`, `{year}`, `{season_episode}` and
`{service}`. For episodes, `{year}` uses the series premiere/release year when
the service provides it, and otherwise falls back to the episode's year. The
template is validated as a relative path and cannot escape
the service directory. An empty value preserves the flat service layout.

During a VOD download, track files, sidecar subtitles and mux output are
staged in an isolated per-task workspace under `paths.temp` (`--tmp-dir` on
the downloader CLI). A successful task commits only its finished artifacts
to the destination folder. If the paths are on different volumes, the
finished file is copied to a temporary name on the destination volume and
published only after the copy succeeds. A failed or cancelled task
removes that workspace by default, so partial files do not accumulate beside
completed downloads. `keep_failed_intermediates` can be enabled when debugging
to retain that failed workspace. Valid segments and completed track-stage
checkpoints are separate from failed debris: `resume_parts` enables their
reuse after failure or cancellation, while `keep_temp` retains caches after
success. Checkpoints are cleared only after the final output is committed
successfully. This staging cleanup applies to VOD, not
captured live recordings. A real-time live mux writes its growing file visibly
in the service download folder; separate live tracks use a visible
`<name>.recording/` folder. Back finishes and commits the recording normally,
then cleans superseded tracks. Quit or a failed finish keeps already-written
recordings without starting additional processing.

Core creates directories on demand and applies owner-only permissions to
credential, device, key and log state where the operating system supports them.

## CDM entries

Each cdm.devices value maps a user-facing name to a .wvd, .prd or .mld file. The
file suffix determines the DRM system; a mismatched system is refused rather than
silently falling back to another device. A MonaLisa device also needs the wasm
module declared by its .mld file.

The TUI's DRM & CDM manager can discover devices under paths.cdm and configured
search paths. A service may offer a service-specific CDM setting; that choice is
kept separate from the app-wide default and from output-track settings.

Remote CDMs are declared under remote_cdm and are selected by name. Alongside
standard pywidevine/pyplayready `serve` endpoints, Decrypt Labs **KeyXtractor**
(`type: keyxtractor`, schemes `ChromeCDM`, `L1`, `L2`, `SL2`, `SL3`) is also
supported with optional `service`, `service_map`, `service_certificate`, and
`get_cached_keys` fields. The endpoint receives only the challenge/parse
operations supported by its DRM system. Use HTTPS and keep its token in a private
configuration file. When editing an existing remote CDM in the TUI, saved
tokens/passwords are masked with dots and can be revealed on demand with **Show**.

Services can opt into incomplete TLS chain recovery through
`unidl.core.network.request_with_aia_fallback()`. It retries with intermediate
certificates only when they chain to an already trusted CA. Certificate issuer
requests run separately, without service credentials or redirects. It does
not disable certificate or hostname checks on the service request.

## Vault entries

Declare one or more local/remote vaults under key_vaults (including `sqlite`,
`HTTP`, `api`, and read-only Decrypt Labs **KeyVault** via `type: keyvault` /
`decryptlabs`). The vault manager supports enable/disable, read/write policy,
service filters and manual KID:key entry. The TUI can edit these resources
without hand-editing YAML, masking saved tokens/passwords with dots (with a
**Show** toggle) and guarding against accidentally overwriting an existing
`unidl.yaml` that was not loaded into memory. Keep vault tokens and keys private.

For HTTP vaults, keep any operator-required trailing slash in the endpoint URL;
some routers distinguish `/vault` from `/vault/`. A `supported_services` list is
an explicit capability declaration for home-screen remote search. Automatic
lookup and storage use the active service ID directly, while `service_map` aliases
are applied to explicit searches.

## Git service repositories (`service_repos`)

External service packages can be tracked directly from Git repositories under
`service_repos` (each entry is a repository URL string or a mapping):

~~~yaml
service_repos:
  - url: https://github.com/org/unidl-services.git
    name: custom-services   # optional folder name under <home>/service_repos/
    branch: main            # optional branch or tag
    subdir: services        # optional subdirectory inside the repo
    ttl_hours: 24           # minimum interval between non-forced pulls
    enabled: true
~~~

Manage repositories in the TUI under **Settings → Services → Git service
repositories** (Add, Edit, Toggle, Delete, Refresh, Force refresh) or run
`unidl refresh-services [--force]` from the CLI. Non-forced pulls honor
`ttl_hours`, and every pull refuses to overwrite a clone that has uncommitted
local edits (dirty-clone guard).

## Proxy providers and IP info (`proxy_providers`, `ipinfo_token`)

In addition to static `proxies`, `proxy_providers` supports `expressvpn`,
`nordvpn`, `surfshark`, `windscribe`, `protonvpn` (`proton:<country>[:city|#num]`),
and `gluetun` (`gluetun[:country]` with optional `instances` map and
`verify_region: true` checking Gluetun Control Server `/v1/publicip/ip`).
An optional `ipinfo_token` top-level key (or `ip_info.token`) supplies an
ipinfo.io token for the live **Check IP** (`i`) exit-IP and timezone lookup in
**Settings → Proxy & VPN**; without a token, UniDL still queries free endpoints
with automatic fallback.

## Service-specific quality settings

The public example service exposes a `manifest_profile` (`hd` or `uhd`)
independently of its `license_profile`. A provider can also declare independent
codec, encryption or bitrate-adaptation source choices. The shared
`video_quality` setting is applied only after a returned manifest is parsed; it
does not choose which manifest profile a service requests.

## Credentials and cookies

Credential slots are declared by the service. Values live under that service's
namespace and are never shared implicitly with another service. Cookie profiles
are selected by profile name and read only from `<paths.cookies>/<service>/`.
You can import cookies from a local Firefox profile directly inside the TUI via
**Settings → Services → Firefox cookies** or by clicking **Extract from
Firefox…** (or pressing `f`) inside any service's **Cookie profile** picker;
UniDL reads a temporary WAL-safe snapshot of `cookies.sqlite` (and optionally
inspects legacy `webappsstore.sqlite` and modern LSNG `localStorage`) and writes
standard Netscape cookie files.

Use a private override for real values:

~~~console
python -m unidl --config ./unidl.private.yaml
~~~

Do not commit credentials, refresh tokens, cookies, device files, content keys,
signed URLs or remote-vault/CDM bearer tokens.
