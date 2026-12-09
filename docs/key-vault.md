# Key vault

[English](key-vault.md) | [简体中文](zh-CN/key-vault.md)

An ordered set of content-key stores. With no `key_vaults` configuration this
is one local SQLite database at `paths.keys_db`; it can also include more SQLite
files and HTTP API vaults. **Settings → DRM & vaults** manages the definitions and
enabled state; its **Vault policy** panel chooses exactly which enabled backends
participate in lookup, search and writes.

## Why it is worth having

Keys are reused far more than you would expect. A single title often issues
**one KID for every encrypted track** — all video renditions and all audio
streams. The first key fetched can therefore cover the whole title, and a repeat
download needs no licence exchange at all.

This is also true within one run, which is why the vault pays for itself before
you have downloaded anything twice.

## Design, and what was borrowed

Borrowed from unshackle (`unshackle/core/vault.py`,
`unshackle/vaults/SQLite.py`, `docs/guide/vaults.md`):

- **Match by KID, never by PSSH.** A PSSH box can differ between requests for
  the very same content — some services even return a CENC header rather than a
  PSSH box. A KID only changes when the media itself changes.
- KID and key stored as **32 lowercase hex characters, no dashes**, compared
  `COLLATE NOCASE`.
- An **all-zero key is not a key**: lookups skip it, writes reject it, so a
  placeholder can never mask a real key.
- `UNIQUE(kid, key)` so re-adding is a no-op rather than a duplicate.
- SQLite in WAL mode, `synchronous=NORMAL`, 30 second busy timeout, one
  connection per thread — the UI thread and the download worker share the file.

Deliberately **not** borrowed: unshackle gives every service its own table named
after the service tag. unidl uses one table with a `service` column instead:

- global "which title did this KID come from" is one indexed query, rather than
  enumerating `sqlite_master` and querying every table — a limitation unshackle
  documents for its own `kv search`
- provenance is per row, not per table: title, source, cdm, timestamp
- no table name is ever interpolated into SQL (unshackle's source carries three
  `TODO: SQL injection risk` comments about exactly that)

## Schema

```sql
CREATE TABLE keys (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kid        TEXT NOT NULL COLLATE NOCASE,
    key        TEXT NOT NULL COLLATE NOCASE,
    service    TEXT NOT NULL COLLATE NOCASE,
    title      TEXT,
    pssh       TEXT,
    source     TEXT NOT NULL DEFAULT 'license',
    cdm        TEXT,
    origin     TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(kid, key)
);
CREATE INDEX keys_kid_idx     ON keys(kid);
CREATE INDEX keys_service_idx ON keys(service);
CREATE INDEX keys_title_idx   ON keys(title);
```

| Column | Meaning |
|--------|---------|
| `kid`, `key` | 32 lowercase hex each |
| `service` | the service id, or `unknown` for a deliberately unscoped manual row |
| `title` | the save name, so a key can be traced to a title |
| `pssh` | when known; informational only, never used for matching |
| `source` | `license` (fetched from the service), `vault` (remote backfill), or `manual` |
| `cdm` | which configured device obtained it |
| `origin` | the explicit writer, such as `tui` for manual entry |

## Where it sits in the pipeline

```
parse manifest  ->  KIDs known
                ->  vault lookup
                    all KIDs found?  ->  use them, no license request
                    any missing?     ->  license unresolved KIDs, merge, then store
                ->  shared output track selection
```

Parsing must come first: the manifest is what reveals the KIDs. The order in
`tui/session.py:_process` is `load_tracks`, `resolve_keys`, then output track
selection for this reason. The vault and licence inventory normally cover the
full parsed encrypted ladder; services may enable **License after final track
selection** to use only their final selected encrypted tracks.

The lookup returns a complete set only when it can skip the licence exchange. A
partial hit is retained on the playback while the service's own licence path
obtains the missing KIDs; core then merges both sets by KID. This matters for
PlayReady, where one PSSH/WRM header can return only its own key. PlayReady
headers already covered by the vault are skipped, but a header carrying another
KID is still sent to that service's licence endpoint. Init-data discovery runs
before the final all-cached decision when a manifest can hide additional KIDs
(for example an HLS media playlist or a Widevine v1 PSSH).

