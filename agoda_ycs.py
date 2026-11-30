"""Agoda YCS supply API client for mapped room and rate-plan prices."""

import json
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode
from xml.etree import ElementTree as XML

CHANNEL = "agoda-ycs"
MAX_RESPONSE = 2_000_000
MINOR_DIGITS = {
    "INR": 2,
    "THB": 2,
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "SGD": 2,
    "AUD": 2,
    "JPY": 0,
}


class AgodaError(ValueError):
    """An Agoda operation failed or could not be confirmed."""


@dataclass(frozen=True)
class RateTarget:
    hotel: str
    room: str
    plan: str
    currency: str

    def __post_init__(self) -> None:
        validate_id(self.hotel, 20, "hotel")
        validate_id(self.room, 20, "room")
        # Agoda's published examples include rate-plan IDs longer than six digits.
        validate_id(self.plan, 20, "rate plan")
        if self.currency not in MINOR_DIGITS:
            raise AgodaError(
                f"Currency {self.currency} is unsupported by the Agoda adapter."
            )


@dataclass(frozen=True)
class NightlyPrice:
    night: date
    guests: int
    amount_minor: int


def validate_id(value: str, max_length: int, label: str) -> None:
    """Validate a numeric identifier issued by Agoda."""
    if not re.fullmatch(rf"[1-9][0-9]{{0,{max_length - 1}}}", value):
        raise AgodaError(
            f"Agoda {label} ID must be a positive number up to {max_length} digits."
        )


