# Election-day IReV ingest — design

Status: **design approved 2026-11-25, not yet built.** The addendum (part B) records
the decisions and changes made at approval and overrides part A where they conflict.

Measurements behind this design:
- Stage 1 (2026-11-25): document download benchmark, 800 Lagos 2023 governorship PDFs.
- Stage 1b: portal API tolerance, see part C.

---

## Part A — Design

### A0. Stage 1 findings this design relies on

| Finding | Consequence |
|---|---|
| `document_url` (irev-results.lon1.digitaloceanspaces.com) served 793/793 PDFs, no 429 or 5xx at concurrency 2 to 16 | Default concurrency 8, cap set in config |
| Measured throughput was capped by the test machine's link (~5 MB/s), not the host | The host's real limit is unknown; measure again from the VPS |
| Time to first byte stayed at 0.17–0.28 s at every level while total latency grew 5× | Throttle on time to first byte, not total latency |
| ETag equals MD5 of the body on 793/793 | HEAD request can detect a changed file cheaply (hint only) |
| `Content-Length` never equals the API's `document.size` | Never use `document.size` for checks |
| `GET /elections/{id}/lga/{lga_id}` returns per-ward document counts (`results[]`) and PU counts (`pus[]`) | Discovery can list only wards whose counts changed |
| `/result/stats` gives election-wide totals only; `?lga=` and `?ward=` are ignored | Stats is a gate, not a locator |
| Upload time only exists in the file name's Unix timestamp and the document ObjectId; there are no device or GPS fields | Record as indicative only |
| PDFs average 3.5 MB | Sizing below |
| Some PUs have no `document_url`; their `url` returns HTML from a parked domain | Missing reason `not_a_pdf` |

### A1. Shape

The three parts run as asyncio tasks in one process on a London VPS. A standby
process on a second VPS runs the same code, idle until it takes the lease.

```
            ┌────────────── leader process (holds lease, epoch E) ──────────────┐
 Portal ────► Discovery ──► irev_unit_state (Mongo) ──► priority work queue     │
 adapter    │   30–60 s target (see C)                     │                    │
            │                                              ▼                    │
 lon1 PDFs ─────────────────────────────────► Download workers ×N (adaptive)   │
            │                                  stream → SHA-256 → spool file    │
            │                                              │ (hash, metadata)   │
            │                                              ▼                    │
            │                               Sequencer (single) ──► scrape_log   │
            │                                  one transaction: lease check +   │
            │                                  head check + ordered insert      │
            │   Uploader ◄── spool dir ──────────────────────────► S3 (by hash) │
            │   Checkpointer / head publisher ──► git (primary + mirror)        │
            └──────────────────────────────────────────────────────────────────┘
 Standby VPS: same binary, polls the lease every 5 s, takes over on expiry.
 Render: API + frontend only. IREV_INGEST_ENABLED=false (the code default).
```

The chain depends on Mongo only. Storage, OCR, publishing and anomaly detection all
run after the sequencer and never block it.

### A2. Discovery loop

The cycle runs every 30–60 s if the API budget allows it (part C), jittered and
configurable.

1. **Stats call.** `stats(election)` for each active election, highest priority first.
   If `documents`, `pus` and `latest._id` are all unchanged, that election's LGA sweep
   is skipped.
2. **LGA calls.** `lga_ward_counts(election, lga)` for each LGA. The per-ward document
   counts are compared with the counts stored in `irev_ward_counts`.
3. **Ward listings.** Only wards whose count changed are listed with
   `list_units(election, ward)`. Each unit is upserted into `irev_unit_state`, and new
   or changed units go on the work queue.
4. **Saving ward counts.** A ward's new count is saved only after its units are in
   `irev_unit_state`. A crash between the two then means a re-list, never a missed ward.

`irev_unit_state` is mutable working state, not evidence. It is keyed by
`(election_id, pu_code)` and holds the current document id, `document_url`,
`etag_hint`, `first_seen_at` (set with `$setOnInsert`), `last_listed_at`, the current
status, and the next retry time.

Counts alone miss a replaced document, because the ward count stays the same. Two
slower sweeps share the API and document-host budgets:
- **Ward re-list rotation.** Every ward is re-listed on a slow rotation, which catches
  a new document id or file name behind an unchanged count.