Each queried vault writes its own result to the session log, including its name
and whether it is local or remote. Results distinguish a complete hit, a partial
hit with a missing-key count, no matching keys, and a failed/unavailable lookup.
Counts refer to the KIDs still missing when that vault was queried, not to all
KIDs in the title. Disabled, unselected, or unnecessary vaults are not queried
and are not reported as misses. The final all-cached summary lists only vaults
that actually supplied keys. This reporting does not add requests or change
lookup order, backfill, or licence fallback.

This ordering also applies when a service declares `USES.drm = self`
and local or remote lookup is enabled.
Immediately before its service-owned `get_keys()` call, Core performs the same
local-first/remote-second lookup using the KIDs already present in the parsed
inventory. A complete hit skips that service's licence request; a partial hit is
placed in the DRM context and merged with the keys returned by the service. The
service still owns its session, challenge and licence endpoint — a vault is never
used as a replacement transport. With the remote switch off, Core only queries
permitted local vaults. If such a service
discovers additional per-track PSSH/KIDs only while running its own parser, it
continues through that parser and the service licence path; Core never guesses a
KID-only request for it.

The service page's **License and vaults** section controls local/remote lookup,
automatic storage, and target lists. Without a saved service override, each row
inherits the global **DRM & vaults → Vault policy** value. The UI displays the
effective value and its source; `r` removes a service override. Explicit off or
an explicit empty destination selection is an override, not a missing value. With
**License after final track selection** enabled, only selected encrypted tracks'
KIDs/PSSH values are sent to vault lookup or licensing; unselected renditions
from the manifest are ignored.

Lookup prefers a same-service match, then falls back to any service. KIDs are
globally unique in practice, so a key imported under one service name still
serves another.

## Inspecting

From the interface, press `/` and type a KID, a `kid:key` pair, or part of a
title. Key results show the service, title, source and date; `ctrl+y` copies the
pair.

**Search vaults** is a separate home-search multi-select setting. Its
default selects the local SQLite vaults only, so local matches remain immediate
and offline. An empty selection turns key search off. Remote backends appear in
this setting only when their YAML entry explicitly declares `searchable: true`
and the adapter has enough information to search safely.

For an exact KID, **Search remote vault** is the first result whenever at least
one selected remote backend supports it. Nothing remote happens while typing.
Selecting that row queries the sole selected remote directly; with several, a
single-choice picker asks which backend to contact. A service-aware HTTP vault
can offer **All supported platforms** first, followed by its
declared platforms. Choosing one platform sends only that platform's `GetKey`
request for each candidate KID; **All** intentionally walks the finite
`supported_services` list and stops at the first hit. The result is displayed and
can be copied, but is not silently written into a local database.

### Adding one or more keys

On that same search screen, click **Add keys** or press `ctrl+n`. It is also in
the command palette as **Add keys to vault**. When opened from inside a service,
that service is already selected; from the global screen, type a platform name or
service id and choose a live filtered result. The typed query stays visible. Edit
or delete the selected id to clear it and immediately choose another service;
only the first eight matches are mounted, rather than a 150-service dropdown.

On wide terminals, the service and optional title sit side by side; narrow
terminals stack them. Selecting a service collapses its suggestions until the
query is edited again. The key editor scrolls independently of the destination
and action rows, which stay available at the bottom. Actions use compact,
single-line controls; validation and conflict details scroll into view before
confirmation.

The editor takes one `KID:key` per line. It also accepts copied `--key KID:key`
arguments, several direct pairs in a JSON or command line, dashed UUID-shaped
KIDs, upper-case hex and a full-width colon. Blank lines are ignored. Every other
line must parse, every half must normalize to 32 hex characters, an all-zero key
is refused, identical pairs are de-duplicated, and two different keys for the
same KID in one paste are an error. The entire batch is checked before anything
is written.

Before saving, **Choose vaults** opens a multi-select list of every writable local
and remote backend. Its initial selection comes from **Vaults receiving acquired
keys**; remote destinations are initially omitted while **Use remote key vaults**
is off. This screen is an explicit one-operation override, so deliberately adding
a remote destination here authorizes this batch to leave the machine without
changing the global automatic-playback setting.

Each selected SQLite file writes the whole batch in one transaction. A pair
already present is reported as `already stored`. A KID already mapped to another
key is a conflict: the first press writes nothing and names the database that has
the conflict; only the explicit **Replace conflicts and add** press removes those
conflicting rows and commits the new batch in that database. Transactions are
atomic per database, not across unrelated files or HTTP servers. Destinations are
independent: one failure does not roll back successful destinations, and the
result names every target without printing full key pairs. `no_push: true`
backends are shown as read-only and cannot be selected as write destinations.

