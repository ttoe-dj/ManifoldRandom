import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests


# ==========================================
# CONFIGURATION
# ==========================================
MANIFOLD_API = "https://api.manifold.markets"

# Reused across all HTTP calls so TCP connections and keep-alive are shared
# (the bet pager makes many sequential requests on large markets).
SESSION = requests.Session()
NIST_BASE = "https://beacon.nist.gov/beacon/2.0"
PULSE_FALLBACK_OFFSET_MS = 3600_000  # 1 hour, applied if NIST is unreachable
CLOSETIME_SANITY_WINDOW_MS = 10 * 365.25 * 86400 * 1000  # ~10 years
MAX_RANGE_CAP = 1_000_000_000
GAP_NOTE_THRESHOLD_MS = 2 * 3600_000  # warn when pulse is much later than close
# League of Entropy drand mainnet ("default" chain). Independent relays serve
# the same immutable, BLS-signed rounds; at least two must agree on a draw.
DRAND_BASES = (
    "https://api.drand.sh",
    "https://api2.drand.sh",
    "https://api3.drand.sh",
    "https://drand.cloudflare.com",
)
DRAND_GENESIS_MS = 1595431050000  # 2020-07-22T14:57:30Z
DRAND_PERIOD_MS = 30_000
DRAND_CUTOFF_MS = 1795842000000  # 2026-11-28 00:00 EST (UTC-5): drand starts
ETF_TZ = ZoneInfo("America/New_York")
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_S = (0.5, 1.0)
BETS_PAGE_LIMIT = 1000


class DrawError(Exception):
    """A problem the user should see and fix."""


class FuturePulseError(DrawError):
    """The draw time has no published pulse yet (market not closed)."""


class BeaconLagError(DrawError):
    """The beacon's newest pulse predates the draw time (NIST outage/lag)."""


class FutureRoundError(DrawError):
    """The drand round for the draw time is not published yet."""


def extract_slug(url: str) -> str:
    """Return the slug (last path segment) from a Manifold market URL."""
    parsed = urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    if not (host == "manifold.markets" or host.endswith(".manifold.markets")):
        raise DrawError(
            f"Not a Manifold market URL: {url}"
            " (expected https://manifold.markets/<creator>/<slug>)"
        )
    segments = [s for s in parsed.path.split("/") if s]
    if len(segments) < 2:
        raise DrawError(f"No market slug found in URL: {url}")
    slug = segments[-1]
    if not re.fullmatch(r"[A-Za-z0-9-]+", slug):
        raise DrawError(f"Malformed market slug in URL: {url}")
    return slug


def _retry_delay(attempt: int) -> float:
    """Backoff before retrying the ``attempt``-th failed request (1-indexed)."""
    index = min(attempt - 1, len(RETRY_BACKOFF_S) - 1)
    return RETRY_BACKOFF_S[index]


def _unavailable_message(label: str, code: int) -> str:
    """User-facing message for an endpoint that kept failing transiently."""
    return (
        f"{label} is temporarily unavailable (HTTP {code});"
        " try again in a few seconds."
    )


def _get_with_retry(
    url: str,
    *,
    params: dict | None = None,
    label: str = "Manifold API",
    timeout: int = 20,
) -> requests.Response:
    """GET a Manifold endpoint, retrying transient 5xx/429 responses.

    Connection-level failures raise immediately. Transient status codes are
    retried up to RETRY_ATTEMPTS with short backoff; exhaustion raises the
    user-facing DrawError. Other status codes are returned as-is for the caller
    to interpret.
    """
    resp: requests.Response | None = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            resp = SESSION.get(url, params=params, timeout=timeout)
        except requests.RequestException as exc:
            raise DrawError(f"Could not reach {label} ({url}): {exc}")
        if resp.status_code not in RETRY_STATUSES:
            return resp
        if attempt < RETRY_ATTEMPTS:
            time.sleep(_retry_delay(attempt))
    code = resp.status_code if resp is not None else "?"
    raise DrawError(_unavailable_message(label, code))


