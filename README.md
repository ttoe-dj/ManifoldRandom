# RandGen — verifiable random draw for Manifold markets

Takes a Manifold market URL and a range `1..MAX`, and prints a random integer
from that range together with a proof any trader can verify against the
**NIST Randomness Beacon 2.0**.

In short:
- The committed draw time is the market's `closeTime`.
- The result is `(int(outputValue, 16) mod MAX) + 1`, where `outputValue` is
  the first NIST pulse issued **at or after** `closeTime` (pulses are normally
  60 s apart).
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
# One draw
.venv/bin/python randgen.py https://manifold.markets/<user>/<slug> 100

# Interactive: prompts for URL and range, repeats until you enter an empty URL
.venv/bin/python randgen.py --ask

# Print the pre-commit market-description text
.venv/bin/python randgen.py https://manifold.markets/<user>/<slug> 100 --description

# Tests
.venv/bin/python -m pytest tests -q
```

`MAX` must be between 2 and 1,000,000,000. The range is **always** `1..MAX`.

## Example output

```
--- RESOLUTION PROOF ---
Market        : https://manifold.markets/CTrainICP/will-the-price-of-icp-hit-5-by-oct1
Draw Source   : closeTime (1784142399000 ms)
Draw Time     : 2026-07-15 20:26:39 UTC (2026-07-15 16:26:39 EDT ET)
Target Range  : 1 to 100
NIST API Link : https://beacon.nist.gov/beacon/2.0/pulse/time/1784142399000
Pulse Index   : 1921238
Pulse Time    : 2026-07-15T20:27:00.000Z
Output Hex    : ...
Formula       : (Decimal_Value % 100) + 1
Decimal_Value : ...
FINAL RESULT  : 42
Verify        : open the NIST API Link above,
               compute int(outputValue, 16) % 100 + 1
42nd unique trader (ranked by first settled bet): @SomeTrader (https://manifold.markets/SomeTrader)
```

### How to verify a draw

1. Open the `NIST API Link` in any browser.
2. Copy `outputValue` (128 hex characters).
3. Compute `int(outputValue, 16) % MAX + 1` (every programming language /
   spreadsheet can do this; 512 bits fits in Python, JavaScript bigint, etc.).
4. Compare to `FINAL RESULT` and to the `X-th unique trader` line (e.g. a
   result of 42 means "the 42nd unique trader").

## Behavior notes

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
  (market + NIST pulse); the trader lookup adds 1+ (one request per page of
  1000 bets plus one user lookup). Large markets page the full bet history
  with an `after` cursor.
- The Manifold API is in alpha and may change; endpoints used:
  `GET /v0/slug/<slug>`, `GET /v0/bets`, `GET /v0/user/by-id/<id>`.