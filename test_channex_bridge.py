import json
from datetime import date, timedelta
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from channel_manager import parser
from channex_bridge import channex_sync

HOTEL = "10000000-0000-4000-8000-000000000001"
ROOM = "20000000-0000-4000-8000-000000000002"
PLAN = "30000000-0000-4000-8000-000000000003"
TASK = "40000000-0000-4000-8000-000000000004"


class ChannexBridgeTest(TestCase):
    def setUp(self) -> None:
        self.start = date.today() + timedelta(days=2)
        self.end = self.start + timedelta(days=2)
        self.dates = [self.start.isoformat(), self.end.isoformat()]
        self.last_night = (self.end - timedelta(days=1)).isoformat()
        key = patch.dict("os.environ", {"CHANNEX_API_KEY": "example-key"}, clear=True)
        key.start()
        self.addCleanup(key.stop)
        transport = patch("channex_bridge.HTTPSConnection")
        self.transport = transport.start()
        self.addCleanup(transport.stop)
        self.connection = self.transport.return_value

    def respond(self, *responses: tuple[int, object]) -> None:
        from unittest.mock import Mock

        self.connection.getresponse.side_effect = [
            Mock(status=status, read=Mock(return_value=json.dumps(body).encode()))
            for status, body in responses
        ]

    def plan(self, sell_mode: str = "per_room") -> dict:
        return {
            "data": {
                "id": PLAN,
                "attributes": {
                    "title": "Breakfast",
                    "currency": "INR",
                    "rate_mode": "manual",
                    "inherit_rate": False,
                    "sell_mode": sell_mode,
                    "options": [{"occupancy": 2}],
                },
                "relationships": {"property": {"data": {"id": HOTEL}}},
            }
        }

    def run_command(self, *args: str) -> dict:
        return channex_sync(parser().parse_args(args))

    def push(self, *args: str) -> dict:
        return self.run_command(
            "channex-push", PLAN, *self.dates, "4500.25", "--currency", "INR", *args
        )

    def test_catalog_discovers_single_hotel_and_rooms(self) -> None:
        self.respond(
            (
                200,
                {
                    "data": [
                        {
                            "id": HOTEL,
                            "attributes": {"title": "Demo", "currency": "INR"},
                        }
                    ]
                },
            ),
            (
                200,
                {
                    "data": [
                        {
                            "id": ROOM,
                            "attributes": {"title": "Deluxe", "property_id": HOTEL},
                        }
                    ]
                },
            ),
            (
                200,
                {
                    "data": [
                        {
                            "id": PLAN,
                            "attributes": {
                                "title": "Breakfast",
                                "room_type_id": ROOM,
                                "property_id": HOTEL,
                            },
                        }
                    ]
                },
            ),
        )
        self.assertEqual(
            self.run_command("channex-catalog")["rate_plans"][0]["room_name"], "Deluxe"
        )
        paths = [call.args[1] for call in self.connection.request.call_args_list]
        self.assertEqual(urlsplit(paths[0]).path, "/api/v1/properties/options")
        self.assertEqual(
            parse_qs(urlsplit(paths[1]).query)["filter[property_id]"], [HOTEL]
        )

    def test_rate_calendar_is_scoped_to_plan_and_end_date_is_exclusive(self) -> None:
        rates = {self.dates[0]: {"rate": "4500.25"}}
        self.respond(
            (200, self.plan()), (200, {"data": {PLAN: rates, ROOM: {"other": 1}}})
        )
        self.assertEqual(
            self.run_command("channex-rates", PLAN, *self.dates)["calendar"], rates
        )
        method, path, _, headers = self.connection.request.call_args.args
        query = parse_qs(urlsplit(path).query)
        self.assertEqual(method, "GET")
        self.assertEqual(query["filter[date][lte]"], [self.last_night])
        self.assertEqual(query["filter[property_id]"], [HOTEL])
        self.assertEqual(headers["user-api-key"], "example-key")
        self.transport.assert_called_with("staging.channex.io", timeout=20)

    def test_push_previews_without_post_and_reports_only_channex_acceptance(
        self,
    ) -> None:
        self.respond((200, self.plan()))
        preview = self.push()
        self.assertEqual(preview["status"], "preview")
        self.connection.request.assert_called_once()
        self.respond(
            (200, self.plan()),
            (
                200,
                {
                    "data": [{"id": TASK, "type": "task"}],
                    "meta": {"message": "Success", "warnings": []},
                },
            ),
        )
        result = self.push("--apply", "--environment", "production")
        self.assertEqual(result["status"], "accepted_by_channex")
        self.assertEqual(result["task_ids"], [TASK])
        method, path, body, _ = self.connection.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/v1/restrictions"))
        self.assertEqual(json.loads(body), {"values": [preview["update"]]})
        self.transport.assert_called_with("app.channex.io", timeout=20)

    def test_per_person_price_requires_configured_occupancy(self) -> None:
        self.respond((200, self.plan("per_person")), (200, self.plan("per_person")))
        with self.assertRaisesRegex(ValueError, "occupancy is not configured"):
            self.push("--occupancy", "3", "--apply")
        preview = self.push("--occupancy", "2")
        self.assertEqual(
            preview["update"]["rates"], [{"occupancy": 2, "rate": "4500.25"}]
        )
        self.assertTrue(
            all(
                call.args[0] == "GET" for call in self.connection.request.call_args_list
            )
        )

    def test_http_success_with_warnings_is_not_accepted(self) -> None:
        self.respond(
            (200, self.plan()),
            (
                200,
                {
                    "data": [{"id": TASK, "type": "task"}],
                    "meta": {"message": "Success", "warnings": [{"rate": "invalid"}]},
                },
            ),
        )
        with self.assertRaisesRegex(ValueError, "Check Property Tasks"):
            self.push("--apply")

    def test_redirect_does_not_forward_credentials(self) -> None:
        self.respond((302, {}))
        with self.assertRaisesRegex(ValueError, "HTTP 302"):
            self.run_command("channex-catalog")
        self.connection.request.assert_called_once()
