"""A local, persistent hotel channel manager with simulated OTA delivery."""

import argparse
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

from agoda_ycs import CHANNEL as AGODA_CHANNEL
from agoda_ycs import (
    AgodaClient,
    AgodaError,
    NightlyPrice,
    RateTarget,
    validate_id,
    validate_range,
)
from channex_bridge import COMMANDS as CHANNEX_COMMANDS
from channex_bridge import HOSTS as CHANNEX_HOSTS
from channex_bridge import channex_sync

SCHEMA = """
CREATE TABLE IF NOT EXISTS properties (
    id TEXT PRIMARY KEY, currency TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rooms (
    property_id TEXT REFERENCES properties(id), id TEXT,
    PRIMARY KEY (property_id, id)
);
CREATE TABLE IF NOT EXISTS plans (
    property_id TEXT, room_id TEXT, id TEXT,
    PRIMARY KEY (property_id, room_id, id),
    FOREIGN KEY (property_id, room_id) REFERENCES rooms(property_id, id)
);
CREATE TABLE IF NOT EXISTS mappings (
    property_id TEXT, room_id TEXT, plan_id TEXT, channel TEXT,
    ota_room TEXT NOT NULL, ota_plan TEXT NOT NULL,
    PRIMARY KEY (property_id, room_id, plan_id, channel),
    UNIQUE (property_id, channel, ota_room, ota_plan),
    FOREIGN KEY (property_id, room_id, plan_id) REFERENCES plans(property_id, room_id, id)
);
CREATE TABLE IF NOT EXISTS stock (
    property_id TEXT, room_id TEXT, night TEXT,
    capacity INTEGER NOT NULL DEFAULT 0 CHECK (capacity >= 0),
    booked INTEGER NOT NULL DEFAULT 0 CHECK (booked >= 0),
    PRIMARY KEY (property_id, room_id, night),
    FOREIGN KEY (property_id, room_id) REFERENCES rooms(property_id, id)
);
CREATE TABLE IF NOT EXISTS rates (
    property_id TEXT, room_id TEXT, plan_id TEXT, night TEXT, guests INTEGER,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    PRIMARY KEY (property_id, room_id, plan_id, night, guests),
    FOREIGN KEY (property_id, room_id, plan_id) REFERENCES plans(property_id, room_id, id)
);
CREATE TABLE IF NOT EXISTS restrictions (
    property_id TEXT, room_id TEXT, plan_id TEXT, night TEXT,
    stop_sell INTEGER NOT NULL CHECK (stop_sell IN (0, 1)),
    min_stay INTEGER NOT NULL CHECK (min_stay >= 1),
    PRIMARY KEY (property_id, room_id, plan_id, night),
    FOREIGN KEY (property_id, room_id, plan_id) REFERENCES plans(property_id, room_id, id)
);
CREATE TABLE IF NOT EXISTS bookings (
    property_id TEXT REFERENCES properties(id), channel TEXT, id TEXT,
    revision INTEGER NOT NULL, room_id TEXT, arrival TEXT, departure TEXT, units INTEGER,
    PRIMARY KEY (property_id, channel, id),
    FOREIGN KEY (property_id, room_id) REFERENCES rooms(property_id, id),
    CHECK ((room_id IS NULL AND arrival IS NULL AND departure IS NULL AND units IS NULL)
        OR (room_id IS NOT NULL AND arrival IS NOT NULL AND departure IS NOT NULL AND units > 0))
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, property_id TEXT NOT NULL, channel TEXT NOT NULL,
    target TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE (property_id, channel, target)
);
CREATE TABLE IF NOT EXISTS simulated_ota (
    property_id TEXT, channel TEXT, target TEXT, payload TEXT NOT NULL,
    PRIMARY KEY (property_id, channel, target)
);
CREATE TABLE IF NOT EXISTS agoda_links (
    property_id TEXT PRIMARY KEY NOT NULL REFERENCES properties(id),
    hotel_id TEXT UNIQUE NOT NULL
);
"""


