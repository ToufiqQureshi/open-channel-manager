from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from channel_manager import open_store, parser, run


class ChannelManagerTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.db"
        self.cli = parser()
        self.command("property hotel INR")
        self.command("room hotel deluxe")
        self.command("plan hotel deluxe breakfast")
        self.command("map hotel deluxe breakfast agoda AG_ROOM AG_RATE")
        self.command("map hotel deluxe breakfast mmt MMT_ROOM MMT_RATE")

    def command(self, command):
        with open_store(self.path) as db:
            return run(db, self.cli.parse_args(command.split()))

    def available(self, channel):
        return [row["available"] for row in self.command(f"inspect hotel {channel}")
                if row["kind"] == "availability"]

    def test_rate_fanout_coalesces_and_seeds_new_mappings(self):
        self.command("rate hotel deluxe breakfast 2027-01-01 2027-01-02 2 450000")
        self.command("rate hotel deluxe breakfast 2027-01-01 2027-01-02 2 500000")
        self.command("restrict hotel deluxe breakfast 2027-01-01 2027-01-02 1 2")
        self.command("map hotel deluxe breakfast expedia EX_ROOM EX_RATE")
        self.assertEqual(self.command("flush"), {"delivered": 6})
        for channel, remote_plan in [("agoda", "AG_RATE"), ("mmt", "MMT_RATE"), ("expedia", "EX_RATE")]:
            rate, restrictions = self.command(f"inspect hotel {channel}")
            self.assertEqual((rate["plan"], rate["amount_minor"], rate["guests"]), (remote_plan, 500000, 2))
            self.assertTrue(restrictions["stop_sell"])
            self.assertEqual(restrictions["min_stay_arrival"], 2)
        self.assertEqual(self.command("flush"), {"delivered": 0})

    def test_booking_revisions_and_inventory_fanout(self):
        self.command("stock hotel deluxe 2027-01-01 2027-01-03 3")
        first = "booking hotel agoda A1 1 AG_ROOM AG_RATE 2027-01-01 2027-01-03 1"
        self.assertTrue(self.command(first)["applied"])
        self.assertFalse(self.command(first)["applied"])
        self.command("flush")
        self.assertEqual(self.available("mmt"), [2, 2])
        self.command("booking hotel agoda A1 2 AG_ROOM AG_RATE 2027-01-02 2027-01-03 4")
        self.command("flush")
        self.assertEqual(self.available("mmt"), [3, 0])
        self.assertEqual(self.command("status hotel")["oversold"][0]["booked"], 4)
        self.command("cancel hotel agoda A1 3")
        self.assertFalse(self.command(first)["applied"])
        self.command("flush")
        self.assertEqual(self.available("agoda"), [3, 3])
        self.assertEqual(self.available("mmt"), [3, 3])
        self.assertEqual(self.command("status hotel")["oversold"], [])

    def test_cancellation_tombstone_and_invalid_mapping(self):
        self.command("cancel hotel agoda A2 2")
        late = "booking hotel agoda A2 1 AG_ROOM AG_RATE 2027-01-01 2027-01-02 1"
        self.assertFalse(self.command(late)["applied"])
        with self.assertRaisesRegex(ValueError, "need a mapping"):
            self.command("booking hotel agoda A3 1 WRONG AG_RATE 2027-01-01 2027-01-02 1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.command("rate hotel deluxe wrong 2027-01-01 2027-01-02 2 100")
        self.assertEqual(self.command("flush"), {"delivered": 0})

    def test_two_properties_can_use_the_same_ota_codes(self):
        self.command("property other INR")
        self.command("room other deluxe")
        self.command("plan other deluxe breakfast")
        self.command("map other deluxe breakfast agoda AG_ROOM AG_RATE")
        self.command("stock hotel deluxe 2027-01-01 2027-01-02 5")
        self.command("stock other deluxe 2027-01-01 2027-01-02 2")
        self.command("booking hotel agoda A1 1 AG_ROOM AG_RATE 2027-01-01 2027-01-02 1")
        self.command("flush")
        self.assertEqual(self.available("agoda"), [4])
        self.assertEqual(self.command("inspect other agoda")[0]["available"], 2)


if __name__ == "__main__":
    unittest.main()
