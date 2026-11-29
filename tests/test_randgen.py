import io
import unittest
from unittest import mock

import requests

import randgen


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.text = ""

    def raise_for_status(self):
        if self.status_code != 200:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload


DROP_URL = "https://manifold.markets/CTrainICP/will-the-price-of-icp-hit-5-by-oct1"
SLUG = "will-the-price-of-icp-hit-5-by-oct1"

NIST_PULSE = {
    "pulse": {
        "pulseIndex": 547534,
        "timeStamp": "2023-11-14T22:14:00.000Z",
        "outputValue": "FF" * 64,
    }
}


class TestExtractSlug(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(randgen.extract_slug(DROP_URL), SLUG)

    def test_with_query(self):
        self.assertEqual(randgen.extract_slug(DROP_URL + "?tab=graph"), SLUG)

    def test_with_fragment(self):
        self.assertEqual(randgen.extract_slug(DROP_URL + "#comment-1"), SLUG)

    def test_trailing_slash(self):
        self.assertEqual(randgen.extract_slug(DROP_URL + "/"), SLUG)

    def test_www_host(self):
        self.assertEqual(
            randgen.extract_slug("https://www.manifold.markets/u/" + SLUG), SLUG
        )

    def test_bad_host(self):
        with self.assertRaises(randgen.DrawError):
            randgen.extract_slug("https://example.com/foo/bar")

    def test_no_slug(self):
        with self.assertRaises(randgen.DrawError):
            randgen.extract_slug("https://manifold.markets")


class TestSelectDrawTime(unittest.TestCase):
    NOW = int(randgen.time.time() * 1000)

    def test_normal_close_time(self):
        market = {"closeTime": self.NOW + 1000, "resolutionTime": None}
        ts, source = randgen.select_draw_time(market)
        self.assertEqual((ts, source), (self.NOW + 1000, "closeTime"))

    def test_past_close_time(self):
        market = {"closeTime": self.NOW - 1000, "resolutionTime": None}
        ts, source = randgen.select_draw_time(market)
        self.assertEqual(source, "closeTime")

    def test_far_future_placeholder_uses_resolution_time(self):
        market = {
            "closeTime": 253392799500000,  # Manifold ~year-10000 placeholder
            "resolutionTime": self.NOW - 500,
        }
        ts, source = randgen.select_draw_time(market)
        self.assertEqual(source, "resolutionTime")
        self.assertEqual(ts, self.NOW - 500)

    def test_no_close_uses_resolution_time(self):
        market = {"closeTime": None, "resolutionTime": 1234}
        self.assertEqual(randgen.select_draw_time(market), (1234, "resolutionTime"))

    def test_neither_raises(self):
        with self.assertRaises(randgen.DrawError):
            randgen.select_draw_time({"closeTime": None, "resolutionTime": None})


class TestToResult(unittest.TestCase):
    def test_known_value(self):
        self.assertEqual(randgen.to_result("ff", 100), (56, 255))

    def test_range_always_1_to_max(self):
        for i in range(200):
            result, _ = randgen.to_result(f"{i:X}{i:X}{i:X}{i:X}", 100)
            self.assertTrue(1 <= result <= 100)

    def test_max_bounds(self):
        result, _ = randgen.to_result("FF" * 64, 2)
        self.assertIn(result, (1, 2))


class TestDrandRound(unittest.TestCase):
    def test_known_market_close_time(self):
        self.assertEqual(randgen.drand_round(1795744500000), 6677115)

    def test_round_time_matches_close_time(self):
        self.assertEqual(randgen.drand_round_time_ms(6677115), 1795744500000)

    def test_exact_boundary_uses_that_round(self):
        ts = randgen.DRAND_GENESIS_MS + 42 * randgen.DRAND_PERIOD_MS
        self.assertEqual(randgen.drand_round(ts), 42)

    def test_one_ms_after_boundary_uses_next_round(self):
        ts = randgen.DRAND_GENESIS_MS + 42 * randgen.DRAND_PERIOD_MS + 1
        self.assertEqual(randgen.drand_round(ts), 43)

    def test_one_ms_before_boundary_uses_same_round(self):
        ts = randgen.DRAND_GENESIS_MS + 42 * randgen.DRAND_PERIOD_MS - 1
        self.assertEqual(randgen.drand_round(ts), 42)

    def test_pre_genesis_clamps_to_first_round(self):
        self.assertEqual(randgen.drand_round(1), 1)
        self.assertEqual(randgen.drand_round(randgen.DRAND_GENESIS_MS), 1)


DRAND_PULSE = {
    "round": 6677115,
    "randomness": (
        "ae0cf2a2ef541430d0f1c278ffb2c4ff95622b6a4f7dceb2991e72dba08f98a0"
    ),
    "signature": "ab" * 96,
    "previous_signature": "cd" * 96,
}
DRAND_TS = 1795744500000  # 2026-11-27T01:55:00Z, round 6677115


class TestDrandPulse(unittest.TestCase):
    def test_two_relays_agree(self):
        side_effect = [FakeResponse(DRAND_PULSE), FakeResponse(DRAND_PULSE)]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect) as get:
            url, pulse = randgen.drand_pulse(DRAND_TS)
        self.assertIn("/public/6677115", url)
        self.assertEqual(pulse["randomness"], DRAND_PULSE["randomness"])
        self.assertEqual(get.call_count, 2)

    def test_known_draw_result(self):
        side_effect = [FakeResponse(DRAND_PULSE), FakeResponse(DRAND_PULSE)]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect):
            _, pulse = randgen.drand_pulse(DRAND_TS)
        self.assertEqual(randgen.to_result(pulse["randomness"], 100)[0], 9)

    def test_failover_after_transient_relay(self):
        side_effect = [
            FakeResponse(None, status_code=503),
            FakeResponse(None, status_code=503),
            FakeResponse(None, status_code=503),
            FakeResponse(DRAND_PULSE),
            FakeResponse(DRAND_PULSE),
        ]
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ) as get, mock.patch.object(randgen.time, "sleep"):
            _, pulse = randgen.drand_pulse(DRAND_TS)
        self.assertEqual(pulse["randomness"], DRAND_PULSE["randomness"])
        self.assertEqual(get.call_count, 5)

    def test_404_moves_to_next_relay(self):
        side_effect = [
            FakeResponse(None, status_code=404),
            FakeResponse(DRAND_PULSE),
            FakeResponse(DRAND_PULSE),
        ]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect) as get:
            _, pulse = randgen.drand_pulse(DRAND_TS)
        self.assertEqual(pulse["randomness"], DRAND_PULSE["randomness"])
        self.assertEqual(get.call_count, 3)

    def test_malformed_payload_is_skipped(self):
        bad = dict(DRAND_PULSE, randomness="xyz")
        side_effect = [
            FakeResponse(bad),
            FakeResponse(DRAND_PULSE),
            FakeResponse(DRAND_PULSE),
        ]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect):
            _, pulse = randgen.drand_pulse(DRAND_TS)
        self.assertEqual(pulse["randomness"], DRAND_PULSE["randomness"])

    def test_relays_disagree_raises(self):
        other = dict(DRAND_PULSE, randomness="11" * 32)
        side_effect = [FakeResponse(DRAND_PULSE), FakeResponse(other)]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect):
            with self.assertRaises(randgen.DrawError) as ctx:
                randgen.drand_pulse(DRAND_TS)
        self.assertIn("disagree", str(ctx.exception))

    def test_only_one_relay_raises(self):
        side_effect = [
            FakeResponse(DRAND_PULSE),
            FakeResponse(None, status_code=404),
            FakeResponse(None, status_code=404),
            FakeResponse(None, status_code=404),
        ]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect):
            with self.assertRaises(randgen.DrawError) as ctx:
                randgen.drand_pulse(DRAND_TS)
        self.assertIn("Only one", str(ctx.exception))

    def test_all_relays_unreachable_raises(self):
        side_effect = [requests.ConnectionError("down")] * (
            len(randgen.DRAND_BASES) * randgen.RETRY_ATTEMPTS
        )
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ), mock.patch.object(randgen.time, "sleep"):
            with self.assertRaises(randgen.DrawError) as ctx:
                randgen.drand_pulse(DRAND_TS)
        self.assertIn("Could not reach any drand relay", str(ctx.exception))

    def test_future_round_raises_without_http(self):
        future_ts = DRAND_TS + 60_000
        with mock.patch.object(
            randgen.time, "time", return_value=DRAND_TS // 1000 - 10
        ), mock.patch.object(randgen.SESSION, "get") as get:
            with self.assertRaises(randgen.FutureRoundError):
                randgen.drand_pulse(future_ts)
        get.assert_not_called()


