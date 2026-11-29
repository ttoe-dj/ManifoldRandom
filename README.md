# RandGen — verifiable random draw for Manifold markets

> **Notice — source change for new markets (28 Nov 2026).** The NIST
> Randomness Beacon can go offline or stall for days (it stalled on 26 Nov
> 2026), leaving markets unresolved. Markets created on or after **28 Nov
> 2026, 00:00 ET** now use the League of Entropy **drand** beacon; markets
> created before that date continue with the original NIST algorithm. Do not
> resolve a market under a different algorithm than the one it was published
> with — `--source drand` is refused for pre-cutoff markets. Details:
> [Behavior notes](#behavior-notes).

Takes a Manifold market URL and a range `1..MAX`, and prints a random integer
from that range together with a proof any trader can verify against a public
randomness beacon. The algorithm is chosen from the market's creation date:
markets created on/after **2026-11-28 00:00 ET** use the **League of Entropy
drand mainnet**; earlier ones use the original **NIST Randomness Beacon 2.0**
algorithm, unchanged.

In short:
- The committed draw time is the market's `closeTime`.
- **Drand (Nov 28+ markets)**: round = `ceil((closeTime_ms - 1595431050000) / 30000)`
  (minimum 1); result = `(int(randomness, 16) mod MAX) + 1`, where `randomness`
  is published at `https://api.drand.sh/public/<round>`. Two independent
  relays must return the same value.
- **NIST (`--source nist`)**: the result is `(int(outputValue, 16) mod MAX) + 1`,
  where `outputValue` is the first NIST pulse issued **at or after** `closeTime`
  (pulses are normally 60 s apart).
- After drawing `X`, the script also looks up the market's **X-th unique
  trader** (ranked by first settled bet) and prints their username.

## Install

Requires Python **3.10+** (the source uses `dict | None` / `list[str]` type
syntax). Install with:

```bash
uv venv --python /usr/local/bin/python3 .venv
uv pip install --python .venv/bin/python requests pytest
# or: .venv/bin/python -m pip install -r requirements.txt pytest
```

## Usage

```bash
# One draw (source selected automatically by market creation date)
.venv/bin/python randgen.py https://manifold.markets/<user>/<slug> 100

# Force the NIST algorithm for a specific market
.venv/bin/python randgen.py https://manifold.markets/<user>/<slug> 100 --source nist

# Interactive: prompts for URL and range, repeats until you enter an empty URL
.venv/bin/python randgen.py --ask
# Interactive with an explicit source (no extra prompt)
.venv/bin/python randgen.py --ask --source nist

# Print the pre-commit market-description text (defaults to drand)
.venv/bin/python randgen.py https://manifold.markets/<user>/<slug> 100 --description
.venv/bin/python randgen.py https://manifold.markets/<user>/<slug> 100 --description --source nist

# Tests
.venv/bin/python -m pytest tests -q
```

`MAX` must be between 2 and 1,000,000,000. The range is **always** `1..MAX`.

## Example output

Default (drand) output, using the close time of
`https://manifold.markets/ttoe/free-lottery-hawking-1993`:

```
--- RESOLUTION PROOF ---
Market        : https://manifold.markets/ttoe/free-lottery-hawking-1993
Draw Source   : closeTime (1795744500000 ms) [drand]
Draw Time     : 2026-11-27 01:55:00 UTC (2026-11-26 20:55:00 EST ET)
Target Range  : 1 to 100
Drand API Link: https://api.drand.sh/public/6677115
Chain         : League of Entropy mainnet (30 s rounds)
Round         : 6677115
Round Time    : 2026-11-27 01:55:00 UTC
Randomness    : ae0cf2a2ef541430d0f1c278ffb2c4ff95622b6a4f7dceb2991e72dba08f98a0
Formula       : (int(randomness, 16) % 100) + 1
Decimal_Value : 78725312433597201333427591951073705794540221405994520534108471021081300277408
FINAL RESULT  : 9
Verify        : open the Drand API Link above,
               compute int(randomness, 16) % 100 + 1
               (the round's BLS signature can be checked against
                the public key at https://api.drand.sh/info)
No 9th unique trader: only 8 unique bettor(s) on this market.
```

With `--source nist` the original proof shape is unchanged (`NIST API Link`,
`Pulse Index`, `Pulse Time`, `Output Hex`, ...).

### How to verify a draw

1. Open the `Drand API Link` (or `NIST API Link` with `--source nist`) in any
   browser.
2. Copy `randomness` (64 hex characters) / `outputValue` (128 hex characters).
3. Compute `int(value, 16) % MAX + 1` (every programming language / spreadsheet
   can do this; 512 bits fits in Python, JavaScript bigint, etc.).
4. Compare to `FINAL RESULT` and to the `X-th unique trader` line (e.g. a
   result of 42 means "the 42nd unique trader").
5. For drand, authenticity can be checked further by verifying the round's BLS
   signature against the public key at `https://api.drand.sh/info`.

## Behavior notes

- **Source by creation date**: markets created **on/after 2026-11-28 00:00 ET**
  use the drand algorithm; markets created earlier (or with no recorded
  creation time) automatically use the original NIST algorithm. This cannot be
  bypassed: `--source drand` on a pre-cutoff market is an error, so only
  Nov 28+ markets can resolve with drand. A description that explicitly
  commits to NIST also keeps the old algorithm. A date-selected drand draw
  prints a reminder to stderr.
- **Don't switch sources**: never resolve an existing market with a different
  algorithm than the one it was published under. `--source nist` remains
  available for any market that needs it; `--source drand` is refused for
  pre-cutoff markets.
- **Drand draw**: the round is fixed by the formula in the commitment text;
  two independent relays must return identical `randomness`. Transient
  `429/5xx` and connection errors are retried per relay, and a relay that
  returns 404 or malformed data is skipped. If fewer than two relays respond,
  the draw errors out — retry later; no time-based or cross-source fallback
  is used, because historical drand rounds are immutable.
- **Drand not published yet**: if the draw time (and therefore the round) is
  still in the future, the script says so and exits; wait until after close
  and rerun.

The remaining notes in this section apply to `--source nist`:

- **Not closed yet**: the NIST endpoint returns a 404 for future draw times.
  The script prints "No NIST pulse is published yet…" — wait until after close
  and rerun.
- **Stalled beacon**: a 404 can also mean the beacon itself is behind. If the
  beacon's newest pulse is older than a *past* draw time, the script reports a
  NIST outage (with the beacon head's timestamp and pulse index) instead of
  blaming the market. Wait for the beacon to resume publishing, then rerun;
  check `https://beacon.nist.gov/beacon/2.0/pulse/last`.
- **Beacon fallback**: if NIST is genuinely unreachable at draw time, the
  committed rule uses the first pulse issued at or after `closeTime + 1 hour`.
  Transient `5xx`/`429` responses and connection errors are retried (2× with
  backoff) before falling back, so a single blip doesn't change the draw.
- **Service gaps**: if the beacon had an outage between the draw time and the
  pulse actually used, the proof includes a `NOTE` line. The rule commits to
  using the first available pulse after close, so the result is still valid.
- **X-th unique trader**: "trader" = a user with at least one *settled* bet
  (excludes cancelled orders, open limit orders, and automatic redemption
  records). Traders are ranked by their first settled bet. The lookup is
  informational; if it fails (network error), the draw result stands.
- **Transient 5xx retries**: the Manifold reads (`market`, `bets`, `user/by-id`)
  are retried up to 3 times on transient `429/5xx` responses with a short
  backoff, so a single flaky response (occasionally seen on `/v0/slug` or
  `/v0/user/by-id`) doesn't abort a draw. Only after repeated failures does the
  script show `ERROR: … is temporarily unavailable …`. The NIST beacon reads
  get the same retries before any fallback. If the user-name lookup still can't
  resolve after retries, the raw user id is printed instead; a 404 (e.g.
  deleted account) is treated as unresolvable immediately.
- **Usernames can change** on Manifold; the username is read at draw time.
- **Rate limits**: 500 requests/minute per IP. A draw normally needs 2 requests
  (market + NIST pulse) or 3 (market + two drand relays); the trader lookup
  adds 1+ (one request per page of 1000 bets plus one user lookup). Large
  markets page the full bet history
  with an `after` cursor.
- The Manifold API is in alpha and may change; endpoints used:
  `GET /v0/slug/<slug>`, `GET /v0/bets`, `GET /v0/user/by-id/<id>`.