- **HEAD sweep.** HEAD requests on `document_url` for chained units, with units
  chained in the last 6 h checked first. A changed ETag queues a re-download.
  - **The ETag is a hint only.** The chain records the SHA-256 of the downloaded bytes.
  - An unchanged ETag never suppresses a download that discovery asked for.
  - Downloads take priority over HEAD requests in the per-host limiter.

### A3. Download workers and adaptive throttling

- **Per-host limiter.** Each host has its own AIMD limiter, so the API host and lon1
  have separate budgets.
  - It starts at **8**, and `IREV_HOST_MAX_CONCURRENCY[host]` is a hard cap
    (suggested: lon1 = 32, API = the Stage 1b safe rate).
  - It adds one slot per 50 completions while healthy, and only if total MB/s actually
    rose.
- **Back-off signal.** The limiter halves on:
  - any 429 or 5xx, honouring `Retry-After`;
  - p95 time to first byte above 2× its rolling baseline.
- **Circuit breaker.** 3 × 429 within 60 s pauses the host for 5 min and raises an alert.
- **Download path.**
  1. The body streams to `spool/tmp/<random>` while SHA-256 is computed over the same
     chunks.
  2. The `%PDF` magic bytes are checked and the file is fsynced.
  3. It is renamed to `spool/<sha256>.pdf` and handed to the sequencer.
- **Fallback order** is `document_url` → `url` → `backup_url`. Hosts that keep failing
  DNS or connection are skipped, as today.

### A4. Missing documents *(changed by B2)*

`document_status = "missing"` with a reason code, never `download_failed` or skipped.