def fetch_market(slug: str) -> dict:
    """Fetch the market JSON for a slug."""
    url = f"{MANIFOLD_API}/v0/slug/{slug}"
    resp = _get_with_retry(url)
    if resp.status_code == 404 or "Contract not found" in resp.text:
        raise DrawError(f"No such market: {slug} (404 from Manifold)")
    if resp.status_code != 200:
        raise DrawError(_unavailable_message("Manifold API", resp.status_code))
    try:
        market = resp.json()
    except ValueError as exc:
        raise DrawError(f"Unexpected response from Manifold API: {exc}")
    if not isinstance(market, dict):
        raise DrawError("Market API returned an unexpected shape")
    return market


def fetch_bets(
    contract_id: str, after: str | None = None, limit: int = BETS_PAGE_LIMIT
) -> list:
    """Fetch one ascending page of bets on a contract.

    ``after`` is a bet id: only bets created strictly after it are returned.
    Forward paging therefore passes the last id of the previous page. (Using
    ``before`` here is unreliable on large markets; it stalls well short of the
    full history.)
    """
    params = {"contractId": contract_id, "order": "asc", "limit": limit}
    if after:
        params["after"] = after
    url = f"{MANIFOLD_API}/v0/bets"
    resp = _get_with_retry(url, params=params, label="Manifold bets API")
    if resp.status_code != 200:
        raise DrawError(_unavailable_message("Manifold bets API", resp.status_code))
    try:
        data = resp.json()
    except ValueError as exc:
        raise DrawError(f"Bets API returned invalid JSON: {exc}")
    if not isinstance(data, list):
        raise DrawError("Bets API returned an unexpected shape")
    return data


def _is_settled(bet: dict) -> bool:
    """True when a bet record represents an actual executed trade.

    Excludes cancelled orders, still-open limit orders, and the automatic
    redemption records written at resolution.
    """
    return (
        bool(bet.get("isFilled"))
        and not bet.get("isCancelled")
        and not bet.get("isRedemption")
    )


def nth_settled_trader(contract_id: str, n: int) -> tuple[str | None, int]:
    """Return the user id of the n-th distinct trader by first settled bet.

    Returns (user_id, total_distinct_traders). user_id is None when there is
    no n-th trader.
    """
    seen = set()
    order: list[str] = []
    after = None
    limit = BETS_PAGE_LIMIT
    while True:
        bets = fetch_bets(contract_id, after=after)
        if not bets:
            break
        for bet in bets:
            if not _is_settled(bet):
                continue
            uid = bet.get("userId")
            if not uid or uid in seen:
                continue
            seen.add(uid)
            order.append(uid)
        if len(bets) < limit:
            break
        after = bets[-1]["id"]
        if len(order) >= n:
            break
    if len(order) >= n:
        return order[n - 1], len(order)
    return None, len(order)