@contextmanager
def open_store(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        with db:
            yield db
    finally:
        db.close()


def encode(value):
    return json.dumps(value, separators=(",", ":"))


def queue(db, property_id, channel, target, payload):
    db.execute(
        """INSERT INTO outbox(property_id, channel, target, payload) VALUES (?, ?, ?, ?)
        ON CONFLICT(property_id, channel, target) DO UPDATE SET payload = excluded.payload""",
        (property_id, channel, encode(target), encode(payload)),
    )


def queue_stock(db, property_id, room_id, night):
    stock = db.execute(
        "SELECT capacity, booked FROM stock WHERE property_id = ? AND room_id = ? AND night = ?",
        (property_id, room_id, night),
    ).fetchone()
    for mapping in db.execute(
        """SELECT DISTINCT channel, ota_room FROM mappings
        WHERE property_id = ? AND room_id = ? AND channel <> ?""",
        (property_id, room_id, AGODA_CHANNEL),
    ):
        queue(db, property_id, mapping["channel"], ["availability", mapping["ota_room"], night], {
            "kind": "availability", "room": mapping["ota_room"], "date": night,
            "available": max(0, stock["capacity"] - stock["booked"]),
        })


def queue_rate(db, property_id, room_id, plan_id, night, guests, amount):
    for mapping in db.execute(
        """SELECT m.channel, m.ota_room, m.ota_plan, p.currency
        FROM mappings m JOIN properties p ON p.id = m.property_id
        WHERE m.property_id = ? AND m.room_id = ? AND m.plan_id = ?""",
        (property_id, room_id, plan_id),
    ):
        queue(
            db, property_id, mapping["channel"],
            ["rate", mapping["ota_room"], mapping["ota_plan"], night, guests],
            {
                "kind": "rate", "room": mapping["ota_room"], "plan": mapping["ota_plan"],
                "date": night, "guests": guests, "amount_minor": amount, "currency": mapping["currency"],
            },
        )


def queue_restrictions(db, property_id, room_id, plan_id, night, stop_sell, min_stay):
    for mapping in db.execute(
        """SELECT channel, ota_room, ota_plan FROM mappings
        WHERE property_id = ? AND room_id = ? AND plan_id = ? AND channel <> ?""",
        (property_id, room_id, plan_id, AGODA_CHANNEL),
    ):
        queue(
            db, property_id, mapping["channel"],
            ["restrictions", mapping["ota_room"], mapping["ota_plan"], night],
            {
                "kind": "restrictions", "room": mapping["ota_room"], "plan": mapping["ota_plan"],
                "date": night, "stop_sell": bool(stop_sell), "min_stay_arrival": min_stay,
            },
        )


def add_mapping(db, args):
    if args.channel == AGODA_CHANNEL:
        validate_id(args.ota_room, 20, "room")
        validate_id(args.ota_plan, 20, "rate plan")
        if not db.execute("SELECT 1 FROM agoda_links WHERE property_id = ?", (args.property,)).fetchone():
            raise AgodaError("Run agoda-link for this property before adding an Agoda mapping.")
    conflict = db.execute(
        """SELECT 1 FROM mappings WHERE property_id = ? AND channel = ?
        AND ((room_id = ? AND ota_room <> ?) OR (room_id <> ? AND ota_room = ?))""",
        (args.property, args.channel, args.room, args.ota_room, args.room, args.ota_room),
    ).fetchone()
    if conflict:
        raise ValueError("A room must map to exactly one matching room per channel.")
    db.execute("INSERT INTO mappings VALUES (?, ?, ?, ?, ?, ?)", (
        args.property, args.room, args.plan, args.channel, args.ota_room, args.ota_plan,
    ))
    for row in db.execute(
        "SELECT night FROM stock WHERE property_id = ? AND room_id = ?", (args.property, args.room),
    ):
        queue_stock(db, args.property, args.room, row["night"])
    for row in db.execute(
        "SELECT night, guests, amount FROM rates WHERE property_id = ? AND room_id = ? AND plan_id = ?",
        (args.property, args.room, args.plan),
    ):
        queue_rate(db, args.property, args.room, args.plan, row["night"], row["guests"], row["amount"])
    for row in db.execute(
        "SELECT night, stop_sell, min_stay FROM restrictions WHERE property_id = ? AND room_id = ? AND plan_id = ?",
        (args.property, args.room, args.plan),
    ):
        queue_restrictions(db, args.property, args.room, args.plan, row["night"], row["stop_sell"], row["min_stay"])


def nights(arrival, departure):
    length = (departure - arrival).days
    if not 1 <= length <= 730:
        raise ValueError("The end date must be 1 to 730 nights after the start date.")
    return [(arrival + timedelta(days=offset)).isoformat() for offset in range(length)]


def set_stock(db, args):
    for night in nights(args.start, args.end):
        db.execute(
            """INSERT INTO stock(property_id, room_id, night, capacity) VALUES (?, ?, ?, ?)
            ON CONFLICT(property_id, room_id, night) DO UPDATE SET capacity = excluded.capacity""",
            (args.property, args.room, night, args.capacity),
        )
        queue_stock(db, args.property, args.room, night)


def set_rates(db, args):
    for night in nights(args.start, args.end):
        db.execute(
            """INSERT INTO rates VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(property_id, room_id, plan_id, night, guests)
            DO UPDATE SET amount = excluded.amount""",
            (args.property, args.room, args.plan, night, args.guests, args.amount_minor),
        )
        queue_rate(db, args.property, args.room, args.plan, night, args.guests, args.amount_minor)


def set_restrictions(db, args):
    for night in nights(args.start, args.end):
        db.execute(
            """INSERT INTO restrictions VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(property_id, room_id, plan_id, night)
            DO UPDATE SET stop_sell = excluded.stop_sell, min_stay = excluded.min_stay""",
            (args.property, args.room, args.plan, night, args.stop_sell, args.min_stay),
        )
        queue_restrictions(db, args.property, args.room, args.plan, night, args.stop_sell, args.min_stay)


def record_booking(db, args):
    identity = (args.property, args.channel, args.booking)
    previous = db.execute(
        "SELECT * FROM bookings WHERE property_id = ? AND channel = ? AND id = ?", identity,
    ).fetchone()
    if previous and args.revision <= previous["revision"]:
        return {"applied": False, "current_revision": previous["revision"]}

    active = args.command == "booking"
    room = arrival = departure = units = None
    if active:
        mapping = db.execute(
            """SELECT room_id FROM mappings
            WHERE property_id = ? AND channel = ? AND ota_room = ? AND ota_plan = ?""",
            (args.property, args.channel, args.ota_room, args.ota_plan),
        ).fetchone()
        if mapping is None:
            raise ValueError("The reservation's OTA room and rate plan need a mapping.")
        room = mapping["room_id"]
        arrival, departure, units = args.start.isoformat(), args.end.isoformat(), args.units
    elif previous is None and not db.execute(
        "SELECT 1 FROM mappings WHERE property_id = ? AND channel = ? LIMIT 1",
        (args.property, args.channel),
    ).fetchone():
        raise ValueError("The cancellation's OTA needs a mapping.")

    delta = {}
    if previous and previous["room_id"] is not None:
        for night in nights(date.fromisoformat(previous["arrival"]), date.fromisoformat(previous["departure"])):
            delta[previous["room_id"], night] = -previous["units"]
    if active:
        for night in nights(args.start, args.end):
            key = (room, night)
            delta[key] = delta.get(key, 0) + units
    for (room_id, night), change in delta.items():
        if change == 0:
            continue
        key = (args.property, room_id, night)
        if change > 0:
            db.execute(
                """INSERT INTO stock(property_id, room_id, night, booked) VALUES (?, ?, ?, ?)
                ON CONFLICT(property_id, room_id, night) DO UPDATE SET booked = booked + excluded.booked""",
                (*key, change),
            )
        else:
            db.execute(
                "UPDATE stock SET booked = booked + ? WHERE property_id = ? AND room_id = ? AND night = ?",
                (change, *key),
            )
        queue_stock(db, *key)

    db.execute(
        """INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(property_id, channel, id) DO UPDATE SET revision = excluded.revision,
        room_id = excluded.room_id, arrival = excluded.arrival, departure = excluded.departure,
        units = excluded.units""",
        (*identity, args.revision, room, arrival, departure, units),
    )
    return {"applied": True, "current_revision": args.revision}


def flush(db, limit):
    # The simulator shares this transaction, so a crash cannot lose a queued delivery.
    jobs = db.execute(
        "SELECT * FROM outbox WHERE channel <> ? ORDER BY id LIMIT ?", (AGODA_CHANNEL, limit),
    ).fetchall()
    for job in jobs:
        db.execute(
            """INSERT INTO simulated_ota VALUES (?, ?, ?, ?)
            ON CONFLICT(property_id, channel, target) DO UPDATE SET payload = excluded.payload""",
            (job["property_id"], job["channel"], job["target"], job["payload"]),
        )
        db.execute("DELETE FROM outbox WHERE id = ?", (job["id"],))
    return {"delivered": len(jobs)}


def agoda_target(db: sqlite3.Connection, args: argparse.Namespace) -> RateTarget:
    """Resolve the connected hotel and the selected local plan's remote IDs."""
    row = db.execute(
        """SELECT a.hotel_id, m.ota_room, m.ota_plan, p.currency
        FROM mappings m JOIN properties p ON p.id = m.property_id
        JOIN agoda_links a ON a.property_id = m.property_id
        WHERE m.property_id = ? AND m.room_id = ? AND m.plan_id = ? AND m.channel = ?""",
        (args.property, args.room, args.plan, AGODA_CHANNEL),
    ).fetchone()
    if row is None:
        raise AgodaError("Link the Agoda property and map this room and rate plan first.")
    return RateTarget(row["hotel_id"], row["ota_room"], row["ota_plan"], row["currency"])


def agoda_sync(args: argparse.Namespace) -> dict[str, object]:
    """Fetch remote rates or send and confirm queued prices for a single mapping."""
    client = AgodaClient()
    if args.command == "agoda-products":
        with open_store(args.db) as db:
            row = db.execute("SELECT hotel_id FROM agoda_links WHERE property_id = ?", (args.property,)).fetchone()
        if row is None:
            raise AgodaError("Run agoda-link for this property before fetching its catalog.")
        return client.products(row["hotel_id"])

    validate_range(args.start, args.end)
    if args.command == "agoda-fetch":
        with open_store(args.db) as db:
            target = agoda_target(db, args)
        return {
            "hotel_id": target.hotel, "currency": target.currency,
            "rates": [{**asdict(price), "night": price.night.isoformat()}
                      for price in client.fetch(target, args.start, args.end)],
        }

    # shortcut: serialize live pushes per database, shard by hotel when adding workers.
    # This lock lives outside the inventory database so network calls never block local edits.
    store_path = args.db.resolve()
    lock_path = store_path.with_name(store_path.name + ".agoda-lock.db")
    lock = sqlite3.connect(lock_path, timeout=0)
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise AgodaError("Another Agoda push is running for this database.") from None
            raise
        with open_store(args.db) as db:
            target = agoda_target(db, args)
            jobs = db.execute(
                """SELECT id, payload FROM outbox WHERE property_id = ? AND channel = ?
                AND json_extract(target, '$[0]') = 'rate'
                AND json_extract(target, '$[1]') = ? AND json_extract(target, '$[2]') = ?
                AND json_extract(target, '$[3]') >= ? AND json_extract(target, '$[3]') < ?
                ORDER BY id""",
                (args.property, AGODA_CHANNEL, target.room, target.plan,
                 args.start.isoformat(), args.end.isoformat()),
            ).fetchall()
        prices = []
        for job in jobs:
            payload = json.loads(job["payload"])
            prices.append(NightlyPrice(date.fromisoformat(payload["date"]), payload["guests"], payload["amount_minor"]))
        if not prices:
            return {"confirmed": 0, "cleared": 0}
        reference = client.publish(target, prices)
        try:
            current = set(client.fetch(target, args.start, args.end))
        except AgodaError as exc:
            raise AgodaError(f"Agoda reference {reference}. Read-back failed; prices remain queued. {exc}") from None
        if not set(prices).issubset(current):
            raise AgodaError(f"Agoda reference {reference}. Read-back differs; prices remain queued.")
        with open_store(args.db) as db:
            cleared = db.executemany("DELETE FROM outbox WHERE id = ? AND payload = ?", (
                (job["id"], job["payload"]) for job in jobs
            )).rowcount
        return {"confirmed": len(prices), "cleared": cleared, "reference": reference}
    finally:
        lock.close()


def run(db, args):
    match args.command:
        case "property":
            db.execute("INSERT INTO properties VALUES (?, ?)", (args.property, args.currency))
        case "room":
            db.execute("INSERT INTO rooms VALUES (?, ?)", (args.property, args.room))
        case "plan":
            db.execute("INSERT INTO plans VALUES (?, ?, ?)", (args.property, args.room, args.plan))
        case "map":
            add_mapping(db, args)
        case "agoda-link":
            validate_id(args.hotel, 20, "hotel")
            db.execute("INSERT INTO agoda_links VALUES (?, ?)", (args.property, args.hotel))
        case "stock":
            set_stock(db, args)
        case "rate":
            set_rates(db, args)
        case "restrict":
            set_restrictions(db, args)
        case "booking" | "cancel":
            return record_booking(db, args)
        case "flush":
            return flush(db, args.limit)
        case "inspect":
            rows = db.execute(
                """SELECT payload FROM simulated_ota WHERE property_id = ? AND channel = ?
                ORDER BY target""", (args.property, args.channel),
            )
            return [json.loads(row["payload"]) for row in rows]
        case "status":
            pending = db.execute(
                """SELECT channel, count(*) AS pending FROM outbox
                WHERE property_id = ? GROUP BY channel ORDER BY channel""", (args.property,),
            )
            oversold = db.execute(
                """SELECT room_id, night, capacity, booked FROM stock
                WHERE property_id = ? AND booked > capacity ORDER BY night, room_id""", (args.property,),
            )
            return {"pending": [dict(row) for row in pending], "oversold": [dict(row) for row in oversold]}
    return {"ok": True}


def identifier(value):
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value):
        raise argparse.ArgumentTypeError("Use 1–128 letters, digits, underscores, hyphens, periods, or colons.")
    return value


