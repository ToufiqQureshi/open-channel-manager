"""Manage rates for hotels that already distribute through Channex."""

import json
import os
import re
from argparse import Namespace
from datetime import timedelta
from decimal import Decimal
from http.client import HTTPException, HTTPSConnection
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

COMMANDS = {"channex-catalog", "channex-rates", "channex-push"}
HOSTS = {"staging": "staging.channex.io", "production": "app.channex.io"}
MAX_RESPONSE = 8 * 1024 * 1024


class ChannexResponseError(ValueError):
    """The API returned an unexpected or incomplete response."""


def uuid(value: object) -> str:
    """Normalize a Channex resource identifier."""
    if not isinstance(value, str):
        raise ChannexResponseError("Expected a valid Channex resource UUID.")
    try:
        return str(UUID(value))
    except ValueError:
        raise ValueError("Expected a valid Channex resource UUID.") from None


def _object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ChannexResponseError(f"Channex returned an invalid {label}.")
    return value


def _list(value: object, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ChannexResponseError(f"Channex returned an invalid {label}.")
    return value


class ChannexClient:
    """Call the documented Channex API, keeping its user key on a fixed TLS origin."""

    def __init__(self, environment: str) -> None:
        self.host = HOSTS[environment]
        self.key = os.environ.get("CHANNEX_API_KEY", "")
        if not re.fullmatch(r"[!-~]{1,512}", self.key):
            raise ValueError(
                "Set CHANNEX_API_KEY to a valid property-scoped Channex user API key."
            )

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Make one API call. An uncertain write is left for the operator to verify."""
        url = "/api/v1/" + path + ("?" + urlencode(query) if query else "")
        headers = {"user-api-key": self.key, "Accept": "application/json"}
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = HTTPSConnection(self.host, timeout=20)
        try:
            connection.request(method, url, body, headers)
            response = connection.getresponse()
            status = response.status
            raw = response.read(MAX_RESPONSE + 1)
        except (OSError, HTTPException):
            if method == "POST":
                raise ValueError(
                    "Channex write status is unknown. Check Property Tasks before retrying."
                ) from None
            raise ValueError("Channex could not be reached.") from None
        finally:
            connection.close()
        if status in (401, 403):
            raise ValueError(
                f"Channex HTTP {status}. Check key access and staging/production selection."
            )
        if status == 429:
            raise ValueError(
                "Channex rate limit reached. Wait before making another request."
            )
        if not 200 <= status < 300:
            suffix = (
                " Check Property Tasks before retrying."
                if method == "POST" and status >= 500
                else ""
            )
            raise ValueError(f"Channex returned HTTP {status}.{suffix}")
        if len(raw) > MAX_RESPONSE:
            raise ValueError("Channex response exceeds the size limit.")
        try:
            result = _object(json.loads(raw), "JSON response")
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("Channex returned invalid JSON.") from None
        if result.get("errors"):
            raise ValueError(
                "Channex returned an API error. Check the target and Property Tasks."
            )
        return result

    def catalog(self, property_id: str | None) -> dict[str, Any]:
        """Get available properties and resolve room and rate-plan names for one hotel."""
        properties = self._options("properties")
        if property_id is None and len(properties) != 1:
            return {"properties": properties}
        selected = (
            properties[0]
            if property_id is None
            else next(
                (entry for entry in properties if entry["id"] == property_id),
                None,
            )
        )
        if selected is None:
            raise ValueError("This key cannot access the selected Channex property.")
        query = {"filter[property_id]": selected["id"]}
        rooms = self._options("room_types", query)
        plans = self._options("rate_plans", query)
        names = {room["id"]: room["title"] for room in rooms}
        for plan in plans:
            plan["room_name"] = names.get(plan["room_type_id"])
        return {"property": selected, "rooms": rooms, "rate_plans": plans}

    def _options(
        self, resource: str, query: dict[str, str] | None = None
    ) -> list[dict[str, Any]]:
        fields = {
            "properties": ("title", "currency"),
            "room_types": ("title",),
            "rate_plans": ("title", "room_type_id", "sell_mode"),
        }[resource]
        response = self.request("GET", f"{resource}/options", query=query)
        options = []
        for row in _list(response.get("data"), f"{resource} list"):
            row = _object(row, f"{resource} entry")
            attrs = _object(row.get("attributes"), f"{resource} attributes")
            if query and attrs.get("property_id") != query["filter[property_id]"]:
                raise ValueError(
                    "Channex returned an entry outside the selected property."
                )
            options.append(
                {
                    "id": uuid(row.get("id")),
                    **{field: attrs.get(field) for field in fields},
                }
            )
        return options

    def plan(self, rate_plan_id: str) -> tuple[str, dict[str, Any]]:
        response = self.request("GET", f"rate_plans/{rate_plan_id}")
        plan = _object(response.get("data"), "rate plan")
        if plan.get("id") != rate_plan_id:
            raise ValueError("Channex returned a different rate plan.")
        relations = _object(plan.get("relationships"), "rate plan relationships")
        property_relation = _object(relations.get("property"), "property relationship")
        property_data = _object(property_relation.get("data"), "rate plan property")
        return uuid(property_data.get("id")), _object(
            plan.get("attributes"), "rate plan attributes"
        )


def channex_sync(args: Namespace) -> dict[str, Any]:
    """List mappings, read a rate calendar, or preview and submit a rate update."""
    client = ChannexClient(args.environment)
    if args.command == "channex-catalog":
        return client.catalog(uuid(args.property_id) if args.property_id else None)

    if not 1 <= (args.end - args.start).days <= 31:
        raise ValueError(
            "Select a date range of 1 to 31 nights. The end date is exclusive."
        )
    rate_plan_id = uuid(args.rate_plan_id)
    property_id, plan = client.plan(rate_plan_id)
    start = args.start.isoformat()
    last_night = (args.end - timedelta(days=1)).isoformat()
    context = {
        "environment": args.environment,
        "property_id": property_id,
        "rate_plan_id": rate_plan_id,
        "rate_plan": plan.get("title"),
        "currency": plan.get("currency"),
    }
    if args.command == "channex-rates":
        result = client.request(
            "GET",
            "restrictions",
            query={
                "filter[property_id]": property_id,
                "filter[date][gte]": start,
                "filter[date][lte]": last_night,
                "filter[restrictions]": "rate",
            },
        )
        data = _object(result.get("data"), "rate calendar")
        return {
            **context,
            "calendar": _object(data.get(rate_plan_id, {}), "selected rate calendar"),
        }

    if args.currency != plan.get("currency"):
        raise ValueError(
            "The supplied currency must match the selected Channex rate plan."
        )
    if plan.get("rate_mode") != "manual" or plan.get("inherit_rate") is not False:
        raise ValueError("Select an independent manual rate plan.")
    amount = args.amount
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,4})?", amount) or Decimal(amount) <= 0:
        raise ValueError(
            "Use a positive decimal price in major currency units, for example 4500.00."
        )
    change: dict[str, Any] = {
        "property_id": property_id,
        "rate_plan_id": rate_plan_id,
        "date_from": start,
        "date_to": last_night,
    }
    if plan.get("sell_mode") == "per_room" and args.occupancy is None:
        change["rate"] = amount
    elif plan.get("sell_mode") == "per_person" and args.occupancy is not None:
        options = _list(plan.get("options"), "occupancy list")
        if not any(
            isinstance(option, dict) and option.get("occupancy") == args.occupancy
            for option in options
        ):
            raise ValueError(
                "That occupancy is not configured on this Channex rate plan."
            )
        change["rates"] = [{"occupancy": args.occupancy, "rate": amount}]
    else:
        raise ValueError("Specify --occupancy only for a per-person Channex rate plan.")

    if not args.apply:
        return {**context, "status": "preview", "update": change}
    result = client.request("POST", "restrictions", payload={"values": [change]})
    meta = _object(result.get("meta"), "task metadata")
    tasks = _list(result.get("data"), "task list")
    if meta.get("warnings") or not tasks or meta.get("message") != "Success":
        raise ValueError(
            "Channex did not confirm a clean submission. Check Property Tasks before retrying."
        )
    task_ids = []
    for row in tasks:
        task = _object(row, "update task")
        if task.get("type") != "task":
            raise ValueError(
                "Channex returned an unexpected update result. Check Property Tasks."
            )
        task_ids.append(uuid(task.get("id")))
    return {**context, "status": "accepted_by_channex", "task_ids": task_ids}
