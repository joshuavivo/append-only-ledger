"""The README shows this output, so a change to it has to be noticed."""
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import demo

EXPECTED = """\
charge the customer      row 1, $50.00
the same request again   row 1, rows in the ledger: 1
edit the row with SQL    REFUSED: ledger is append-only: rows cannot be updated
delete the row with SQL  REFUSED: ledger is append-only: rows cannot be deleted

reverse it the right way:
  row 1    $50.00  order 1
  row 2   -$50.00  order cancelled
  balance $0.00, rows checked: 2
"""


class Demo(unittest.TestCase):
    def test_the_demo_prints_what_the_readme_shows(self):
        out = io.StringIO()
        with redirect_stdout(out):
            demo.main()
        self.assertEqual(out.getvalue(), EXPECTED)


if __name__ == "__main__":
    unittest.main()