class TestFetchMarket(unittest.TestCase):
    def test_ok(self):
        fake = FakeResponse({"id": "x", "closeTime": 1})
        with mock.patch.object(randgen.SESSION, "get", return_value=fake):
            self.assertEqual(randgen.fetch_market("slug")["id"], "x")

    def test_not_found(self):
        fake = FakeResponse({"message": "Contract not found"}, status_code=404)
        fake.text = '{"message": "Contract not found"}'
        with mock.patch.object(randgen.SESSION, "get", return_value=fake):
            with self.assertRaises(randgen.DrawError):
                randgen.fetch_market("nope")

    def test_server_error_raises_clean_error(self):
        fake = FakeResponse({"message": "Service Unavailable"}, status_code=503)
        with mock.patch.object(
            randgen.SESSION, "get", return_value=fake
        ) as get, mock.patch.object(randgen.time, "sleep"):
            with self.assertRaises(randgen.DrawError) as ctx:
                randgen.fetch_market("slug")
        self.assertEqual(get.call_count, randgen.RETRY_ATTEMPTS)
        self.assertIn("temporarily unavailable", str(ctx.exception))

    def test_recovers_after_transient(self):
        market = {"id": "x", "closeTime": 1}
        side_effect = [
            FakeResponse({"message": "no healthy upstream"}, status_code=503),
            FakeResponse({"message": "no healthy upstream"}, status_code=503),
            FakeResponse(market),
        ]
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ) as get, mock.patch.object(randgen.time, "sleep"):
            self.assertEqual(randgen.fetch_market("slug")["id"], "x")
        self.assertEqual(get.call_count, 3)


