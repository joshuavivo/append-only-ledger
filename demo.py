"""A mistake is corrected by adding a row, never by changing one. Run: python3 demo.py"""
import sqlite3

from ledger import Ledger


def money(cents):
    return f"{'-' if cents < 0 else ''}${abs(cents) / 100:.2f}"


def attempt(ledger, sql):
    """Go around the Python code and send raw SQL to the database."""
    try:
        with ledger.db:
            ledger.db.execute(sql)
    except sqlite3.IntegrityError as error:
        return f"REFUSED: {error}"
    return "IT WORKED"


def main():
    with Ledger() as ledger:
        charge = ledger.post("acct_1", 5000, idempotency_key="charge-1", memo="order 1")
        print(f"charge the customer      row {charge['id']}, {money(charge['amount_cents'])}")

        again = ledger.post("acct_1", 5000, idempotency_key="charge-1", memo="order 1")
        print(f"the same request again   row {again['id']}, rows in the ledger: {len(ledger.entries())}")

        print("edit the row with SQL    " + attempt(ledger, "UPDATE entries SET amount_cents = 1 WHERE id = 1"))
        print("delete the row with SQL  " + attempt(ledger, "DELETE FROM entries WHERE id = 1"))

        ledger.reverse(charge["id"], idempotency_key="reverse-1", reason="order cancelled")
        print("\nreverse it the right way:")
        for row in ledger.entries():
            print(f"  row {row['id']}  {money(row['amount_cents']):>8}  {row['memo']}")
        print(f"  balance {money(ledger.balance('acct_1'))}, rows checked: {ledger.verify()}")


if __name__ == "__main__":
    main()
