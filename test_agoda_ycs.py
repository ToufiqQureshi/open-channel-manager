import sqlite3
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs
from xml.etree import ElementTree as XML

from agoda_ycs import AgodaError
from channel_manager import agoda_sync, open_store, parser, run


class AgodaSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "sync.db"
        self.parser = parser()
        self.target = "hotel deluxe breakfast 2027-01-01 2027-01-03"
        self.env = patch.dict(
            "os.environ", {"AGODA_ACCESS_TOKEN": "test-token"}, clear=True
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.command("property hotel INR")
        self.command("room hotel deluxe")
        self.command("plan hotel deluxe breakfast")
        self.command("agoda-link hotel 12345")
        self.command("map hotel deluxe breakfast agoda-ycs 30 40")
        self.command("map hotel deluxe breakfast mmt MMT_ROOM MMT_RATE")
        self.command(f"rate {self.target} 2 450025")

    def command(self, command: str):
        args = self.parser.parse_args(["--db", str(self.db), *command.split()])
        if args.command.startswith("agoda-") and args.command != "agoda-link":
            return agoda_sync(args)
        with open_store(self.db) as db:
            return run(db, args)

    def remote_prices(self, amount: str, *, currency: str = "INR") -> bytes:
        result = XML.Element("result")
        hotels = XML.SubElement(result, "properties")
        for night in ("2027-01-01", "2027-01-02"):
            hotel = XML.SubElement(hotels, "property", id="12345", date=night)
            plan = XML.SubElement(hotel, "rates", rateplan_id="40", currency=currency)
            room = XML.SubElement(plan, "room", room_id="30")
            XML.SubElement(
                XML.SubElement(room, "prices"), "occupancy", person="2", price=amount
            )
        return XML.tostring(result)

    def test_push_and_fetch_are_scoped_and_only_confirmed_rates_are_cleared(
        self,
    ) -> None:
        self.assertEqual(self.command("flush"), {"delivered": 2})
        self.command("stock hotel deluxe 2027-01-01 2027-01-03 5")
        self.command(f"restrict {self.target} 0 2")
        self.assertEqual(self.command("flush"), {"delivered": 4})
        self.assertEqual(
            self.command("status hotel")["pending"],
            [{"channel": "agoda-ycs", "pending": 2}],
        )
        responses = [
            (200, b'<result TUID="abc12345"/>'),
            (200, self.remote_prices("4500.25")),
        ]
        with patch("agoda_ycs._post", side_effect=responses) as post:
            self.assertEqual(
                self.command(f"agoda-push {self.target} --apply"),
                {
                    "confirmed": 2,
                    "cleared": 2,
                    "reference": "abc12345",
                },
            )
        set_call, get_call = [call.args for call in post.call_args_list]
        self.assertEqual(set_call[0], "/api")
        self.assertEqual(set_call[2]["Authorization"], "Bearer test-token")
        sent = XML.fromstring(set_call[1])
        self.assertEqual(sent.get("type"), "10")
        self.assertEqual(sent.find("criteria").get("property_id"), "12345")
        updates = sent.findall("criteria/rate/update")
        self.assertEqual(
            [update.find("date_range").get("to") for update in updates],
            ["2027-01-01", "2027-01-02"],
        )
        self.assertEqual(
            updates[0].find("prices/normal/occupancy").attrib,
            {"person": "2", "price": "4500.25"},
        )
        read = XML.fromstring(get_call[1])
        self.assertEqual(read.get("type"), "11")
        self.assertEqual(
            read.find("criteria").attrib, {"from": "2027-01-01", "to": "2027-01-02"}
        )
        self.assertEqual(
            read.find("criteria/property").attrib,
            {"id": "12345", "room_id": "30", "rateplan_id": "40"},
        )
        self.assertEqual(self.command("status hotel")["pending"], [])
        self.assertEqual(self.command("inspect hotel agoda-ycs"), [])
        with patch("agoda_ycs._post", return_value=responses[-1]):
            fetched = self.command(f"agoda-fetch {self.target}")
        self.assertEqual(
            fetched["rates"][0],
            {"night": "2027-01-01", "guests": 2, "amount_minor": 450025},
        )

    def test_api_rejection_and_read_back_mismatch_keep_the_queue(self) -> None:
        with (
            patch(
                "agoda_ycs._post",
                return_value=(
                    207,
                    b'<result TUID="abc12345"><errors><error code="2201" description="remote-text"/></errors></result>',
                ),
            ),
            self.assertRaisesRegex(AgodaError, "HTTP 207, error codes 2201"),
        ):
            self.command(f"agoda-push {self.target} --apply")
        responses = [
            (200, b'<result TUID="abc12345"/>'),
            (200, self.remote_prices("4300.25")),
        ]
        with (
            patch("agoda_ycs._post", side_effect=responses),
            self.assertRaisesRegex(AgodaError, "Read-back differs"),
        ):
            self.command(f"agoda-push {self.target} --apply")
        self.assertEqual(self.command("status hotel")["pending"][0]["pending"], 2)

    def test_new_local_prices_are_preserved_during_delivery(self) -> None:
        responses = iter(
            [(200, b'<result TUID="abc12345"/>'), (200, self.remote_prices("4500.25"))]
        )

        def remote(
            path: str, body: bytes, headers: dict[str, str]
        ) -> tuple[int, bytes]:
            if XML.fromstring(body).get("type") == "10":
                self.command(f"rate {self.target} 2 460000")
            return next(responses)

        with patch("agoda_ycs._post", side_effect=remote):
            self.assertEqual(
                self.command(f"agoda-push {self.target} --apply")["cleared"], 0
            )
        self.assertEqual(self.command("status hotel")["pending"][0]["pending"], 2)

    def test_credentials_and_explicit_write_flag(self) -> None:
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            self.command(f"agoda-push {self.target}")
        responses = [
            (200, b'{"access_token": "new-token"}'),
            (200, self.remote_prices("4500.25")),
        ]
        with (
            patch.dict(
                "os.environ",
                {"AGODA_CLIENT_ID": "test-id", "AGODA_CLIENT_SECRET": "test-secret"},
                clear=True,
            ),
            patch("agoda_ycs._post", side_effect=responses) as post,
        ):
            self.command(f"agoda-fetch {self.target}")
        auth, api = [call.args for call in post.call_args_list]
        self.assertEqual(auth[0], "/token-based-authentication/v2/exchange")
        self.assertEqual(
            parse_qs(auth[1].decode())["grant_type"], ["client_credentials"]
        )
        self.assertEqual(api[2]["Authorization"], "Bearer new-token")

    def test_concurrent_push_is_blocked_without_network_calls(self) -> None:
        lock = sqlite3.connect(
            self.db.with_name(self.db.name + ".agoda-lock.db"), timeout=0
        )
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        with (
            patch("agoda_ycs._post") as post,
            self.assertRaisesRegex(AgodaError, "Another Agoda push"),
        ):
            self.command(f"agoda-push {self.target} --apply")
        post.assert_not_called()

    def test_catalog_reads_existing_products_with_long_rate_plan_ids(self) -> None:
        catalog = b"""<result>
            <property id="12345" name="Example" currency="INR">
              <rooms><room room_id="30" room_name="Deluxe"/></rooms>
              <rateplans><rateplan rateplan_id="3392615" rateplan_name="Breakfast" master_rate="0"/></rateplans>
              <products><product room_id="30" rateplan_id="3392615"/></products>
            </property>
        </result>"""
        with patch("agoda_ycs._post", return_value=(200, catalog)) as post:
            fetched = self.command("agoda-products hotel")
        request = XML.fromstring(post.call_args.args[1])
        self.assertEqual(request.get("type"), "5")
        self.assertEqual(request.find("criteria/property").get("id"), "12345")
        self.assertEqual(
            fetched["products"],
            [
                {
                    "room_id": "30",
                    "rate_plan_id": "3392615",
                    "room_name": "Deluxe",
                    "rate_plan_name": "Breakfast",
                    "independent_rate": True,
                }
            ],
        )

    def test_currency_and_date_validation(self) -> None:
        with (
            patch("agoda_ycs._post") as post,
            self.assertRaisesRegex(AgodaError, "1 to 31 nights"),
        ):
            self.command("agoda-fetch hotel deluxe breakfast 2027-01-01 2027-02-03")
        post.assert_not_called()
        with (
            patch(
                "agoda_ycs._post",
                return_value=(200, self.remote_prices("4500.25", currency="USD")),
            ),
            self.assertRaisesRegex(AgodaError, "currency differs"),
        ):
            self.command(f"agoda-fetch {self.target}")


if __name__ == "__main__":
    unittest.main()
