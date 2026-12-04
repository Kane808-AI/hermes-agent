# Dormant workspace metadata artifact

Reader: Hermes maintainers and item 75 independent QA. Entity: Hermes infrastructure.
This is a source-only Agent OS IDE pilot. No production caller arms or invokes this path.
Deployment, grant creation, live capture, cleanup and native Sessions binding remain separate approval gates.

The original approved design is
`item-75-metadata-artifact-proposal-2026-12-03.md`,
SHA-256 `a027c83f5f5d692109809bf7c4254fc57d8cf955cedf68d02745a8d4d15e9b42`.
This source correction narrows its capture contract in response to item 78's scope packet,
`item-78-private-sessions-live-pilot-scope-2026-12-03.md`,
SHA-256 `ac360757dab18592ca65db10bcd8d9a855539bdc57f47c91718dfeda999ff0e8`.
Independent code and storage QA must approve the exact correction before publication.
The previous direct mutable-SQLite selector stays unsupported and is absent from this branch.

## Producer boundary

`hermes_state_sessions.SessionSessionsMixin._create_session_with_metadata` is a private,
explicit acknowledgement path. Only the exact current, newly inserted durable row can be captured.
Inside the producer's existing write callback, preflight requires an explicit full durable ID,
TUI/Desktop source, explicit default profile and an explicit cwd exactly equal to the granted
workspace. It proves that the ID is absent before the ordinary upsert. Capture runs after the
normal upsert and parent inheritance. The existing `_execute_write` commits before returning
that callback's result. Ordinary `create_session` still returns the durable ID.
Capture also requires the ordinary session upsert's cursor to report exactly one affected row.
A schema lookalike can silently ignore an insertion through a constraint conflict policy.
That zero-row outcome stays unavailable without a further row query or a receipt.
No additional connection, transaction, journal operation or raw database descriptor is introduced.

`hermes_state_session_metadata.capture_metadata` checks all three queried main-schema objects
and their complete schema-31 layouts before selecting values. Views, virtual/shadow tables,
generated/hidden columns, extra or changed columns and invalid key/version cardinalities
make capture unavailable. TEMP and attached objects cannot supply the metadata. Triggers on
`sessions` or `system_prompts` in main or TEMP also disable capture, because they could change
the new row during the ordinary operation. The exact two non-cascading session foreign keys
are checked without reading SQL/default text, so an added cascading scope relation is rejected.
Preflight also rejects any TEMP relation named `sessions` or `system_prompts`, with SQLite's
case-insensitive identifier spelling. Such a relation can redirect the producer's unqualified
write away from the validated main table. This check reads schema names only. Ordinary writes
retain their existing namespace and rollback behavior, while export stays unavailable without
an acknowledgement or receipt.

Preflight checks the primary-key index's unique, nonpartial BINARY layout, then uses a forced
covering exact-ID existence seek returning only a constant. It never reads a persisted cwd,
profile or source, including the current row's. Native query-plan tests verify the covering
search. No `WHERE cwd = ?` scan supplies isolation. After the ordinary insert, capture uses the
already validated explicit metadata. The new row's non-NULL scope values survive ordinary parent
inheritance unchanged, and the write lock excludes a concurrent insertion of the same ID.
The remaining value reads are the exact existing store-generation key, schema version and
application ID. The capture carries no foreign row list or cwd list. Publication traverses only
the approved workspace and the pre-existing approved store/artifact namespace.

Existing IDs always produce unavailable, even if their incoming cwd matches the grant. An upsert
can retain an older foreign cwd through `COALESCE`, so incoming arguments cannot prove its durable
scope. Missing/inherited-only cwd or profile, a different source, mismatched store/physical identity,
expired authority or unsupported schema also produces unavailable. Ordinary persistence still
proceeds. No existing workspace row is used as a fallback. Other workspace matches, malformed
foreign rows and foreign row counts have no effect on which row is captured.

No prompt, model, origin, title, credential or lineage field enters capture.
Export validation errors are contained inside the
callback so they cannot roll back ordinary persistence. Genuine write and commit failures retain
the existing rollback behavior.

## Explicit one-use host handoff

An approved host must already hold reviewed context with request ID, generation, build,
owner/project/entity mapping, default store path and physical identity, workspace, and clocks
in integer milliseconds. Constructing `ArtifactReceiver` asserts that authority. It does not
authenticate a caller or discover a mapping.

Only that host may explicitly enter `session_metadata_artifact.claim(receiver)` around an
already-required producer operation and pass its attempt to the private
`_ensure_session_db_row(..., metadata_attempt=attempt)` seam. The default argument preserves
the ordinary path. There is no production arming caller, grant creator, scheduler, RPC, socket,
environment opt-in or native adapter.

The claim consumes one existing grant by rename. Its sole capture request is tied to the exact
store, physical identity, request and receiver generation. Capture happens on natural persistence,
never by manufacturing a session or prompt. A failed attempt cannot rearm or replay the grant.
The wrapper forwards ordinary persistence arguments to their existing writer. Preflight receives
only the separate metadata request, explicit scope fields and the owner's active connection.
The post-write capture helper receives a private preflight token bound to that connection.
It is an internal producer ordering guarantee, not authentication against a malicious Python host.