class TestNistPulse(unittest.TestCase):
    def test_returns_url_and_pulse(self):
        with mock.patch.object(
            randgen.SESSION, "get", return_value=FakeResponse(NIST_PULSE)
        ) as get:
            url, pulse = randgen.nist_pulse(1700000040000)
            self.assertIn("/pulse/time/1700000040000", url)
            self.assertEqual(pulse["outputValue"], "FF" * 64)
            get.assert_called_once()

    def test_fallback_on_unreachable(self):
        side_effect = [
            requests.ConnectionError("down"),
            requests.ConnectionError("down"),
            requests.ConnectionError("down"),
            FakeResponse(NIST_PULSE),
        ]
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ) as get, mock.patch.object(randgen.time, "sleep"):
            url, pulse = randgen.nist_pulse(1700000040000)
            self.assertIn(str(1700000040000 + randgen.PULSE_FALLBACK_OFFSET_MS), url)
            self.assertEqual(get.call_count, 4)

    def test_fallback_on_server_error(self):
        side_effect = [
            FakeResponse(None, status_code=500),
            FakeResponse(None, status_code=500),
            FakeResponse(None, status_code=500),
            FakeResponse(NIST_PULSE),
        ]
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ) as get, mock.patch.object(randgen.time, "sleep"):
            url, _ = randgen.nist_pulse(1700000040000)
            self.assertIn(str(1700000040000 + randgen.PULSE_FALLBACK_OFFSET_MS), url)
            self.assertEqual(get.call_count, 4)

    def test_transient_recovers_without_fallback(self):
        side_effect = [
            FakeResponse(None, status_code=503),
            FakeResponse(None, status_code=503),
            FakeResponse(NIST_PULSE),
        ]
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ) as get, mock.patch.object(randgen.time, "sleep"):
            url, pulse = randgen.nist_pulse(1700000040000)
            self.assertIn(str(1700000040000), url)
            self.assertNotIn(str(1700000040000 + randgen.PULSE_FALLBACK_OFFSET_MS), url)
            self.assertEqual(get.call_count, 3)

    def test_future_404_raises_future_pulse(self):
        future_ts = int(randgen.time.time() * 1000) + 3_600_000
        side_effect = [FakeResponse(None, status_code=404)]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect) as get:
            with self.assertRaises(randgen.FuturePulseError):
                randgen.nist_pulse(future_ts)
            self.assertEqual(get.call_count, 1)

    def test_past_404_with_lagging_beacon_raises_beacon_lag(self):
        ts = 1700000040000  # in the past
        head = {"pulse": {"pulseIndex": 5, "timeStamp": "2023-11-14T22:00:00.000Z"}}
        side_effect = [FakeResponse(None, status_code=404), FakeResponse(head)]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect) as get:
            with self.assertRaises(randgen.BeaconLagError) as ctx:
                randgen.nist_pulse(ts)
            self.assertEqual(get.call_count, 2)
        msg = str(ctx.exception)
        self.assertIn("stalled", msg)
        self.assertIn("index 5", msg)
        self.assertIn("NIST outage", msg)

    def test_past_404_with_unknown_head_falls_back(self):
        ts = 1700000040000
        side_effect = [
            FakeResponse(None, status_code=404),
            FakeResponse(None, status_code=503),
            FakeResponse(NIST_PULSE),
        ]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect) as get:
            url, _ = randgen.nist_pulse(ts)
            self.assertIn(str(ts + randgen.PULSE_FALLBACK_OFFSET_MS), url)
            self.assertEqual(get.call_count, 3)

    def test_fallback_lag_reports_original_draw_time(self):
        ts = 1700000040000  # 2023-11-14T22:14:00Z
        head = {"pulse": {"pulseIndex": 5, "timeStamp": "2023-11-14T22:00:00.000Z"}}
        side_effect = [
            FakeResponse(None, status_code=404),  # primary pulse/time
            FakeResponse(None, status_code=503),  # primary beacon head -> None
            FakeResponse(None, status_code=404),  # fallback pulse/time
            FakeResponse(head),                   # fallback beacon head
        ]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect):
            with self.assertRaises(randgen.BeaconLagError) as ctx:
                randgen.nist_pulse(ts)
        msg = str(ctx.exception)
        self.assertIn("2023-11-14 22:14:00 UTC", msg)
        self.assertNotIn("23:14:00", msg)