def _post(path: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    # Fixed TLS origin and direct transport keep credentials out of redirect URLs.
    connection = HTTPSConnection("supply.agoda.com", timeout=15)
    try:
        connection.request("POST", path, body, headers)
        response = connection.getresponse()
        content = response.read(MAX_RESPONSE + 1)
        if len(content) > MAX_RESPONSE:
            raise AgodaError("Agoda returned a response larger than expected.")
        return response.status, content
    except (HTTPException, OSError):
        raise AgodaError(
            "Agoda request failed. Check the connection before trying again."
        ) from None
    finally:
        connection.close()


def _request(operation: str) -> XML.Element:
    return XML.Element(
        "request", timestamp=str(time.time_ns() // 1_000_000), type=operation
    )


def _reference(value: str) -> str:
    return value if re.fullmatch(r"[0-9a-fA-F-]{8,64}", value) else ""


class AgodaClient:
    """Use an existing access token or exchange partner credentials once per invocation."""

    def __init__(self) -> None:
        self._token: str | None = os.environ.get("AGODA_ACCESS_TOKEN")

    def _access_token(self) -> str:
        if self._token is None:
            client_id = os.environ.get("AGODA_CLIENT_ID")
            secret = os.environ.get("AGODA_CLIENT_SECRET")
            if not client_id or not secret:
                raise AgodaError(
                    "Set AGODA_CLIENT_ID and AGODA_CLIENT_SECRET or AGODA_ACCESS_TOKEN."
                )
            status, body = _post(
                "/token-based-authentication/v2/exchange",
                urlencode(
                    {
                        "grant_type": "client_credentials",
                        "client_id": client_id,
                        "client_secret": secret,
                    }
                ).encode("ascii"),
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
            )
            if status != 200:
                raise AgodaError(
                    f"Agoda OAuth returned HTTP {status}. Check credentials and IP allowlisting."
                )
            try:
                data = json.loads(body)
            except ValueError:
                raise AgodaError("Agoda returned an invalid OAuth response.") from None
            token = data.get("access_token") if isinstance(data, dict) else None
            if not isinstance(token, str):
                raise AgodaError("Agoda did not return an access token.")
            self._token = token
        if not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", self._token):
            raise AgodaError("Agoda access token has an invalid format.")
        return self._token

    def _send(self, request: XML.Element) -> XML.Element:
        status, body = _post(
            "/api",
            XML.tostring(request, encoding="utf-8", xml_declaration=True),
            {
                "Authorization": f"Bearer {self._access_token()}",
                "Content-Type": "application/xml",
            },
        )
        try:
            xml = body.decode("utf-8")
            if "<!DOCTYPE" in xml:
                raise ValueError("Unexpected document type.")
            result = XML.fromstring(xml)
        except (ValueError, XML.ParseError):
            raise AgodaError(
                f"Agoda returned an unrecognized response (HTTP {status})."
            ) from None
        reference = _reference(result.get("TUID", ""))
        codes = sorted(
            {
                code
                for node in result.iter("error")
                if (code := node.get("code", "")).isdigit()
            }
        )
        if (
            status != 200
            or result.tag != "result"
            or result.find(".//errors") is not None
            or result.find(".//error") is not None
            or result.get("status", "success").lower() != "success"
        ):
            details = f", error codes {', '.join(codes)}" if codes else ""
            tracking = f", reference {reference}" if reference else ""
            raise AgodaError(
                f"Agoda did not confirm the request (HTTP {status}{details}{tracking})."
            )
        return result

    def products(self, hotel: str) -> dict[str, object]:
        """Read the existing room and rate-plan combinations for a linked hotel."""
        validate_id(hotel, 20, "hotel")
        request = _request("5")
        criteria = XML.SubElement(request, "criteria", language="EN")
        property_node = XML.SubElement(criteria, "property", id=hotel)
        XML.SubElement(property_node, "rooms")
        XML.SubElement(property_node, "rateplans")
        result = self._send(request)
        properties = [
            node for node in result.findall("property") if node.get("id") == hotel
        ]
        if len(properties) != 1:
            raise AgodaError("Agoda did not return the linked hotel's catalog.")
        property_node = properties[0]
        rooms = {
            node.get("room_id"): node for node in property_node.findall("rooms/room")
        }
        plans = {
            node.get("rateplan_id"): node
            for node in property_node.findall("rateplans/rateplan")
        }
        pairs = []
        for product in property_node.findall("products/product"):
            room_id, plan_id = product.get("room_id", ""), product.get(
                "rateplan_id", ""
            )
            validate_id(room_id, 20, "room")
            validate_id(plan_id, 20, "rate plan")
            room, plan = rooms.get(room_id), plans.get(plan_id)
            pairs.append(
                {
                    "room_id": room_id,
                    "rate_plan_id": plan_id,
                    "room_name": room.get("room_name") if room is not None else None,
                    "rate_plan_name": (
                        plan.get("rateplan_name") if plan is not None else None
                    ),
                    "independent_rate": (
                        plan.get("master_rate") == "0" if plan is not None else None
                    ),
                }
            )
        return {
            "hotel_id": hotel,
            "hotel_name": property_node.get("name"),
            "currency": property_node.get("currency"),
            "products": pairs,
        }

    def fetch(self, target: RateTarget, start: date, end: date) -> list[NightlyPrice]:
        """Read mapped base prices for a half-open range of up to 31 nights."""
        validate_range(start, end)
        request = _request("11")
        criteria = XML.SubElement(
            request,
            "criteria",
            {"from": start.isoformat(), "to": (end - timedelta(days=1)).isoformat()},
        )
        XML.SubElement(
            criteria,
            "property",
            id=target.hotel,
            room_id=target.room,
            rateplan_id=target.plan,
        )
        result = self._send(request)
        if result.find("properties") is None:
            raise AgodaError("Agoda did not return rate data.")
        prices: dict[tuple[date, int], NightlyPrice] = {}
        for hotel in result.findall("properties/property"):
            if hotel.get("id") != target.hotel:
                continue
            for rate in hotel.findall("rates"):
                if rate.get("rateplan_id") != target.plan:
                    continue
                for room in rate.findall("room"):
                    if room.get("room_id") != target.room:
                        continue
                    if rate.get("currency") != target.currency:
                        raise AgodaError(
                            "Agoda's property currency differs from the local property currency."
                        )
                    for item in room.findall("prices/occupancy"):
                        price = _parse_price(
                            hotel.get("date", ""), item, target.currency
                        )
                        key = (price.night, price.guests)
                        if key in prices or not start <= price.night < end:
                            raise AgodaError(
                                "Agoda returned duplicate or unexpected rate dates."
                            )
                        prices[key] = price
        return [prices[key] for key in sorted(prices)]

    def publish(self, target: RateTarget, prices: list[NightlyPrice]) -> str:
        """Send absolute nightly prices and return Agoda's tracking reference."""
        request = _request("10")
        criteria = XML.SubElement(request, "criteria", property_id=target.hotel)
        rates = XML.SubElement(criteria, "rate")
        by_date: dict[date, list[NightlyPrice]] = defaultdict(list)
        for price in prices:
            by_date[price.night].append(price)
        for night, nightly_prices in sorted(by_date.items()):
            update = XML.SubElement(
                rates, "update", room_id=target.room, rateplan_id=target.plan
            )
            XML.SubElement(
                update,
                "date_range",
                {"from": night.isoformat(), "to": night.isoformat()},
            )
            normal = XML.SubElement(
                XML.SubElement(update, "prices", currency=target.currency), "normal"
            )
            for price in sorted(nightly_prices, key=lambda rate: rate.guests):
                amount = Decimal(price.amount_minor).scaleb(
                    -MINOR_DIGITS[target.currency]
                )
                XML.SubElement(
                    normal,
                    "occupancy",
                    person=str(price.guests),
                    price=format(amount, "f"),
                )
        result = self._send(request)
        reference = _reference(result.get("TUID", ""))
        if not reference:
            raise AgodaError(
                "Agoda did not return a valid rate-update tracking reference."
            )
        return reference


def _parse_price(night: str, item: XML.Element, currency: str) -> NightlyPrice:
    person, value = item.get("person", ""), item.get("price", "")
    try:
        day = date.fromisoformat(night)
    except ValueError:
        raise AgodaError("Agoda returned an invalid rate date.") from None
    if not re.fullmatch(r"[1-9][0-9]{0,2}", person) or not re.fullmatch(
        r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value
    ):
        raise AgodaError("Agoda returned an invalid occupancy or price.")
    minor = Decimal(value).scaleb(MINOR_DIGITS[currency])
    if minor != minor.to_integral_value():
        raise AgodaError("Agoda returned fractional minor currency units.")
    return NightlyPrice(day, int(person), int(minor))


def validate_range(start: date, end: date) -> None:
    """Enforce Agoda's maximum read range."""
    if not 1 <= (end - start).days <= 31:
        raise AgodaError("Select a range of 1 to 31 nights. The end date is exclusive.")