def user_username(user_id: str) -> str | None:
    """Resolve a user id to a username, or None on any failure."""
    url = f"{MANIFOLD_API}/v0/user/by-id/{user_id}"
    try:
        resp = _get_with_retry(url)
        if resp.status_code != 200:
            return None
        data = resp.json()
    except (DrawError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("username")


def select_draw_time(market: dict) -> tuple[int, str]:
    """Pick the committed milliseconds timestamp.

    Prefer the market's closeTime when it is a sane real date; otherwise use the
    platform-recorded resolutionTime (script must then run after resolving).
    """
    now_ms = int(time.time() * 1000)
    close_time = market.get("closeTime")
    resolution_time = market.get("resolutionTime")
    if close_time and 0 < close_time <= now_ms + CLOSETIME_SANITY_WINDOW_MS:
        return int(close_time), "closeTime"
    if resolution_time:
        return int(resolution_time), "resolutionTime"
    raise DrawError(
        "This market has neither a usable closeTime nor a resolutionTime."
        " Set a close time at creation, or resolve it first."
    )


def _try_pulse(url: str, ts_ms: int, draw_ts_ms: int | None = None) -> dict:
    """GET a NIST pulse URL, retrying transient failures.

    ``ts_ms`` is the time encoded in ``url`` (the fallback URL asks for a later
    time); ``draw_ts_ms`` is the market's committed draw time, used only for
    messaging so a lag detected on the fallback URL still names the real close
    time. Defaults to ``ts_ms``.

    Transient 5xx/429 responses and connection errors are retried up to
    RETRY_ATTEMPTS with backoff, so nist_pulse only falls back to closeTime+1h
    when the beacon is genuinely unreachable, not on a single blip. A 404 is
    never retried, but it is ambiguous: it means no pulse exists at/after
    ``ts_ms``, which happens both when the draw time is genuinely in the future
    and when the beacon itself has stalled with its head behind a past draw
    time. The beacon's current head disambiguates the two.
    """
    draw_ts = ts_ms if draw_ts_ms is None else draw_ts_ms
    resp: requests.Response | None = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            resp = SESSION.get(url, timeout=20)
        except requests.RequestException as exc:
            if attempt < RETRY_ATTEMPTS:
                time.sleep(_retry_delay(attempt))
                continue
            raise DrawError(f"Could not reach NIST beacon ({url}): {exc}")
        code = resp.status_code
        if code == 404:
            now_ms = int(time.time() * 1000)
            if draw_ts > now_ms:
                draw_utc, _ = _fmt_time(draw_ts)
                raise FuturePulseError(
                    "No NIST pulse is published yet for this draw time "
                    f"({url}).\n"
                    f"The market draw time ({draw_utc}) is in the future or has"
                    " not closed; wait until after close, then rerun."
                )
            head = _beacon_head()
            head_ms = _iso_to_ms(str((head or {}).get("timeStamp", "")))
            if head is not None and head_ms is not None and head_ms < ts_ms:
                head_utc, _ = _fmt_time(head_ms)
                draw_utc, _ = _fmt_time(draw_ts)
                raise BeaconLagError(
                    "The NIST beacon appears to be stalled: its latest pulse is"
                    f" {head_utc} (index {head.get('pulseIndex', '?')}), but"
                    f" this draw time is {draw_utc}. No pulse exists at/after"
                    " the draw time yet - this is a NIST outage, not a market"
                    " issue.\n"
                    f"Beacon head : {NIST_BASE}/pulse/last\n"
                    "Retry after the beacon resumes publishing pulses."
                )
            raise DrawError(
                f"NIST beacon returned 404 for {url}, but its head is not"
                " before the draw time (unexpected beacon response)."
            )
        if code == 200:
            break
        if code not in RETRY_STATUSES:
            raise DrawError(f"NIST beacon error ({url}): HTTP {code}")
        if attempt < RETRY_ATTEMPTS:
            time.sleep(_retry_delay(attempt))
        else:
            raise DrawError(_unavailable_message("NIST beacon", code))
    try:
        data = resp.json()
    except ValueError as exc:
        raise DrawError(f"NIST beacon returned invalid JSON ({url}): {exc}")
    pulse = data.get("pulse", data)
    if not isinstance(pulse, dict) or not pulse.get("outputValue"):
        raise DrawError(f"NIST beacon returned an unexpected payload: {url}")
    return pulse


def nist_pulse(ts_ms: int) -> tuple[str, dict]:
    """Fetch the first NIST pulse issued at-or-after ts_ms.

    A 404 means no pulse exists at/after the draw time: either the draw time is
    genuinely in the future, or the beacon has stalled with its head behind a
    past draw time (see BeaconLagError). Both are reported to the user and never
    retried. Only genuine beacon availability failures trigger the documented
    fallback: the first pulse at-or-after ts_ms + PULSE_FALLBACK_OFFSET_MS.
    """
    primary = f"{NIST_BASE}/pulse/time/{ts_ms}"
    try:
        return primary, _try_pulse(primary, ts_ms)
    except (FuturePulseError, BeaconLagError):
        raise
    except DrawError:
        fallback_ms = ts_ms + PULSE_FALLBACK_OFFSET_MS
        fallback_url = f"{NIST_BASE}/pulse/time/{fallback_ms}"
        return fallback_url, _try_pulse(
            fallback_url, fallback_ms, draw_ts_ms=ts_ms
        )


def drand_round(ts_ms: int) -> int:
    """First drand round at or after ``ts_ms`` (round 1 is the earliest)."""
    delta = ts_ms - DRAND_GENESIS_MS
    if delta <= 0:
        return 1
    return -(-delta // DRAND_PERIOD_MS)  # ceiling division


def drand_round_time_ms(round_no: int) -> int:
    """Nominal publication time of a drand round, in milliseconds."""
    return DRAND_GENESIS_MS + round_no * DRAND_PERIOD_MS


def _validate_drand_payload(data: object, round_no: int) -> dict:
    """Return a normalized drand pulse, or raise DrawError if malformed."""
    if not isinstance(data, dict) or data.get("round") != round_no:
        raise DrawError(f"drand relay returned the wrong round (expected {round_no})")
    randomness = data.get("randomness")
    signature = data.get("signature")
    if not isinstance(randomness, str) or not re.fullmatch(
        r"[0-9a-fA-F]{64}", randomness
    ):
        raise DrawError("drand relay returned invalid randomness")
    if not isinstance(signature, str) or not signature:
        raise DrawError("drand relay returned no signature")
    return {
        "round": round_no,
        "randomness": randomness.lower(),
        "signature": signature,
    }


def _drand_fetch_one(base: str, round_no: int) -> tuple[str, dict] | None:
    """Fetch one round from one relay; None if that relay cannot serve it.

    Transient 5xx/429 responses and connection errors are retried like the
    other HTTP reads. A 404 means this relay has no record of the round, and
    any malformed payload is treated as a bad relay: both just move us on to
    the next relay, since a second independent relay must still agree.
    """
    url = f"{base}/public/{round_no}"
    resp: requests.Response | None = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            resp = SESSION.get(url, timeout=20)
        except requests.RequestException:
            if attempt < RETRY_ATTEMPTS:
                time.sleep(_retry_delay(attempt))
                continue
            return None
        code = resp.status_code
        if code == 200:
            break
        if code == 404 or code not in RETRY_STATUSES:
            return None
        if attempt < RETRY_ATTEMPTS:
            time.sleep(_retry_delay(attempt))
        else:
            return None
    try:
        data = resp.json()
    except ValueError:
        return None
    try:
        return url, _validate_drand_payload(data, round_no)
    except DrawError:
        return None


def drand_pulse(ts_ms: int) -> tuple[str, dict]:
    """Fetch the first drand round at/after ts_ms, confirmed by two relays."""
    round_no = drand_round(ts_ms)
    round_ms = drand_round_time_ms(round_no)
    if round_ms > int(time.time() * 1000) + 2000:  # small clock-skew allowance
        round_utc, _ = _fmt_time(round_ms)
        raise FutureRoundError(
            f"No drand round is published yet for this draw time (round"
            f" {round_no}, {round_utc}). Wait until after that time, then rerun."
        )
    checked: list[tuple[str, dict]] = []
    for base in DRAND_BASES:
        got = _drand_fetch_one(base, round_no)
        if got is None:
            continue
        checked.append(got)
        if len(checked) == 2:
            break
    if not checked:
        raise DrawError(
            "Could not reach any drand relay for round"
            f" {round_no}; try again in a few seconds."
        )
    if len(checked) < 2:
        raise DrawError(
            f"Only one drand relay served round {round_no}; cannot cross-check."
            " Try again in a few seconds."
        )
    (url, pulse), (_, other) = checked
    if pulse["randomness"] != other["randomness"]:
        raise DrawError(
            f"drand relays disagree on round {round_no}; refusing to draw."
        )
    return url, pulse


def to_result(output_hex: str, max_val: int) -> tuple[int, int]:
    """Map a 512-bit hex value into [1, max_val]. Returns (result, decimal)."""
    decimal_val = int(output_hex, 16)
    return (decimal_val % max_val) + 1, decimal_val


def ordinal(n: int) -> str:
    """1st, 2nd, 3rd, 4th, ... 11th, 12th, 13th, ..."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _fmt_time(ms: int) -> tuple[str, str]:
    utc_dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    et_dt = utc_dt.astimezone(ETF_TZ)
    return (
        utc_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
        et_dt.strftime("%Y-%m-%d %H:%M:%S %Z ET"),
    )


def _iso_to_ms(iso: str) -> int | None:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def _beacon_head() -> dict | None:
    """Return the beacon's newest published pulse, or None if unavailable.

    Used only to disambiguate a 404: if the head predates a *past* draw time the
    beacon itself is behind, which is a NIST outage rather than a market that
    has not closed.
    """
    try:
        resp = SESSION.get(f"{NIST_BASE}/pulse/last", timeout=20)
        if resp.status_code != 200:
            return None
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None
    pulse = data.get("pulse", data)
    return pulse if isinstance(pulse, dict) else None


def _gap_note(ts_ms: int, pulse: dict) -> str | None:
    """Warn when the chosen pulse is much later than the draw time."""
    pulse_ms = _iso_to_ms(str(pulse.get("timeStamp", "")))
    if pulse_ms is None or pulse_ms - ts_ms <= GAP_NOTE_THRESHOLD_MS:
        return None
    return (
        "NOTE           : the NIST beacon had a gap between the draw time and"
        " this pulse;\n"
        "               the draw uses the first available pulse at/after close"
        " (per the committed rule)."
    )


def format_proof(
    market_url: str,
    source: str,
    ts_ms: int,
    pulse_url: str,
    pulse: dict,
    max_val: int,
    result: int,
    decimal_val: int,
) -> str:
    utc, et = _fmt_time(ts_ms)
    note = _gap_note(ts_ms, pulse)
    lines = [
        "--- RESOLUTION PROOF ---",
        f"Market        : {market_url}",
        f"Draw Source   : {source} ({ts_ms} ms)",
        f"Draw Time     : {utc} ({et})",
        f"Target Range  : 1 to {max_val}",
        f"NIST API Link : {pulse_url}",
        f"Pulse Index   : {pulse.get('pulseIndex', '?')}",
        f"Pulse Time    : {pulse.get('timeStamp', '?')}",
        f"Output Hex    : {pulse['outputValue']}",
        f"Formula       : (Decimal_Value % {max_val}) + 1",
        f"Decimal_Value : {decimal_val}",
        f"FINAL RESULT  : {result}",
        "Verify        : open the NIST API Link above,",
        f"               compute int(outputValue, 16) % {max_val} + 1",
    ]
    if note:
        lines.append(note)
    return "\n".join(lines)


def format_drand_proof(
    market_url: str,
    source: str,
    ts_ms: int,
    pulse_url: str,
    pulse: dict,
    max_val: int,
    result: int,
    decimal_val: int,
) -> str:
    """Proof for a drand draw, laid out like the NIST proof."""
    utc, et = _fmt_time(ts_ms)
    round_utc, _ = _fmt_time(drand_round_time_ms(pulse["round"]))
    lines = [
        "--- RESOLUTION PROOF ---",
        f"Market        : {market_url}",
        f"Draw Source   : {source} ({ts_ms} ms) [drand]",
        f"Draw Time     : {utc} ({et})",
        f"Target Range  : 1 to {max_val}",
        f"Drand API Link: {pulse_url}",
        "Chain         : League of Entropy mainnet (30 s rounds)",
        f"Round         : {pulse['round']}",
        f"Round Time    : {round_utc}",
        f"Randomness    : {pulse['randomness']}",
        f"Formula       : (int(randomness, 16) % {max_val}) + 1",
        f"Decimal_Value : {decimal_val}",
        f"FINAL RESULT  : {result}",
        "Verify        : open the Drand API Link above,",
        f"               compute int(randomness, 16) % {max_val} + 1",
        "               (the round's BLS signature can be checked against",
        f"                the public key at {DRAND_BASES[0]}/info)",
    ]
    return "\n".join(lines)


def print_description(url: str, max_val: int, source: str = "drand") -> str:
    if source == "nist":
        return (
            "RANDOM NUMBER COMMITMENT\n"
            "\n"
            f"Market  : {url}\n"
            f"Range   : 1 to {max_val}\n"
            "\n"
            f"This market resolves to an integer in 1..{max_val}.\n"
            "\n"
            f"Result = (int(outputValue, 16) mod {max_val}) + 1\n"
            "where outputValue is the first NIST Randomness Beacon 2.0 pulse\n"
            "issued at or after this market's closeTime (pulses are normally 60 s\n"
            "apart; if the beacon had a service gap around close time, the first\n"
            "pulse after the gap is used):\n"
            "  https://beacon.nist.gov/beacon/2.0/pulse/time/<closeTime_ms>\n"
            "\n"
            "Anyone can verify: open that link, take outputValue (128 hex\n"
            f"characters), and compute int(outputValue, 16) mod {max_val} + 1.\n"
            "\n"
            "If the beacon is unreachable at resolution time, use the first pulse\n"
            "issued at or after closeTime + 1 hour.\n"
        )
    return (
        "RANDOM NUMBER COMMITMENT\n"
        "\n"
        f"Market  : {url}\n"
        f"Range   : 1 to {max_val}\n"
        "\n"
        f"This market resolves to an integer in 1..{max_val}.\n"
        "\n"
        f"Result = (int(randomness, 16) mod {max_val}) + 1\n"
        "where randomness is from the League of Entropy drand mainnet\n"
        '("default" chain, 30-second rounds). The round is the first one\n'
        "issued at or after this market's closeTime:\n"
        f"  round = ceil((closeTime_ms - {DRAND_GENESIS_MS}) / {DRAND_PERIOD_MS}),\n"
        "          minimum 1\n"
        f"  {DRAND_BASES[0]}/public/<round>\n"
        "\n"
        "Anyone can verify: open that link, take randomness (64 hex\n"
        f"characters), and compute int(randomness, 16) mod {max_val} + 1.\n"
        "Each round carries a BLS signature verifiable against the public\n"
        f"key at {DRAND_BASES[0]}/info; a draw is accepted only when two\n"
        "independent relays return the same randomness.\n"
        "\n"
        "If a relay is temporarily unreachable at resolution time, retry\n"
        "later: the round is historical and immutable, so no time-based\n"
        "fallback applies.\n"
    )


def trader_report(market: dict, x: int) -> str:
    """Describe the X-th unique trader of the market (or its absence)."""
    contract_id = market.get("id")
    if not contract_id:
        return "(trader lookup skipped: market has no id)"
    # Shortcut hint only. uniqueBettorCount counts bettors, which can include
    # users with only cancelled/open/redemption bets; the lookup below counts
    # *settled traders*, so this check is informational, not authoritative.
    known = market.get("uniqueBettorCount")
    if known is not None and known < x:
        return (
            f"No {ordinal(x)} unique trader: only {known} unique bettor(s)"
            " on this market."
        )
    try:
        uid, total = nth_settled_trader(contract_id, x)
    except DrawError:
        return "(trader lookup unavailable: Manifold bets API is temporarily unavailable)"
    if uid is None:
        return (
            f"No {ordinal(x)} unique trader: only {total} trader(s)"
            " with a settled bet on this market."
        )
    username = user_username(uid)
    if username:
        return (
            f"{ordinal(x)} unique trader (ranked by first settled bet):"
            f" @{username} (https://manifold.markets/{username})"
        )
    return (
        f"{ordinal(x)} unique trader (ranked by first settled bet):"
        f" {uid} (https://manifold.markets/{uid})"
    )


def _description_mentions_nist(market: dict) -> bool:
    """Best-effort check for an explicit NIST commitment in the description.

    Manifold descriptions are ProseMirror JSON objects, so search their
    serialized text as well as plain strings.
    """
    description = market.get("description")
    if description is None:
        return False
    if isinstance(description, str):
        text = description.lower()
    else:
        try:
            text = json.dumps(description, ensure_ascii=False).lower()
        except (TypeError, ValueError):
            text = str(description).lower()
    return "nist" in text


def _effective_source(market: dict, requested: str | None) -> str:
    """Select the algorithm from the market's creation date.

    Markets created before 2026-11-28 00:00 ET — or with no creation time —
    use the original NIST algorithm; later ones use drand. A description
    that explicitly commits to NIST also stays on NIST. An explicit
    ``--source drand`` is refused for a pre-cutoff market, so the date rule
    cannot be bypassed. ``requested=None`` means "choose by date".
    """
    created = market.get("createdTime")
    old = not isinstance(created, (int, float)) or created < DRAND_CUTOFF_MS
    if old or _description_mentions_nist(market):
        if requested == "drand":
            raise DrawError(
                "This market was created before 2026-11-28 00:00 ET (or is"
                " committed to NIST), so it must resolve with the NIST"
                " algorithm. Do not pass --source drand."
            )
        return "nist"
    return requested or "drand"


def run_draw(url: str, max_val: int, source: str | None = None) -> int:
    """Draw for a market; ``source=None`` selects by creation date."""
    slug = extract_slug(url)
    market = fetch_market(slug)
    effective = _effective_source(market, source)
    ts_ms, draw_time_source = select_draw_time(market)
    if effective == "nist":
        pulse_url, pulse = nist_pulse(ts_ms)
        result, decimal_val = to_result(pulse["outputValue"], max_val)
        proof = format_proof(
            url, draw_time_source, ts_ms, pulse_url, pulse,
            max_val, result, decimal_val,
        )
    else:
        pulse_url, pulse = drand_pulse(ts_ms)
        result, decimal_val = to_result(pulse["randomness"], max_val)
        proof = format_drand_proof(
            url, draw_time_source, ts_ms, pulse_url, pulse,
            max_val, result, decimal_val,
        )
    print(proof)
    if effective == "drand" and source is None:
        print(
            "NOTE: drand selected (market created on/after 2026-11-28 ET);"
            " earlier markets use the NIST algorithm.",
            file=sys.stderr,
        )
    print(trader_report(market, result))
    return result


def ask_loop(source: str | None = None) -> None:
    """Interactively prompt for a market URL and range until the user exits."""
    label = source or "date-selected"
    print(f"RandGen: verifiable {label} draw for Manifold markets.")
    print("Enter a market URL and a range (1..MAX); empty URL exits.\n")
    while True:
        try:
            url = input("Market URL> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not url:
            return
        try:
            max_val = input("Range (1..MAX)> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        try:
            max_val = int(max_val)
        except ValueError:
            print(f"ERROR: not an integer: {max_val}\n")
            continue
        if not (2 <= max_val <= MAX_RANGE_CAP):
            print(f"ERROR: max must be between 2 and {MAX_RANGE_CAP}\n")
            continue
        print()
        try:
            run_draw(url, max_val, source=source)
        except DrawError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
        print()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Verifiable random draw for a Manifold market. Markets"
        " created on/after 2026-11-28 00:00 ET use the drand beacon; earlier"
        " ones use the NIST beacon. Range is always 1..MAX."
    )
    parser.add_argument("url", nargs="?", help="Manifold market URL")
    parser.add_argument(
        "max", type=int, nargs="?", help="upper bound of the range (inclusive)"
    )
    parser.add_argument(
        "--source",
        choices=("drand", "nist"),
        default=None,
        help="force a source instead of choosing by market creation date",
    )
    parser.add_argument(
        "--ask",
        action="store_true",
        help="prompt interactively for the market URL and range",
    )
    parser.add_argument(
        "--description",
        action="store_true",
        help="print the pre-commit market-description text and exit",
    )
    args = parser.parse_args(argv)
    source = args.source  # None = choose by market creation date

    if args.ask:
        ask_loop(source=source)
        return 0

    if not args.url or args.max is None:
        parser.error("a market URL and a max value are required (or use --ask)")

    if not (2 <= args.max <= MAX_RANGE_CAP):
        parser.error(f"max must be between 2 and {MAX_RANGE_CAP}")

    if args.description:
        print(print_description(args.url, args.max, source=source or "drand"))
        return 0

    try:
        run_draw(args.url, args.max, source=source)
    except DrawError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))