class TestProofGapNote(unittest.TestCase):
    def test_no_note_without_gap(self):
        proof = randgen.format_proof(
            DROP_URL, "closeTime", 1700000040000,
            "url", NIST_PULSE["pulse"], 100,
            randgen.to_result(NIST_PULSE["pulse"]["outputValue"], 100)[0],
            randgen.to_result(NIST_PULSE["pulse"]["outputValue"], 100)[1],
        )
        self.assertNotIn("NOTE", proof)

    def test_note_when_pulse_much_later(self):
        far_pulse = {
            "pulseIndex": 1920000,
            "timeStamp": "2025-11-13T14:00:00.000Z",
            "outputValue": "FF" * 64,
        }
        proof = randgen.format_proof(
            DROP_URL, "closeTime", 1759644998374,
            "url", far_pulse, 100,
            randgen.to_result(far_pulse["outputValue"], 100)[0],
            randgen.to_result(far_pulse["outputValue"], 100)[1],
        )
        self.assertIn("NOTE", proof)
        self.assertIn("had a gap", proof)


class TestDrandProof(unittest.TestCase):
    def test_proof_fields(self):
        pulse = {
            "round": 6677115,
            "randomness": DRAND_PULSE["randomness"],
        }
        proof = randgen.format_drand_proof(
            DROP_URL, "closeTime", DRAND_TS,
            "https://api.drand.sh/public/6677115", pulse, 100, 9, 42,
        )
        self.assertIn("Drand API Link: https://api.drand.sh/public/6677115", proof)
        self.assertIn("Round         : 6677115", proof)
        self.assertIn("Round Time    : 2026-11-27 01:55:00 UTC", proof)
        self.assertIn("Randomness    : " + DRAND_PULSE["randomness"], proof)
        self.assertIn("FINAL RESULT  : 9", proof)
        self.assertIn("% 100", proof)

    def test_description_drand(self):
        text = randgen.print_description(DROP_URL, 100)
        self.assertIn("drand", text)
        self.assertIn("ceil((closeTime_ms - 1595431050000) / 30000)", text)
        self.assertIn("public/<round>", text)
        self.assertIn("mod 100", text)
        self.assertNotIn("closeTime + 1 hour", text)

    def test_description_nist_unchanged(self):
        text = randgen.print_description(DROP_URL, 100, source="nist")
        self.assertIn("NIST Randomness Beacon 2.0", text)
        self.assertIn("closeTime + 1 hour", text)


