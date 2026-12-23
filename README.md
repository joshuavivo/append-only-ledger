# Append-only payments ledger

[![tests](https://github.com/joshuavivo/append-only-ledger/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/joshuavivo/append-only-ledger/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-informational)](LICENSE)

**When a customer disputes a charge, you have to show what happened.** In this payments ledger a mistake is fixed by adding a row, never by editing one.

![Someone tries to erase a payment. Editing or deleting it with SQL is refused. A second row cancels it, and both rows stay.](docs/demo.gif)

*Real output of `make demo`, trimmed and slowed down. Drawings and captions added.*

- **Refuses edits and deletes in the database itself**, so raw SQL is refused too.
- **Charges once** when the same request arrives twice.
- **Reverses a charge once**, for the full amount.
- **Shows most tampering:** each row is chained to the one before it.

Someone who controls the database file can still get around it. See [Limits](#limits).

## Try it

```sh
git clone https://github.com/joshuavivo/append-only-ledger.git
cd append-only-ledger
make demo
```

Needs Python 3.11+. One file, nothing else to install.

## More detail

Click a line to open it.

<details>
<summary><a name="on-a-mac"></a><b>On a Mac</b></summary>

The `python3` that comes with a Mac is older than 3.11. With a newer one installed, name it: `make demo PYTHON=python3.14`.

</details>

<details>
<summary><a name="checking-the-chain"></a><b>Checking the chain</b></summary>

`verify()` checks that every row still matches the one before it. The [design notes](DESIGN.md) list the ways around it.

</details>

<details>
<summary><a name="background"></a><b>Background</b></summary>

**When a customer disputes a charge, you have to show what happened.** An edited payment row
can't: the history now says it was never wrong, the dispute gets argued from memory, and the
accountant can't tell a bug from a correction.

This is a small ledger where money records are never edited and never deleted. A mistake is fixed
by adding a reversal row that points at the original, so the history always shows what happened
and what was done about it.

I built this to show how I think money records should be kept, in one small file of Python and SQLite.

</details>

<details>
<summary><a name="what-it-guarantees"></a><b>What it guarantees</b></summary>

| Rule | Where it is enforced |
|---|---|
| Rows cannot be updated, deleted or overwritten with `INSERT OR REPLACE` | Database triggers, so it holds for any code that touches the table |
| A reversal must mirror its original: same account, opposite amount | Database trigger |
| An entry can be reversed once, and a reversal cannot be reversed | Unique constraint and trigger |
| A retried request writes once | Unique idempotency key; the retry gets the first result back |
| A key reused for a different request is refused | Checked inside the write transaction |
| Amounts are whole minor units | Floats, booleans, strings, zero and amounts beyond 10^15 are refused |
| Differences from an external statement are listed, never auto-fixed | `reconcile()` reports missing rows, amount mismatches and duplicates, and writes nothing |
| Edits made after removing the triggers are detected | Each row stores a hash of itself and the previous row; `verify()` recomputes the chain. Row numbers must run 1, 2, 3, ... without gaps. Rows cut off the end are caught only with an anchor kept outside the database (see Limits) |

</details>

<details>
<summary><a name="why-payment-records-specifically"></a><b>Why payment records specifically</b></summary>

Money records get read later by people who weren't there: a customer disputing a
charge, a card network asking for evidence, an accountant closing the month, an
auditor. Each of them asks the same question, "what happened, and when", and an
edited row can't answer it. If a balance was wrong and someone fixed it in place,
the history now says it was never wrong, and the fix is invisible. With reversals,
the original charge, the mistake, the correction and the reason all stay on
record, so a dispute is answered from the ledger instead of from someone's memory.
It also makes a bug in the code that writes money show up as rows you can count,
not as a balance that quietly drifted.

For the same rule inside a webhook handler (signature check, exactly-once, a ledger
row in the same Postgres transaction, dead letter), see the
[payment-path example](https://github.com/joshuavivo/exactly-once-webhooks/tree/main/examples/payment-path)
in exactly-once-webhooks.

</details>

<details>
<summary><a name="tests"></a><b>Tests</b></summary>

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests
```

Forty-eight tests, and that's the command CI runs: `-W error::ResourceWarning` makes a leaked
database connection fail the build. Several tests go around the module and write to the
database directly, to prove the rules live in the database and not only in the Python.

</details>

<details>
<summary><a name="limits"></a><b>Limits</b></summary>

- The hash chain detects an edited row or a row removed from the middle. On its own it does
  not detect the newest rows being cut off the end. `anchor()` exports the end of the chain
  (`{"entries": n, "hash": ...}`); kept somewhere the database owner cannot write (a separate
  append-only log, write-once storage, another system), `verify(anchor)` catches a cut tail,
  including one hidden by new rows appended in its place. Rows added after the last anchor are
  not covered until the next one, so anchor often. This repo doesn't store anchors for you.
- The hash covers each row's contents and the previous row's hash, not its row number.
  `verify()` checks the row numbers separately: in order they must be exactly 1, 2, 3, ...
  with no gaps, so with the triggers dropped, renumbering a row (for example detaching a
  reversal from the entry it reverses) is caught. That check does not catch cutting the
  newest rows off the end, even with new rows appended after them, which reuse the cut
  numbers; only an anchor catches that.
- Someone with full write access to the file can rebuild the whole chain. The chain is tamper
  evidence against partial edits, not a substitute for access control and backups.
- One currency per ledger. No double-entry accounts; this is a single-sided record of entries.
- SQLite, one writer at a time. The pattern carries to Postgres with the same triggers and
  constraints.

Standard library only, Python 3.11 or later.

</details>

## Use

```python
from ledger import Ledger

ledger = Ledger("payments.db")
charge = ledger.post("acct_1", 5000, idempotency_key="charge-1", memo="order 1")
ledger.reverse(charge["id"], idempotency_key="reverse-1", reason="order cancelled")
ledger.balance("acct_1")   # 0, with both rows still on record
ledger.verify()            # 2 rows checked
anchor = ledger.anchor()   # {"entries": 2, "hash": ...}: store it outside this database
ledger.verify(anchor)      # also fails if entries up to the anchor were cut off the end
ledger.reconcile([("charge-1", 5000)])   # lists reverse-1 as missing from the statement
ledger.close()             # or use `with Ledger("payments.db") as ledger: ...`
```

How the three enforcement layers fit together, the write-path concurrency argument,
and — importantly — the threat model with what this does **not** defend against
(tail truncation without an anchor, a full rewrite, trusted time) are in
[`DESIGN.md`](DESIGN.md).

## Credits

Architected and directed by [Joshua Vivo](https://github.com/joshuavivo) ([Shadow Vivo LLC](https://shadowvivo.com)), built with AI assistance (Claude). The design and the judgment are mine.

If you want your own system checked for this kind of failure, my Postgres and payments reliability review is described at https://shadowvivo.com/reliability-review/.
