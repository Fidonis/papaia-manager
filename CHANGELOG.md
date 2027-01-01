# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Release notes are generated automatically by [release-drafter](https://github.com/release-drafter/release-drafter)
based on merged pull requests; this file mirrors the published releases.

## [Unreleased]

<!-- Updated automatically by release-drafter as PRs are merged to `main`. -->

### Added
- The review of an add-on upgrade lists the image references of the add-on's configuration that
  the upgrade replaces with the new version's, and those it removes so that the default of the new
  version applies. A core before 1.14.0 names none, and the review is as before (#305).
- **Clear chats…** on the Users page also clears an account's history in the workplace (core
  command `work clear-history`, papAIa core 1.16.0 or newer). The dialog counts the workplace and
  LibreChat separately, lets the administrator choose what to clear, and reports each deletion on
  its own. A core without the command leaves the page as it was (#345).
- The page **Models** lets people with the role `agentgateway-editor` add, change and remove the
  models of agentgateway with their prices and provider key, choose the default models, test a
  connection and approve a waiting change. It needs a core with the `model-config-*` commands
  (#378).
- Models & Usage shows prices and spend of agentgateway in the currency of the installation, which
  Settings > Installation sets (#378).

- **Service credentials**: a person with the role `connect-admin` lists, adds, replaces and deletes
  the credentials that services and add-ons keep in papaia Connect, for example the keys of a
  messaging service. Until now only the move of a stored credential of the RAG system wrote there.
  A secret goes in and is never shown again; storing and deleting need a fresh sign-in. Needs
  papaia-connect 0.2.0 or newer.
- **Targets for credentials**: the servers papaia Connect may hand credentials out for are
  proposed, approved, refused and withdrawn in the browser. While the four-eyes setting is on,
  another person with `connect-admin` or one with `papaia-confirm` approves.

### Fixed
- A form sent after the session has ended is no longer sent on to the sign-in with everything typed
  into it, which ended in an error 405. A page says that nothing was saved and leads to the sign-in.
- **Move into the registry** names data class and missing encryption of every target, and chooses
  one in advance only when exactly one approved target is for the host and port the sources name
  and is encrypted. Before, the first target of the same host stood there, or the only one at all,
  so a credential could go to an unencrypted target unnoticed.

### Changed
- The ID token is checked with PyJWT instead of `python-jose`, which has a known weakness without a
  fixed release (CVE-2026-85394); the manager was not exposed to it. The messages at sign-in stay
  the same. `python-jose` and the four packages only it needed (`ecdsa`, `pyasn1`, `rsa`, `six`)
  leave the image (#294).

## [1.14.1] - 2026-12-30

Manager 1.14.1 closes seven known vulnerabilities in the Docker Compose plugin of the image, corrects
the renewal of a sign-in, the module page of a pre-release core and the call of the connection
registry, and shows how to allow Keycloak's administration console on the host. It follows 1.14.0.

It runs with the same cores as 1.14.0. No migration runs and no setting has to be changed. The
connection registry stays unused until a core sets `CONNECT_TLS_*`; the pages say so.

### Added
- The **Administration console** tab of the Users page shows the command that allows windows on the
  host, or forbids them again, with buttons to copy it and a note on the risk. The manager itself
  still cannot change the setting (#379).
- CI builds the image of both platforms on pull requests that change it and scans it for known
  vulnerabilities; the release workflow scans it before the push. A CRITICAL or HIGH finding with
  a fix fails; accepted HIGH findings are listed in `security/image-exceptions.yaml` with a reason
  and an expiry date (#304).
- Dependabot proposes new digests of the base images (#304).
- `CONNECT_TLS_CA_FILE`, `CONNECT_TLS_CERT_FILE` and `CONNECT_TLS_KEY_FILE`: the CA and the client
  certificate for the connection registry papaia-connect. They have no default; a core that
  connects the two sets them (Fidonis/papaia#1067) (#372).

### Changed
- The image installs the Docker CLI in one pinned version, 29.10.2 (#304).
- The connection registry is no longer called with the certificate of papaia-audit
  (`AUDIT_TLS_*`), which is of another CA, so the TLS handshake could not succeed. While the new
  settings are not set or a file is missing, the manager sends nothing to the registry: the source
  form and the credentials page say that this installation does not connect the two yet, *Move into
  the registry* is not offered, and credentials stay in `secrets.yaml` (#372).

### Fixed
- The image build no longer fails when the base image or the Debian archive has a newer version of
  a package with a security fix. The pinned versions are a minimum now (#278).
- With a core that is a pre-release (`VERSION` 1.12.0-rc.2), the Modules page reads the signed
  bill of materials of the suite it is a candidate of (`compat/suite-1.12.0.yaml`), as the core
  does. Before, it said that there was none and offered no module. The check of the supported core
  range and the uninstall dialog read such a version as well (#277).
- Two requests of one page that need the signed-in person's own token no longer end the session.
  The request that was served from the token the other one had just fetched kept the used refresh
  token in its session and could write it back into the cookie; Keycloak accepts it only once, so
  the next refresh answered 401 "session expired". It now takes over the new refresh token and
  the claims of that refresh (#276).
- When the connection registry cannot be used, the page names the reason: the pairing
  `papaia-manager` -> `papaia-connect` is not active (`papaia-ctl pairing list`), Keycloak issued no
  token, the registry cannot be reached, the TLS handshake failed, or the registry refused the
  token. Only a sign-in that Keycloak no longer accepts asks to sign in again. The log names the
  step that failed, without a token or a credential (#372).

### Security
- The Docker Compose plugin 5.8.1 in the image is built from the source of its release with Go
  1.27.5 and `golang.org/x/net` 0.64.0. The package Docker publishes is built with older versions
  that carry CVE-2026-78661, CVE-2026-97044, CVE-2026-97047, CVE-2026-97048, CVE-2026-97049,
  CVE-2026-97050 and CVE-2026-97053 (#328).

## [1.14.0] - 2026-12-29

Manager 1.14.0 supports agentgateway as a second model gateway next to LiteLLM, brings the pages
of the shared memory, switches the memory module and the web search of papAIa core 1.16.0,
attaches add-on catalogs through `papaia-ctl` and adds the review of ingested documents. It
follows 1.13.0.

agentgateway, the memory and the web search without the chat need papAIa core 1.16.0. With an
older core they are missing or disabled, and the manager works with LiteLLM as before.

### Added
- With a core that has agentgateway next to LiteLLM, Settings > Modules lists agentgateway as a
  mandatory component and LiteLLM as a module of its own, and an administrator chooses under
  *Active model gateway* which of the two takes the model calls. The job stores the choice with
  the core's `setup --model-gateway` and starts the stack. LiteLLM stays on until a start of the
  whole stack has succeeded after the change, and cannot be switched off while it is the active
  gateway. Needs papAIa core 1.16.0 (#358, Fidonis/papaia#1009).
- The page *Models & Usage*, the overlay editor, the restore selection, the tiles, the services
  page and the AI map follow the active gateway. agentgateway is read through its read-only
  manager listener, which names no prices: the price column is missing there, and without a
  request log database the page lists the models without usage figures (#358).
- The notification *service is unhealthy* also covers an active agentgateway that does not answer
  the manager or has not applied its configuration, and names a guard that is down (#358).
- The dialog that switches LiteLLM off links to a CSV file of the usage LiteLLM recorded, one row
  per UTC day and model; agentgateway takes over no history (#358).
- **Memory** pages for the realm role `memory-editor`: the entries of the company and of teams,
  the suggestions of members, the changes that wait for a second person and who may edit a team.
  Settings > Installation switches what counts of the memory and, with a core that has these
  settings, how knowledge comes about by itself. Needs the core profile `memory`
  (Fidonis/papaia#913).
- Settings > Modules switches the core module `memory` on and off, with the choice to delete its
  data and settings when it goes off. Switching it recreates the chat, and switching it off ends
  with a realm sync. Needs papAIa core 1.16.0 (Fidonis/papaia#913).
- The *Usage & quality* tab of the AI map says in one line how many days question texts are kept
  or that none are recorded, and why: set by the operator, professional secrecy, or the standard
  setting. The map server's own value is the one shown; where the render's settings name another,
  the line says that it applies after a restart. It needs a core that writes `telemetry` into
  `knowledge-map/lints.yaml` (Fidonis/papaia#1007); with an older core the tab is unchanged. The
  learning mode *off* is described as recording no question texts instead of nothing, because the
  map server still records results without text.
- The AI map's **Usage & quality** tab can show the last 30 days besides the last 14, says when the
  map server records nothing or keeps fewer days than chosen, and offers the questions that got no
  source as a CSV download (`GET /api/v1/knowledge-map/unmatched.csv?days=14|30&confirm_no_personal_data=true`,
  audited as `knowledge-map.export`). The list is the map server's own aggregate: it masks contact
  details and long numbers but not names, so the download needs the confirmation that the list names no
  person. Floor, profile minimum, limit and covered days are columns of the file.
- The AI map's governance export offers a reachability report as `reachability.json` and
  `reachability.csv`: per role, source and access path the class, personal data, record-of-processing
  reference and exceptions, and a separate table of the model routes with class and tier. What the
  inputs do not state reads `not determined`, missing inputs are named, and the report says that it
  documents configuration and is no proof of enforcement. Its content hash is written to the audit
  log, and posting an earlier report adds a `changes` section. What it does not show (roles
  recorded in the map and not the rights in the target systems, servers set up only in the
  workplace, access through agents, the chat not bound to the map) is stated first in both files
  and next to the export buttons.
- An ingest job has a tab *Quality* with the documents waiting for a decision, the ones with a
  quality flag and the block list. An administrator approves or rejects documents, removes them
  from the index for good and allows them again; the job editor offers *Approval before
  indexing*. Needs an ingester that reports `quality`, `review` and `blocks` (#334).
- A run of a gold set also reports Recall@k and nDCG@k, records what it was measured under
  (embedding model, number of chunks and, as far as the search server reports them, kind of
  search and reranking) and says how many questions came better or worse than in the run before
  with the same questions. With k above 10 a run asks for
  k hits; before, Hit@k was counted over ten.
- The job editor knows two settings of qdrant-ingest 1.5.0: indexing the files inside ZIP archives
  (`expand_archives`) and adding the full-text index to an existing collection
  (`target.text_index`). They are offered when the ingester announces them.
- The page **Outside access** (Monitor) shows which service may reach what outside the
  installation: the allow lists of papaia-egress, and the services that have a way out of their
  own, which no list limits.
- While the RAG system is on, the manager writes `platform/rag-collections.json` for the
  knowledge map of the core: data class, read roles and last successful ingest run of each
  collection that an ingest job fills (Fidonis/papaia#951). While the map runs, a change of
  classes, of roles or of the day of a last run queues a render of it
  (`papaia-ctl start --profiles=knowledge-map`), without anyone asking for it; a stopped map is
  not started.
- The uninstall dialog, the rollback dialog and the upgrade review offer to delete the realm roles
  an add-on leaves behind. They show the roles `papaia-ctl` would delete, each with its users,
  groups and the composite roles that contain it. The box is never ticked by itself,
  `--delete-roles` is passed only for a confirmation of exactly that list, and giving it needs
  `MANAGER_IDENTITY_ADMIN_ROLE`. The uninstall needs papAIa core 1.15.0 or newer, upgrade and
  rollback a core that lists the roles a version drops; with an older core everything behaves as
  before (Fidonis/papaia#903).
- The install notes of an add-on (`install_notes`, the steps to do by hand) are listed on the
  page of the installed add-on; an install started from a gallery card links to them, and the
  review of an upgrade lists the ones the new version adds (Fidonis/papaia#243).
- With papAIa core 1.15.0, catalogs are attached, confirmed, refreshed and detached through
  `papaia-ctl catalog`. The dialog shows publisher, claimed namespaces, signing key and warnings
  before anything is accepted (#338).
- The install dialog and the upgrade review show the names an add-on brings (realm roles, service
  accounts, audiences, images, source and content, and on an upgrade what changes). The confirmation
  passes the hash of exactly what was shown to `papaia-ctl`; a namespace or name that is refused is
  shown with the reason (#338).
- A box, never ticked by itself, accepts images the signed bill of materials does not list, which an
  add-on of another publisher needs (#338).

### Changed
- The catalog declaration names `rag.uploads` at `https://manager-tls:8443`, the TLS
  bridge the core runs in front of the manager, so that a caller can send a person's token
  (Fidonis/papaia#952). The manager's own pages keep their address.
- The manager runs papaia-kit 0.6.0 in place of 0.4.0.
  Where the sidebar scrolls in a low window, a band at its edge shows that more
  entries lie beyond it.
  Kit 0.6.0 is a visual release: the modules of a suite that render kit UI move to it
  together.
- Development only: `soupsieve` 4.1.6 (#367).

### Fixed
- Saving a job, a location or the catalog defaults no longer removes a setting of a newer ingester
  that the manager does not know. The save is refused and names the setting; the file stays as it is.
- Changing the active model gateway to agentgateway works behind a reverse proxy of your own.
  Settings > Modules asks to confirm that the proxy no longer forwards to port 4000 of
  `litellm`, `model-gateway` or `agentgateway`, and hands that to the core's `setup`; without
  the confirmation the gateway is not switched (Fidonis/papaia#1042).
- Web search on Settings > Modules follows the core 1.16.0, where it has the profile
  `web-search` and works without the chat: the switch no longer asks for LibreChat, an
  installation that still lists `librechat-websearch` shows it as on, switching it off stops the
  chat's and the workplace's parts too and switching it recreates the workplace and its
  database container, which the row says. The SearXNG
  overlay restarts the new profile. With an older core the web search stays the chat's
  (Fidonis/papaia#925).
- Accepting a suggestion of the map server (example question, "not here", authoritative source) for
  an entry of your own now writes the change into `sources.yaml`, where the entry editor keeps the
  entry. Before, it went into `overrides.yaml`, whose lists win over the entry at render, so a
  later change of the same field in the editor was saved ("Saved") but never reached the map.
  Entries an add-on, a module or the inventory declares are still changed by an override.
- An own entry that already has such an override (from a suggestion accepted with an earlier
  release) shows in the editor what applies, is saved into that override like a declared entry
  (changed fields marked, "reset" removes one from it), and a suggestion for a field the override
  holds is accepted into it, so nothing is lost and what the page confirms is what the map renders.
  **Remove adjustment** takes the whole override away, fields the form does not show included; the
  entry itself can be removed after that. A change of either file by someone else while the form is
  open is refused as a conflict.
- Accepting a suggestion that changed after the list was read (the map server offers the second
  suggestion of an entry under a new id once the first was accepted) answers 409 with a text and
  the page reloads the list, instead of "Unknown suggestion".
- Install and upgrade requests are checked for the format of the add-on name and of the
  reviewed revision; other values are refused with 422.
- An encrypted restore point is no longer offered for restore in the browser: the page shows the
  command for the host, and the API answers 409 `restore_point_encrypted` before a runner or job
  starts, also for the data rollback of an add-on. The way back shown after an interrupted
  upgrade reads the key from standard input for such a point.
- The way back shown after an interrupted upgrade names the step that builds the runtime
  environment of the earlier release after the checkout. Without it that release's `papaia-ctl`
  refused the `restore` or `start` that follows.
- The AI map's **Usage & quality** tab no longer says that learning mode `off` records nothing:
  only question texts are left out. The note to the list of unanswered questions says that
  questions recorded before can still show until their retention period ends, instead of calling
  the list empty (Fidonis/papaia#1007).
- The AI map editor reads `required_roles` written as one text as that one role, also on an access
  path, and refuses to save an entry whose value holds no role name. The marker the core's map
  shows for such a value is not offered as a role. Role names are saved as written, a role typed
  but not confirmed with Enter is saved with the entry, and a save that does not send the roles
  or access paths of an entry keeps them. Saving a reference keeps its access paths.

### Upgrade notes
- A catalog the manager already lists keeps working as before until it is attached (**Attach** on the
  Catalogs page). With core 1.15.0 a catalog added from now on is attached.
- Check on the **Collections** page that the data class stored for each existing collection fits its
  content, and change it there where it does not. The dialog for a new collection preselects
  `internal`.

### Notes
- New settings, all optional: `PAPAIA_MODEL_GATEWAY`, `PAPAIA_MODEL_GATEWAY_URL`,
  `AGENTGATEWAY_ADMIN_URL`, `AGENTGATEWAY_MANAGER_READ_KEY` and `MEMORY_URL`. The core sets them;
  without the first one in the root `.env` the manager works with LiteLLM, as before.
- A change of the model gateway has no check in advance: a refusal of the core's `setup` shows in
  the job log and nothing is changed. After a `papaia-ctl start` on the host the record
  `manager/gateway-switch.json` of an open change has to be deleted by hand.
- Not offered in the manager yet, to be set with `papaia-ctl`: the core settings
  `work.web_search_default`, `memory.modules` and `memory.modules_off`, and the `setup` options
  `--rag-docling` and `--reranker-model`.
- The restore selection shows the volumes of the memory's database (`memory-pgdata`) and of the
  web search's log (`papaia-websearch-audit`) under a name made from the volume's, without a
  description.
- **Roll back** of an add-on passes no confirmation of names. Where the core asks for one, the job
  ends with the core's message and changes nothing.
- **Known issue:** the image still contains the Docker Compose plugin 5.8.1 from Docker's APT
  repository, the newest there for both platforms. It is built with Go 1.27.4 and
  `golang.org/x/net` 0.60.0, which have high-severity advisories: CVE-2026-78661 (fixed in
  `golang.org/x/net` 0.62.0), CVE-2026-97044 (fixed in `golang.org/x/net` 0.64.0 and Go 1.27.5),
  and CVE-2026-97048, CVE-2026-97049, CVE-2026-97050 and CVE-2026-97053 (fixed in Go 1.27.5). The
  plugin runs only the `papaia-ctl` calls of the operator inside the manager.

## [1.13.0] - 2026-12-23

Manager 1.13.0 brings the RAG administration, refreshes the add-on catalogs in the background and
lets an administrator choose what new chats start with. It follows 1.12.1.

The RAG administration needs qdrant-ingest 1.4.0 and qdrant-mcp-rbac 0.7.0. Not every part of it
hides itself with an older backend: group and person grants and the identity filter are offered
whatever the version of the search server is (see the notes). The functions and MCP servers of
new chats need papAIa core 1.15.0.

### Added
- The job editor keeps and edits the document rights of the ingester (`acl_users`, `acl_groups`,
  `acl_rules`, section "Who may read the documents") and the processing settings
  `chunking.max_chars` and `extraction` (`engine: tika|docling`, `fallback`); a job that sets
  neither is written without them (#316, #317).
- Collections have a data class of the platform scale, stored as `data_class` in their
  `_collection_meta` point: chosen when a collection is created (default `internal`), shown as a
  badge and changed in a dialog; lowering it needs a confirmation and every change is audited as
  `rag.collection.data_class.update` (Fidonis/qdrant-mcp-rbac#110).
- Locations (named sources) on `/ingest/sources`, rights from Nextcloud with a group map,
  grants for groups and persons (`group:<path>`, `user:<sub>`) with the identity filter per
  collection, and credentials from the papaia Connect registry (#318, #319, #320, #321).
- RAG overview, search test with gold sets (Hit@k, MRR) and a tuning tab per job that measures
  chunking variants in sandbox collections and applies the best one (#322, #323, #324, #331).
- The operation `rag.uploads/put_document@1`: another service puts a document into an ingest
  job's folder with a bearer token and a per-job approval (#325).
- A drafted knowledge-map entry per collection, sampled through the search server (#326, #333).
- Runs refused by papaia-egress show the operator's step, and the egress allow list is
  rendered again after a source or job is saved or deleted (papaia core 1.15).
- The job editor keeps the newer job settings of the ingester (`target.hybrid`, `chunking.table`,
  `document_metadata`, `review`) and offers keyword search and document properties; documents
  held back for review show as "Waiting for review".
- The add-on catalogs are fetched in the background: shortly after the start, then at the
  interval of the new card *Add-on Catalogs* under Settings (default 6 hours, 1 to 168), and
  when the Add-ons page is opened after more than an hour. A refresh only changes which versions
  are offered; nothing is installed or upgraded. It can be switched off for all catalogs or for
  one, each Git catalog shows its last successful refresh and its last error, and every fetch is
  audited as `catalog-refresh` (#292, #297).
- The Add-ons page says so while the last refresh of an enabled Git catalog failed (#298).
- Settings > Installation has a card "Functions in new chats": web search, file search and the
  MCP servers of the chat that new chats start with. The core stores and checks the choice
  (`chat.default_tools`, `chat.default_mcp_servers`); LibreChat is started again while it is
  switched on (papAIa core 1.15.0, #339, Fidonis/papaia#904, Fidonis/papaia#908).

### Changed
- `DELETE` of a source answers 200 with `egress` / `egress_note` (was 204).

### Fixed
- The services page no longer reports the services of an add-on as missing whose profiles are
  all switched off (#314, #315).
- A changed address of an add-on catalog is fetched from then on; the former one was still read.

### Notes
- New settings: `CONNECT_URL`, `RAG_SEARCH_URL`, `RAG_SEARCH_AUDIENCE`, `MANAGER_MODEL_KEY`,
  `MANAGER_MODEL_ALIAS`, `MANAGER_API_AUDIENCE`, `RAG_SERVICE_UPLOAD_MAX_MB`,
  `RAG_SERVICE_UPLOAD_TYPES`; the README lists them with their defaults.
- Keycloak: the manager client may exchange tokens for `mcp-qdrant` (for tuning the token must
  carry `MANAGER_ADMIN_ROLE`) and for `papaia-connect`.
- A data class above `internal` is refused while the ingester is unreachable or older than
  qdrant-ingest 1.4.0, which would drop it again at its next run.
- Group and person grants and the identity filter need qdrant-mcp-rbac 0.7.0 or later: an older
  server skips every grant that carries their markers, so switching the identity filter on there
  takes every role's access to the collection away.
- Approving documents held back by `review` is not in the manager yet (#334).
- The background refresh of the add-on catalogs is on by default: the manager contacts the
  catalog hosts on its own.

## [1.12.1] - 2026-12-17

Manager 1.12.1 lets the page "Data subject requests" follow papaia-audit of papAIa core 1.14.0
when a person may confirm a request alone.

### Fixed
- The page "Data subject requests" (Betroffenenanträge) refused every confirmation of a request
  the signed-in person had filed, before asking papaia-audit. Core 1.14.0 lets a person named as
  both requesting and confirming confirm alone while `approvals.four_eyes` is off (never in the
  security profile `kritis`) and says so with `can_confirm`. The page now refuses an own request
  only when papaia-audit does not offer the confirmation, and the row no longer says "Waiting for
  the second person" to a person who may confirm it themselves (Fidonis/papaia#808, #310).

### Notes
- With papAIa core 1.13.0 the page behaves as in 1.12.0: that core never offers a person the
  confirmation of a request they filed. The change takes effect with core 1.14.0.
- No migration runs; the image is otherwise that of 1.12.0, including its known issue with the
  Docker Compose plugin (see 1.12.0).

## [1.12.0] - 2026-12-17

Manager 1.12.0 is the manager of papAIa core 1.14.0. It runs papaia-kit 0.4.0, whose shell the
manager, Mein Bereich and the workplace now share; language, appearance and the state of the
sidebar follow the person between them. It also notices a core that was upgraded in place under
the same timestamp.

### Changed
- The checks an add-on declares in its manifest (`checks:`) belong to add-on API 25, not 24 as the
  entry of 1.11.0 says: the core gives generation 24 to the roles of the modules
  (Fidonis/papaia#699). Only the code comment and the README change. The manager compares no
  add-on API, and it reads the results from `platform/checks.json` (`papaia.checks/1`) as before,
  so the card "Checks" works with either core.
- The manager runs papaia-kit 0.4.0 (released on 2026-12-15), whose shell has the look every
  module now shares. The brand names the manager while the installation keeps the product name
  papAIa, and leads to the manager's overview instead of Mein Bereich, which stays in the account
  menu; every row of the navigation has a symbol in the open sidebar too, and a line at its foot
  names the releases ("papAIa <platform> · Manager <release>"). The image carries `pyproject.toml` next to the code for that
  line, and the fact export of the AI Map names the manager's release in `generator` as well.
- The sidebar's state (`pk_sidebar`) is kept for the domain of `PREFS_COOKIE_DOMAIN`, the one of
  `pk_ui`, so every module opens the sidebar the way the person left it. The first change removes
  the cookie an earlier release set for the manager's host alone, and a change of the language or
  the appearance does the same for `pk_ui`: the browser sent both, and the old one could hide the
  shared one until it was closed. Without the variable both stay cookies of that host.
- The design check of the kit has no check `measure` any more: running text takes the full width
  of the page.

### Fixed
- Data an add-on keeps in the directory of its version is no longer deleted (#299). An add-on with
  a relative bind mount, such as Paperless-ngx with the default `./data/media`, stores its files
  in `addons/_managed/<catalog>/<revision>/<add-on>`. The manager deleted these directories
  together with the files: the one of the layout before upgrades at the second upgrade or at an
  uninstall, the others once three newer versions were there. Now a directory is deleted only
  while nothing but the unchanged files of its version is in it. The manager writes their
  checksums to `_<add-on>.files.json` next to the directory. Everything else stays, and the job
  log names the path and the reason: a directory with other or changed files, one that cannot be
  read, and one that a manager before 1.12.0 wrote, because it has no such list. The same holds
  for `_<add-on>.prev` and `_<add-on>.staging`, and a version is not written over a directory
  that holds other files.
- An uninstall deletes all unchanged directories of the add-on's versions, as the README says;
  up to three stayed before. The dialog now names the files that stay and that another version
  does not use them.
- The review of an add-on upgrade shows a refusal of papaia-ctl completely and with its line
  breaks; it showed the last four lines as one. It also shows what core 1.14.0 adds to the plan:
  the steps with which it refuses an upgrade while data is in the directory of the installed
  version, and the warnings of each part of the plan, such as files an earlier upgrade left
  behind or image pins changed by hand.
- The image takes `passwd` and `login.defs` 1:4.17.5-0+deb13u1 from the Debian 13 security updates
  (CVE-2026-150246, DSA-6714-1); the base image still has 1:4.17.4-2. They are pinned like the
  other packages with a fix, and the image workflow checks them on both platforms.
- The base of the image, `python:3.12-slim`, is pinned by digest in every stage. A release is
  built on the base it was tested with, also when the tag has moved since.
- A core upgraded in place under the same timestamp. Whether the core can clear chats, upgrade
  add-ons and preview a configuration was kept by the timestamp of the core's files, so files
  that changed without a newer one (restored with their times, or written within one tick of the
  clock) kept the old answer until the manager restarted. The manager now reads the files on
  every call.

### Notes
- **Requirements:** 1.12.0 is for papAIa core 1.14.0, whose release pins it. With core 1.10.x to
  1.13.x it still starts. An older core does not set `PREFS_COOKIE_DOMAIN`, so `pk_ui` and
  `pk_sidebar` stay cookies of the manager's own host.
- **Upgrading:** `papaia-ctl upgrade --version=1.14.0` brings 1.12.0. From 1.11.0 nothing in the
  manager's own data (`$PAPAIA_CONFIG_DIR/manager/`) changes, and no migration runs. The core
  sets `PREFS_COOKIE_DOMAIN` to the domain its setup derives (`PAPAIA_COOKIE_DOMAIN`). Set by
  hand, it must be the manager's host or a domain above it: the manager checks only the spelling,
  and a browser drops a cookie for another domain.
- **Directories of earlier add-on versions:** those a manager before 1.12.0 wrote below
  `$PAPAIA_WORKSPACE_DIR/addons/_managed/` are not deleted any more, not even without data in them,
  and the job log of an upgrade or an uninstall names them. Once nothing in such a directory is
  needed and the add-on neither runs from it nor can be rolled back to it, it can be deleted by hand.
- **Together with the other modules:** kit 0.4.0 is a visual release. Manager 1.12.0, papaia-me
  0.3.0 and papaia-work 0.4.0 go together.
- **Known issue:** the image still contains the Docker Compose plugin 5.8.1 from Docker's
  APT repository, the newest there for both platforms. It is built with Go 1.27.4 and
  `golang.org/x/net` 0.60.0, which have high-severity advisories: CVE-2026-78661 (fixed in
  `golang.org/x/net` 0.62.0), CVE-2026-97044 and CVE-2026-97047 (fixed in `golang.org/x/net`
  0.64.0 and Go 1.27.5), and CVE-2026-97048, CVE-2026-97049 and CVE-2026-97053 (fixed in Go
  1.27.5). The manager uses the plugin only to drive the core's Compose project through the
  core's Docker gate. This goes away with the first manager release after Docker publishes a
  package built with Go 1.27.5 and `golang.org/x/net` 0.64.0.

## [1.11.0] - 2026-12-14

Manager 1.11.0 is the manager of papAIa core 1.13.0. The add-on page shows the last results of
the add-on's checks, the Modules page shows the workplace as part of the core and lists the
modules the suite's bill of materials leaves out, and switching a module on provisions its host
names on every Nginx Proxy Manager node of a distributed installation.

### Added
- The last results of an add-on's checks on its page (#281, #280). An add-on declares checks in
  its manifest (add-on API 24), and the core runs them and writes the last result of every check
  to `$PAPAIA_CONFIG_DIR/platform/checks.json`, format `papaia.checks/1` (Fidonis/papaia#617,
  Fidonis/papaia#699). The page shows them in the card **Checks** (German "Prüfungen"), one row
  per check of the add-on: the result (OK, failing, warning, not run because its service is
  stopped, switched off, not run yet), when the problem first appeared, the last run, the
  interval and, for a problem, what the check printed. The card title counts the failing checks.
  - `app.core.addon_checks` reads only the format `papaia.checks/1` and at most 2 MiB. A row that
    is not of the format is left out, and `reason` is plain text, cut to 1 KiB with control
    characters removed. What a check printed is escaped.
  - A result older than 30 minutes carries a note that the core's timer may not run, naming
    `papaia-ctl checks timer status`.
  - The manager only reads: it runs no check and sends no mail. Rows of the core (`core/...`)
    are not shown; the Host page covers containers, disk space and certificates. Without the
    file, with another format or without rows of the add-on there is no card, and nothing else
    changes.

### Fixed
- The workplace on the Modules page (#286, #284). The page offered **Install** for `papaia-work`
  although the core runs it: the workplace is a core profile (`work`) like Mein Bereich (`me`),
  and the platform catalog lists it under the provider `core:work`, never `papaia-work`. A core
  module now takes title, state and the links **Open** and **Manage** from its catalog entry of
  the provider `core:<profile>` when there is one, and otherwise the address of the core's
  `.env` (`WORK_PUBLIC_URL`, as `ME_PUBLIC_URL` for Mein Bereich). The note "Part of the core:
  always on, set up with the core." shows in every state, `papaia-work` is never installable,
  and staging it is refused with `409`. Settings → Modules links the workplace with
  `WORK_PUBLIC_URL` while the catalog has no surface `work`.
- The modules the suite leaves out on the Modules page (#287, #285). Since core 1.12.0 the page
  no longer showed Data, Flow and the assistant, because the current bill of materials leaves
  them out, also on a host that runs one. The page now also lists each module that an earlier
  signed list of the core checkout (`compat/suite-<X.Y.Z>.yaml`, newest first, at most 16)
  names and the current list leaves out, with the version of the newest earlier list that names
  it, marked "not part of this suite" with the suite that last listed it. Its state, **Open**
  and **Manage** come from the platform catalog like for any other module. It is not offered
  for install: the row names the core command with `--accept-unlisted-images`, and staging it
  is refused with `409`. An earlier list counts only while the current list is verified and
  only when it verifies against the same pinned release key; a list that does not verify or
  does not parse is skipped. `GET /api/v1/modules` carries `listed_in` per module.
- `npm-provision` on every proxy node when a module starts (#279, #258). With Nginx Proxy
  Manager on more than one node (Fidonis/papaia#614, `placement.nginx: [edge, internal]`), a
  host name that `topology.ingress` gives to a further proxy appeared only with the next full
  `papaia-ctl start`. A start of a module now visits the module's node, then every proxy node
  (the default one first), then Keycloak's node, each node once. A further proxy whose run
  fails is skipped like the default proxy's node, with the `papaia-ctl start --node=<node>`
  that catches it up. A core whose topology has no `nodes_of` gives the runs of before.

### Notes
- **Requirements:** 1.11.0 is for papAIa core 1.13.0, whose release pins it. With core 1.10.x
  to 1.12.x it still starts. The card of an add-on's checks shows results only with a core that
  writes `platform/checks.json` (Fidonis/papaia#699), and the second proxy needs a core with
  Fidonis/papaia#614 (1.13.0).
- **Upgrading:** `papaia-ctl upgrade --version=1.13.0` brings 1.11.0. From 1.10.0 nothing in the
  manager's own data (`$PAPAIA_CONFIG_DIR/manager/`) changes, and no migration runs.
- **Known issue:** the image still contains the Docker Compose plugin 5.8.1 from Docker's APT
  repository, built with the Go module `golang.org/x/net` 0.60.0, for which a high-severity
  advisory is fixed in 0.62.0. No Compose release with the fixed module is published yet. The
  manager uses the plugin only to drive the core's Compose project through the core's Docker
  gate. A later manager release takes the fixed plugin once Docker publishes it.

## [1.10.0] - 2026-12-12

Manager 1.10.0 is the manager of papAIa core 1.12.0. It installs the suite modules from the
Modules page, opens Keycloak's administration console for a short window from the Users page,
and finds Mein Bereich by the core profile `me`, for its preferences and for its address. It
binds papaia-kit 0.3.1 like the other modules of the suite, and its image takes the glibc fix
of Debian 13.

### Added
- The suite modules install from the Modules page (#257, #256). A module the bill of materials
  lists as available has an **Install** button when the list is signature-verified and names
  its tag and commit. The manager clones the repository at the pinned tag over https, refuses
  it when the tag no longer points at the pinned commit or when the add-on names another module
  or version, and publishes it to the local catalog `suite`. The install itself is the ordinary
  add-on install; the staging is audited as `module.stage`. `MODULE_SOURCE_URL` (a template
  with `{name}`, https only) points the clone at a mirror.
  - My area (`papaia-me`) counts as installed while the core runs the profile `me`. Its
    **Open** link is `ME_PUBLIC_URL`, and it offers no install.
- Keycloak's administration console for a short window (#260, #259). A tab on the Users page
  opens the console at the edge through the core's `keycloak-console` (Fidonis/papaia#629),
  for up to the installation's maximum (`KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES`). Opening needs
  a reason, the identity role and a fresh sign-in; **Close now** ends the window at once. The
  core records the window and closes the console again by itself. The manager writes one audit
  entry per request, refused ones included (`idp_console.open`, `idp_console.close`).

### Changed
- papaia-kit 0.3.1 in place of 0.1.0 (#252, #261). Above the kit's width cap of 1680 px the page
  column is centred; at 1440 px and below nothing moves. The kit marks 0.3.0 and 0.3.1 as
  visual, so the modules of a suite that render kit UI move to 0.3.1 together.
- Build and test tools: `actions/setup-node` 7.2.0 and `sigstore/cosign-installer` 4.1.4
  (#250), `beautifulsoup4` 4.15.0 and `soupsieve` 4.1.4 for the tests (#239, #240), and a
  refreshed `THIRD_PARTY_LICENSES.md` (#265).

### Fixed
- The Users page right after sign-in (#271, #270). The manager refused a refresh answer without
  an id token, although Keycloak had already rotated the refresh token: the page answered `401`
  and every later refresh `400` while Mein Bereich ran. With the session's claims such an
  answer is now accepted. The person and the time of the sign-in stay those of the session; the
  roles and the expiry come from the new access token, which has to be issued to this client
  and name the same person.
- The language and the appearance come from `prefs` while the core runs Mein Bereich (#266,
  #264). The manager looked for a surface `me` in the platform catalog, which the core never
  writes; the profile `me` in the core's `.env` is now the signal. The core releases the
  manager at prefs from 1.12.0 on (Fidonis/papaia#593).
- My area's address on Settings → Modules and at `/me` (#269, #268). Both take `ME_PUBLIC_URL`
  of the core's `.env` while the profile `me` is on. Without Mein Bereich the row has no link,
  and `/me` stays the account page.
- The Modules page reads the bill of materials of core 1.10.1 and newer (#255, #254), which
  names the kit release of each repository (`kit`). Any other unknown field is still refused.
- The workplace has its symbol in the module switcher (#252, #251): the vendored kit carries the
  symbol `work`.
- The upgrade check with a checkout that belongs to another account (#263, #262). The image's
  entrypoint trusts `$PAPAIA_WORKSPACE_DIR/papaia` for git, every runner does the same, and a
  `.git` that git cannot use is reported with git's reason instead of "not a git checkout"
  (core side: Fidonis/papaia#643).
- The browser check of the dashboard waits for the widget's first load before it reads its
  refresh baseline (#253, #247).

### Security
- glibc in the image: `libc6` and `libc-bin` 2.41-12+deb13u6 from the Debian 13 security updates
  (CVE-2026-136270, DSA-6693-1) (#272). They are pinned like `libzstd1`, `zlib1g` and the
  OpenSSL packages, and the image workflow checks every pin on both platforms before it signs
  the image.

### Notes
- **Requirements:** 1.10.0 is for papAIa core 1.12.0, whose release pins it. With core 1.10.x
  and 1.11.x it still starts, as 1.9.0 did.
- **Upgrading:** `papaia-ctl upgrade --version=1.12.0` brings 1.10.0. From 1.9.0 nothing in the
  manager's own data (`$PAPAIA_CONFIG_DIR/manager/`) changes, and no migration runs.
  `MODULE_SOURCE_URL` is optional.
- **Known issue:** the image contains the Docker Compose plugin 5.8.1 from Docker's APT
  repository. It is built with the Go module `golang.org/x/net` 0.60.0, for which a
  high-severity advisory is fixed in 0.62.0. No Compose release with the fixed module is
  published yet. The manager uses the plugin only to drive the core's Compose project through
  the core's Docker gate. A later manager release takes the fixed plugin once Docker publishes
  it.

## [1.9.0] - 2026-12-06

Manager 1.9.0 is the manager of papAIa core 1.11.0. It follows the core's modules: the chat can
be switched off, My area and the workplace are mandatory components, a module's audit entries
open from the module, and the uninstall dialog says what the core keeps. Its image takes the
OpenSSL fix of Debian 13.

### Added
- The workplace on the Modules tab (#245). papAIa core 1.11.0 adds the workplace
  (`papaia-work`, profile `work`) as a mandatory component. Its row has no switch, links to the
  address the platform catalog names for it, and its data and settings are not offered for
  deletion.
- A module's audit entries (#245). The kit's admin map links a module's audit log
  (entry `audit_log`, `filter: module`) to `/audit?module=<id>`, which answers `303` to the
  module's page `/audit/modules/<id>`. The page shows the `papaia.audit/1` rows the core's
  papaia-audit holds for the module's audit source (`work`, `studio`, `flow`, `data`,
  `assistant`), newest first and 50 per page.
  - Only `MANAGER_AUDITOR_ROLE` (default `papaia-auditor`) sees the page. Without the role the
    answer is `403` before anything is asked, and the refusal is one `audit.module_view` entry
    in the manager's log.
  - As for the permission report, the manager exchanges the signed-in person's token for the
    audience `papaia-audit` and asks papaia-audit over mutual TLS. An answer that is not one
    page of the requested source is not shown.
  - Without `module`, `/audit` stays the manager's own log for administrators.
- A card "Workplace" on the page of an add-on whose catalog entries include MCP servers (#245).
  It names those servers and links "Enable integrations" to the workplace's `admin_url`, where
  the workplace's administration approves each server and its functions. The card appears only
  while the catalog has the workplace's entry with that address.

### Changed
- The chat is a module with a switch (#244). papAIa core 1.11.0 makes the chat (profile
  `librechat`: LibreChat, its stores and the chat relay) an optional module, on by default, and
  the Modules tab switches it with `setup --enable-librechat`. Switching it off stops the web
  search with it before `setup` drops both profiles, and ends with a realm sync. The web search
  is refused while the chat is off, and "Clear chats" on the Users page is disabled with the
  reason. A core whose module table does not list the chat shows its row without a switch.
- My area is a mandatory component (#244). Its row has no switch, `--enable-me` is no longer
  passed, and its data and settings are not offered for deletion: `PURGE_MODULES` follows the
  core's modules that are not mandatory.

### Fixed
- The uninstall dialog says what the running core keeps (#246). From papAIa core 1.11.0 on,
  `addon uninstall` keeps an add-on's configuration files (`addons/<name>/` in the config
  directory) with its volumes (Fidonis/papaia#523), and the dialog lists them as kept. With an
  older core, or when `papaia/VERSION` cannot be read, the dialog says the configuration files
  are deleted and a new install creates new ones. The manager still sends no `--purge-data`.

### Security
- OpenSSL in the image: `libssl3t64`, `openssl` and `openssl-provider-legacy` 3.5.10-1~deb13u1
  from the Debian 13 security updates (CVE-2026-107494 and CVE-2026-124709, DSA-6682-1).
  They are pinned like `libzstd1` and `zlib1g`, and the image workflow checks them on both
  platforms before it signs the image.

### Notes
- **Requirements:** 1.9.0 needs papAIa core 1.11.0, whose release pins it. With core 1.10.x it
  still starts, as 1.8.1 did: the chat's row has no switch there, and the uninstall dialog names
  the configuration files as deleted.
- **Upgrading:** `papaia-ctl upgrade --version=1.11.0` brings 1.9.0. From 1.8.1 nothing in the
  manager's own data (`$PAPAIA_CONFIG_DIR/manager/`) changes, and no migration runs. No setting
  and no dependency changes.

## [1.8.1] - 2026-11-30

Manager 1.8.1 is the manager of papAIa core 1.10.0. It finds an add-on's containers under the
Compose project the core runs the add-on under, and its image takes the fixed releases of two
Python dependencies.

### Fixed
- Add-ons in a Compose project of their own (#241). papAIa core 1.10.0 runs every add-on it
  installs in a Compose project named after the add-on and records it as `project` in the
  add-on's entry of `deployment.yaml` (Fidonis/papaia#464). Before, the project was the name of
  the add-on's directory, and the suite modules Flow, Assistant, Data and Studio, which all ship
  their bundle as `deploy/papaia-addon`, shared the project `papaia-addon`: 1.8.0 would show
  them as not running. The manager now takes the project from the entry, and the name of the
  directory only for an entry without one, which an earlier core wrote and which keeps running
  under that name. The add-on's status, its section on the Services page and the image report
  use it; the restore scope reads the project the backup records for each volume. Catalog
  add-ons are unchanged: their directory carries their name.

### Security
- `cryptography` 50.0.2 (was 49.0.0; CVE-2026-69247, HIGH, fixed in 50.0.0: PKCS#7 decryption
  could act as a Bleichenbacher oracle) and `pyasn1` 0.6.5 (was 0.6.4; CVE-2026-119194 to
  CVE-2026-119197, HIGH: denial of service in schemaless decoding). No other dependency moves.
- Known finding, not reachable: the Docker Compose plugin in the image is the newest release,
  5.8.1, and its `golang.org/x/net` 0.60.0 is reported with CVE-2026-78661 (HIGH, fixed in
  0.62.0). The vulnerable package `golang.org/x/net/html` is not in the plugin's binary, which
  links only other packages of the module. No Compose release requires 0.62.0 yet; the plugin
  comes unpinned from Docker's APT repository, so the first image built after such a release
  takes it in.

### Notes
- **Requirements:** like 1.8.0, 1.8.1 needs papAIa core 1.10.0, whose release pins it. With a
  core that records no project the manager uses the directory name, as before.
- **Upgrading:** the upgrade notes of 1.8.0 apply as they are;
  `papaia-ctl upgrade --version=1.10.0` brings 1.8.1. From 1.8.0 nothing in the manager's own
  data (`$PAPAIA_CONFIG_DIR/manager/`) changes, and no migration runs.

## [1.8.0] - 2026-11-29

Manager 1.8.0 is the manager of papAIa core 1.10.0: the core's release pins it, and a core
upgrade brings it along. It joins the platform's shared frame, keeps the installation's brand
and contact point in the core, records every write as a `papaia.audit/1` row and reaches Docker
only through the core's `papaia-docker-gate`.

### Added
- Shared frame. Every page sits inside the platform's frame from `papaia-kit` (shell contract
  `papaia.shell-input/1`): brand, module switcher from the platform catalog
  (`platform/services.json`, the modules the account's roles may see), navigation, footer and
  account menu. Colours, radii and fonts are the kit's design tokens. The stack status and the
  host, job, add-on upgrade and release hints form a status row at the top of the content. The
  frame's assets are served under `/_kit/<kit version>/`, the platform logo under
  `/_kit/brand/logo` (only while its SHA-256 matches the catalog), and `/_kit/specimen` shows
  the kit's specimen to any signed-in account.
- Language and appearance from Mein Bereich. While the platform catalog lists Mein Bereich (core
  profile `me`), the platform's preference service `prefs` holds the interface language and the
  appearance of every module: the manager reads them at sign-in and again before a page whenever
  the shared cookie `pk_ui` says another module changed them, and writes the choices of the
  frame's footer and account menu there, with the signed-in account's own token exchanged for the
  audience `papaia-prefs`. A `prefs` that does not answer never stops a page. New optional
  settings `PREFS_URL` (default `http://prefs:8080`) and `PREFS_COOKIE_DOMAIN` (default: the
  manager's own host). Without Mein Bereich nothing changes.
- Settings > Installation (papAIa core 1.10.0): the installation's name, suffix and logo (PNG,
  JPEG or WebP up to 1 MiB) shown in every module, the contact point every module names when
  access is denied, the four-eyes rule `approvals.four_eyes` and the delegation lifetime. The
  manager stores none of them: each change goes through the core's `papaia-ctl settings` and
  `papaia-ctl delegations lifetime`, which check it again, apply the security profile (in
  `kritis` four eyes stays on and a delegation lives at most 7 days unused and 30 days in all),
  audit it and render the platform catalog. API under `/api/v1/settings/installation`; needs the
  manager's administrator role and the platform's administration role
  (`MANAGER_IDENTITY_ADMIN_ROLE`).
- Modules page at `/modules` (`GET /api/v1/modules`): the modules of the suite with the
  versions of the core's bill of materials (`compat/suite-<version>.yaml`, its signature checked
  when the core pins a release key), each with *Open* and, where the module has one, *Manage*.
  The identity administrator also sees the delegations per module (counts only) and can revoke a
  person's (`GET /api/v1/delegations`, `DELETE /api/v1/delegations/{module}/persons/{user_id}`).
- Audit rows. Every write, send and delete of the manager is also stored as one `papaia.audit/1`
  row in a SQLite outbox (`AUDIT_OUTBOX_PATH`, default
  `$PAPAIA_CONFIG_DIR/manager/audit/outbox.sqlite3`, mode 0600) and delivered to the core's
  `papaia-audit` over mutual TLS (`AUDIT_INGEST_URL`, `AUDIT_TLS_CA_FILE`, `AUDIT_TLS_CERT_FILE`,
  `AUDIT_TLS_KEY_FILE`). A row names who acted and the correlation id, never a target, a value or
  a token. Without the certificate files the rows wait in the outbox.
- The interface texts follow the platform glossary, checked with the kit's word check
  (`python -m app.i18n.export --check`, `python -m app.i18n.wordcheck`), and every manager place
  of the kit's administration map is a navigation row.
- A design check (CI job `design`) runs the kit's conformance check over every page in light and
  dark.
- Content security policy, enforced. Every HTML response carries `Content-Security-Policy`
  (`script-src 'self'`, `style-src 'self'`, `frame-ancestors 'self'`, no `unsafe-inline`, no
  `unsafe-eval`, no report endpoint), so a script that gets into a page through a value is not
  run. The pages moved to static ES modules and JSON data islands group by group; every page runs
  the CSP build of Alpine (the standard build is no longer in the image), htmx evaluates nothing
  and runs no script of a swapped fragment, and no global names are left on `window`.
  `tests/test_csp_zero.py` keeps every template free of inline scripts, `on*` attributes,
  unsupported Alpine expressions, `<style>` blocks and `style` attributes, and the CI job `csp`
  fails on any violation on any page in both colour schemes.
- Inventory page at `/inventory` (`GET /api/v1/inventory`, `GET /api/v1/inventory/export`) for
  the realm role `MANAGER_AUDITOR_ROLE` (default `papaia-auditor`) alone: the work objects of
  Studio, Flow, Data and Assistant, collected from each module's `GET /internal/inventory` over
  mutual TLS (`INVENTORY_SOURCES`) on each visit, with flags, filters and CSV/JSON export. Every
  export leaves an audit entry and one `inventory_exported` row; no content is carried.
- Manager data migrations (`app.core.migrations`): a value an older release kept where 1.8.0
  no longer reads it is moved once when the manager starts, recorded in
  `manager/migrations.json`. 1.8.0 has one, `1.8.0-branding`; see the upgrade notes below.
- Native LocalAI on an Apple Silicon Mac (#208): with `LOCALAI_RUNTIME=native` in the root
  `.env`, the LocalAI row of the Modules page is read-only and names `papaia-ctl setup` on the
  Mac, the Services page lists the process as "LocalAI (native)" without a container, a job no
  longer waits for a LocalAI container, and the host page shows the check of the native runtime
  in a section of its own.
- Clearing a user's chat history (#225): the row menu of the Users page has "Clear chats…". A
  dry run shows what would be removed (conversations, messages, files, shared links, tool call
  records); the confirmed deletion runs as a job through the core's
  `papaia-ctl librechat clear-history` (papAIa core 1.9.0 or newer) and is audited as
  `user.chat-history.clear`. The address comes from Keycloak, never from the request; an older
  core shows the entry disabled.
- Modules page (#234): **My area** (profile `me`, on by default) and the **connection registry**
  (profile `connect`, off by default) are switched here, with `setup --enable-me` and
  `--enable-connect` of papAIa core 1.10.0, and their data and settings can be deleted on switching
  off. The row of My area links to the address the platform catalog names for it while it is on;
  switching the registry recreates My area, which reads the registry's client certificate at
  start. The registry has no page of its own.

### Changed
- **Docker access:** the manager mounts no Docker socket. It reaches Docker only through the
  core's `papaia-docker-gate` (`DOCKER_GATE_URL`, default `http://papaia-docker-gate:2375`),
  which allows the status of the installation's containers and starting and stopping them.
  Service groups on a single host are started and stopped one container at a time; the group
  action *Clean up* is refused. Without an answering gate the Services page says that running the
  manager without it is not supported, and group actions answer 503. Published ports are no
  longer shown. `docker/docker-compose.yml` drops the socket mount and `DOCKER_GID`.
- The kit `papaia-kit` 0.1.0, its first public release (MIT), is vendored
  (`src/vendor/papaia-kit/0.1.0/`, `src/kit.lock`, image label `de.fidonis.platform-kit`). Numeric
  table cells (`.pk-num`) are end-aligned; the kit ships no `NOTICE` file any more.
- The kit is the release v0.1.0 (commit `b0d9d81`). Quotes are indented with a start border; the
  appearance button names the appearance it turns on (**Dark mode** while light shows, **Light
  mode** while dark shows, also under the system setting); the menu button below 1024 px reads
  **Menu** next to the menu symbol. The design check knows the kit's new check
  `appearance-label`.
- Renamed for the glossary: *Dashboard* is *Overview*, the settings tab *Modules* is *Core
  features*, *Connections* is *Vector databases*, *Catalogs* is *Add-on catalogs*, and the group
  *Extensions* is *Modules and add-ons*.
- With a platform catalog, the frame shows the catalog's brand; the sidebar brand of Settings >
  Manager applies only while the core publishes no catalog.
- The manager warns at start when the core is older than 1.10.0.
- Mail page and the mail relay on the Modules page (#235): the sender name is no longer a
  setting. papAIa core 1.10.0 sends every mail under the name of the installation and refuses
  any other sender name, so the manager no longer passes `--smtp-from-name`: both forms show the
  name of the installation read-only and say that it is changed in Settings > Installation, and
  the Mail page says when the relay still has a former name, which the next save replaces.
  `PUT /api/v1/mail` and the `mail` of `POST /api/v1/config/modules/mail/enable` ignore a
  `from_name`.

### Fixed
- Overlay tab (#220): an operator's own LocalAI model file (a top-level `*.yaml` below
  `ai/localai/models`, which the core renders since 1.9.0) is listed as used, not as ignored; the
  known issue of 1.7.0 is gone.
- Add-on maintenance actions (#223): a destructive action asks for confirmation in a dialog that
  names the action and the add-on; the section shows the last run of an action with its exit
  status and the end of its output, open after a failure.
- Modules (#229): switching LocalAI recreates LiteLLM, which reads LocalAI's models from its
  rendered configuration since core 1.9.0. A recreate touches only profiles that are switched on.
- Tests only (#221): the `required_by` field of the add-on list and the gallery, the re-check of
  the uninstall job and the hidden maintenance actions on a distributed installation are pinned
  by tests.
- Upgrade page: the list of outdated Docker images gets 20 seconds for all its Docker calls
  together, and the images are inspected four chunks at a time instead of one after another. A
  daemon that takes longer no longer keeps the page waiting (on a host with hundreds of images,
  for minutes): its calls are ended and the page says that Docker did not answer within 20 s,
  without offering a removal. `GET /api/v1/upgrade/images` answers the same way. The removal
  itself keeps its per-call limits.
- Ingest job editor: the collections of a connection and the check of a job while it is typed
  get 20 seconds each, name resolution and every call to Qdrant or the ingester included. A
  slow or silent Qdrant no longer keeps the editor waiting: it says that Qdrant did not answer
  within 20 s, and shows the reason of an unavailable collection list under the collection. A
  silent ingester leaves the manager's own checks of the job and a note that its verdict is
  missing. `GET /api/v1/rag/ingest/collections` and `POST /api/v1/rag/ingest/jobs/validate`
  (new field `reason`) answer the same way.
- Closed sections (`<details>`) start no animation or transition while they are closed. The
  browser never ran one there to its end, so a check box ticked inside the closed section
  "Processing" of the job editor left an animation behind that never finished; the kit's
  design check, which waits for every animation of a page, hung on `/ingest/new`.
- Upgrade page (#231): the buttons of the image report wrap on narrow screens; the page was
  380 px wide at a viewport of 320 px.

### Removed
- The Docker socket mount and the `DOCKER_GID` setting (see *Changed*).

### Security
- Runtime image: `libzstd1` is upgraded to 1.5.7+dfsg-1+deb13u1 (CVE-2026-124851, HIGH) and
  `zlib1g` is pinned to 1:1.3.dfsg+really1.3.1-1+deb13u1 (CVE-2026-85091, HIGH), the fixed Debian 13
  versions; no other package is upgraded. The release workflow checks both platforms of the
  pushed digest for these versions before it signs the image (`docker/check-fixed-packages.sh`).

### Notes
- **Requirements:** 1.8.0 needs papAIa core 1.10.0. Older cores have no `papaia-docker-gate`
  (the Services page and group actions do not work), publish no platform catalog (no module
  switcher, the old sidebar brand) and have no installation settings (the tab shows an error).
  Studio, Data, Flow and Assistant are add-ons of core 1.10.0 and Mein Bereich is its profile
  `me`; the module switcher and the Modules page show the ones the platform runs.

### Upgrading from 1.6.0 or 1.7.0
The manager is not upgraded on its own: the core's release pins the manager image, so the core's
upgrade replaces it. For an installation of papAIa core 1.8.0 with manager 1.6.0 (or core 1.9.0
with manager 1.7.0):

1. Read the core's upgrade notes for 1.10.0 and check that a backup target is configured.
2. On the host, in the core checkout: `papaia-ctl upgrade --version=1.10.0`. It takes a restore
   point first, runs the release migrations, renders the configuration and starts the stack with
   the manager the release pins. Upgrade the add-ons after it, for example
   `papaia-ctl addon upgrade paperless`, or from the add-on's page.
3. A manager run from this repository's `docker/docker-compose.yml` instead of the core's stack:
   remove `DOCKER_GID` from `docker/.env`, set `DOCKER_GATE_URL` to an address of the gate the
   container can reach, and for audit delivery mount the client certificate and set the
   `AUDIT_TLS_*` files.

What happens to the manager's own data (`$PAPAIA_CONFIG_DIR/manager/`):

- Every file of 1.6.0 and 1.7.0 is read as it is: settings, backup schedule, dashboard, add-on
  catalogs, installed add-ons and their versions, notification recipients, saved overlay
  versions and the audit log, which 1.8.0 continues. None of them is rewritten on the upgrade.
- The sidebar brand of 1.6.0 and 1.7.0 (`manager/settings.yaml`, the logo in
  `manager/branding/`) is handed once to the core's installation settings when 1.8.0 first
  starts on core 1.10.0: the name becomes the installation's name, the second line its suffix and
  the logo its logo, each only where the core has no value of its own yet. The core takes no SVG:
  an SVG logo stays with the manager, so upload a PNG, JPEG or WebP under Settings > Installation.
  `manager/migrations.json` records what became of each value (`applied`, `kept`, `refused`,
  `unsupported`); the audit log has one entry `migration.branding` naming the fields, not their
  values. If the core does not answer, the move is tried again at the next start. The old values
  stay in `manager/settings.yaml`.
- A language an account chose in the manager (`manager/preferences.yaml`) still applies while
  the platform has no Mein Bereich. With Mein Bereich, the account's language and appearance are
  the ones kept there; the manager's file is not read and not copied.
- The audit outbox `manager/audit/outbox.sqlite3` is new and starts empty.
- Dashboard tile icons (`manager/tiles.yaml`): the enforced content security policy loads images
  from the manager's own site and from `data:` only (`img-src 'self' data:`). An `icon` is now a
  path on the manager's site (`/…`) or a `data:image/` value of at most 64 KiB. A stored icon on
  another site (`https://…`) is no longer shown: the tile shows its bundled icon (default
  applications) or the lettered badge instead, and the file is not rewritten. The editor marks
  such an icon, and a save (editor or raw file) is refused until it is cleared or replaced, for
  example by the image as a `data:image/` value.

**Rollback:** `papaia-ctl rollback` returns the whole installation, including manager 1.6.0 or
1.7.0 and its data, to the restore point the upgrade took. Manager 1.7.0 and earlier ignore
`manager/migrations.json` and the outbox.

## [1.7.0] - 2026-11-20

### Added
- Add-on requirements. An add-on whose manifest requires other add-ons (`requires.addons`, a
  name or a name with a SemVer range) shows them as badges on its gallery card and its page,
  each linking to the required add-on and marked active, inactive, missing, too old or
  unchecked. While one is not met, *Install* and *Reactivate* are disabled with "Install the
  required add-ons first". The verdict follows `papaia-ctl`, which stays the gate: what the
  manager cannot read is unchecked and never disables the button, and in warn mode
  (`PAPAIA_COMPAT_MODE` or `mode:` in `deployment.yaml`) the button stays usable. The add-on
  JSON carries `requirements`, `requirements_met` and `requirements_enforced`
  ([#183](https://github.com/Fidonis/papaia-manager/pull/183); closes
  [#181](https://github.com/Fidonis/papaia-manager/issues/181)).
- The other direction: an add-on's page lists the active add-ons that require it under
  "Required by", and while one does, *Remove* and *Uninstall* are disabled in its menu and
  `POST /api/v1/addons/{name}/remove` and `/uninstall` answer 409, in warn mode as well, as
  `papaia-ctl` refuses them. The remove and uninstall jobs check again before anything is
  taken down, so a refused remove no longer leaves the required add-on active but stopped. The
  add-on JSON carries `required_by`
  ([#202](https://github.com/Fidonis/papaia-manager/pull/202); closes
  [#189](https://github.com/Fidonis/papaia-manager/issues/189)).
- Add-on maintenance actions. The actions an add-on's manifest declares (`actions`: a name,
  a description, optionally `destructive`) are buttons in a "Maintenance actions" section of its
  page while it is installed and active, and run as a job through `papaia-ctl addon run`. A
  destructive action is outlined in red and asks for confirmation; the page toasts the outcome
  with a link to the job log. API: `POST /api/v1/addons/{name}/actions/{action}`, which takes
  a declared name and never a command or an argument (404 for an action the manifest does not
  declare or an add-on that is not active, 409 in a distributed installation, where the core
  does not run actions). Audited as `addon_action`
  ([#184](https://github.com/Fidonis/papaia-manager/pull/184); closes
  [#182](https://github.com/Fidonis/papaia-manager/issues/182)).
- Voice in Settings > Modules: the core's local speech-to-text and text-to-speech
  (profile `voice`) is switched on and off there, with the accelerator variant the core's
  `setup --voice-variant` takes (CPU, NVIDIA, AMD ROCm). A switch recreates LiteLLM and
  LibreChat, and the switch-off offers the usual three scopes. The first start downloads several
  GB of models: a voice still starting when the switch's wait ends is reported as loading, not
  as a failure. The speech synthesis' configuration (`ai/voice/chatterbox.yaml`) is the fourth
  file of the Overlay tab
  ([#209](https://github.com/Fidonis/papaia-manager/pull/209); closes
  [#210](https://github.com/Fidonis/papaia-manager/issues/210)).
- AI map page at `/knowledge-map` (German "KI-Landkarte") and its API at
  `/api/v1/knowledge-map`, for the core's knowledge map: the rendered map as a layered graph
  that can be viewed as a role, the entries with their access paths, the render's findings, a
  routing test, usage and gold-set runs, refinement suggestions and an editor for the operator
  files under `overlay/knowledge-map/`. An entry editor shows an entry as a form instead of YAML,
  with a quality checklist and a probe of where example questions would land before it is
  saved; entries an add-on declares are adjusted field by field and can be reset. The
  **Governance** tab (`/api/v1/knowledge-map/governance`) documents owner, classification,
  personal data, data subjects and record of processing per source and the tier of each model,
  shows which agents reach what and lists the findings with what to change, each acceptable
  until a date; the facts export as `facts.json` and `facts.csv`. Every change is a queued job
  that writes the file, keeps the previous version in `manager/knowledge-map-history/` and lets
  the core render again; a file the render refuses is put back. Admin-only. The sidebar entry
  is shown while the core runs its `knowledge-map` profile
  ([#211](https://github.com/Fidonis/papaia-manager/pull/211); closes
  [#215](https://github.com/Fidonis/papaia-manager/issues/215)).
- New optional setting `KNOWLEDGE_MAP_URL` (default `http://knowledge-map-mcp:8200`), where the
  manager reaches the map server's admin API. Its bearer is not a setting: `KM_ADMIN_TOKEN` is
  read from `ai/knowledge-map/.env` when a request needs it
  ([#211](https://github.com/Fidonis/papaia-manager/pull/211)).
- New notification event `knowledge_map_finding` ("AI map finding"): a new or changed high
  finding of the AI map that no exception covers, while the `knowledge-map` profile runs
  ([#211](https://github.com/Fidonis/papaia-manager/pull/211)).
- The AI map in Settings > Modules: the knowledge map is switched on and off there like the
  other modules (switching it on generates its secrets on an installation set up before the
  module existed, and recreates LibreChat). The files written on the AI map page are neither
  data nor settings: no scope deletes them, and the switch-off dialog lists the ones that exist
  under "Your own files" with a separate, unticked choice that deletes them, their edit history
  and the map built from them (`operator_files` in the disable request; it needs the module's
  name typed back and a single host). While the module is off, the AI map page links to the
  Modules tab
  ([#218](https://github.com/Fidonis/papaia-manager/pull/218); closes
  [#217](https://github.com/Fidonis/papaia-manager/issues/217)).

### Fixed
- The core upgrade panel no longer shows every phase as skipped next to "upgrade complete" when
  the image pull fills the log window it reads: the phases before the first one in the window
  count as done ("earlier than the part of the log shown"). A backup skipped with
  `--no-backup` is read back from the runner's command line and still shows as skipped
  ([#205](https://github.com/Fidonis/papaia-manager/pull/205),
  [#207](https://github.com/Fidonis/papaia-manager/pull/207),
  [#212](https://github.com/Fidonis/papaia-manager/pull/212); closes
  [#179](https://github.com/Fidonis/papaia-manager/issues/179) and
  [#206](https://github.com/Fidonis/papaia-manager/issues/206)).
- On a distributed installation, switching the mail relay on no longer fails when the node that
  only runs the proxy's hooks does not answer: that node is skipped and named with the command
  that catches it up, as in the module and overlay jobs, while a failure on the relay's own node
  or on Keycloak's still ends the step. A failed module start or switch-off names the skipped
  nodes in its error as well. A node's health report stays readable while it is measured again,
  and the relay's reading carries the node's time
  ([#200](https://github.com/Fidonis/papaia-manager/pull/200),
  [#213](https://github.com/Fidonis/papaia-manager/pull/213),
  [#216](https://github.com/Fidonis/papaia-manager/pull/216); closes
  [#198](https://github.com/Fidonis/papaia-manager/issues/198)).
- The Overlay tab names a new file below a directory target (`ai/localai/models`,
  `infra/keycloak/themes/papaia`) as ignored by the render, because the core ships no file of
  that name to merge it into; a file the core ships stays "used by the render". The reason is a
  line under the path, so it wraps on a phone
  ([#201](https://github.com/Fidonis/papaia-manager/pull/201),
  [#214](https://github.com/Fidonis/papaia-manager/pull/214); closes
  [#199](https://github.com/Fidonis/papaia-manager/issues/199)).

### Notes
- **Requirements:** Add-on requirements and maintenance actions belong to add-on contract
  generation 4, which papAIa core 1.9.0 serves; a core before it refuses such an add-on in its
  compatibility gate, and an add-on without the two fields looks and behaves as before. Voice
  and the AI map need papAIa core 1.9.0 as well: on an older core their rows in Settings >
  Modules say the core is too old to switch them, and without the `knowledge-map` profile the
  AI map has no sidebar entry. Everything else starts against the same cores as 1.6.0.
- **Known issue:** with papAIa core 1.9.0 the Overlay tab lists an operator's own LocalAI model
  file (a new top-level `*.yaml` below `overlay/ai/localai/models`) as ignored, although the
  core renders it since 1.9.0
  ([#219](https://github.com/Fidonis/papaia-manager/issues/219)).

## [1.6.0] - 2026-11-07

### Added
- Models & Usage page at `/models` (Monitor group, after Host) and its API at `/api/v1/models`
  and `/api/v1/models/usage`: which models LiteLLM serves and what they consumed. Tokens (input
  and output), spend in USD and requests are shown as bars per day, stacked by model, for the
  last 7 days (the default), 30 or 90 days, this month or a custom range of up to a year, for
  all models together and for each model, with a table of the days under every chart. The page
  only reads: models, prices, teams, budgets and keys stay in LiteLLM's own Admin UI, which it
  links to when `LITELLM_PUBLIC_URL` is set. Days are UTC days, a model without a price shows
  no spend, and there is no split by account. Admin-only
  ([#166](https://github.com/Fidonis/papaia-manager/pull/166); closes
  [#165](https://github.com/Fidonis/papaia-manager/issues/165)).
- New optional setting `LITELLM_URL` (default `http://litellm:4000`), documented in both
  `.env.example` files. The master key is not a setting: it is read from `ai/litellm/.env` when
  a request needs it
  ([#166](https://github.com/Fidonis/papaia-manager/pull/166)).
- Review, apply and roll back add-on upgrades. **Review upgrade** (`/addons/<name>/upgrade`)
  stages the catalog's version and shows what `papaia-ctl addon upgrade --dry-run` reports: the
  compatibility verdict, the components that change, new and removed configuration keys, changed
  defaults, new Keycloak clients and service attachments, and the add-on's own changelog. Keys
  that need a value get a form. The upgrade applies exactly the reviewed version (a catalog that
  moved in between is a 409 "review again") and takes a restore point of the add-on first unless
  the box is unticked. The detail page has a **Versions** card and a **Roll back** dialog: code
  and configuration only, or code and data from that restore point. The Add-Ons page counts the
  upgrades, lists them, can narrow the cards to them and has a **Refresh catalogs** button; the
  Add-Ons entry of the sidebar carries a dot. API: `GET /api/v1/addons/upgrades`,
  `POST /api/v1/addons/{name}/upgrade-plan`, `/upgrade` and `/rollback`. Needs papAIa core 1.8.0
  ([#168](https://github.com/Fidonis/papaia-manager/pull/168); closes
  [#167](https://github.com/Fidonis/papaia-manager/issues/167)).
- Nodes page at `/nodes` for a distributed installation (the experimental mode of papAIa 1.8.0):
  the machines with their services, address, status, version and link health, adding a node with
  its enrolment commands, confirming the host keys it offers, handing it its bundle and removing
  it. A node that does not answer stays in the list. Each change needs a fresh sign-in at
  Keycloak (`/auth/step-up`, valid for five minutes) on top of the admin role and CSRF, and is
  audited, refusals included. Remote calls go through the core's `node-exec`, so keys and pinned
  host keys stay with the core. On a single host the page, its sidebar entry and its routes do
  not exist
  ([#175](https://github.com/Fidonis/papaia-manager/pull/175); closes
  [#171](https://github.com/Fidonis/papaia-manager/issues/171)).
- On a distributed installation the other pages follow the nodes. Services has a section per
  node, read from the core's merged `status`, and a group action runs on the node that owns the
  group. Host has a node selector and shows the core's `nodes` and `links` checks, read in the
  background. The service, disk and certificate widgets and the `service_unhealthy` and
  `cert_expiring` notifications look at every node and name it; a node without a reading is a
  condition of its own
  ([#176](https://github.com/Fidonis/papaia-manager/pull/176); part of
  [#172](https://github.com/Fidonis/papaia-manager/issues/172)).
- Backups, restores and upgrades across nodes. The Backup page backs up one node or all, a
  restore can pick a remote node as a whole, and the Upgrade page shows the release per node and
  each node's latest step. While an upgrade has not finished or a node runs another release,
  every admin page shows a banner with the way back, and backups, starts and add-on, module,
  overlay and mail changes answer 409; `stop`, the upgrade and a restore stay possible
  ([#177](https://github.com/Fidonis/papaia-manager/pull/177); closes
  [#173](https://github.com/Fidonis/papaia-manager/issues/173)).
- Settings > Modules, the overlay editor and Mail name the node a module runs on, and a change
  runs on that node and then on the nodes of the proxy and of Keycloak, whose provisioning steps
  add proxy hosts, roles and the realm's mail server. A failure on one of those later nodes keeps
  the change: the job ends with a warning that names the node and the `papaia-ctl start
  --profiles=<profile> --node=<node>` that catches it up, and the audit entry is `partial`.
  Switching a module off keeps its data there, since the core does not delete volumes across
  nodes yet. The mail relay's state is read from its node's health reading
  ([#178](https://github.com/Fidonis/papaia-manager/pull/178),
  [#190](https://github.com/Fidonis/papaia-manager/pull/190); closes
  [#172](https://github.com/Fidonis/papaia-manager/issues/172) and
  [#188](https://github.com/Fidonis/papaia-manager/issues/188)).

### Changed
- An add-on's versions are directories of their own,
  `addons/_managed/<catalog>/<revision>/<add-on>`, written once and never renamed or overwritten.
  The one it runs from, the one a rollback goes back to and one under review stay on disk; an
  install made before keeps working and is pruned after its first upgrade
  ([#168](https://github.com/Fidonis/papaia-manager/pull/168)).
- "Upgrade available" follows SemVer precedence in one place: a catalog that is behind the
  installed version offers nothing, and a version that is not SemVer counts when it differs. The
  dashboard and the `update_available` notification use the same rule
  ([#168](https://github.com/Fidonis/papaia-manager/pull/168)).
- A restore point an add-on upgrade takes holds that add-on only. The Backup page marks it, it
  can be restored by selection only (a whole-stack restore of it answers 409) and it does not
  count as the last successful backup of the stack
  ([#168](https://github.com/Fidonis/papaia-manager/pull/168)).
- The image carries an SSH client and `nss_wrapper`, and its new entrypoint gives the host's user
  id a name, which OpenSSH requires. A user the image knows is left alone, and the command is run
  unchanged
  ([#175](https://github.com/Fidonis/papaia-manager/pull/175),
  [#186](https://github.com/Fidonis/papaia-manager/pull/186)).

### Removed
- `POST /api/v1/addons/{name}/update` and the manager's own update path (stop, take the new
  snapshot, reinstall, start). Upgrades go through `POST /api/v1/addons/{name}/upgrade-plan` and
  `/upgrade`, which `papaia-ctl addon upgrade` carries out; the audit action is `upgrade` instead
  of `update`
  ([#168](https://github.com/Fidonis/papaia-manager/pull/168)).

### Fixed
- After a core upgrade that skipped or failed a provisioning step (NPM proxy hosts, Keycloak role
  sync), the result panel lists each step with the line `papaia-ctl` printed and the command that
  runs it again, instead of only saying "upgrade complete". This also covers a hook that failed
  on a node. The runner logs now carry stderr, so the recovery block of `papaia-ctl` and the
  warnings and errors of the restore and stack runners reach the panels as well. The cause, the
  runner not joining `papaia-net`, is fixed in the core (`Fidonis/papaia#267`, papAIa 1.8.0)
  ([#174](https://github.com/Fidonis/papaia-manager/pull/174); closes
  [#170](https://github.com/Fidonis/papaia-manager/issues/170)).
- Upgrading an add-on no longer fails with `Errno 39` on a Windows drive: the `_<name>.prev`
  swap of the old update path is gone
  ([#168](https://github.com/Fidonis/papaia-manager/pull/168)).
- The Overlay tab names a file below `infra/keycloak/themes/papaia` as used by the render instead
  of ignored by it; the core renders that directory since `Fidonis/papaia#261`
  ([#192](https://github.com/Fidonis/papaia-manager/pull/192); closes
  [#191](https://github.com/Fidonis/papaia-manager/issues/191)).

### Security
- `certifi` 2026.10.23 replaces 2026.6.17, which the 1.5.0 image carries
  (GHSA-6q48-6c7w-9gw2, critical)
  ([#187](https://github.com/Fidonis/papaia-manager/pull/187)).

### Notes
- **Requirements:** Upgrading and rolling back add-ons and every node feature need papAIa core
  1.8.0. The manager starts against the same cores as 1.5.0; on an older core the add-on pages
  show a hint instead of the upgrade, and without a topology in `deployment.yaml` nothing of the
  nodes runs, so a single host behaves as before.
- **Behavior change:** With a core older than 1.8.0 the manager no longer upgrades add-ons,
  because its own update path is gone. The papAIa releases before 1.8.0 pin papaia-manager 1.5.0
  or older, which keep it.
- A restore point is not one moment across nodes, and the Backup page says so. A scheduled backup is not skipped while an upgrade holds the lock; the core
  refuses it and the job fails visibly.
- The per-node progress of an upgrade reads the core's `node <name>: ...` lines, so it depends on
  that wording.

## [1.5.0] - 2026-10-24

### Added
- German and English interface with a language per account. Every account chooses **Automatic**,
  **English** or **Deutsch** in the account menu at the bottom of the sidebar. The choice is stored
  on the server by the account's OIDC subject in `$PAPAIA_CONFIG_DIR/manager/preferences.yaml`
  (part of a backup), so it is the same on every computer and browser the account signs in from.
  **Automatic**, which is also what an account has before it chooses, follows the browser's
  language and falls back to the new optional setting `MANAGER_DEFAULT_LOCALE` (`en` by default).
  Another language is one catalogue file, `src/app/locale/<code>/LC_MESSAGES/messages.po`, and needs
  no change to the code; `CONTRIBUTING.md` describes how to add or update one, and a test fails
  for a catalogue that is incomplete. Log lines, the audit log, job logs and the emails and
  webhooks of notifications stay in English
  ([#156](https://github.com/Fidonis/papaia-manager/pull/156); closes
  [#155](https://github.com/Fidonis/papaia-manager/issues/155)).
- The dashboard shows an icon for the default tiles: LibreChat, LiteLLM, Keycloak, NGINX Proxy
  Manager and Qdrant. The files are bundled with the manager, so nothing is loaded from another
  site. A tile in an existing `tiles.yaml` that has no icon of its own picks the bundled one up by
  its name without the file being rewritten, and an icon an operator set always wins. The sources
  and licences of the files are in `src/app/static/icons/NOTICE.txt`, and `TRADEMARK.md` says that
  the logos stay the property of their owners
  ([#153](https://github.com/Fidonis/papaia-manager/pull/153); closes
  [#152](https://github.com/Fidonis/papaia-manager/issues/152)).
- The add-on pages show the software an add-on bundles, not only the add-on's own version. The
  gallery card lists the primary components (`Paperless-ngx 3.0.5 → 3.1.0` when an update changes
  one), and the detail page has a **Components** table with each component's role and version, the
  version an update brings, tags the catalog leaves floating, and tags an operator pinned in the
  add-on's `.env`. The same list is `components` in the add-on summary of `GET /api/v1/addons` and
  `GET /api/v1/addons/{name}`. It reads the `components` key of the catalog manifests
  (`Fidonis/papaia-addons#47`, released in papaia-addons 1.2.0); a catalog without it shows
  nothing new
  ([#161](https://github.com/Fidonis/papaia-manager/pull/161); closes
  [#160](https://github.com/Fidonis/papaia-manager/issues/160)).
- New optional setting `MANAGER_DEFAULT_LOCALE`, documented in both `.env.example` files
  ([#156](https://github.com/Fidonis/papaia-manager/pull/156)).

### Changed
- A single line of `papaia-ctl` output is cut at 1 MiB and ends in `... [truncated]`; the rest of
  that line up to the next newline is dropped. The pending output is kept in a growable buffer that
  is searched from where the last read stopped, so a line that never ends no longer costs memory
  and time that grow with every chunk, and no longer fills the job log
  ([#157](https://github.com/Fidonis/papaia-manager/pull/157); closes
  [#154](https://github.com/Fidonis/papaia-manager/issues/154)).
- `babel` is a runtime dependency. It reads the language catalogues at start-up and supplies the
  language names; there is no build step and the Docker image is built as before
  ([#156](https://github.com/Fidonis/papaia-manager/pull/156)).

### Fixed
- **Remove** now stops and removes the add-on's containers, as its dialog says. `papaia-ctl addon
  remove` only marks an add-on inactive and left its containers running, and an inactive add-on
  offers neither Stop nor Remove. The job runs `addon stop --clean-up` first (the volumes stay) and
  then `addon remove`; if the stop fails the add-on stays active. Remove is refused with a 409
  (404 for an add-on that is not installed) while the add-on's `docker-compose.yml` is missing, and
  the job checks again before it stops anything
  ([#159](https://github.com/Fidonis/papaia-manager/pull/159); closes
  [#158](https://github.com/Fidonis/papaia-manager/issues/158)).
- A job no longer fails with `Separator is not found, and chunk exceed the limit` when
  `papaia-ctl` prints a line longer than 64 KiB, for example the progress of a local image build.
  The output is read in chunks and lines are put together by the manager
  ([#151](https://github.com/Fidonis/papaia-manager/pull/151); closes
  [#150](https://github.com/Fidonis/papaia-manager/issues/150)).

### Notes
- **Behavior change:** Remove takes the add-on's containers down. Before, they kept running after
  the add-on was marked inactive.
- Without an add-on's `docker-compose.yml`, `papaia-ctl` aims its Compose call at the core project
  instead of the add-on's, so a stop, restart or uninstall of such an add-on can take down the core
  stack, this manager included (`Fidonis/papaia#244`). Only Remove is guarded here. The core fix is
  merged into the branch of the papAIa release after 1.6.0 and is not part of 1.6.0; until then,
  restore the add-on's files before stopping or uninstalling it.
- The language preference lives in its own file, `manager/preferences.yaml`, and is not part of
  `settings.yaml`, so a user changing their language never makes an administrator's save fail as
  stale. A damaged file reads as "no preference" and is never overwritten.
- The icons for the default tiles are third-party files. `NOTICE.txt` records the source, the
  licence and the owner of the mark for each of them; the LiteLLM tile shows the emoji its project
  uses, not its logo.
- No new requirement on the core: 1.5.0 asks for the same papAIa releases as 1.4.0 (see the notes
  there).

## [1.4.0] - 2026-10-19

### Added
- Users page at `/users` and its API at `/api/v1/users`: manage the accounts of the bundled
  Keycloak without the Admin Console. List with search and paging; create an account with the
  roles to start from and a first password (a temporary one shown once, or a link Keycloak
  mails when the realm has a mail server); enable and disable it (disabling also ends its
  sessions); change its roles; reset its password; view and end one or all of its sessions.
  The page is reserved for the new tier `MANAGER_IDENTITY_ADMIN_ROLE` (default `papaia-admin`)
  above the admin role. There is no credential of the manager's own: Keycloak's Admin API is
  called with the access token of the signed-in account, kept in memory only. Nobody can
  disable their own account, take the identity role from themselves or end all of their own
  sessions here. The page does not exist where the accounts live in an external identity
  provider
  ([#135](https://github.com/Fidonis/papaia-manager/pull/135); closes
  [#134](https://github.com/Fidonis/papaia-manager/issues/134)).
- Roles tab at `/users/roles` and its API at `/api/v1/roles`: list every realm role with what it
  contains, create a role, change its description and the roles it contains, and delete it after
  naming the accounts that hold it. The roles the stack ships and the three the manager is
  configured with are shown but not changed or deleted; a role is not renamed, and a loop
  between roles is refused
  ([#135](https://github.com/Fidonis/papaia-manager/pull/135)).
- Mail Server page at `/mail/server` and its API at `/api/v1/mail` (System > Mail): set up the
  stack's outbound mail relay, the core's optional `smtp` profile. Edit the mail server behind
  it (host, connection security, port, login, write-only password, sender), with the relay on
  or off; test the connection to that server without sending a mail or saving anything, and
  send a test mail through the relay; see whether the relay runs and how many messages wait in
  its queue. A
  change is a queued job: the core's own `setup` stores the values and, while the relay is on,
  it is recreated and Keycloak's realm gets it as its mail server, so the Users page can mail
  links
  ([#139](https://github.com/Fidonis/papaia-manager/pull/139); closes
  [#138](https://github.com/Fidonis/papaia-manager/issues/138)).
- Notifications page at `/mail` and its API at `/api/v1/notifications`: recipients, each an
  email address or a webhook URL, choose which of five events they receive. The events are a
  failed job, an overdue backup, a service that was running and is stopped, unhealthy or gone, an
  available update (of the core or of an installed add-on) and an expiring certificate. Each is
  reported once per occurrence, and what was reported is remembered across restarts. Email goes
  through the mail relay, a webhook gets a JSON `POST`; a webhook URL is never shown again after
  it is saved, and a notification carries no job log and no error text
  ([#141](https://github.com/Fidonis/papaia-manager/pull/141); closes
  [#140](https://github.com/Fidonis/papaia-manager/issues/140)).
- Dashboard widgets: cards on the dashboard that show one piece of live state and link to the page
  that explains it. Six ship with the manager (papAIa version, backup age, disk space, services,
  open warnings, certificate expiry). They are placed in the dashboard editor (**Add widget**,
  with a live preview, and **Undo** after a removal), appear in `tiles.yaml` as `type: widget`
  tiles, refresh on their own and honour the tile's visibility on the server. A tile without
  `type` is still a link, so existing files read as before
  ([#143](https://github.com/Fidonis/papaia-manager/pull/143); closes
  [#142](https://github.com/Fidonis/papaia-manager/issues/142)).
- Settings has two more tabs next to **Manager**, with the sidebar keeping its single entry.
  **Modules** (`/settings/modules`) is the one place that switches the optional modules on and
  off: LocalAI (with its accelerator variant), web search, the RAG system and the mail relay. The
  choice is stored by the core's own `setup` and the module's profile is started. Switching a
  module on asks what `papaia-ctl setup` asks, only where the answer is missing; switching it off
  asks whether to keep the data and the settings, delete the data, or delete both (the module's
  name has to be typed back to delete). **Overlay** (`/settings/overlay`) edits the librechat,
  litellm and searxng overlay files with a syntax check while typing, the effective result as a
  diff, and **Apply** as a queued job that recreates the services that read the file. Before
  every Apply, Discard and Roll back the previous file is saved (the latest 20 per file); the
  **Versions** tab restores one as a draft or rolls back to it, and a failed start puts the
  previous file back automatically. A file edited on the host in the meantime is detected and
  refused
  ([#147](https://github.com/Fidonis/papaia-manager/pull/147); closes
  [#146](https://github.com/Fidonis/papaia-manager/issues/146)).
- New optional setting `MANAGER_IDENTITY_ADMIN_ROLE`, documented in both `.env.example` files
  ([#135](https://github.com/Fidonis/papaia-manager/pull/135)).

### Changed
- `papaia-ctl` calls are still restricted to allowlists, now with one more core verb
  (`keycloak-role-sync`), two more read-only commands of the core's Python entry point
  (`render-preview`, `module-info`) and a separate allowlist for the two commands that write
  (`setup`, `module-purge`). Those are reachable only through typed requests that pass nothing
  but the options of the mail relay or of one optional module, never `--force`, `--env` or any
  other part of the stack's configuration. The mail server's password reaches the core in the
  environment of the child process only
  ([#139](https://github.com/Fidonis/papaia-manager/pull/139),
  [#147](https://github.com/Fidonis/papaia-manager/pull/147)).
- The host health poll skips the core's `smtp` check where the core has it: it runs `docker exec`
  into the relay on every poll and the answer was discarded
  ([#139](https://github.com/Fidonis/papaia-manager/pull/139)).

### Fixed
- **Sign out** ends the Keycloak session and shows the Keycloak login page. The sidebar's form
  was refused with a 403, and the redirect to the login page was answered by the still-open
  Keycloak session, which signed the user straight back in. `POST /auth/logout` now accepts the
  CSRF token as a form field as well as a header and ends the session at the realm's logout
  endpoint before the manager's own cookie is cleared
  ([#137](https://github.com/Fidonis/papaia-manager/pull/137); closes
  [#136](https://github.com/Fidonis/papaia-manager/issues/136)).
- The Upgrade page names the reason when **Install** is disabled because the result of an earlier
  upgrade has not been dismissed (tooltip and label "Dismiss the previous upgrade first"). "An
  upgrade is already in flight" is shown only while a runner is actually running
  ([#145](https://github.com/Fidonis/papaia-manager/pull/145); closes
  [#144](https://github.com/Fidonis/papaia-manager/issues/144)).

### Notes
- **Behavior change:** `GET /auth/logout` is removed (405). It ended the session without a CSRF
  check and would now end the Keycloak session shared with the rest of the stack. Sign out is a
  `POST`; nothing in this repository or in the core calls the old route.
- The Users and Roles pages act with the signed-in account's own rights, so the identity role has
  to carry Keycloak's `manage-users`, `view-users`, `query-users`, `view-realm` and
  `manage-realm` (of the realm's `realm-management` client). The realm template and the role sync
  of papAIa 1.6.0 grant them to `papaia-admin`; on an older core the page says which right is
  missing instead of failing.
- Features that depend on the core: the Mail Server page and the relay need the `smtp` profile
  (papAIa 1.6.0), and its realm step needs the role sync fix of `Fidonis/papaia#235`, in the same
  release; switching the RAG system and the mail relay, and deleting a module's data or settings,
  need the module operations of papAIa 1.6.0 (before that the Modules tab still switches LocalAI
  and web search, and switches modules off keeping everything, and disables the rest with an
  explanation); the effective-result diff of the Overlay tab needs the core's `render-preview`
  (papAIa 1.6.0, otherwise only the syntax check is available). The RAG pages themselves need
  papAIa 1.5.0 or newer.

## [1.3.0] - 2026-10-08

### Added
- The RAG system in the manager. While the core's optional `rag` profile is active,
  administrators get a computed **RAG** group on the dashboard with a *Qdrant* tile (the vector
  database's dashboard) and a **RAG** category in the sidebar, between Extensions and System,
  holding the pages below. Without the profile nothing changes
  ([#119](https://github.com/Fidonis/papaia-manager/pull/119); closes
  [#118](https://github.com/Fidonis/papaia-manager/issues/118)).
- Collections page at `/collections`: list, create and delete the Qdrant collections of the
  selected connection and keep the Keycloak roles that may use each of them, with the access
  level *read* or *read + write*. The roles are stored in the format `qdrant-mcp-rbac` reads, so
  its MCP server enforces them unchanged
  ([#121](https://github.com/Fidonis/papaia-manager/pull/121); closes
  [#120](https://github.com/Fidonis/papaia-manager/issues/120)).
- Connections page at `/connections`: create, edit, test and delete the vector database
  connections of the RAG system. They live in the ingester's own store,
  `ai/rag/catalog/connections.yaml`, with the api-keys encrypted as the ingester expects them.
  The connection `default` (the integrated Qdrant) is created automatically. The Collections
  page works on any connection
  ([#123](https://github.com/Fidonis/papaia-manager/pull/123); closes
  [#122](https://github.com/Fidonis/papaia-manager/issues/122)).
- Embedding page at `/embedding`: upload files or a folder, or pick files in the documents
  folder, and embed them into a collection through the ingester, as *add and update* or *replace
  the collection*. An upload is deleted after a run that succeeded without a failed document and
  after `INGEST_UPLOAD_TTL_HOURS` (24 by default) in any case
  ([#125](https://github.com/Fidonis/papaia-manager/pull/125); closes
  [#124](https://github.com/Fidonis/papaia-manager/issues/124)).
- Ingest Jobs pages under `/ingest/`: create, edit, pause, run and delete the ingester's jobs
  with a schedule builder, a dry run and live validation; follow runs with their phase,
  progress and a file-by-file result and abort them; store the credentials of remote sources
  encrypted; remove the leftovers of deleted jobs; edit the catalog defaults and `jobs.yaml`. The
  pages take over what the ingester's own web interface offered
  ([#127](https://github.com/Fidonis/papaia-manager/pull/127); closes
  [#126](https://github.com/Fidonis/papaia-manager/issues/126)).
- Deleting an ingest job now deletes its runs with it, and *Delete runs* removes the history of a
  job for a period (whole days, counted before anything is deleted)
  ([#129](https://github.com/Fidonis/papaia-manager/pull/129); closes
  [#128](https://github.com/Fidonis/papaia-manager/issues/128)).
- New optional settings `QDRANT_URL`, `QDRANT_INGEST_URL`, `INGEST_UPLOAD_TTL_HOURS`,
  `INGEST_MAX_UPLOAD_MB` and `INGEST_MAX_BATCH_MB`, documented in both `.env.example` files
  ([#125](https://github.com/Fidonis/papaia-manager/pull/125)).

### Changed
- `cryptography` and `certifi` are declared as runtime dependencies; both were already installed
  as dependencies of other packages. They encrypt the stored api-keys and let a connection to a
  Qdrant outside the stack be verified against the public certificate authorities as well as the
  stack's own ([#123](https://github.com/Fidonis/papaia-manager/pull/123)).

### Fixed
- The row menus of the Ingest Jobs lists are no longer clipped, a wide table scrolls inside its
  wrapper instead of widening the page, and the tabs no longer wrap. The sidebar has one entry,
  *Ingest Jobs*, which is also marked on the *Runs* tab
  ([#131](https://github.com/Fidonis/papaia-manager/pull/131); closes
  [#130](https://github.com/Fidonis/papaia-manager/issues/130)).

### Notes
- The RAG pages appear only with a core that ships the optional `rag` profile (newer than papAIa
  1.4.0). With an older core the manager looks and behaves as before.
- The pages use what the ingester reports it can do. For run progress, the file list, the
  ingester's own validation, deleting runs, stored credentials and the *add and update* mode of
  the Embedding page, use `qdrant-ingest` 1.0.0 or newer. With 0.3.0 each of them is missing and
  says so; *add and update* is refused, *replace the collection* works.
- `qdrant-ingest` 1.0.0 no longer has a web interface of its own. Its jobs, runs, connections
  and credentials are managed on the pages above.

## [1.2.0] - 2026-10-03

### Added
- Settings page for administrators with configurable branding: the name and second line
  at the top of the sidebar (the second line can be hidden) and a custom logo (PNG, JPEG,
  WebP or SVG, up to 512 KB). Values are stored in
  `$PAPAIA_CONFIG_DIR/manager/settings.yaml`, the logo in `manager/branding/`, so both are
  part of a backup ([#104](https://github.com/Fidonis/papaia-manager/pull/104); closes
  [#105](https://github.com/Fidonis/papaia-manager/issues/105)).
- Host page at `/host` showing disk space and certificate expiry of the machine under the
  deployment. The manager measures nothing itself: it shows the verdicts of the core's
  `papaia-ctl doctor`. The status chip and a sidebar dot carry the host's counts to every
  role ([#107](https://github.com/Fidonis/papaia-manager/pull/107); closes
  [#106](https://github.com/Fidonis/papaia-manager/issues/106)).
- The Host page also shows memory, CPU, GPU and clock synchronisation, a "Docker usage"
  section (images, containers, volumes and build cache with their reclaimable part), and the
  interval at which the host is measured is a setting (Settings, "Host monitoring"; 10 seconds
  to 60 minutes, default 60 seconds)
  ([#111](https://github.com/Fidonis/papaia-manager/pull/111); closes
  [#110](https://github.com/Fidonis/papaia-manager/issues/110)).
- Scheduled backups from the Backup page: every day, on chosen days, every N hours or as a
  cron expression, in an IANA timezone, with a configurable retention, a live preview of the
  next runs, a catch-up run after a start that missed a slot, and a status strip with the last
  successful backup, the schedule and the next run. The schedule is held in
  `$PAPAIA_CONFIG_DIR/manager/schedule.yaml` and run by a scheduler inside the manager, so it
  needs nothing from the host; the new endpoints are `GET`/`PUT`/`DELETE
  /api/v1/maintenance/schedule`
  ([#113](https://github.com/Fidonis/papaia-manager/pull/113); closes
  [#112](https://github.com/Fidonis/papaia-manager/issues/112)).

### Changed
- The sidebar navigation is grouped into Monitor, Extensions and System, and the stack status
  moves from the page header into a row above the sidebar footer
  ([#109](https://github.com/Fidonis/papaia-manager/pull/109); closes
  [#108](https://github.com/Fidonis/papaia-manager/issues/108)).
- The runtime image lists `openssl`, which the core's `doctor` uses to read certificate expiry
  ([#107](https://github.com/Fidonis/papaia-manager/pull/107)).
- New runtime dependencies: `apscheduler` (3.x) and `tzdata`
  ([#113](https://github.com/Fidonis/papaia-manager/pull/113)).

### Notes
- The Host page needs a core that ships `papaia-ctl doctor` (papAIa 1.4.0 or newer). With an
  older core the page says so and the status chip carries on without a Host row.

## [1.1.0] - 2026-09-28

### Added
- Audit log viewer at `/audit` with filtering, CSV/JSONL export and retention pruning
  ([#101](https://github.com/Fidonis/papaia-manager/pull/101); closes
  [#99](https://github.com/Fidonis/papaia-manager/issues/99)).
- Audit recording closes prior gaps: failed jobs, catalog changes and runner-clear
  acknowledgements are now logged ([#100](https://github.com/Fidonis/papaia-manager/pull/100)).
- The Upgrade page offers to remove outdated Docker images after a successful upgrade
  ([#97](https://github.com/Fidonis/papaia-manager/pull/97); closes
  [#96](https://github.com/Fidonis/papaia-manager/issues/96)).

### Changed
- **Breaking:** `MANAGER_ADMIN_ROLE` default changes from `admin` to `manager-admin`
  ([#93](https://github.com/Fidonis/papaia-manager/pull/93); closes
  [#92](https://github.com/Fidonis/papaia-manager/issues/92)).
- The "Update" page and menu entry are renamed **Upgrade**
  ([#97](https://github.com/Fidonis/papaia-manager/pull/97)).

### Fixed
- Release-tag checks no longer fail silently for SSH-origin checkouts; a failed check now
  shows a warning instead of a false "up to date"
  ([#95](https://github.com/Fidonis/papaia-manager/pull/95); closes
  [#94](https://github.com/Fidonis/papaia-manager/issues/94)).

## [1.0.0] - 2026-09-04

### Added
- **Neutral dark theme and modernised panel layout.** The navy dark theme is replaced with a
  cool-neutral graphite one so status colours no longer sit on blue; each accent role now
  carries one meaning — primary is a filled action, secondary is navigation and links, accent
  is "update available", and the state colours mean only state. Seven layout corrections ship
  alongside it: `base-100` is the raised surface and `base-200` the page ground in both
  themes, card shadows become hairline borders, the active navigation row is a tint rather
  than a filled block, monogram squares stop cycling through success/info, stat tiles condense
  into one bordered strip, module state moves to a left-edge stripe running down the module's
  container rows, and content is capped at 1680px with a breadcrumb above the title on detail
  pages. The light theme keeps its role assignment and navy primary; only its neutral ramp and
  state colours change — those had been badge colours used as body copy and read as low as
  1.76:1 on white, now clearing 4.5:1 against both surfaces.
- **Delete restore points from the Backup page.** A per-row **Delete** action and checkbox
  multi-select with a bulk **Delete selected** bar, backed by a new
  `POST /api/v1/maintenance/restore-points/delete`. The endpoint validates each id against the
  catalogue (400 for a malformed id, 404 for an unknown one) and runs a queued job invoking
  `papaia-ctl backup-delete`, serialised against a concurrent backup through the same job
  queue; refused while another job or a restore/upgrade runner is active.

### Fixed
- The Update panel now always shows a way back when an upgrade run aborts between phases.
  `papaia-ctl` re-execs itself from the target tree at the phase-1 → phase-2 hand-off, so a run
  that dies there previously left the panel with only a raw exit code — checkout on the new
  tag, config on the old version, stack down, and no recovery guidance. A recovery block is
  now synthesised from the recorded version state whenever the log carries none, labelled as
  manager-assembled rather than verbatim `papaia-ctl` output.

## [0.6.0] - 2026-09-02

### Added
- **Dashboard editor.** `/dashboard` is now its own editor for administrators: groups and
  tiles are created, renamed, reordered, moved between groups and deleted from the page
  instead of by editing `tiles.yaml` over SSH. Edits are staged as a client-side draft and
  one **Save changes** writes the whole document atomically; **Discard** reverts everything.
  The write is a whole-document `PUT` carrying a `revision` hash — an edit made on the host
  while the editor was open is refused with 409 rather than overwritten. Link and `{{KEY}}`
  placeholder validation moved into the tile dialog, which previews the resolved address and
  reports the problem before saving; placeholder resolution stays server-side behind
  `POST /api/v1/tiles/resolve` so no core `.env` value reaches the browser. A raw-YAML editor
  covers bulk edits, and drag-and-drop reordering uses SortableJS as a progressive
  enhancement over the existing menu commands.
- **Selective restore.** The single `Restore` menu entry becomes a three-step flow — choose,
  review impact, confirm. Restore points can be recovered per module ("LibreChat —
  conversations, uploads, search index and embeddings") instead of only as a whole; the
  impact step is computed from Compose profiles (what actually stops), and ticking Keycloak
  pulls the configuration archive in and explains why. A scoped restore runs as an ordinary
  queued job with a live log — `$PAPAIA_CONFIG_DIR` is never replaced — behind the new
  `POST /api/v1/restore/scoped` route and the `restore-scoped` core verb. Against an older
  core the wizard reports the point as restorable only as a whole.
- **Core upgrade.** A new admin-only **Update** page (`/upgrade`) moves the deployment to a
  newer papAIa release from the panel. A read-only check resolves the target tag, runs the
  add-on compatibility gate against a temporary `git worktree`, and lists the release
  migrations that would run — every version decision delegated to the core's own
  `upgrade-resolve` / `upgrade-plan` / `addon-check --json` sub-commands. The upgrade itself
  runs in a detached container (it removes the container serving the request and re-execs
  from the target tree), with `--version` always pinned and readiness rows shown before the
  operator commits. There is no automatic rollback: a failed upgrade renders the recovery
  commands verbatim.

### Fixed
- The manager session is now renewed against Keycloak before the access token expires,
  using a refresh token stored at login, so operators are no longer silently logged out
  after ~5 minutes. HTMX and `/api/` callers receive a bare `401` they can act on while only
  real navigations get a `307` redirect, which now carries a validated `?next=` so the
  callback returns to the originating page. Concurrent pollers share a single token
  round-trip.
- A `tiles.yaml` that cannot be parsed no longer answers `/dashboard` with a 500; the raw
  editor surfaces the parse error instead.

## [0.5.0] - 2026-08-18

### Added
- **Unified action placement.** Function buttons across every page now follow a three-tier
  contract — one page action in the sticky header, row actions right-aligned with every
  destructive verb behind an overflow menu, and a bulk action pinned to the bottom edge for as
  long as a selection exists — expressed as macros in the new `partials/_actions.html` instead
  of scattered per-page markup. The whole-stack menu, the per-group start/stop bar, add-on
  lifecycle verbs and `Create backup` all move onto it; `Delete`, `Remove`, `Uninstall` and
  `Restore` are reachable only through the overflow menu now.
- The group selection bar is `sticky bottom-4` over an opaque background instead of a static
  block below the service list, so acting on a selection no longer means scrolling past a dozen
  expanded modules first.
- **One service status chip.** The two header pills (core, add-ons) are replaced by a single
  fixed-width chip with a popover breaking the verdict down by section, an `n / m running` count
  per section and a local-time timestamp — the header no longer reflows as the pill text changes
  on every poll.
- **Server-tracked backup jobs.** `JobQueue.active_job()` is the single predicate behind the
  backup guard and the stack-action guard; the running state is no longer held only in the
  browser tab that started it, so a reload, a second tab or navigating away no longer forgets it,
  and the endpoint now answers 409 while a backup is already in flight instead of queueing a
  second one invisibly.
- A status strip on `/backup` reports what job is running and since when, links to its log, and
  reports the outcome of a job that finished while the operator was elsewhere before clearing
  itself after five minutes.
- A **Jobs** entry in the admin nav group opens `/jobs`, carrying an indicator dot visible from
  Add-Ons, Services and the dashboard whenever a job is in flight.
- **Brand-layer vendoring contract with `qdrant-ingest`'s operator UI.** `docker/tailwind.input.css`
  is split into `tailwind.brand.css` and `tailwind.app.css`, matching the layout already vendored
  into that interface, so the brand half can be diffed file-for-file against its copy; the
  Dockerfile concatenates them back at build time and the combined file is no longer committed.
  Every vendored file carries a `fidonis-brand: 1` stamp, checked by the new
  `tests/test_brand_layer.py`, and the cross-repo rule — bump the stamp in both places, in the
  same milestone — is documented in `CONTRIBUTING.md`.

### Changed
- `tailwind.brand.css` adopts relative `@font-face` URLs, closing the one documented deviation
  from the vendored copy; the stylesheet is always served from `/static/app.css`, so the
  resolved path is unchanged.

### Fixed
- The job log page rendered the raw `{"log": "…"}` JSON response into the page instead of plain
  text, and its poll never stopped once the job reached a terminal state.
- `.dockerignore` still listed the removed `tailwind.input.css` instead of the two files that
  replaced it, so the `css-builder` Docker stage failed with the split files missing from the
  build context.

## [0.4.0] - 2026-08-02

### Added
- **Service group control.** `/services` is no longer read-only: the page is now
  where the stack is started and stopped. The unit is the Compose profile — a
  *service group* — because that is the only granularity `papaia-ctl` accepts;
  there is no per-container verb. Each module header carries its profile and a
  checkbox, and ticking one module ticks every module the same profile brings up,
  so the coupling is visible rather than surprising: `librechat-websearch` alone
  covers Firecrawl, SearXNG, Jina and the Firecrawl MCP server. Several groups can
  be started, stopped or restarted in one job.
- The whole stack can be started, stopped and restarted from the header menu.
  That action removes the container serving the request, so it runs in a detached
  container that outlives the manager — the same mechanism restore already uses —
  and reports its outcome back through `/partials/stack-runner` once the page is
  reachable again.
- Add-ons gained a restart endpoint and their own per-add-on start / stop /
  restart controls on the services page. There is deliberately no bulk action
  across add-ons, and a stack action never passes `--addons`.
- `--clean-up` (`docker compose down` rather than `stop`) is offered by every
  confirmation dialog that stops something — a stop, and the stop half of a
  restart, where it turns the operation into a full recreate. A start rejects the
  field with 400 instead of ignoring it, since it stops nothing and honouring it
  would confirm an operation that did not happen. Volumes and
  `$PAPAIA_CONFIG_DIR` are untouched either way.
- A `/api/v1/stack/` surface backing all of the above: `groups` and
  `groups/{start,stop,restart}` for scoped actions, `{start,stop,restart}` for the
  whole stack, plus `runner` and `runner/clear` to read back and acknowledge a
  detached action.

### Changed
- `ALLOWED_CORE_VERBS` gains `start` and `stop`; `restore` stays out for the
  reason already documented there. Profile names are validated against the set
  `inventory.core_groups` reads out of the shipped Compose fragments — an
  allowlist, not a pattern — and the profile the manager itself runs under is
  refused regardless of what the caller passed, since stopping it would remove
  the container handling the request.
- `restart` is composed as stop → start rather than calling a `papaia-ctl` verb
  that does not exist; adding one would mean a change in the stack repo plus a
  minimum-version coupling. Nothing in `Fidonis/papaia` is touched by this
  release.
- `RunnerStatus.restore_point` is renamed to `target`, a runner no longer always
  being a restore. The JSON shape of the backup page is unchanged — the key is
  chosen per caller — and the legacy `de.fidonis.restore-point` label is still
  read back, because a restore recreates the manager mid-operation and the new
  code routinely inspects a runner the previous version started.

## [0.3.0] - 2026-07-31

### Added
- **Services.** An admin-only page at `/services` reporting what this deployment
  is configured to run and how much of it is up. Containers are read from a
  single unfiltered `docker ps -a`, partitioned by `com.docker.compose.project`
  into the core stack and the active add-ons, grouped by the `de.fidonis.module`
  label the Compose files put on every service, and scored from their
  healthcheck; the module in the worst state sorts to the top. Each module lists
  its containers with role, uptime, healthcheck result and published ports. The
  view is read-only — lifecycle control over core services stays with
  `papaia-ctl`.
- The declared state is read next to the live one, so a service that was
  configured but never started renders as *not deployed* rather than being
  absent. Core services come from the Compose fragments listed in
  `papaia/src/docker-compose.yml`, filtered by the profiles enabled in
  `COMPOSE_PROFILES`; add-on services from the active entries of
  `deployment.yaml` and their own Compose files. A torn-down stack therefore
  reports every module instead of an empty page, while an unreachable Docker
  socket still reports nothing at all — not knowing is not the same as knowing
  it is gone.
- Add-ons render in their own section with their own aggregate, so a failing
  add-on out of a customer catalogue does not report the stack itself as broken.
- Two status pills in the header of every page, one per section, visible to every
  authenticated account regardless of role. Each carries the aggregate only and
  links to the matching page for administrators, so a user without the admin role
  learns that something is unhealthy but not which service.
- **Collapsible sidebar.** The navigation panel collapses to a 4rem icon rail,
  peeks open on hover, pins back to full width, and remembers the choice across
  page loads. State is a single `data-sidebar` attribute on `<html>`, set before
  first paint the same way the theme already is, so a collapsed panel renders
  collapsed on the first frame. Below `lg` the rail is forced regardless of the
  stored value and the toggle drives a transient overlay drawer without writing
  the preference.
- The four administrative navigation entries are grouped under a divider and an
  "Administration" caption; the caption disappears with every other label when
  the panel collapses to a rail.
- An `asset_url()` template global appends a short content digest to the
  `/static` references in `base.html`, so a stylesheet held in a browser cache
  cannot outlive the markup it was generated from. The digest is keyed on the
  file's stat signature, so an asset rebuilt under a running process is picked up
  without a restart.

### Changed
- The Maintenance surface is now called **Backup / Restore** and is served at
  `/backup`, including its partials. The old paths answer 308, and the REST
  prefix stays `/api/v1/maintenance/` so the versioned surface is unaffected; it
  follows the UI name at the next major.
- `state.compute_status` takes its set of running Compose projects from the
  shared stack snapshot rather than issuing a `docker ps` of its own, so
  `/addons` and `/services` can no longer disagree about whether an add-on is up.
  The snapshot cache is invalidated whenever `papaia-ctl` returns, so a freshly
  started add-on does not read as stopped for another five seconds.

### Fixed
- A service shut down through `papaia-ctl` is reported as down rather than
  completed. Its exit is as clean as that of a one-shot container that finished
  its work, so the restart policy is read alongside the exit code: `unless-stopped`
  and `always` mark something that was meant to keep running, and its exit is an
  outage.
- The expanded sidebar geometry stays on the `w-64`/`ml-64` utilities in the
  markup, with only the deviations — rail, peek, drawer — defined in the
  stylesheet, so a stale or missing `app.css` build artifact degrades to the
  previous layout instead of rendering the content underneath the sidebar.

## [0.2.0] - 2026-07-30

### Added
- **Dashboard.** `/` now serves a tile overview of the deployed applications,
  configured through `$PAPAIA_CONFIG_DIR/manager/tiles.yaml` and seeded on first
  run with the applications the stack ships today. `{{KEY}}` placeholders in tile
  links resolve against the core `.env`.
- **Second access tier.** `MANAGER_USER_ROLE` (default `user`) grants
  dashboard-only access alongside `MANAGER_ADMIN_ROLE` (default `admin`).
  `/auth/callback` admits either role; accounts holding neither are rejected at
  login without a session being created.
- Per-tile `visibility: all | admin`, filtered server-side — an admin-only tile
  is absent from a regular user's response, not hidden by CSS. Groups left empty
  are dropped, an unrecognised `visibility` value restricts the tile rather than
  widening it, and a link that does not resolve to an `http(s)` or site-relative
  target is dropped instead of rendered.
- **Maintenance section** (admin-only) for stack-level operations, driving
  `papaia-ctl backup` and `papaia-ctl restore` so backups no longer require shell
  access on the host. Backup runs hot as an ordinary queued job with an optional
  retention period; restore runs in a detached container that survives the
  teardown of the stack the manager itself is part of.
- Restore points are listed from the catalogue `papaia-ctl` writes next to the
  snapshots. A restore point recorded as `failed` is listed and inspectable but
  not restorable.
- New API surface under `/api/v1/maintenance/` — `backup-dir`, `restore-points`,
  `restore-points/{id}`, `backup`, `restore`, `restore/status`, and a `DELETE`
  to acknowledge a finished restore.
- The papAIa backup directory is mounted at its host path (path parity, same as
  workspace and config). `PAPAIA_BACKUP_DIR` is documented in
  `docker/.env.example`; the manager itself reads the value from
  `$PAPAIA_CONFIG_DIR/.env` at request time so it always agrees with the stack.
- Catalogs can be edited from the UI — URL and branch for git sources, path for
  local ones, plus the enabled state — wired to the existing
  `PUT /api/v1/catalogs/{name}`.
- The "Add catalog" form has a **Branch** field for git sources (default `main`).

### Changed
- The add-on gallery moved from `/` to `/addons` and is labelled **Add-Ons**.
- Authorization is expressed as two route dependencies (`AdminUser`, `AnyUser`)
  backed by pure predicates in `auth/roles.py`, replacing the single
  `require_admin` dependency. Pages and the JSON API are gated by the same rule;
  a denied navigation renders an HTML error page while `/api/` keeps returning
  JSON.
- The `papaia-ctl` wrapper carries a second, separate allowlist for stack-level
  verbs containing `backup` only. `restore` is deliberately absent, so it cannot
  be dispatched as a child of the manager process.

### Fixed
- Refreshing a git catalog no longer swaps the raw job-queue JSON response into
  the page, and deleting a catalog removes its row without a manual reload. Both
  actions now use the app's job-polling pattern: busy spinner, live "view log"
  link, automatic list refresh, and a success/failure toast.
- The remaining German UI strings are now English. The dashboard's "Installierte
  Add-Ons" stat tile is now labelled "Add-Ons", since it counts all add-ons
  (installed and available), not just installed ones.

## [0.1.0] - 2026-07-27

### Added
- Install dialog now shows **all** `.env.example` variables (not just a filtered subset).
- Non-secret, non-marker fields are pre-filled with their `.env.example` default value.
- Add-on manifests can declare `type:` (`text`/`integer`/`decimal`/`url`), `secret:`,
  `min:`, `max:`, and `pattern:` per variable in `env_prompts`.
- Secret fields render masked by default; an eye button inside each field toggles
  plaintext reveal / hide.
- Declared types are validated server-side before the install/update/save-config job
  is enqueued; type mismatches return HTTP 422 synchronously.
- Newline and carriage-return injection in any env value is now rejected on all three
  write paths (`install`, `update`, `save-config`).
- Variables with a `GENERATE_*` or `REPLACE_WITH_*` placeholder in `.env.example` are
  now grouped under "Weitere Einstellungen" and shown with an appropriate badge.

### Changed
- **Breaking (security):** `GET /api/v1/addons/{name}/env-form` no longer returns
  `current_value` for secret fields. The field is always `null` — the value is never
  sent to the browser. `current_set: true` still indicates that a value is stored in
  the config bundle.
- Only changed values are submitted on install/update (diff against `.env.example`),
  preventing accidental overrides of auto-generated secrets.
- Add-on install now accepts `core_env` so the install form can pre-fill
  `default_from_core` values from the running core's environment.

### Fixed
- Local catalogs (`type: local`) now scan, display, and install end to end.
- The add-catalog dialog submits its form as JSON, matching the API's expected
  content type.
- The add-catalog dialog shows the path field when the catalog type is `local`.
- Add-ons with the same name in more than one enabled catalog are no longer
  silently dropped — each distinct version is now surfaced as its own entry,
  with same-version duplicates collapsed and annotated with the catalogs that
  shadow the primary one.

[1.5.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v1.5.0

[1.4.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v1.4.0

[1.3.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v1.3.0

[1.2.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v1.2.0

[1.1.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v1.1.0

[1.0.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v1.0.0

[0.6.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v0.6.0

[0.5.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v0.5.0

[0.4.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v0.4.0

[0.3.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v0.3.0

[0.2.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v0.2.0

[0.1.0]: https://github.com/Fidonis/papaia-manager/releases/tag/v0.1.0

[Unreleased]: https://github.com/Fidonis/papaia-manager/compare/v1.5.0...HEAD