class TestMainPipeline(unittest.TestCase):
    def test_run_draw_end_to_end(self):
        market = {
            "id": "m1",
            "uniqueBettorCount": 100,
            "closeTime": 1700000040000,
            "resolutionTime": None,
        }
        bets = [
            {
                "id": f"b{i}",
                "userId": f"u{i}",
                "createdTime": i,
                "isFilled": True,
                "isCancelled": False,
                "isRedemption": False,
            }
            for i in range(96)
        ]
        side_effect = [
            FakeResponse(market),
            FakeResponse(NIST_PULSE),
            FakeResponse(bets),
            FakeResponse({"id": "u95", "username": "alice"}),
        ]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect) as get:
            result = randgen.run_draw(DROP_URL, 100, source="nist")
        self.assertEqual(randgen.to_result("FF" * 64, 100)[0], result)
        self.assertEqual(result, 96)
        self.assertEqual(get.call_count, 4)

    def test_description_output(self):
        text = randgen.print_description(DROP_URL, 100, source="nist")
        self.assertIn("1 to 100", text)
        self.assertIn("mod 100", text)
        self.assertIn("closeTime + 1 hour", text)


class TestFetchBets(unittest.TestCase):
    def test_builds_params_and_returns_list(self):
        fake = FakeResponse([])
        with mock.patch.object(randgen.SESSION, "get", return_value=fake) as get:
            out = randgen.fetch_bets("m1", after="b5", limit=50)
        self.assertEqual(out, [])
        self.assertEqual(get.call_args.args[0], randgen.MANIFOLD_API + "/v0/bets")
        self.assertEqual(
            get.call_args.kwargs["params"],
            {"contractId": "m1", "order": "asc", "limit": 50, "after": "b5"},
        )

    def test_network_error_raises(self):
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=requests.ConnectionError("down")
        ):
            with self.assertRaises(randgen.DrawError):
                randgen.fetch_bets("m1")

    def test_recovers_after_transient(self):
        side_effect = [
            FakeResponse({"message": "no healthy upstream"}, status_code=503),
            FakeResponse({"message": "no healthy upstream"}, status_code=502),
            FakeResponse([]),
        ]
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ) as get, mock.patch.object(randgen.time, "sleep"):
            self.assertEqual(randgen.fetch_bets("m1"), [])
        self.assertEqual(get.call_count, 3)


class TestNthSettledTrader(unittest.TestCase):
    def _bet(self, bet_id, user_id, filled=True, cancelled=False, redemption=False):
        return {
            "id": bet_id,
            "userId": user_id,
            "createdTime": 1,
            "isFilled": filled,
            "isCancelled": cancelled,
            "isRedemption": redemption,
        }

    def test_found_within_one_page(self):
        bets = [self._bet("b1", "u1"), self._bet("b2", "u2"), self._bet("b3", "u3")]
        with mock.patch.object(randgen.SESSION, "get", return_value=FakeResponse(bets)):
            uid, total = randgen.nth_settled_trader("m1", 2)
        self.assertEqual(uid, "u2")
        self.assertEqual(total, 3)

    def test_skips_unfilled_canceled_and_redemptions(self):
        bets = [
            self._bet("b1", "u1", filled=False, cancelled=True),
            self._bet("b2", "u1", filled=False),
            self._bet("b3", "u1", redemption=True),
            self._bet("b4", "u2"),
        ]
        with mock.patch.object(randgen.SESSION, "get", return_value=FakeResponse(bets)):
            uid, total = randgen.nth_settled_trader("m1", 1)
        self.assertEqual(uid, "u2")
        self.assertEqual(total, 1)

    def test_deduplicates_same_user(self):
        bets = [self._bet("b1", "u1"), self._bet("b2", "u1"), self._bet("b3", "u2")]
        with mock.patch.object(randgen.SESSION, "get", return_value=FakeResponse(bets)):
            uid, total = randgen.nth_settled_trader("m1", 2)
        self.assertEqual(uid, "u2")

    def test_pages_forward_with_after_cursor(self):
        page1 = [self._bet(f"b{i}", f"u{i}") for i in range(1000)]
        page2 = [self._bet("b1000", "u1000")]
        calls = []

        def fake_fetch(contract_id, after=None, limit=1000):
            calls.append(after)
            return page2 if after else page1

        with mock.patch.object(randgen, "fetch_bets", side_effect=fake_fetch):
            uid, total = randgen.nth_settled_trader("m1", 1001)
        self.assertEqual(uid, "u1000")
        self.assertEqual(calls, [None, "b999"])

    def test_nth_beyond_total(self):
        bets = [self._bet("b1", "u1")]
        with mock.patch.object(randgen.SESSION, "get", return_value=FakeResponse(bets)):
            uid, total = randgen.nth_settled_trader("m1", 5)
        self.assertIsNone(uid)
        self.assertEqual(total, 1)