def calendar_date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use YYYY-MM-DD.")


def currency(value):
    if not re.fullmatch(r"[A-Z]{3}", value):
        raise argparse.ArgumentTypeError("Use a three-letter uppercase currency code.")
    return value


def number(minimum, maximum):
    def parse(value):
        try:
            parsed = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("Use an integer.") from exc
        if not minimum <= parsed <= maximum:
            raise argparse.ArgumentTypeError(f"Use a number from {minimum} to {maximum}.")
        return parsed
    return parse


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=Path("channel-manager.db"))
    commands = cli.add_subparsers(dest="command", required=True)
    definitions = {
        "property": ("Add a property", "property currency"),
        "room": ("Add a room type", "property room"),
        "plan": ("Add a room's rate plan", "property room plan"),
        "map": ("Map the room and plan to a simulated OTA", "property room plan channel ota_room ota_plan"),
        "stock": ("Set total capacity for a date range", "property room start end capacity"),
        "rate": ("Set price for an occupancy and date range", "property room plan start end guests amount_minor"),
        "restrict": ("Set stop-sell and minimum stay on arrival", "property room plan start end stop_sell min_stay"),
        "booking": ("Apply a new or amended OTA reservation", "property channel booking revision ota_room ota_plan start end units"),
        "cancel": ("Apply an OTA cancellation", "property channel booking revision"),
        "flush": ("Deliver pending changes to the OTA simulator", ""),
        "inspect": ("Read delivered simulated OTA state", "property channel"),
        "status": ("Show pending updates and oversold nights", "property"),
        "agoda-link": ("Associate an existing Agoda Hotel ID with this property", "property hotel"),
        "agoda-products": ("List the linked Agoda hotel's existing rooms and rate plans", "property"),
        "agoda-fetch": ("Read current prices for a mapped Agoda room and rate plan", "property room plan start end"),
        "agoda-push": ("Send queued prices to Agoda and confirm them with a read-back", "property room plan start end"),
        "channex-catalog": ("Discover properties, room types and rate plans in Channex", ""),
        "channex-rates": ("Read rates from an existing Channex rate plan", "rate_plan_id start end"),
        "channex-push": ("Preview or submit a rate change via Channex", "rate_plan_id start end amount"),
    }
    types = {
        "currency": currency, "start": calendar_date, "end": calendar_date,
        "capacity": number(0, 100_000), "amount_minor": number(0, 10**12),
        "guests": number(1, 100), "units": number(1, 100_000), "revision": number(1, 2**63 - 1),
        "stop_sell": number(0, 1), "min_stay": number(1, 730),
    }
    for name, (help_text, fields) in definitions.items():
        command = commands.add_parser(name, help=help_text)
        for field in fields.split():
            command.add_argument(field, type=types.get(field, identifier))
        if name == "flush":
            command.add_argument("--limit", type=number(1, 10_000), default=500)
        if name == "agoda-push":
            command.add_argument("--apply", action="store_true", required=True, help="Allow updates to the live Agoda listing")
        if name in CHANNEX_COMMANDS:
            command.add_argument("--environment", choices=CHANNEX_HOSTS, default="staging")
        if name == "channex-catalog":
            command.add_argument("--property-id", help="Select a property if your API key can see several hotels")
        if name == "channex-push":
            command.add_argument("--currency", type=currency, required=True)
            command.add_argument("--occupancy", type=number(1, 100), help="Guests for per-person rate plans")
            command.add_argument("--apply", action="store_true", help="Submit the update to Channex")
    return cli


def main():
    args = parser().parse_args()
    try:
        if args.command in CHANNEX_COMMANDS:
            result = channex_sync(args)
        elif args.command in ("agoda-products", "agoda-fetch", "agoda-push"):
            result = agoda_sync(args)
        else:
            with open_store(args.db) as db:
                result = run(db, args)
    except (ValueError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
