# Design notes

How the integrity holds, which layer enforces what, and the threat model —
including what this does **not** defend against. If you are storing real money
records, read the threat model before relying on any of it.

## The claim

> Money rows are never edited or deleted; a mistake is corrected only by a reversal
> that mirrors the original; a retried request is written once; and an edit to a
> stored row's contents, or in the order of the row numbers, is detectable afterwards
> (see "What this does NOT defend against" for what that leaves out).

Three independent layers enforce that, so a bug (or a hand) in one does not quietly
defeat the whole thing.

## Layer 1 — the database refuses mutation (prevention)

`BEFORE UPDATE` and `BEFORE DELETE` triggers `RAISE(ABORT)` on the `entries` table.
A third, `BEFORE INSERT`, refuses any insert that collides with an existing row (same
`id`, idempotency key or reversal target). Without it, `INSERT OR REPLACE` could overwrite
a row: SQLite resolves that conflict by deleting the old row and does not fire `DELETE`
triggers for it unless `recursive_triggers` is on.
This is enforced in SQLite itself, so the rule holds even for code that bypasses
this module and runs raw SQL — the tests prove it by issuing `UPDATE`/`DELETE`
directly and asserting they're refused. A reversal is also checked by a
`BEFORE INSERT` trigger: it must point at an existing, non-reversal entry and carry
the *same account and the opposite amount*. You cannot post a reversal that doesn't
balance, even in raw SQL.

## Layer 2 — uniqueness constraints (correctness)

- `idempotency_key` is `UNIQUE`: a retried request collides and returns the first
  result instead of writing twice. A key reused for a *different* request is
  refused (checked inside the write transaction).
- `reverses` is `UNIQUE` and references `entries(id)`: an entry can be reversed at
  most once, and a reversal cannot itself be reversed.
- `amount_cents` is `CHECK (typeof = 'integer' AND != 0)`. Through the Python API,
  floats, booleans, strings, zero and amounts beyond 10^15 minor units are refused
  with `LedgerError`. Raw SQL goes through SQLite's type affinity first, so `'5000'`,
  `49.0` and Python's `True` arrive as the integers 5000, 49 and 1 and pass the check;
  a non-integer like `49.5` is still refused. Money is integer minor units, one
  currency per ledger.
- Accounts and idempotency keys can't be blank or padded with spaces, in Python and in
  a `BEFORE INSERT` trigger, so `"acct_1"` and `"acct_1 "` can't become two accounts.

## Layer 3 — the hash chain (tamper evidence)

Every row stores `hash = sha256(prev_hash ‖ its own fields)`, chaining back to a
genesis of 64 zeros. The fields are **length-prefixed** before hashing
(`"5:acct_1" + "4:5000" + ...`), so two different rows can never serialise to the
same string — without that, `account="ab", memo="c"` and `account="a", memo="bc"`
would hash identically. `verify()` recomputes the whole chain and raises
`TamperError` on the first row whose stored hash disagrees. It catches an edited
row and a row removed from the middle (every later row's `prev_hash` breaks).

The row id is **not** part of the hash, so `verify()` checks it separately: walking the
rows in id order, the id must equal the row's position (1, 2, 3, ...), or it raises
`TamperError`. That catches renumbering (with the triggers dropped, changing ids so a
reversal no longer points at the entry it reversed). It is safe to require because
`_append` gives each new row the current highest id plus one, read after
`BEGIN IMMEDIATE` has taken the write lock, so no other writer can pick the same id and
no write through the API leaves a gap: a rejected post, a rejected or repeated reversal,
an exact retry, and a write that fails or is interrupted before commit all leave the ids
contiguous. The tests exercise each of those, and a failed raw `INSERT OR IGNORE`, which
advances AUTOINCREMENT's counter without writing a row. The schema and hash format are
unchanged.

A row written by other code with raw SQL must follow the same rule (the highest id plus
one). Any other id makes `verify()` raise, because it cannot tell that row from a renumbered one.

A file written by an older version can already skip an id (that same failed insert, then a
write by the old code, which uses the counter). `verify()` raises on it, and it cannot be
repaired in place, because rows cannot be edited. Rows appended by this version after a
counter burn, with no old-version write in between, are fine.

```mermaid
flowchart LR
  G["genesis<br/>0000…"] --> E1["entry 1<br/>+5000<br/>hash₁ = H(genesis, fields₁)"]
  E1 -->|prev_hash = hash₁| E2["entry 2<br/>+700<br/>hash₂ = H(hash₁, fields₂)"]
  E2 -->|prev_hash = hash₂| E3["entry 3 · reverses 1<br/>−5000<br/>hash₃ = H(hash₂, fields₃)"]
  V(["verify() recomputes<br/>genesis → tip"]) -.checks.-> E1 & E2 & E3
```

## The write path, and why concurrency is safe

`_append` runs `BEGIN IMMEDIATE` *before* it reads the current chain tip. `IMMEDIATE`
takes SQLite's write lock up front, so two writers cannot both read the same tip
hash and then both chain a new row off it (which would fork the chain). The read of
the tip, the hash computation, and the insert are one serialized transaction; on
any error it rolls back and nothing is written.

A writer that cannot get the lock waits up to the ledger's `timeout` (5 seconds by
default), then raises `LedgerBusy`, a `LedgerError`, with nothing written. The
request is safe to retry under the same idempotency key. The lock can also be the
hold-up at `COMMIT`: with SQLite's default rollback journal, an open read on another
connection keeps a commit from finishing even after `BEGIN IMMEDIATE` succeeded. That
wait ends the same way: `LedgerBusy`, rolled back, nothing written.