class TestTraderReport(unittest.TestCase):
    def test_no_nth_when_count_hint_below_x(self):
        market = {"id": "m1", "uniqueBettorCount": 3}
        with mock.patch.object(randgen.SESSION, "get") as get:
            line = randgen.trader_report(market, 10)
        get.assert_not_called()
        self.assertIn("No 10th unique trader", line)
        self.assertIn("3", line)

    def test_unavailable_is_short(self):
        market = {"id": "m1", "uniqueBettorCount": 5}
        with mock.patch.object(
            randgen, "fetch_bets", side_effect=randgen.DrawError("boom")
        ):
            line = randgen.trader_report(market, 1)
        self.assertIn("trader lookup unavailable:", line)
        self.assertIn("temporarily unavailable", line)
        self.assertNotIn("boom", line)

    def test_found_reports_username(self):
        market = {"id": "m1", "uniqueBettorCount": 5}
        bet = {
            "id": "b1",
            "userId": "u1",
            "createdTime": 1,
            "isFilled": True,
            "isCancelled": False,
            "isRedemption": False,
        }
        side_effect = [
            FakeResponse([bet]),
            FakeResponse({"id": "u1", "username": "alice"}),
        ]
        with mock.patch.object(randgen.SESSION, "get", side_effect=side_effect):
            line = randgen.trader_report(market, 1)
        self.assertIn("1st unique trader", line)
        self.assertIn("@alice", line)

    def test_username_unresolvable_falls_back_to_id(self):
        market = {"id": "m1", "uniqueBettorCount": 1}
        bet = {
            "id": "b1",
            "userId": "u1",
            "createdTime": 1,
            "isFilled": True,
            "isCancelled": False,
            "isRedemption": False,
        }
        missing = FakeResponse({"message": "nope"}, status_code=404)
        with mock.patch.object(randgen.SESSION, "get", side_effect=[FakeResponse([bet]), missing]):
            line = randgen.trader_report(market, 1)
        self.assertIn("u1", line)
        self.assertNotIn("alice", line)

    def test_username_recovers_after_transient(self):
        market = {"id": "m1", "uniqueBettorCount": 1}
        bet = {
            "id": "b1",
            "userId": "u1",
            "createdTime": 1,
            "isFilled": True,
            "isCancelled": False,
            "isRedemption": False,
        }
        side_effect = [
            FakeResponse([bet]),
            FakeResponse({"message": "no healthy upstream"}, status_code=503),
            FakeResponse({"message": "no healthy upstream"}, status_code=503),
            FakeResponse({"id": "u1", "username": "alice"}),
        ]
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ) as get, mock.patch.object(randgen.time, "sleep"):
            line = randgen.trader_report(market, 1)
        self.assertEqual(get.call_count, 4)
        self.assertIn("@alice", line)
        self.assertNotIn("(https://manifold.markets/u1)", line)


class TestAskLoop(unittest.TestCase):
    def test_ask_loop_runs_draw_and_exits_on_empty_url(self):
        market = {
            "id": "m1",
            "uniqueBettorCount": 100,
            "closeTime": 1700000040000,
            "resolutionTime": None,
        }
        bets = [
            {
                "id": f"b{i}",
                "userId": f"u{i}",
                "createdTime": i,
                "isFilled": True,
                "isCancelled": False,
                "isRedemption": False,
            }
            for i in range(96)
        ]
        side_effect = [
            FakeResponse(market),
            FakeResponse(NIST_PULSE),
            FakeResponse(bets),
            FakeResponse({"id": "u95", "username": "alice"}),
        ]
        inputs = iter([DROP_URL, "100", ""])
        with mock.patch("builtins.input", side_effect=inputs), mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            randgen.ask_loop(source="nist")
        self.assertIn("FINAL RESULT", out.getvalue())
        self.assertIn("@alice", out.getvalue())

    def test_ask_loop_rejects_bad_max(self):
        inputs = iter([DROP_URL, "-3", "", ""])
        with mock.patch("builtins.input", side_effect=inputs), mock.patch(
            "sys.stdout", new_callable=io.StringIO
        ) as out:
            randgen.ask_loop()
        self.assertIn("must be between 2", out.getvalue())


