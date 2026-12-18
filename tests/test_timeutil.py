import os
import sys
import unittest
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.timeutil import (
    DEFAULT_TIMEZONE,
    before_cutoff,
    get_timezone,
    local_date,
    local_greeting_period,
    next_cutoff,
    normalize_cutoffs,
    parse_datetime,
    to_timezone,
)


class TimeutilTests(unittest.TestCase):
    def test_dublin_winter_is_utc_and_summer_is_utc_plus_one(self):
        winter = parse_datetime("2026-12-18T16:00:00Z")
        summer = parse_datetime("2026-06-18T16:00:00Z")
        winter_local = to_timezone(winter, "Europe/Dublin")
        summer_local = to_timezone(summer, "Europe/Dublin")
        self.assertEqual(winter_local.utcoffset().total_seconds(), 0)
        self.assertEqual(winter_local.hour, 16)
        self.assertEqual(summer_local.utcoffset().total_seconds(), 3600)
        self.assertEqual(summer_local.hour, 17)
        self.assertEqual(winter_local.tzname(), "GMT")
        self.assertEqual(summer_local.tzname(), "IST")

    def test_eu_dst_boundaries_2026(self):
        # EU DST starts last Sunday in March (29 Mar 2026 01:00 UTC) and ends
        # last Sunday in October (25 Oct 2026 01:00 UTC).
        tz = get_timezone("Europe/Dublin")
        before_start = datetime(2026, 3, 29, 0, 59, tzinfo=timezone.utc).astimezone(tz)
        at_start = datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc).astimezone(tz)
        self.assertEqual(before_start.utcoffset().total_seconds(), 0)
        self.assertEqual(at_start.utcoffset().total_seconds(), 3600)
        self.assertEqual(at_start.hour, 2)
        before_end = datetime(2026, 10, 25, 0, 59, tzinfo=timezone.utc).astimezone(tz)
        at_end = datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc).astimezone(tz)
        self.assertEqual(before_end.utcoffset().total_seconds(), 3600)
        self.assertEqual(at_end.utcoffset().total_seconds(), 0)
        self.assertEqual(at_end.hour, 1)

    def test_naive_timestamps_are_interpreted_in_dublin_local_time(self):
        winter_naive = parse_datetime("2026-12-18 16:00:00")
        summer_naive = parse_datetime("2026-06-18 17:00:00")
        self.assertEqual(winter_naive.astimezone(timezone.utc).hour, 16)
        self.assertEqual(summer_naive.astimezone(timezone.utc).hour, 16)
        self.assertEqual(parse_datetime("2026-12-18").date().isoformat(), "2026-12-18")
        self.assertIsNone(parse_datetime("not a date"))
        self.assertIsNone(parse_datetime(None))
        self.assertEqual(DEFAULT_TIMEZONE, "Europe/Dublin")

    def test_local_date_and_greeting_across_timezone_boundary(self):
        # 23:30 UTC on 18 Dec is 23:30 GMT in Dublin (same date), but at a
        # fixed UTC+2 offset it is already 19 Dec 01:30.
        instant = parse_datetime("2026-12-18T23:30:00Z")
        self.assertEqual(local_date(instant, "Europe/Dublin").isoformat(), "2026-12-18")
        self.assertEqual(local_greeting_period(instant, "Europe/Dublin"), "evening")
        self.assertEqual(local_date(instant, "UTC+02:00").isoformat(), "2026-12-19")
        self.assertEqual(local_date(instant, "Europe/London").isoformat(), "2026-12-18")
        morning = parse_datetime("2026-12-18T08:00:00Z")
        self.assertEqual(local_greeting_period(morning, "Europe/Dublin"), "morning")
        afternoon = parse_datetime("2026-12-18T13:00:00Z")
        self.assertEqual(local_greeting_period(afternoon, "Europe/Dublin"), "afternoon")

    def test_normalize_cutoffs_accepts_documented_and_tolerant_shapes(self):
        raw = {
            "timezone": "Europe/Dublin",
            "cutoffs": [
                {
                    "delivery_date": "2026-12-18",
                    "cutoff_at": "2026-12-18T16:00:00+00:00",
                    "timezone": "Europe/Dublin",
                },
                {"delivery_date": "bad", "cutoff_at": "nonsense"},
                {"delivery_date": "2026-12-21", "cutoff_at": "2026-12-21T17:00:00+01:00"},
            ],
        }
        records = normalize_cutoffs(raw)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["delivery_date"], "2026-12-18")
        self.assertEqual(records[0]["timezone"], "Europe/Dublin")
        self.assertEqual(records[0]["cutoff_at"].astimezone(timezone.utc).hour, 16)
        # 17:00 IST (summer offset given explicitly) normalises to 16:00 UTC.
        self.assertEqual(records[1]["cutoff_at"].astimezone(timezone.utc).hour, 16)
        # Tolerant mapping shape.
        mapped = normalize_cutoffs(
            {"cutoffs": {"2026-12-18": "2026-12-18T16:00:00+00:00"}}, default_tz="Europe/Dublin"
        )
        self.assertEqual(mapped[0]["delivery_date"], "2026-12-18")
        self.assertEqual(normalize_cutoffs({}), [])
        self.assertEqual(normalize_cutoffs({"cutoffs": [{"cutoff_at": "bad"}]}), [])

    def test_before_cutoff_is_inclusive_and_next_cutoff_skips_past(self):
        records = normalize_cutoffs(
            {
                "cutoffs": [
                    {"delivery_date": "2026-12-18", "cutoff_at": "2026-12-18T16:00:00+00:00"},
                    {"delivery_date": "2026-12-21", "cutoff_at": "2026-12-21T16:00:00+00:00"},
                ]
            }
        )
        before = parse_datetime("2026-12-18T15:59:59Z")
        at = parse_datetime("2026-12-18T16:00:00Z")
        after = parse_datetime("2026-12-18T16:00:01Z")
        self.assertTrue(before_cutoff(before, records[0]))
        self.assertTrue(before_cutoff(at, records[0]))
        self.assertFalse(before_cutoff(after, records[0]))
        self.assertEqual(next_cutoff(records, before)["delivery_date"], "2026-12-18")
        self.assertEqual(next_cutoff(records, at)["delivery_date"], "2026-12-18")
        self.assertEqual(next_cutoff(records, after)["delivery_date"], "2026-12-21")
        late = parse_datetime("2026-12-22T00:00:00Z")
        self.assertIsNone(next_cutoff(records, late))

    def test_unsupported_iana_timezone_raises_instead_of_dublin_fallback(self):
        # An unsupported IANA name must never silently become Europe/Dublin.
        with self.assertRaises(ValueError):
            get_timezone("Europe/Nowhere")
        with self.assertRaises(ValueError):
            parse_datetime("2026-12-18T10:00:00Z", default_tz="Europe/Nowhere")
        with self.assertRaises(ValueError):
            to_timezone(parse_datetime("2026-12-18T10:00:00Z"), "Europe/Nowhere")

    def test_supported_timezones_are_handled(self):
        dublin = get_timezone("Europe/Dublin")
        london = get_timezone("Europe/London")
        self.assertIsInstance(dublin, tzinfo)
        self.assertIsInstance(london, tzinfo)
        self.assertEqual(get_timezone("UTC"), timezone.utc)
        offset = get_timezone("UTC+05:30")
        self.assertEqual(offset.utcoffset(None), timedelta(hours=5, minutes=30))
        instant = parse_datetime("2026-12-18T16:00:00Z")
        self.assertEqual(to_timezone(instant, "Europe/Dublin").hour, 16)
        self.assertEqual(to_timezone(instant, "UTC+02:00").hour, 18)


if __name__ == "__main__":
    unittest.main()
