import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ledger
from ledger import Ledger, LedgerBusy, LedgerError, TamperError


class AppendOnly(unittest.TestCase):
    def setUp(self):
        self.l = Ledger()
        self.addCleanup(self.l.close)
        self.e = self.l.post("acct_1", 5000, "charge-1", "order 1")

    def test_update_is_refused_by_the_database(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.db.execute("UPDATE entries SET amount_cents = 1 WHERE id = ?", (self.e["id"],))
        self.assertEqual(self.l.balance("acct_1"), 5000)

    def test_delete_is_refused_by_the_database(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.db.execute("DELETE FROM entries")
        self.assertEqual(len(self.l.entries()), 1)


class NoReplace(unittest.TestCase):
    """INSERT OR REPLACE deletes the conflicting row without firing DELETE triggers."""

    def setUp(self):
        self.l = Ledger()
        self.addCleanup(self.l.close)
        self.l.post("acct_1", 5000, "charge-1", "order 1")
        self.l.post("acct_1", 700, "charge-2", "order 2")

    def replace(self, row_id, **changes):
        row = dict(self.l.db.execute("SELECT * FROM entries WHERE id = ?", (row_id,)).fetchone())
        row.update(changes)
        cols = ", ".join(row)
        self.l.db.execute(f"INSERT OR REPLACE INTO entries ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))

    def test_replace_cannot_overwrite_a_row(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(1, amount_cents=1)
        self.assertEqual(self.l.balance("acct_1"), 5700)

    def test_replace_cannot_rewrite_the_newest_row_even_with_a_valid_hash(self):
        # Rewriting the tip and recomputing its hash would otherwise pass verify().
        from ledger import _hash
        tip = dict(self.l.db.execute("SELECT * FROM entries WHERE id = 2").fetchone())
        h = _hash(tip["prev_hash"], tip["account"], 1, tip["reverses"], tip["idempotency_key"], tip["memo"], tip["created_at"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.replace(2, amount_cents=1, hash=h)
        self.assertEqual(self.l.balance("acct_1"), 5700)
        self.assertEqual(self.l.verify(), 2)


class Reversals(unittest.TestCase):
    def setUp(self):
        self.l = Ledger()
        self.addCleanup(self.l.close)
        self.e = self.l.post("acct_1", 5000, "charge-1")

    def test_reversal_zeroes_the_balance_and_keeps_both_rows(self):
        r = self.l.reverse(self.e["id"], "reverse-1", "charged twice")
        self.assertEqual(self.l.balance("acct_1"), 0)
        self.assertEqual(r["reverses"], self.e["id"])
        self.assertEqual([x["amount_cents"] for x in self.l.entries("acct_1")], [5000, -5000])

    def test_an_entry_can_be_reversed_only_once(self):
        self.l.reverse(self.e["id"], "reverse-1")
        with self.assertRaisesRegex(LedgerError, "already been reversed"):
            self.l.reverse(self.e["id"], "reverse-2")
        self.assertEqual(self.l.balance("acct_1"), 0)

    def test_a_reversal_cannot_be_reversed(self):
        r = self.l.reverse(self.e["id"], "reverse-1")
        with self.assertRaises(LedgerError):
            self.l.reverse(r["id"], "reverse-2")

    def test_database_refuses_a_reversal_that_does_not_mirror(self):
        # Bypass the module entirely: the trigger still holds the rule.
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.db.execute(
                "INSERT INTO entries (account, amount_cents, reverses, idempotency_key, created_at, prev_hash, hash)"
                " VALUES ('acct_1', -1, ?, 'bad', 'now', 'x', 'y')", (self.e["id"],))

    def test_missing_entry(self):
        with self.assertRaises(LedgerError):
            self.l.reverse(999, "reverse-1")


class Idempotency(unittest.TestCase):
    def setUp(self):
        self.l = Ledger()
        self.addCleanup(self.l.close)

    def test_retry_with_the_same_key_writes_once(self):
        a = self.l.post("acct_1", 5000, "charge-1")
        b = self.l.post("acct_1", 5000, "charge-1")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(self.l.balance("acct_1"), 5000)

    def test_same_key_with_a_different_amount_is_refused(self):
        self.l.post("acct_1", 5000, "charge-1")
        with self.assertRaises(LedgerError):
            self.l.post("acct_1", 9000, "charge-1")
        self.assertEqual(self.l.balance("acct_1"), 5000)

    def test_same_key_with_a_different_memo_is_refused(self):
        first = self.l.post("acct_1", 5000, "charge-1", memo="order 1")
        self.assertEqual(self.l.post("acct_1", 5000, "charge-1", memo="order 1")["id"], first["id"])
        with self.assertRaises(LedgerError):
            self.l.post("acct_1", 5000, "charge-1", memo="order 2")
        self.assertEqual([e["memo"] for e in self.l.entries()], ["order 1"])


class Amounts(unittest.TestCase):
    def test_floats_bools_and_zero_are_refused(self):
        l = Ledger()
        self.addCleanup(l.close)
        for bad in (49.99, True, 0, "5000"):
            with self.assertRaises(LedgerError):
                l.post("acct_1", bad, f"k-{bad!r}")
        self.assertEqual(l.entries(), [])

    def test_blank_account_or_key_is_refused(self):
        l = Ledger()
        self.addCleanup(l.close)
        for account, key in (("   ", "k-1"), ("acct_1", " "), (None, "k-2")):
            with self.assertRaises(LedgerError):
                l.post(account, 5000, key)
        self.assertEqual(l.entries(), [])

    def test_amounts_and_text_the_ledger_cannot_store_are_refused(self):
        # These used to escape as raw OverflowError / UnicodeEncodeError.
        l = Ledger()
        self.addCleanup(l.close)
        for bad in (2**63, -(2**63), ledger.MAX_MINOR_UNITS + 1):
            with self.assertRaises(LedgerError):
                l.post("acct_1", bad, f"k-{bad}")
        for account, key, memo in (("acct_1", "k-a", "\ud800"), ("\ud800", "k-b", ""), ("acct_1", "\ud800", "")):
            with self.assertRaises(LedgerError):
                l.post(account, 5000, key, memo)
        self.assertEqual(l.entries(), [])

    def test_padded_account_or_key_is_refused_in_python_and_in_the_database(self):
        # "acct_1" and "acct_1 " would otherwise be two different accounts.
        l = Ledger()
        self.addCleanup(l.close)
        with self.assertRaises(LedgerError):
            l.post("acct_1 ", 5000, "k-1")
        with self.assertRaises(LedgerError):
            l.post("acct_1", 5000, " k-2")
        for account, key in (("acct_1 ", "k-3"), ("   ", "k-4"), ("acct_1", "")):
            with self.assertRaises(sqlite3.IntegrityError):
                l.db.execute(
                    "INSERT INTO entries (account, amount_cents, idempotency_key, created_at, prev_hash, hash)"
                    " VALUES (?, 5000, ?, 'x', 'x', 'x')", (account, key))
        self.assertEqual(l.entries(), [])

    def test_tabs_newlines_and_nonbreaking_spaces_count_as_padding_in_the_database(self):
        l = Ledger()
        self.addCleanup(l.close)
        for account in ("acct_1" + chr(9), "acct_1" + chr(10), chr(160) + "acct_1"):
            with self.assertRaises(sqlite3.IntegrityError):
                l.db.execute(
                    "INSERT INTO entries (account, amount_cents, idempotency_key, created_at, prev_hash, hash)"
                    " VALUES (?, 5000, 'k', 'x', 'x', 'x')", (account,))

    def test_memo_and_reason_must_be_text(self):
        # A None memo used to crash inside the hash with a TypeError instead of a LedgerError.
        l = Ledger()
        self.addCleanup(l.close)
        with self.assertRaises(LedgerError):
            l.post("acct_1", 5000, "charge-1", memo=None)
        e = l.post("acct_1", 5000, "charge-2")
        with self.assertRaises(LedgerError):
            l.reverse(e["id"], "refund-2", reason=None)
        self.assertEqual(len(l.entries()), 1)


class Interrupted(unittest.TestCase):
    def test_an_interrupted_write_rolls_back_and_the_next_write_works(self):
        # A KeyboardInterrupt mid-append used to leave the transaction open, so the next
        # post failed with "cannot start a transaction within a transaction".
        l = Ledger()
        self.addCleanup(l.close)
        with mock.patch("ledger._hash", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                l.post("acct_1", 5000, "charge-1")
        self.assertFalse(l.db.in_transaction)
        self.assertEqual(l.entries(), [])
        l.post("acct_1", 5000, "charge-1")
        self.assertEqual(l.verify(), 1)


class TamperEvidence(unittest.TestCase):
    def test_clean_chain_verifies(self):
        l = Ledger()
        self.addCleanup(l.close)
        e = l.post("acct_1", 5000, "charge-1")
        l.reverse(e["id"], "reverse-1")
        l.post("acct_2", 1200, "charge-2")
        self.assertEqual(l.verify(), 3)

    def test_edit_after_removing_the_triggers_is_detected(self):
        l = Ledger()
        self.addCleanup(l.close)
        l.post("acct_1", 5000, "charge-1")
        l.post("acct_1", 700, "charge-2")
        l.db.execute("DROP TRIGGER entries_no_update")
        l.db.execute("UPDATE entries SET amount_cents = 50 WHERE id = 1")
        with self.assertRaises(TamperError):
            l.verify()

    def test_changing_only_prev_hash_is_detected(self):
        # The row's own hash is left alone, so only the prev_hash comparison in verify() can see this.
        l = Ledger()
        self.addCleanup(l.close)
        l.post("acct_1", 5000, "charge-1")
        l.post("acct_1", 700, "charge-2")
        l.db.execute("DROP TRIGGER entries_no_update")
        l.db.execute("UPDATE entries SET prev_hash = ? WHERE id = 2", ("f" * 64,))
        with self.assertRaisesRegex(TamperError, "entry 2"):
            l.verify()

    def test_deleted_middle_row_is_detected(self):
        l = Ledger()
        self.addCleanup(l.close)
        for i in range(3):
            l.post("acct_1", 100, f"charge-{i}")
        l.db.execute("DROP TRIGGER entries_no_delete")
        l.db.execute("DELETE FROM entries WHERE id = 2")
        with self.assertRaises(TamperError):
            l.verify()


class IdContinuity(unittest.TestCase):
    """Row ids are not hashed, so verify() requires them to run 1, 2, 3, ... in order."""

    def tamper(self, *statements):
        # What someone with write access to the file does: drop the triggers, edit, put them back.
        for name in ("entries_no_update", "entries_no_delete"):
            self.l.db.execute(f"DROP TRIGGER {name}")
        self.l.db.execute("PRAGMA foreign_keys = OFF")
        for sql in statements:
            self.l.db.execute(sql)
        self.l.db.executescript(ledger.SCHEMA)

    def setUp(self):
        self.l = Ledger()
        self.addCleanup(self.l.close)

    def test_a_failed_raw_insert_that_burns_the_autoincrement_counter_is_not_tampering(self):
        # With the triggers intact and nothing tampered with, INSERT OR IGNORE whose CHECK fails
        # writes no row but still advances SQLite's counter. The next post must take id 2, not 3.
        l = self.l
        l.post("acct_1", 100, "charge-1")
        l.db.execute(
            "INSERT OR IGNORE INTO entries (account, amount_cents, idempotency_key, created_at, prev_hash, hash)"
            " VALUES ('acct_1', 0, 'zero', 't', 'p', 'h')"
        )
        self.assertEqual(l.db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'entries'").fetchone()[0], 2)
        self.assertEqual(l.post("acct_1", 200, "charge-2")["id"], 2)
        self.assertEqual(l.verify(), 2)

    def test_ids_follow_the_highest_row_not_the_counter(self):
        # A file whose counter is ahead of its rows (an old burned id, or a cut tail) keeps working.
        l = self.l
        for i in range(3):
            l.post("acct_1", 100, f"charge-{i}")
        self.tamper("DELETE FROM entries WHERE id = 3")
        self.assertEqual(l.post("acct_1", 5, "charge-x")["id"], 3)
        self.assertEqual(l.verify(), 3)

    def test_two_connections_get_distinct_consecutive_ids(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "ledger.db")
            with Ledger(path) as a, Ledger(path, timeout=0.05) as b:
                a.post("acct_1", 1, "k1")
                a.db.execute("BEGIN IMMEDIATE")  # the lock the id is read under
                with self.assertRaises(LedgerBusy):
                    b.post("acct_1", 2, "k2")
                a.db.execute("ROLLBACK")
                b.post("acct_1", 2, "k2")
                self.assertEqual([e["id"] for e in a.entries()], [1, 2])

    def test_renumbering_every_row_is_detected(self):
        # Shift every id up by one. No amount, account, memo, key, time or hash changes, and
        # without the id check verify() passes, and so does reversing the original charge again.
        first = self.l.post("acct_1", 5000, "charge-1")
        self.l.post("acct_2", 700, "charge-2")
        self.l.reverse(first["id"], "refund-1")
        anchor = self.l.anchor()
        self.tamper("UPDATE entries SET id = 4 WHERE id = 3", "UPDATE entries SET id = 3 WHERE id = 2", "UPDATE entries SET id = 2 WHERE id = 1")
        self.assertEqual([(e["id"], e["reverses"]) for e in self.l.entries()], [(2, None), (3, None), (4, 1)])
        with self.assertRaisesRegex(TamperError, "entry 2 is row 1"):
            self.l.verify()
        with self.assertRaisesRegex(TamperError, "entry 2 is row 1"):
            self.l.verify(anchor)

    def test_the_second_reversal_that_renumbering_allows_is_still_reported(self):
        first = self.l.post("acct_1", 5000, "charge-1")
        self.l.reverse(first["id"], "refund-1")
        self.tamper("UPDATE entries SET id = 3 WHERE id = 2", "UPDATE entries SET id = 2 WHERE id = 1")
        self.l.reverse(2, "refund-2")  # the API accepts it: the charge is now id 2, and nothing points at it
        self.assertEqual(self.l.balance("acct_1"), -5000)
        with self.assertRaises(TamperError):
            self.l.verify()

    def test_swapping_two_rows_ids_is_detected(self):
        # The chain already notices this (the rows come back in the wrong order), so this
        # pins that both checks still agree; it does not depend on the id check alone.
        self.l.post("acct_1", 100, "charge-1")
        self.l.post("acct_1", 200, "charge-2")
        self.l.post("acct_1", 300, "charge-3")
        self.tamper("UPDATE entries SET id = 99 WHERE id = 1", "UPDATE entries SET id = 1 WHERE id = 2", "UPDATE entries SET id = 2 WHERE id = 99")
        with self.assertRaises(TamperError):
            self.l.verify()

    def test_renumbering_the_last_row_to_a_higher_id_is_detected(self):
        self.l.post("acct_1", 100, "charge-1")
        self.l.post("acct_1", 200, "charge-2")
        self.tamper("UPDATE entries SET id = 10 WHERE id = 2")
        with self.assertRaisesRegex(TamperError, "entry 10 is row 2"):
            self.l.verify()

    def test_a_deleted_middle_row_with_the_ids_closed_up_is_still_caught_by_the_chain(self):
        # Closing the gap satisfies the id check, so this one is the hash chain's to catch.
        for i in range(3):
            self.l.post("acct_1", 100, f"charge-{i}")
        self.tamper("DELETE FROM entries WHERE id = 2", "UPDATE entries SET id = 2 WHERE id = 3")
        with self.assertRaisesRegex(TamperError, "entry 2 does not match its hash"):
            self.l.verify()

    def test_an_honest_ledger_with_refused_and_repeated_requests_has_no_gaps(self):
        l = self.l
        first = l.post("acct_1", 5000, "charge-0")
        refused = 0
        for i in range(1, 60):
            e = l.post("acct_1", 100 + i, f"charge-{i}")
            l.post("acct_1", 100 + i, f"charge-{i}")  # an exact retry: returns the first row
            for call in (
                lambda: l.post("acct_1", 0, f"zero-{i}"),
                lambda: l.post("acct_1", 1.5, f"float-{i}"),
                lambda: l.post(" ", 5, f"blank-{i}"),
                lambda: l.post("acct_1", 5, f"charge-{i}"),  # the key again, for a different request
                lambda: l.reverse(10**6, f"missing-{i}"),
                lambda: l.reverse(e["id"] + 10**6, f"missing-again-{i}", "x"),
            ):
                with self.assertRaises(LedgerError):
                    call()
                refused += 1
            if i % 10 == 0:
                l.reverse(e["id"], f"refund-{i}")
                with self.assertRaises(LedgerError):  # a second reversal is refused by the database
                    l.reverse(e["id"], f"refund-again-{i}")
                refused += 1
        l.reverse(first["id"], "refund-0")
        with mock.patch("ledger._hash", side_effect=KeyboardInterrupt):  # a write interrupted before the insert
            with self.assertRaises(KeyboardInterrupt):
                l.post("acct_1", 1, "interrupted")
        self.assertGreater(refused, 300)
        rows = l.entries()
        self.assertEqual([e["id"] for e in rows], list(range(1, len(rows) + 1)))
        self.assertEqual(len(rows), 1 + 59 + 5 + 1)
        self.assertEqual(l.verify(), len(rows))
        self.assertEqual(l.verify(l.anchor()), len(rows))

    def test_a_write_that_fails_at_commit_leaves_no_gap(self):
        # The row was inserted, then COMMIT timed out and rolled back. The row is gone, so the
        # retry reads the same highest id and gets the same id.
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "ledger.db")
            with Ledger(path, timeout=0.05) as writer, Ledger(path) as reader:
                writer.post("acct_1", 100, "charge-1")
                reader.db.execute("BEGIN")
                reader.db.execute("SELECT * FROM entries").fetchall()  # holds a shared lock
                with self.assertRaises(LedgerBusy):
                    writer.post("acct_1", 200, "charge-2")
                reader.db.execute("ROLLBACK")
                writer.post("acct_1", 200, "charge-2")
                self.assertEqual([e["id"] for e in writer.entries()], [1, 2])
                self.assertEqual(writer.verify(), 2)


class HashEncoding(unittest.TestCase):
    def test_fields_that_would_join_to_the_same_string_hash_differently(self):
        # "acct1" + "2" and "acct" + "12" are the same text if the fields are simply joined.
        # The length prefix is what keeps them apart, and nothing else in the suite notices it.
        a = ledger._hash(ledger.GENESIS, "acct1", 2, None, "k", "m", "t")
        b = ledger._hash(ledger.GENESIS, "acct", 12, None, "k", "m", "t")
        self.assertNotEqual(a, b)


class Anchor(unittest.TestCase):
    """The newest rows cut off the end, caught by an anchor kept outside the database."""

    def setUp(self):
        self.l = Ledger()
        self.addCleanup(self.l.close)
        for i in range(3):
            self.l.post("acct_1", 100, f"charge-{i}")

    def cut_tail(self, keep):
        self.l.db.execute("DROP TRIGGER entries_no_delete")
        self.l.db.execute("DELETE FROM entries WHERE id > ?", (keep,))

    def test_the_chain_alone_cannot_see_a_cut_tail(self):
        # The limit this fixes: every remaining row still chains correctly.
        self.cut_tail(keep=2)
        self.assertEqual(self.l.verify(), 2)

    def test_a_cut_tail_is_caught_by_the_anchor(self):
        anchor = self.l.anchor()
        self.assertEqual(anchor["entries"], 3)
        self.cut_tail(keep=2)
        with self.assertRaisesRegex(TamperError, "newest entries were removed"):
            self.l.verify(anchor)

    def test_a_cut_tail_hidden_by_new_rows_is_caught(self):
        anchor = self.l.anchor()
        self.cut_tail(keep=1)
        self.l.post("acct_1", 100, "charge-x")
        self.l.post("acct_1", 100, "charge-y")
        self.assertEqual(self.l.verify(), 3)  # same length, valid chain
        with self.assertRaisesRegex(TamperError, "no longer matches the anchor"):
            self.l.verify(anchor)

    def test_rows_added_after_the_anchor_are_fine(self):
        anchor = self.l.anchor()
        self.l.post("acct_1", 100, "charge-later")
        self.assertEqual(self.l.verify(anchor), 4)

    def test_an_anchor_survives_a_json_round_trip_and_a_reopen(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "ledger.db")
            with Ledger(path) as l:
                l.post("acct_1", 100, "charge-0")
                stored = json.dumps(l.anchor())
            with Ledger(path) as l:
                self.assertEqual(l.verify(json.loads(stored)), 1)

    def test_an_empty_ledger_has_a_valid_anchor(self):
        with Ledger() as l:
            anchor = l.anchor()
            self.assertEqual(anchor, {"entries": 0, "hash": ledger.GENESIS})
            self.assertEqual(l.verify(anchor), 0)

    def test_a_malformed_anchor_is_refused(self):
        good = self.l.anchor()
        for bad in (
            "not a dict",
            {"entries": 3},
            {**good, "entries": -1},
            {**good, "entries": True},
            {**good, "entries": 3.0},
            {**good, "hash": "xyz"},
            {**good, "hash": good["hash"][:-1]},
            {**good, "hash": good["hash"].upper()},
            {"entries": 0, "hash": good["hash"]},
            {**good, "extra": 1},
        ):
            with self.assertRaises(LedgerError, msg=repr(bad)):
                self.l.verify(bad)


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.l = Ledger()
        self.addCleanup(self.l.close)
        e = self.l.post("acct_1", 5000, "charge-1")
        self.l.post("acct_1", 700, "charge-2")
        self.l.reverse(e["id"], "refund-1")

    def test_matching_statement_reports_nothing(self):
        r = self.l.reconcile([("charge-1", 5000), ("charge-2", 700), ("refund-1", -5000)])
        self.assertEqual(r, {"missing_in_ledger": [], "missing_in_statement": [], "amount_mismatch": [],
                             "duplicate_in_statement": [], "difference_cents": 0})

    def test_each_kind_of_mismatch_is_listed(self):
        r = self.l.reconcile([("charge-1", 5000), ("charge-2", 750), ("charge-2", 750), ("charge-9", 100)])
        self.assertEqual(r["missing_in_ledger"], ["charge-9"])
        self.assertEqual(r["missing_in_statement"], ["refund-1"])
        self.assertEqual(r["amount_mismatch"], [("charge-2", 700, 750)])
        self.assertEqual(r["duplicate_in_statement"], ["charge-2"])
        self.assertEqual(r["difference_cents"], 700 - (5000 + 750 + 750 + 100))

    def test_reconcile_writes_nothing_and_can_filter_by_account(self):
        self.l.post("acct_2", 1200, "charge-3")
        before = self.l.entries()
        r = self.l.reconcile([("charge-3", 1200)], account="acct_2")
        self.assertEqual(r["missing_in_statement"], [])
        self.assertEqual(r["difference_cents"], 0)
        self.assertEqual(self.l.entries(), before)


class Concurrency(unittest.TestCase):
    """Two connections to one database file, as two processes would have."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "ledger.db")

    def test_two_writers_never_fork_the_chain(self):
        # Each thread posts through its own connection, released together by a barrier.
        # With a plain (deferred) BEGIN instead of BEGIN IMMEDIATE, both writers read the
        # tip under a shared lock and one fails with "database is locked" when it tries
        # to write. verify() checks that the 100 rows form one unforked chain.
        per_thread, errors = 50, []
        start = threading.Barrier(2)

        def writer(name):
            try:
                with Ledger(self.path) as ledger:
                    start.wait()
                    for i in range(per_thread):
                        ledger.post("acct_1", 1, f"{name}-{i}")
            except Exception as e:  # surfaced below; a thread cannot fail the test itself
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        with Ledger(self.path) as ledger:
            self.assertEqual(ledger.verify(), 2 * per_thread)
            self.assertEqual(ledger.balance("acct_1"), 2 * per_thread)

    def test_a_writer_that_times_out_gets_a_clear_error_and_writes_nothing(self):
        with Ledger(self.path) as holder, Ledger(self.path, timeout=0.05) as waiter:
            holder.db.execute("BEGIN IMMEDIATE")  # another writer mid-transaction
            with self.assertRaises(LedgerBusy):
                waiter.post("acct_1", 5000, "charge-1")
            holder.db.execute("ROLLBACK")
            self.assertEqual(waiter.entries(), [])
            waiter.post("acct_1", 5000, "charge-1")  # the retry goes through once the lock is free
            self.assertEqual(waiter.balance("acct_1"), 5000)

    def test_a_commit_blocked_by_a_reader_gets_a_clear_error_and_writes_nothing(self):
        # The write lock is free at BEGIN IMMEDIATE, but an open read on another connection
        # keeps COMMIT from finishing. That timeout must also surface as LedgerBusy, not a raw
        # sqlite3.OperationalError, and must leave nothing behind.
        with Ledger(self.path) as reader, Ledger(self.path, timeout=0.05) as waiter:
            reader.db.execute("BEGIN")
            reader.db.execute("SELECT * FROM entries").fetchall()  # holds a shared lock
            with self.assertRaises(LedgerBusy):
                waiter.post("acct_1", 5000, "charge-1")
            reader.db.execute("ROLLBACK")
            self.assertEqual(waiter.entries(), [])
            waiter.post("acct_1", 5000, "charge-1")  # the retry goes through once the reader is done
            self.assertEqual(waiter.balance("acct_1"), 5000)
            self.assertEqual(waiter.verify(), 1)


if __name__ == "__main__":
    unittest.main()