## Private files and receipt

The destination derives from the platform's default Hermes home, ignoring ambient profile
`HERMES_HOME`. Nondefault data-directory suffixes are unsupported. The fixed relative root is
`desktop/metadata-artifacts/agent-os-ide-item75/<request_id>/`.
Source identity is checked with filesystem metadata only. Source bytes are never opened by
the publisher or receiver.

The supported host is macOS on local APFS/HFS. Descriptor-relative no-follow operations,
physical name checks and retained directory identities reject symlinks, namespace replacement,
case/Unicode aliases and unsupported filesystems. Request/root directories must be current-UID
0700 and files current-UID single-link regular 0600, without extended ACL entries.
Unknown access metadata fails closed. Darwin ABI details are confined to
`hermes_platform.private_artifacts`.

Publication writes at most 4,096 bytes to an exclusive sibling temporary file, flushes and
successfully fsyncs it, renames it to `result.json`, then successfully fsyncs the containing
directory. It rechecks scope and expiry before issuing an in-memory `PublicationReceipt`.
File existence, valid JSON or advisory-lock release cannot substitute for that receipt.
A result can be physically visible before directory fsync, but the authorized receiver opens
nothing without the trusted receipt. Every publication failure yields no receipt.

The host passes `attempt.receipt` directly to `receiver.receive`. The receipt binds context,
namespace identities, file identity, byte length, hash, publication ID and expiry. It is not
serialized or reconstructed from artifact data. The receiver opens only the one result file,
with nonblocking no-follow checks, verifies the binding and strict JSON allowlist, and consumes
one read attempt. No SQLite/runtime/provider/process access or directory enumeration is used.

## Lifetime and truth

The grant lasts at most 120 seconds. Capture validity lasts at most 30 seconds from the
metadata SELECT, bounded by the grant deadline. Commit/publication delay consumes that window.
The host must call `current_result()` before every display or selection. It checks retained
wall/monotonic high-water clocks and returns a fresh projection without reopening any file.
Scope replacement requires a new request ID and strictly increasing receiver generation,
immediately invalidating the old selection and receipt.
On a trusted notification of source replacement or contradictory authority, the host calls
`receiver.revoke()` to retire pending capture, receipt and cached selection. Replacement can
establish a fresh context. No watcher or automatic detection is added. An unannounced source
change can remain undetected until expiry.

`selected` exposes exactly full session ID, profile, qualified store and cwd.
There is no workspace enumeration, uniqueness claim across the workspace, global row cap or
`complete_empty` result. The receiver rejects that former status. Zero eligible current writes,
missing activity/grant/receipt, existing or ambiguous identities, invalid metadata, replacement,
revocation, expiry or I/O failure means `unavailable`. Several sessions may share a workspace.
Only the one newly persisted by this operation is a candidate, so the exporter never chooses
among them. Existing-session discovery needs a separately reviewed design and authority.

This is a historical persisted-metadata candidate. It establishes no process liveness,
runtime ID/incarnation, owner authority, child lineage or current source-change detection.
The producer's existing store UUID is initial discovery metadata pending separate confirmation.
Neither this result nor its source label satisfies the existing synthetic native Sessions gate.

## Privacy, retention and verification

The new path emits no logs, telemetry or exception payloads containing paths, IDs or fields.
Normal producer work remains outside its SQL/application-field privacy boundary. SQLite may
cache co-located record bytes internally during ordinary persistence.

Only one result is retained per request. Publication failure can leave a private temporary or
unacknowledged result file. No cleanup daemon, history, refresh, backup or secure-erasure promise
is added. The operator must retire the trusted request before approved settled-file cleanup.
Without the trusted in-memory handoff, the result remains unavailable. Arbitrary same-UID code
or a malicious trusted Python host is outside this boundary.

Synthetic acceptance lives in `tests/hermes_state/test_session_metadata_capture.py`,
`test_session_metadata_scope.py`,
`test_session_metadata_wal.py` and
`tests/tui_gateway/test_session_metadata_artifact.py`. The standalone stdlib WAL probe also
runs on the second installed SQLite build. It compares native persistence with and without
capture in rollback and WAL modes, including a cooperating writer during schema preparation.
Ordinary producer sidecars are allowed. The exporter and receiver must add none.
Foreign-row canaries, SQL authorizers and filesystem tripwires check both capture and publication.
These tests establish the application-field boundary. SQLite can still access co-located index
and record pages internally, and ordinary producer persistence retains its normal data access.

Independent code and storage/privacy QA must review the exact local commit before publication.
Atlas must check the source-only gate before any PR. A later live decision must name the
reviewed deployed build, physical store/profile/workspace, mapping, grant, receiving operator,
capture window and cleanup authority. This implementation supplies none of those live facts.