From the command line:

```bash
unidl keys                                          # summary by service
unidl keys 96a9ef1af1094578974d4c09ef8fcecc         # one KID
unidl keys 96a9ef... --service example
```

## API

```python
from unidl.core.vault import KeyVault

vault = KeyVault(config.paths.keys_db)

vault.add("example", kid, key, title="Show.S01E01", source="license")
vault.add_pairs("example", ["kid:key", ...], title="Show.S01E01")
preview = vault.preview_pairs(["kid:key", ...])
result = vault.add_many(
    "example", ["kid:key", ...], title="Show.S01E01", source="manual"
)

vault.get_key(kid, "example")              # str | None
vault.get_keys([kid, ...], "example")     # dict, only what was found
vault.find("Big.Brother")              # by KID, kid:key, or title text
vault.by_service("example")
vault.stats()
```

Helpers: `normalize_hex()` accepts dashed, uppercase and quoted forms;
`split_pair()` parses `kid:key`; `is_null_key()` identifies the all-zero key.

## Turning reuse off

Reusing a stored key is most of the value here, but it has to be possible to switch
off — otherwise there is no way to make a run actually talk to the licence server.

The unified **Vault policy** panel contains the master safety switches and four
independent remote-operation switches:

- **Use the local key vault** — on by default
- **Use remote key vaults** — off by default
- **Home-screen remote key search** — on by default; it is an explicit action,
  never runs while typing, and requires a selected searchable backend
- **Manual Add keys to remote vaults** — on by default
- **Store licensed keys in remote vaults** — on by default
- **Check remote vaults before licensing** — on by default

Three target pickers in the same panel narrow those switches and control search:

- **Vaults used for key lookup** — all configured backends by default
- **Vaults receiving acquired keys** — all writable backends by default
- **Search vaults** — local backends by default; remote
  search is always an explicit click

**All available** writes to every enabled, writable target permitted by the
remote safety switches, just like explicitly selecting those same vaults. It
does not mean "no targets". Disabled and read-only vaults are still excluded;
an explicit empty selection disables storage. The same policy applies to live
key-rotation writes. Changing this selection does not upload historical keys
or start a vault-to-vault synchronization.

The first target picker controls automatic playback lookup. The second controls
licence writes, live-key rotation writes and which local databases receive a
remote lookup backfill. The third controls which local databases appear in home
search and which capability-declared remote backends may be queried there.
Choosing no targets is valid in every list. The remote-operation switches are
deliberately separate: for example, you can read a remote vault before licensing
while refusing to upload newly acquired keys, or allow manual uploads without
enabling automatic uploads. Turning off the master **Use remote key vaults** gate
overrides automatic lookup and store; the explicit Home search has its own
permission and does not erase its preference.

The master switch remains because reading a local file is free and private while
reaching a remote vault is a network call that also sends your
keys to somebody else's server.

With both target lists left at their `all` default:

| | Local read | Local write | Remote read before licence | Remote write after licence |
|---|---|---|---|---|
| local on, remote off *(default)* | yes | yes | no | no |
| local on, remote on; lookup/store on | first | yes | only KIDs local missed | yes |
| local on, remote on; lookup on/store off | first | yes | only KIDs local missed | no |
| local off, remote on; lookup/store on | no | yes | yes | yes |
| both master/operation gates off | no | yes | no | no |

Two things in that table are deliberate and worth stating:

**A selected local write still happens.** Switching local reuse off means you do not
trust what is stored — a suspect key, a service that re-encrypted something under
the same key IDs, a CDM or licence server that is what you are testing. It does not
mean you want to stop recording what a licence request just returned. Remove a
database from **Vaults receiving acquired keys** when it should not be written.

**The remote switch governs writes too.** That is the asymmetry: not reading a
local file is a preference, but pushing keys to a server is an action, and a switch
that is off should not be taking it.

### With both on

The local vault is asked **first**, always, whatever order `key_vaults` lists — a
local hit is free and offline, and a config file should not be able to make every
lookup a round trip. Only the key IDs the local store did not have reach the
network.

A key that comes back from a remote vault is then **copied into the selected
writable local target(s)**, so
the second download of the same title needs no network at all. The copy only ever
goes inward: a lookup never sends anything out as a side effect.

`Engine.vault_targets(settings)` combines the two safety switches with both name
lists at the single automatic-playback decision point. No settings scope at all —
a check script, a caller with no scope — means local only and all local names,
which is the safe reading of "no opinion": nothing leaves the machine because
nobody asked for it to. The log names the backend that answered:

```
vault: all 1 keys served from local, no license request
vault: both vault switches are off, going to the licence server
vault local: cached 1 key(s) from the remote vault
```

## More than one vault

`paths.keys_db` is the default and, with no configuration, the only one.
`key_vaults` in `unidl.yaml` replaces that default with an ordered list:

```yaml
key_vaults:
  - type: sqlite
    name: local
    enabled: true
  - type: sqlite
    name: archive
    path: db/archive.db
  - type: api
    name: shared
    uri: https://keys.example.com
    token: your-token
    no_push: true
```

Every entry needs a case-insensitively unique `name`, because that name is the
stable identifier stored by the two target settings. Every additional SQLite
entry should have its own `path`; a relative path is resolved beside
`unidl.yaml`, and its parent directory is created privately. The TUI can scan
the project `db/` folder (and the configured home `db/` folder when different)
for SQLite files with a UniDL `keys` table. It shows those files as
**discovered** candidates; a user must explicitly import the selected one(s)
before they become configured vaults, so a backup or unrelated database never
joins licence lookups or writes by accident.

Four backends, because four is what the shapes are:

| Type | Where | Interface |
|------|-------|-----------|
| `sqlite`, `local` | a file on disk | the `KeyVault` above |
| `HTTP`, `httpapi` | an HTTP service | one URL, the operation in the body: `{"method": "GetKey"\|"InsertKey", "params": {...}, "token": ...}`. `api_mode: query` puts the same fields in a GET query string and needs a `username` too |
| `api` | an HTTP service | `GET`/`POST {uri}/{service}/{kid}`, `Authorization: Bearer` |
| `keyvault`, `decryptlabs` | Decrypt Labs KeyVault | read-only `POST /get-cached-keys` with header `decrypt-labs-api-key` and batched `kid` lists (max 10 KIDs, or 5 KIDs + 5 PSSHs when paired) |

`HTTP` and `api` are both HTTP and are still separate backends, because they are
separate protocols — one names the operation in the body against a single URL, the
other puts the service and key id in the path.

An `HTTP` backend uses the following JSON shape:

```json
{
  "method": "GetKey",
  "params": {"kid": "<kid>", "service": "<service>", "title": null, "session_id": null},
  "token": "<vault-token>"
}
```

Writes use `InsertKey` and add `key` to `params`; `title` and `session_id` remain
explicit fields. The token belongs in the secret-bearing project `unidl.yaml`,
never in a service module, test fixture, log or command export. The configured
entry only makes the backend available; the global **Use remote key vaults**
switch controls whether reads and writes reach it. If a backend declares
`supported_services`, unidl maps only the configured `service_map` aliases and
skips unsupported local service IDs without sending them to the server.

The configured remote endpoint may publish a finite list of supported service
tags and optional aliases. UniDL sends only a tag explicitly declared by that
backend; unsupported local service IDs are skipped rather than guessed or sent
over the network. Keep this list in the private configuration, not in public
documentation.

An endpoint may declare `searchable: true`. That does not make typing a KID
issue network requests; it only makes the backend selectable under **Search
vaults** and enables the explicit result-row action.

- reads take the first key offered, local before remote
- writes go to every selected writable vault with `no_push` unset
- a vault that errors or cannot be reached is **logged and skipped**. A key store
  being down means "no cached key", never a failed download

`Engine` keeps both: `engine.vaults` is the collection used for lookups and
writes, while `engine.vault` remains the primary SQLite compatibility handle.
The key screen aggregates the selected local members of the collection for KID,
title and provenance search. HTTP vaults are never asked for fuzzy title or
provenance search; a capability-declared backend may only receive the exact KID
after the explicit remote-search action.

An existing unshackle vault of either kind works without a server-side change; the
request and response shapes are the same, including the `api` backend's numeric
`code` table and the `HTTP` backend's in-body `status_code`.

Three details of the `HTTP` backend come from a live server rather than from the
reference implementation, and each would otherwise be a silent misread:

- `status_code` lives **in the body**, so an HTTP 200 can still carry a refusal —
  the body is what decides
- a rejected password is an HTTP **401** with a plain message; an unknown method is
  a **400** carrying `error`/`type` instead of `message`, so both field names are
  read when reporting why
- `InsertKey` answering `{"status": "cached"}` without `inserted` means the vault
  already held that key, which counts as success: the point was for it to have it