| Reason | When |
|---|---|
| `no_document_uploaded` | No `document` object |
| `no_url_fields` | Document present, all URL fields empty |
| `not_a_pdf` | Every candidate returned something other than a PDF (for example the parked domain's HTML) |
| `host_unresolvable` | DNS failure on every candidate |
| `http_<code>` | Permanent 4xx (403 or 404) on every candidate |

How rows are written:
- **Only on change.** A row is appended once per (unit, document identity, status,
  reason), and again only when one of those changes.
- **Units stay watched.** The unit stays in `irev_unit_state`, so a document that
  appears later is still picked up.
- **Legacy rows.** Rows already stored as `no_document` or `download_failed` keep
  loading.
- **C4.** C4 (late result) changes from "missing rows in this `run_id`" to "latest
  status per unit is `missing`".

**Test** `tests/test_irev_missing.py` (uses `httpx.MockTransport`):
- **Setup:** one unit with no `document_url`; its `url` returns
  `200 text/html <html>parked</html>`.
- **Expected row:** `document_status="missing"`, `missing_reason` starts with
  `not_a_pdf`, and no `chain_sequence`, image hash or previous block hash.
- **Expected side effects:** the chain tip is unchanged, the missing counter goes up,
  nothing is written to the spool, and `is_broken_url` is False.

### A5. Timestamps (labelled, never presented as proof)

New optional `ScrapeLogEntry` fields:
- `indicative_upload_at` with `indicative_upload_source = "filename_unix_ts"`
- `irev_document_id`, whose ObjectId time is a second indicative value
- `first_seen_by_us_at`, copied from `irev_unit_state`
- `etag_hint`, `writer_epoch`

The UI label reads "Indicative upload time (from file name, not verified)".
`first_seen_by_us_at` is an upper bound on availability, accurate to one discovery
cycle plus the ward re-list delay. Neither value feeds an anomaly check without
separate approval.

### A6. Sequencer and lease *(transaction detail in B3)*

**Lease.** One document, `irev_leases {_id: "irev-ingest", holder, epoch, expires_at}`.
- It is acquired or renewed with one atomic `findOneAndUpdate`, using Mongo server
  time (`$$NOW`) so VPS clock skew doesn't matter.
- The TTL is 30 s, renewed every 10 s. A new holder increments `epoch`.
- `IRevScrapeRun` stays as one record per leader tenure, for history and counters.

**Each batch** (flushed at 100 rows or after 1 s, whichever comes first):
1. Check and renew the lease. If it's lost, stop sequencing, drop the in-memory tip
   and become standby.
2. Re-read the chain head and compare it with the tip this process last stored.
3. Drop rows already stored, with one `$in` query on
   `(election_id, pu_code, image_hash_sha256)`. These come from crash replays.
4. Assign `chain_sequence` and `prev_image_block_hash` now, not earlier.
5. Insert with `insert_many(ordered=True)`, each row carrying `writer_epoch`.

**Recovery without gaps or forks:**
- **Source of truth.** Mongo is the only source of truth. Sequence numbers are
  assigned just before insert, and the unique partial index on `chain_sequence`
  rejects a second row at the same sequence.
- **Partial insert.** An ordered insert stores exactly the first k rows. The tip is
  reset to the DB head and the rest are re-chained.
- **Crash after insert, before ack.** On restart the head is read from the DB, and the
  duplicate check (step 3) skips the replayed rows.
- **Zombie leader.** See B3.
- **Worker crash.** In-flight items have a 120 s deadline. A supervisor restarts dead
  tasks, and expired items are re-queued. A partial download only ever exists in
  `tmp/`, which is deleted.
- **Process crash.** systemd restarts it in about 5 s, or the standby takes over in
  about 30–40 s. The first cycle re-queues every unit whose current document has no
  chained row. A spool file is reused only if its re-computed SHA-256 matches its
  name.
- **Discovery crash.** It restarts from `irev_ward_counts` and `irev_unit_state`, with
  the write order from A2.
- **Verification.** `verify_image_chain` still runs every 15 min.

### A7. Storage *(spool changed by B9)*

- **Layout.** Key `ec8a/sha256/ab/cd/<sha256>.pdf`. Because the key is the content
  hash, a PUT is idempotent and identical files are stored once. Object Lock (WORM)
  is on for the retention period.
- **Manifest.** The uploader drains the spool to S3. On success it upserts
  `ec8a_blobs {sha256, key, size, s3_etag, stored_at}` and only then deletes the spool
  file. This is a separate collection because `scrape_log` rows can't be updated.
- **If storage is down, the chain continues.** Download, hash, chain and spool carry on,
  and the upload backlog grows. Past the spool high-water mark, files are chained but
  not kept (`retained=false` plus the source URL). They are downloaded again after
  storage recovers (B9).
- **Retention.** At least the petition and appeal window (roughly 8–9 months under
  s.285 of the Constitution). Proposed: 24 months, then lifecycle deletion. **Confirm
  with legal.**
- **Rough monthly storage cost** per ~620 GB election. These are list prices from
  memory; verify before choosing.

  | Provider | Approx. per month |
  |---|---|
  | Backblaze B2 | ~$4 |
  | Cloudflare R2 (no egress fees) | ~$9 |
  | DO Spaces | ~$12 |
  | AWS S3 Standard | ~$14 |

  PUT requests cost under $1. See B5 for the three-election day.

### A8. Peak sizing, single election *(three-election day in B5)*

Half of 177,000 units in 4 h → 6.1 units/s on average, 12.3 units/s in a 2× burst.

| Quantity | Value |
|---|---|
| Download bandwidth | 21.5 MB/s average (172 Mbit/s), 43 MB/s burst (344 Mbit/s) |
| Concurrency (c = λ·T) | 15 average / 30 burst at 1.6 MB/s per stream; 4 / 7 at 10 MB/s per stream |
| Sequencer | 6–12 rows/s, about 1–2 transactions/s |
| Hashing | about 0.1 CPU core |

### A9. Replay mode

- **Record.** `irev_replay record --election <id>` stores the API responses (stats, LGA
  list, LGA detail, ward listings) at 1 request/s into a gzipped fixture. No PDFs.
- **Serve.** `irev_replay serve --speed 60` runs a local mock server with the same
  routes and a virtual clock.
  - A document becomes visible once its file-name timestamp is at or before the
    virtual time.
  - PDFs are synthesised deterministically: `%PDF-` plus seeded bytes, at the recorded
    size, with ETag = MD5.
  - `--clone N` relabels PU codes to model a national peak.
- **Fault injection:** 429 and 5xx rates, latency, bandwidth caps, parked-HTML hosts,
  in-place file swaps (exercising ETag, C6 and B9), and a MinIO outage.
- **Safety.** Replay refuses to start unless the API host and the document-host
  rewrite map point to localhost and the Mongo URI is local. Atlas is shared with
  production.
- **Report:** discovery lag, chain lag, queue depth, concurrency over time, p95 time
  to first byte, spool size and upload backlog.
- **Adapter.** Replay uses the real `irev_v1` adapter pointed at localhost (B8), so the
  adapter is exercised too.

---

## Part B — Addendum: decisions and changes at approval (2026-11-25)

### B1. This file

Part A plus this addendum is the approved design. Nothing has been built.

### B2. `unreachable` is a separate status from `missing`

- **`missing`** means real absence only: the reasons in A4.
- **`unreachable`** applies to a unit whose every attempt failed with a *transient*
  error only (timeout, connection reset, 429, 5xx) after the in-cycle retries.
  - It is written once per transition, like `missing`, with `unreachable_reason`
    (for example `timeout`, `http_503`, `http_429`) and `attempts`.
  - It is **excluded from missing counts.** The run gets a separate
    `unreachable_count`, and `is_missing_url` and `is_broken_url` are both False.
  - It is **excluded from every anomaly check.** C4 and any future check filter on
    `document_status == "missing"` explicitly.
  - It is **retried with backoff** through `irev_unit_state.next_attempt_at`: 1, 2, 5,
    10 min, then every 30 min until the document downloads or the election is closed.
    A later success appends a `downloaded` row as usual.
  - **Alert** when unreachable units ÷ units attempted, over a rolling 15 min window,
    is above `IREV_UNREACHABLE_ALERT_RATE` (default 0.02). The alert needs at least
    `IREV_UNREACHABLE_ALERT_MIN` (default 20) units, so that a handful of units can't
    trigger it.
- The `unreachable_after_retries` reason in the original A4 is withdrawn.
- **Test:** a unit whose only candidate returns 503 four times is recorded as
  `unreachable`, not counted as missing, not seen by C4, and has a retry time set.

### B3. Lease (approved), transaction, AuditLog and takeover test

**Transactions are available.** A read-only check on 2026-11-25 found MongoDB 8.0.39
running as a replica set on Atlas. Multi-document transactions need a replica set and
MongoDB 4.0 or later; Atlas shared and free tiers support them. So the lease check and
the insert become **one transaction**, with snapshot read concern and majority write
concern:

1. `update_one({_id: "irev-ingest", holder: me, epoch: E, $expr: {$gt: ["$expires_at", "$$NOW"]}},
   {$set: {last_batch_at: "$$NOW", last_batch_tip: <new tip seq>}})`. If it matches 0,
   abort: the lease is lost.
2. Read the chain head inside the transaction and compare it with the expected tip.
3. Run the duplicate check.
4. `insert_many(rows, ordered=True)`.
5. Commit.

Step 1 *writes* the lease document, so a takeover that commits its own write to the
lease document conflicts with an in-flight batch, and one of them aborts with a
`WriteConflict`. A retry by the old leader then fails step 1, and it stops.

Implementation notes:
- **Heartbeat.** The 10 s heartbeat also writes the lease document. To avoid conflicts
  with its own batch transactions, the leader serialises heartbeat and batch through
  one lock, or simply renews the lease inside each batch transaction and sends
  heartbeats only when idle.
- **Retries.** `TransientTransactionError` is retried, and `UnknownTransactionCommitResult`
  retries the commit, following the driver's `with_transaction` pattern. Each retry
  starts again from step 1.
- **Limits.** A batch of 100 rows is about 120 KB, well inside the transaction size and
  60 s lifetime limits.
- **Backstop.** The unique partial index on `chain_sequence` stays as the second guard.
- **Fallback.** If transactions are ever unavailable (a misconfigured URI or a
  non-replica-set local `mongod`), the sequencer logs a warning at start-up. The
  unique index plus the head re-check are then the only guards. That mode is allowed
  in replay and tests only; production refuses to start without transactions.

**Rows from an older epoch.** With transactions, a zombie leader can't commit after a
takeover has committed. Its rows from before the takeover are legitimate and are what
the new leader reads as the head. The new leader still checks its first head:
- If the newest rows carry an older `writer_epoch` than its own, it accepts them as
  valid links (their hashes are verified first).
- It writes an **AuditLog** entry with action `IREV_CHAIN_OLDER_EPOCH_ROWS_ACCEPTED`
  and details: old and new epoch, old and new holder, accepted sequence range, run ids,
  head hash.
- The same entry is written in fallback mode, where the duplicate-key path makes this
  case more likely.
- A conflicting row with the **same or a newer** epoch halts ingest and raises an alert.

**Test** `tests/test_irev_lease_takeover.py`:
1. Leader A takes the lease (epoch 1) and starts a batch.
2. An `asyncio.Event` hook pauses A **after** its lease check and before insert.
3. The test advances the lease past expiry; standby B acquires it (epoch 2), reads the
   head and inserts its own batch.
4. A resumes.

Expected outcome:
- **With transactions:** A's transaction aborts or fails the lease match, A stops and
  writes nothing.
- **In fallback mode:** A gets a duplicate key, sees epoch 2 rows, stops, and writes
  nothing more.
- **In both modes:**
  - the chain verifies end to end with no gap or fork;
  - B continues;
  - exactly one AuditLog entry exists when A's rows landed before B's head read, and
    none otherwise.

The transaction path needs a real replica set (`mongod --replSet` in Docker, marked
as an integration test), because mongomock doesn't support transactions. The
fallback path runs on mongomock.

### B4. `IREV_INGEST_ENABLED`

- **Default.** It defaults to **false in code** (`config.py`).
- **Scheduler.** When it's false, the scheduler doesn't register the IReV job.
  (`scheduler.py` currently registers it unconditionally.)
- **Ingest service.** The `python -m app.ingest` entry point refuses to start.
- **Deployment.** Render keeps it false; only the VPS leader and standby set it to
  true.

### B5. Peak sizing: presidential, Senate and Reps on one day (~531,000 sheets)

Assumptions:
- Half of 531,000 sheets (265,500) arrive within 4 h.
- Bursts reach 2× the average rate.
- Sheets average 3.5 MB, as in the Lagos sample.
- The three elections arrive in roughly equal shares.

| Quantity | Average | 2× burst |
|---|---|---|
| Arrivals | **18.4 sheets/s** | **36.9 sheets/s** |
| Inbound bandwidth | 64.5 MB/s ≈ **516 Mbit/s** | 129 MB/s ≈ **1,033 Mbit/s ⚠** |
| Outbound (upload to S3) | 64.5 MB/s ≈ 516 Mbit/s | 129 MB/s ≈ 1,033 Mbit/s ⚠ |
| Concurrency at 1.6 MB/s per stream (T ≈ 2.4 s) | **44** | **89 ⚠** (above the cap of 32) |
| Concurrency at 10 MB/s per stream (T ≈ 0.55 s) | 10 | 20 |
| Sequencer | 18–37 rows/s; about 1 transaction/s per 100 rows | under 1% of the sequencer's capacity |
| SHA-256 | about 0.3 CPU core | |
| Spool with storage healthy | < 5 GB (upload backlog only) | |
| Spool fill time with storage down: 50% alert (100 GB) | **26 min** | **14 min** (at port limit) |
| Spool fill time with storage down: 85% high-water (170 GB) | **44 min** | **24 min** |
| Mongo data | ~0.72 GB of `scrape_log` (1.35 KB/row measured) + ~0.27 GB `irev_unit_state` | |

**Where a 1 Gbit port is not enough:**
- **Inbound at burst.** A 1 Gbit port gives about 940 Mbit/s (≈117 MB/s) of TCP
  goodput. Burst demand is about 129 MB/s, so it falls short by about 10%. Outbound
  S3 upload runs in the other direction of a full-duplex port, so it has the same
  shortfall separately.
- **Shared ports.** Many "1 Gbit" VPS ports are shared or burst-limited, so the
  sustained average of 516 Mbit/s should be treated as the realistic ceiling to plan
  around, not as comfortable.
- **Consequence.** With the presidential queue taking priority, the presidential
  queue alone peaks at 12.3 sheets/s ≈ 43 MB/s and always fits. The shortfall falls on
  Senate and Reps. With a 1-hour burst at ~117 MB/s capacity, about 12–13k sheets
  (≈ 44 GB) queue up and drain in about 15 min after the burst. That delays Senate and
  Reps by up to about 10–15 min, and drops nothing.
- **Options:**
  - a 2 Gbit or 10 Gbit port, or a dedicated server, for election week;
  - delaying the S3 upload of Senate and Reps until after the peak, which saves
    outbound bandwidth at the cost of spool space;
  - two downloader VPSs (one presidential, one Senate and Reps) behind a single
    sequencer. That needs a remote work hand-off and is out of scope for now.

**Concurrency is a second wall.** At the worst per-stream speed measured (1.6 MB/s),
a cap of 32 delivers only about 13 sheets/s, below the 18.4 average. The per-stream
speed from the London VPS to lon1 must be measured before election day. If it's under
about 4 MB/s, the lon1 cap must rise to 64–96, and only after confirming the host
tolerates it.

**Spool.** On a 200 GB disk, a storage outage at peak fills it within half an hour to
45 min. Recommendation: attach a 500 GB block volume for election week, or accept
that outages longer than ~45 min at peak produce `retained=false` files (chained, and
downloaded again later per B9).

**Monthly outbound transfer** in the election month:
- S3 upload: 531k × 3.5 MB ≈ **1.86 TB**
- Re-uploads after outages: +10–20%
- Git publishing, alerts and API traffic: negligible
- **Plan for ≥ 2.5 TB of outbound in the election month.** Inbound (~1.9 TB) is
  normally free; verify with the chosen VPS provider and region.

**Mongo.** About 1 GB of chain and state data, plus the polling-unit register, is
about **2× the 512 MB cap of the M0 free tier**. A paid Atlas tier is required for a
general election day. A single 177k-unit election (~0.33 GB) fits M0 only
marginally.

**Priority queue:**
- The work queue is ordered by (election priority, `first_seen_at`):
  presidential = 0, Senate = 1, Reps = 2.
- **Aging.** An item waiting over 30 min is promoted one level, so Senate and Reps
  can't starve.
- **Discovery** also runs presidential first in every cycle, and its API budget
  serves the presidential election first.

**Discovery budget for the three-election day:**
- One stats call per election means about 470 stats calls (1 presidential + 109
  Senate + 360 Reps). In IReV each Senate and Reps race is its own election.
- About 2,350 LGA calls (≈ 774 per election type).

At the Stage 1b safe rate this is far beyond 30–60 s (part C). The stats call must
gate each election, and Senate and Reps sweeps must run on a slower rotation than
presidential.

### B6. Making missing and unreachable observations tamper-evident

Today only downloaded rows are chained. A missing or unreachable row could be deleted
or edited without detection, and those rows are themselves evidence ("no result
sheet 4 h after close").

**Proposal: an observation chain plus signed checkpoints.**

1. **Observation chain.** A second hash chain in `scrape_log` that covers every
   non-download observation (`missing`, `unreachable`).
   - New optional fields: `obs_sequence` (unique partial index), `obs_hash`,
     `prev_obs_block_hash`, `obs_block_hash`.
   - `obs_hash` = SHA-256 of a canonical JSON of `{election_id, pu_code, status,
     reason, irev_document_id, candidate_urls, observed_at, writer_epoch}`, with
     sorted keys and no whitespace.
   - Genesis = `SHA-256(GENESIS_BLOCK_SEED + ":irev-observations")`.
   - Written by the same sequencer in the same transaction as image-chain rows.
   - The image chain and its verifier are **unchanged**: downloads stay in the image
     chain only.
   - A new `verify_observation_chain` runs next to `verify_image_chain` every 15 min.
2. **Signed checkpoints.** Every 10 min the leader writes `chain_checkpoints`
   (write-once) with:
   - both chain heads (sequence and hash);
   - a Merkle root over the canonical hashes of **all** `scrape_log` rows inserted
     since the previous checkpoint, in `_id` order;
   - the row count, the time window, `writer_epoch` and the node id;
   - an Ed25519 signature.

   Each node has its own key. Public keys are published in the head repository (B7),
   and key rotation is recorded there.

**What that means for existing rows** (4,970 `scrape_log` rows on 2026-11-25):
- **Rows are not modified.** The append-only rule holds, and no chain fields are
  backfilled.
- **Downloaded rows** are already covered by the image chain.
- **Cutover checkpoint.** Existing non-downloaded rows (`no_document`,
  `download_failed`) get a one-time *cutover checkpoint*: a signed Merkle root over
  every row that exists at cutover, published in B7.
  - This proves those rows are unchanged **from the cutover date onward**. It says
    nothing about earlier, and the UI and docs say so.
- **Verifier rule.** The verifier treats rows whose `_id` time is before cutover as
  "covered by cutover checkpoint" and later non-download rows as "must be in the
  observation chain".

### B7. Publishing the chain head (design only)

**Primary repository.**
- A public GitHub repository, for example `nigeriavotewatch-chain-heads`, holding no
  application code.
- Every 10 min the leader appends one line to `heads/YYYY/MM/DD.jsonl`:
  ```json
  {"t":"2027-02-25T14:10:00Z","image_seq":123456,"image_head":"…","obs_seq":2345,"obs_head":"…",
   "checkpoint_merkle_root":"…","rows":812,"epoch":7,"node":"lon-a","sig":"<ed25519>"}
  ```
  It then commits and pushes.
- **Credentials.** Each VPS (leader and standby) has its own SSH **deploy key**,
  write-scoped to this one repository.
- **Signing.** Commits are signed with a separate SSH signing key. The line itself is
  signed with the checkpoint key (B6), so it's verifiable without trusting GitHub.
- **Protection.** A ruleset on `main` blocks force-push and deletion, with no bypass
  for deploy keys, so published history can't be rewritten silently.

**Second mirror.**
- Codeberg or GitLab.com, with its own deploy key.
- The leader pushes the same commit independently; it is *not* a server-side mirror
  of GitHub, so compromising one host doesn't rewrite the other.

**Witness value.**
- A commit's date is set by the client. The independent witnesses are the
  server-recorded push times (GitHub's push events and the mirror's), plus the fact
  that anyone can clone either repository.
- `verify_published_heads` checks that every published `(seq, head)` pair exists
  exactly in our chain, which detects any rewrite after publication.

**Rules.**
- **Only the leader publishes,** with the lease epoch in each line.
- **Failure handling.** A failed publish never blocks the chain; it retries with
  backoff and alerts if the last successful publish is over 30 min old.
- **Content.** Only hashes, sequence numbers and counts, with no personal data.
- **Optional later:** OpenTimestamps anchoring of each day file.

### B8. Portal adapter interface

All portal access goes through `PortalAdapter` (in `app/scrapers/portal/`). Discovery,
workers and replay use only normalised types, so a changed 2027 API needs a new
adapter, not a rewrite.

```python
class PortalAdapter(Protocol):
    name: str                                    # "irev_v1"
    capabilities: AdapterCaps                    # ward_counts, etag_on_documents, per_lga_unit_listing, …
    async def list_elections(self, *, state=None, date=None) -> list[ElectionRef]
    async def stats(self, election: ElectionRef) -> ElectionStats       # totals + latest doc id
    async def list_lgas(self, election: ElectionRef) -> list[LgaRef]    # with ward refs
    async def lga_ward_counts(self, election, lga) -> dict[WardId, WardCounts]
    async def list_units(self, election, ward) -> list[UnitRecord]      # with DocumentRef
    def document_candidates(self, doc: DocumentRef) -> list[Candidate]  # ordered (field, url)
```

- **Normalised types.** `UnitRecord` and `DocumentRef` carry what the core needs: PU
  code and name, hierarchy codes, document id, candidate URLs, indicative upload time
  and its source, and `raw_sha256` (SHA-256 of the raw portal record, kept as
  evidence of what the portal said).
- **Selection.** `IREV_PORTAL_ADAPTER=irev_v1` selects the adapter.
- **Behaviour switches on capabilities.** If an adapter lacks `ward_counts`, discovery
  falls back to the ward rotation alone.
- **Contract tests** per adapter run against recorded fixtures (the same fixtures
  replay uses). A new API means a new adapter, new fixtures and the same core.
- **HTTP** throttling, retry and the per-host limiter live below the adapter, in a
  shared client, so every adapter gets them.

### B9. Spool

- **Disk.** 200 GB assumed. **Alert at 50%** (100 GB), alert again at 75%, and stop
  keeping file bytes at **85%** (`retained=false`, chained, re-download queued).
- **Fill times** are in B5. Spool usage and upload backlog are exported as metrics.
- **Re-download.** When storage recovers, `retained=false` files are downloaded again.
  If the SHA-256 matches the chained hash, the file is uploaded and the manifest is
  updated.
- **If the re-downloaded hash differs,** the new bytes are stored under their own hash
  and `ec8a_blob_reviews` gets a record with status **`needs_review`**, linking the
  chained hash, the new hash, URLs and times.
  - It is never labelled as tampering.
  - It does not append a new chain row.
  - It does not trigger C6 automatically.
  - A person reviews it. C6 still fires as today when *discovery* sees a new document
    for a unit.

---

## Part C — Stage 1b: portal API tolerance (2026-11-25)

**Method.**
- Endpoints: `GET /elections/{id}/result/stats` (1.1 KB) and `GET /elections/{id}/lga`
  (154 KB), alternating, for the Lagos 2023 governorship.
- Pacing was open loop (each request starts on schedule whatever earlier responses
  did), at 1, then 2, then 4 req/s for 60 s each. Never above 4.
- Stop rules: the first 429, or the rolling median latency (last 10 requests per
  endpoint) reaching 2× the 1 req/s median. Any 5xx would also have stopped it.
- Run from a Mac in the user's network, the same link as Stage 1. These responses are
  small (about 155 KB/s at 2 req/s), so the ~5 MB/s link was not a factor.

| Rate | Requests | Status | stats p50 / p95 | LGA list p50 / p95 |
|---|---|---|---|---|
| 1 req/s | 60 | 60 × 200 | 0.78 s / 2.36 s | 0.69 s / 1.88 s |
| 2 req/s | 21 (stopped) | 21 × 200 | 2.49 s / 5.70 s | 2.79 s / 5.06 s |
| 4 req/s | not run | — | — | — |

- **Stopped** at 2 req/s: the rolling stats median reached 2.99 s against a 0.78 s
  baseline (3.8×).
- **No 429 or 5xx** was returned, and no rate-limit or `Retry-After` headers appeared.
- **Responses go through Cloudflare** with `cf-cache-status: BYPASS`, so every
  request reaches the origin.

**Safe rate: 1 req/s.**
- Even at 1 req/s, the tail was wide (p95 about 2–2.4 s, max 4 s).
- Latency rising before any 429 means the origin slows under load rather than
  refusing. Our limiter must therefore back off on latency, which A3 already does; it
  will not get a clean 429 signal.
- This is a single run at one time of day. Repeating it from the London VPS, and on a
  weekday afternoon, would show whether 1 req/s is the host's limit or that day's.

**What 1 req/s supports**, with requests in series and the budget shared by stats,
LGA and ward calls:

| Sweep | Calls | Time at 1 req/s |
|---|---|---|
| Presidential stats gate only | 1 | every 30 s costs 2 req/min |
| Presidential full LGA sweep | ~774 LGA calls | **≈ 13 min** |
| Three-election day: stats gate | ~470 | ≈ 8 min |
| Three-election day: full LGA sweep | ~2,350 | ≈ 39 min |
| Ward listings (each changed ward) | 1 per ward | ~8,800 presidential wards ≈ 2.4 h to list all once |

**Consequences for the design.**
- **The 30–60 s cycle is not achievable** for a national election at 1 req/s. Discovery
  is the first bottleneck, well before bandwidth (B5) or the sequencer.
- At 1 req/s, discovery can surface roughly 20 PUs per ward listing, at most about 20
  units/s, and only when every listed ward has many new documents. At peak, many
  listings return few new documents, so discovery throughput falls below the 18.4
  sheets/s three-election arrival rate.
- **Revised cadence.**
  - The presidential stats gate runs every 30 s.
  - Presidential LGA counts run as a rolling sweep (about a 13 min full rotation),
    with LGAs whose wards changed recently checked first.
  - Ward listings are prioritised by count delta.
  - Senate and Reps get leftover budget only.
  - Without better access, the realistic expectation for presidential is "first seen
    within ~15–30 min of upload", not 30–60 s.
- **To verify before building.** These are design-only questions; none are tested:
  1. Whether a per-LGA unit listing exists (for example `/pus?lga=`). One call per LGA
     (~230 PUs) would replace the LGA count call plus ~10 ward calls.
  2. Whether the `/lga/{lga_id}` detail endpoint costs the same as the LGA list.
  3. Whether stats or another endpoint can return recent uploads after a timestamp.
  4. A formal data-access arrangement with INEC/IReV (a feed or a higher agreed
     rate). This is the legitimate route to higher throughput.

  Spreading requests across several IPs to get around the origin's limit is **not**
  an option.
