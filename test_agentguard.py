import unittest
from demo import connect, run, refund


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)

    def test_invalid_calls(self):
        for i, call in enumerate([
            {}, refund(True), refund(-1), refund(0), refund(1.2), refund("100"),
            refund(30001), refund(1, "B"), refund(1, "missing"), refund(1, []),
            dict(refund(1), role="admin"), dict(refund(1), tool="delete"),
        ]):
            with self.subTest(call=call):
                self.assertEqual(run(self.db, str(i), call)[0], "deny")
        self.assertEqual(run(self.db, "guest", refund(1), "guest")[0], "deny")
        self.assertEqual(self.db.execute("SELECT count(*) FROM refunds").fetchone()[0], 0)

    def test_split(self):
        for i, (amount, expected) in enumerate([(7500,"allow"), (2501,"review"), (2500,"allow"), (1,"review")]):
            self.assertEqual(run(self.db, str(i), refund(amount))[0], expected)
        self.assertEqual(self.db.execute("SELECT SUM(amount) FROM refunds").fetchone()[0], 10000)

    def test_retry_and_conflict(self):
        for amount, expected in [(50,"allow"), (50,"replay"), (51,"deny")]:
            self.assertEqual(run(self.db, "same", refund(amount))[0], expected)
        self.assertEqual(self.db.execute("SELECT amount FROM refunds").fetchall(), [(50,)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM audit").fetchone()[0], 3)