class TestSourceDispatch(unittest.TestCase):
    def _market(self, description="", created_time=None):
        return {
            "id": "m1",
            "uniqueBettorCount": 0,
            "closeTime": DRAND_TS,
            "resolutionTime": None,
            "description": description,
            "createdTime": (
                randgen.DRAND_CUTOFF_MS + 1 if created_time is None else created_time
            ),
        }

    def _run(self, market, source=None, nist=False):
        use_nist = source == "nist" or nist
        pulse = NIST_PULSE if use_nist else DRAND_PULSE
        side_effect = [FakeResponse(market)] + [FakeResponse(pulse)] * (
            1 if use_nist else 2
        )
        with mock.patch.object(
            randgen.SESSION, "get", side_effect=side_effect
        ), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            result = randgen.run_draw(DROP_URL, 100, source=source)
        return result, out.getvalue()

    def test_default_draw_uses_drand(self):
        result, text = self._run(self._market())
        self.assertEqual(result, 9)
        self.assertIn("FINAL RESULT  : 9", text)
        self.assertIn("[drand]", text)

    def test_pre_cutoff_market_uses_nist(self):
        market = self._market(created_time=randgen.DRAND_CUTOFF_MS - 1)
        result, text = self._run(market, nist=True)
        self.assertEqual(result, randgen.to_result("FF" * 64, 100)[0])
        self.assertIn("NIST API Link", text)

    def test_exactly_at_cutoff_uses_drand(self):
        market = self._market(created_time=randgen.DRAND_CUTOFF_MS)
        result, _ = self._run(market)
        self.assertEqual(result, 9)

    def test_one_ms_before_cutoff_uses_nist(self):
        market = self._market(created_time=randgen.DRAND_CUTOFF_MS - 1)
        _, text = self._run(market, nist=True)
        self.assertIn("NIST API Link", text)

    def test_missing_created_time_uses_nist(self):
        market = self._market()
        del market["createdTime"]
        _, text = self._run(market, nist=True)
        self.assertIn("NIST API Link", text)

    def test_nist_description_on_new_market_uses_nist(self):
        description = {
            "type": "doc",
            "content": [{"text": "resolve using the NIST Randomness Beacon"}],
        }
        _, text = self._run(self._market(description), nist=True)
        self.assertIn("NIST API Link", text)

    def test_explicit_drand_on_old_market_is_refused(self):
        market = self._market(created_time=randgen.DRAND_CUTOFF_MS - 1)
        with mock.patch.object(
            randgen.SESSION, "get", return_value=FakeResponse(market)
        ) as get:
            with self.assertRaises(randgen.DrawError) as ctx:
                randgen.run_draw(DROP_URL, 100, source="drand")
        self.assertIn("Do not pass --source drand", str(ctx.exception))
        self.assertEqual(get.call_count, 1)

    def test_explicit_drand_on_nist_description_is_refused(self):
        market = self._market("NIST Randomness Beacon commitment")
        with mock.patch.object(
            randgen.SESSION, "get", return_value=FakeResponse(market)
        ):
            with self.assertRaises(randgen.DrawError):
                randgen.run_draw(DROP_URL, 100, source="drand")

    def test_nist_source_keeps_original_path(self):
        result, text = self._run(self._market(), source="nist")
        self.assertEqual(result, randgen.to_result("FF" * 64, 100)[0])
        self.assertIn("NIST API Link", text)

    def test_cli_source_flag(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            randgen.main([DROP_URL, "100", "--description"])
            default_text = out.getvalue()
        self.assertIn("drand", default_text)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            randgen.main([DROP_URL, "100", "--source", "nist", "--description"])
            nist_text = out.getvalue()
        self.assertIn("NIST Randomness Beacon 2.0", nist_text)


if __name__ == "__main__":
    unittest.main()