Three tests in the `Concurrency` class exercise this with two connections to one
database file. One releases two threads at once, each posting 50 entries, and
checks that all 100 land and `verify()` passes over one unforked chain; with a
plain deferred `BEGIN` in place of `BEGIN IMMEDIATE` it fails with
`database is locked`. The other holds the lock from one connection and checks the
second gets `LedgerBusy`, writes nothing, and succeeds on retry once the lock is
free. The third holds an open read instead and checks the same outcome at `COMMIT`.
These are tests of SQLite's locking on one machine, not a proof: they cover
threads in one process, not separate processes or a network filesystem, where
SQLite's locking is known to be unreliable.

## Threat model — what each layer stops, and what it doesn't

| Threat | Defended by | Caveat |
|---|---|---|
| App code (or a bug) updating/deleting a row | Layer 1 triggers | — |
| Raw SQL updating, deleting or `INSERT OR REPLACE`-ing a row, or posting an unbalanced reversal | Layer 1 triggers | Holds until someone `DROP`s the triggers |
| Double-processing a retried webhook | Layer 2 idempotency key | — |
| A row's contents edited after the triggers are dropped | Layer 3 `verify()` | Detects, does not prevent |
| A row renumbered after the triggers are dropped | Layer 3 `verify()` id check | Ids must run 1, 2, 3, ... in order; the id is not hashed |
| A middle row deleted after triggers dropped | Layer 3 (chain breaks) | Detected |
| The newest rows cut off the end after triggers dropped | `verify(anchor)` with an anchor kept off the database | Detected for entries up to the last anchor; rows after it are not covered |

### What this does NOT defend against (read this)

- **What the id check does not cover.** The hash covers each row's contents and the
  previous hash, not its `id`; `verify()` instead requires the ids to run 1, 2, 3, ...
  in order. That catches renumbering, but it is a check on position, not a seal:
  - Cutting the newest rows off passes, as before, and so does cutting them off and
    appending new rows through the API, because the new rows reuse the cut ids; only an
    anchor catches either.
  - A full rewrite by someone with the hashing code (below) can produce contiguous ids
    too. Putting `id` into the hash would make renumbering part of the chain, at the cost
    of re-hashing existing ledgers.

- **Tail truncation without an anchor.** Cutting the newest rows off the end leaves a
  chain that still verifies: `verify()` alone has no independent record of how long the
  chain *should* be. `anchor()` exports that record (`{"entries": n, "hash": ...}`), and
  `verify(anchor)` checks that the *n*th entry (by position, not id) is still there with
  the same hash, which also catches a cut tail with new rows appended to hide it. The
  anchor only helps if it is stored where the database owner can't rewrite it (a
  separate append-only log, write-once storage, another system), and it covers entries
  up to the moment it was taken. Storing and scheduling anchors is left to the
  deployment. It remains the single most important external control.
- **A full rewrite by someone with write access *and* the hashing code.** The chain
  is tamper *evidence*, not tamper *proofing*: anyone who can write the file and run
  `_hash` can recompute a consistent chain from genesis. It raises the cost and
  catches casual edits and partial corruption; it does not replace access control,
  backups, and off-box anchoring. An anchor taken before the rewrite does catch it,
  because the rewritten chain no longer reaches the anchored hash.
- **Trusted time.** `created_at` is the application's own UTC clock and is part of
  the hash, so a wrong clock is locked in. This is not a timestamping authority.
- **Scale.** `balance()` and `verify()` are O(n) full scans; a large ledger wants
  periodic checkpoints (a signed tip at row N) rather than re-summing from genesis.
- **Accounting completeness.** This is a single-sided record of entries, not
  double-entry bookkeeping, and one currency per ledger. `reconcile()` matches on
  the idempotency key as the statement reference; a real bank/processor export
  rarely carries your key, so mapping their reference to yours is the integration's
  job.

## Testing

`tests/` runs under `python -W error::ResourceWarning`, so a leaked database
connection fails the build — which is why `Ledger` is closeable (`close()`, or
`with Ledger(path) as ledger:`). Several tests deliberately go around the module and
write raw SQL, to prove the rules live in the database, not only in the Python.
