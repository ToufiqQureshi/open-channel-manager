# Open Channel Manager

A local-first, open-source hotel channel manager. Define rooms and rate plans, map them to OTA identifiers, and sync rates, availability, restrictions, and reservation revisions against a built-in simulator.

## Run it

Requires Python 3.11 or newer. There are no third-party Python dependencies. Each command reads and writes the same local SQLite database. Pass `--db PATH` before the command to use a different database.

```sh
python channel_manager.py --help
python channel_manager.py property demo INR
python channel_manager.py room demo deluxe
python channel_manager.py plan demo deluxe breakfast
python channel_manager.py map demo deluxe breakfast agoda AG_ROOM AG_RATE
python channel_manager.py map demo deluxe breakfast mmt MMT_ROOM MMT_RATE
python channel_manager.py stock demo deluxe 2027-01-01 2027-01-03 3
python channel_manager.py rate demo deluxe breakfast 2027-01-01 2027-01-03 2 450000
python channel_manager.py restrict demo deluxe breakfast 2027-01-01 2027-01-03 0 2
python channel_manager.py status demo
python channel_manager.py flush
python channel_manager.py inspect demo agoda
```

Here `450000` is ₹4,500.00 in minor currency units. Date ranges include the start date and exclude the end date. The two channel names and all OTA identifiers above are simulated.

Apply a two-night booking from Agoda, check MakeMyTrip's available inventory, and then cancel the booking with a higher revision.

```sh
python channel_manager.py booking demo agoda RES1 1 AG_ROOM AG_RATE 2027-01-01 2027-01-03 1
python channel_manager.py flush
python channel_manager.py inspect demo mmt
python channel_manager.py cancel demo agoda RES1 2
python channel_manager.py flush
python channel_manager.py inspect demo mmt
```

Both nights start with three available rooms, drop to two after the booking, and return to three after cancellation.

## Data and sync

- Inventory is shared by all rate plans and channels mapped to a room. Prices are set per date, rate plan, and occupancy. Restrictions support stop-sell and minimum stay on arrival.
- The database commits inventory or rate edits together with the outbound queue. Pending changes to the same OTA date and target are coalesced. Adding a mapping queues existing inventory and rates for it.
- A newer booking revision replaces the previous stay. Duplicate and older revisions are ignored. Oversold nights appear in `status`, while outbound availability stays at zero until stock is available.
- `flush` atomically delivers a batch to the simulator. Its default batch size is 500. Run it again or pass `--limit` for larger queues.

## Integration status

This release ships a CLI and simulator only. Live distribution requires an approved supply connectivity agreement specific to each OTA, a test property, and an adapter tested against that OTA's API. A network-backed publisher needs delivery acknowledgements, retries, throttling, and reconciliation. The simulator uses a local database transaction for delivery and does not model these network failure modes.

## Tests and license

```sh
python -m unittest -v
```

Released under the [MIT License](LICENSE).
