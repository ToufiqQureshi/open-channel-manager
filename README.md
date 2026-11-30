# Open Channel Manager

A local-first, open-source hotel channel manager. Define rooms and rate plans, map them to OTA identifiers, and sync rates, availability, restrictions, and reservation revisions against a built-in simulator. Hotels with Agoda YCS supply access can also read and update prices for their existing listings.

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

## Manage an existing Agoda listing

Authorize your Agoda property for the connectivity partner credentials and allowlist the outbound IP in YCS. The application uses the official Agoda Supply API at `supply.agoda.com`. Supply credentials and property entitlement come from Agoda. [Property setup](https://developer.agoda.com/supply/docs/connecting-to-a-property) · [OAuth setup](https://developer.agoda.com/supply/docs/authentication-2025)

Provide `AGODA_CLIENT_ID` and `AGODA_CLIENT_SECRET` using environment variables or a secret manager. For repeated CLI calls, provide an existing, unexpired `AGODA_ACCESS_TOKEN` to reuse the token within Agoda's rate limits. Credentials are never stored in the database or passed on the command line. Each command uses the credentials from its current environment.

Create the local property, room, and rate plan as above, then substitute your own authorized numeric Agoda Hotel ID below. Use `agoda-products` to confirm the hotel name and find the room and rate-plan IDs. Select an independent rate plan for updates, since Agoda manages derived plans from their parent. Use a date range for your pilot.

```sh
python channel_manager.py agoda-link demo 12345
python channel_manager.py agoda-products demo
python channel_manager.py map demo deluxe breakfast agoda-ycs 30 40
python channel_manager.py agoda-fetch demo deluxe breakfast 2027-01-01 2027-01-03
python channel_manager.py rate demo deluxe breakfast 2027-01-01 2027-01-03 2 450000
python channel_manager.py agoda-push demo deluxe breakfast 2027-01-01 2027-01-03 --apply
```

`agoda-fetch` reads the remote base rate per date and occupancy without changing the local calendar. `agoda-push` applies queued prices to the mapped listing and clears them after a matching Agoda read-back. Check `status` for pending prices and use the Agoda reference to investigate a failed or mismatched read-back. Review the remote rates before retrying an unconfirmed write. Ranges are limited to 31 nights. Supported currencies are INR, THB, USD, EUR, GBP, SGD, AUD and JPY. [Agoda rates API](https://developer.agoda.com/supply/docs/availability-and-rates)

## Integration status

- **Agoda YCS** — Rate fetch and push use the official API and have tests with mocked Agoda responses. Live pilot verification and Agoda certification are pending. Availability, restrictions, and booking sync currently run in the simulator. [Agoda certification requirements](https://developer.agoda.com/supply/docs/certification)
- **MakeMyTrip / Goibibo** — Simulated. A live connector requires the supply API contract and authorized hotel credentials. A Hotel Code and access token are issued against a selected channel manager. [Go-MMT property connection guide](https://partners.go-mmt.com/support/solutions/articles/81000197192-how-can-i-map-my-property-s-channel-manager-with-ingo-mmt-extranet-)
- **Other OTAs** — Simulated. Each live connector requires its own supply API access, property authorization, and pilot verification.

## Tests and license

```sh
python -m unittest -v
```

Released under the [MIT License](LICENSE).
