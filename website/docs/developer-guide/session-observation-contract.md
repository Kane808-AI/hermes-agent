# Dormant TUI/Desktop session metadata observation

Entity: Hermes infrastructure. Reader: producer implementers and reviewers of Atlas item 75.
Status: source and synthetic tests only. `tui_gateway/session_observation.py` has no runtime
caller, registration, RPC, tool, configuration switch or installed-plugin integration.

## Authority and scope

An approved host calls `bind_host` with primitive metadata obtained independently of the
observation packet. Calling this factory is an assertion by that host, not authentication.
The binding copies and freezes one exact source, canonical local store path, opaque store
incarnation ID, profile, producer incarnation ID, positive producer generation, replacement
generation and up to 20 approved persisted identities. An explicitly empty allowlist is valid.

Each identity requires the full Hermes interactive durable ID, engine `hermes`, surface `tui`
or `desktop`, approved owner/project/entity, canonical cwd, full opaque 32-hex runtime ID,
positive runtime generation, `persisted: true` and `borrowed: false`. The host must obtain
persistence acknowledgement from the producer. Minting a durable-shaped ID is insufficient.
Drafts, viewers, borrowed compute children, other engines and other surfaces are excluded.

Store and producer incarnation IDs and runtime IDs must be supplied by their owning producer.
The module does not mint or discover them. `store_id` changes when the store is replaced.
`producer_id` qualifies a producer incarnation. `producer_generation` fences that producer's
scope changes. `runtime_id` is an exporter-owned identity, distinct from the existing short UI
sid, and is qualified by store/profile/producer. `runtime_generation` advances when an existing
runtime's durable ID, scope mapping or cwd changes. No PID, argv, title, inferred project,
transport user, queue generation, Git generation or completion-consumer fence supplies authority.

The module checks lexical absolute POSIX path form. It cannot prove physical canonicality,
symlink resolution, backend namespace, row existence, ownership or business entity mapping
without forbidden discovery. The approved host must attest those facts before binding.
Strings are deliberately bounded and ASCII. Nonlocal paths and unsupported ID forms need a
separate reviewed contract rather than coercion or shortened IDs.

## Projection and replacement

```python
binding = bind_host(approved_context)  # trusted host input, never observation-derived
result = project_sessions(binding, producer_metadata, now_ms=trusted_clock_ms)
binding = result.binding              # retain this on failures too
payload = result.to_dict()            # fresh primitive copy
```

Every packet requires version 2, source `hermes-tui-metadata-v1`, the complete exact binding
scope, coverage `allowlisted-hermes-tui-desktop`, `complete: true`, `health: available`, integer
millisecond `observed_at` and `expires_at`, and exactly one matching row per approved identity.
Every row has its exact identity, state and the envelope's observation time. Missing, duplicate,
foreign or extra rows invalidate the whole packet. Unknown keys at every input boundary fail
closed. Only exact builtin dictionaries, lists, strings, booleans and integers are admitted.
Custom mappings, string/int subclasses, descriptors and arbitrary coercion are not evaluated.

Validity is at most 30,000 milliseconds. Future observations, expiry at or before now, unsafe
integers and invalid clocks are rejected. Carrying `result.binding` forward retains the clock
high-water mark so clock rollback cannot resurrect expired data. The host must reproject cached
metadata when the clock advances, including at expiry. This module schedules no polling.

An approved context replacement goes through `replace_host(current_binding, new_context)`.
Its replacement generation must increase, including when the next observation is unavailable.
For one producer incarnation, producer/runtime generations cannot decrease. Store/profile
replacement requires a higher producer generation. Changed identity metadata for a retained
runtime ID requires a higher runtime generation. A new producer incarnation requires a newly
approved binding. Historical bindings must never be reused by the host.

Pure functions cannot revoke references held by a caller. The future host must own one current
binding/cursor, serialize replacement and projection, reject late results against that current
binding, clear selection on replacement/failure/expiry, and publish revocation immediately.
No global binding registry or concurrency enforcement is included here.

## Output and privacy

Available output contains only the approved metadata, reason, `liveness: unknown`, and a Hermes
count over the exact bound cohort. A complete empty cohort yields zero. Unavailable output has
no rows or observation and a null Hermes count. It carries a static reason without input values.
Other engines have no counts in this contract. Nothing here establishes a machine-wide total.

Successful compact JSON is capped at 16,384 UTF-8 bytes. Over-budget packets fail atomically,
without truncation. The bounded fallback is unavailable. `to_dict()` returns a fresh copy so a
consumer cannot mutate the accepted DTO. `observed` means metadata was observed at the supplied
time. `ended` and `unknown` are metadata assertions from the bound producer. All states leave
process liveness unknown and grant no message, launch, resume or stop capability.

The module performs no application I/O, logging, DB reads, registry snapshots, provider calls,
process probes, agent construction or control effects. It never handles transcript objects or
serializes a runtime session dictionary. There is no payload denylist or sensitive fallback.
An untrusted packet cannot create a binding by including a trusted flag or copied scope.
This boundary does not defend against a compromised approved host or arbitrary code execution
inside that same Python process.

## Verification and integration limits

`tests/tui_gateway/test_session_observation.py` supplies synthetic primitive records directly.
It covers exact and empty cohorts, all required fields, mismatched identities/scopes, duplicate
IDs, drafts/borrowed children/missing mappings, hostile objects and unknown private fields,
expiry/clock rollback/replacement, output caps and import/projection I/O/logging tripwires.
Run only the scoped suite through the repository runner:

```sh
scripts/run_tests.sh tests/tui_gateway/test_session_observation.py -q
```

The base `472514ee` lacks this module. The new suite fails there at import, then runs the
behavior cases after implementation. This is new-contract red/green evidence, not proof of an
existing runtime bug. No live session identity, liveness or producer integration is tested.

Agent OS IDE PR 5's private native Sessions validator remains synthetic-only. This contract
is deliberately separate and cannot be passed to its fixture binding or ordinary `/board`
response to establish trust. A later real consumer needs an independently approved host binding,
scope-aware counts and expiry/replacement revocation. Its existing synthetic negatives must stay.

Before live integration, Chris must approve the exact receiving host and producer/profile/store/
session cohort, plus the authority and meaning of owner/project/entity/cwd. Runtime hooks,
metadata capture, persistence acknowledgements, IPC authorization, concurrent revocation and
native UI integration remain future work. This source slice does not authorize installing,
starting, attaching to, querying or modifying any live producer or the production board.
