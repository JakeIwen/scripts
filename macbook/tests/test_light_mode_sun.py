"""Daylight behavior against fixture macOS files and published city times."""

from datetime import UTC, datetime
from pathlib import Path
import plistlib
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import TZPATH, ZoneInfo

from light_mode import sun
from light_mode_contract import Source

CITY_KEY = 'com.apple.TimeZonePref.Last_Selected_City'
LOS_ANGELES = 'America/Los_Angeles'
NEW_YORK = 'America/New_York'


def utc(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


class DaylightTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.localtime = root / 'localtime'
        self.city_prefs = root / 'GlobalPreferences.plist'
        self.zone_tab = root / 'zone.tab'
        self.enterContext(patch.multiple(
            sun, LOCALTIME=self.localtime, CITY_PREFS=self.city_prefs, ZONE_TAB=self.zone_tab,
        ))

    def select_zone(self, zone):
        zone_file = next(Path(root) / zone for root in TZPATH if (Path(root) / zone).is_file())
        self.localtime.unlink(missing_ok=True)
        self.localtime.symlink_to(zone_file)
        return zone_file

    def set_city(self, lat, lon, zone):
        self.city_prefs.write_bytes(plistlib.dumps(
            {CITY_KEY: [lat, lon, 'fixture', zone]}, fmt=plistlib.FMT_BINARY,
        ))

    def assert_events(self, result, sunrise, sunset, *, tolerance=0):
        self.assertAlmostEqual(result.sunrise, utc(sunrise), delta=tolerance)
        self.assertAlmostEqual(result.sunset, utc(sunset), delta=tolerance)

    def test_matching_city_overrides_zone_and_sunset_rolls_into_next_utc_day(self):
        self.select_zone(LOS_ANGELES)
        self.zone_tab.write_text('US\t+340308-1181434\tAmerica/Los_Angeles\n')
        self.set_city('37.7749', '-122.4194', LOS_ANGELES)
        result = sun.daylight(utc('2025-06-22T03:00'))
        self.assertEqual((result.day, result.source), ('2025-06-21', Source.CITY))
        # timeanddate.com/sun/usa/san-francisco?month=6&year=2025: about 05:48/20:35 PDT.
        self.assert_events(result, '2025-06-21T12:48', '2025-06-22T03:35', tolerance=180)

    def test_invalid_city_uses_zone_tab_and_winter_reference_times(self):
        self.select_zone(NEW_YORK)
        self.zone_tab.write_text('# fixture\nUS\t+404251-0740023\tAmerica/New_York\n')
        invalid = (
            ['40', '-74', 'fixture', LOS_ANGELES], ['nan', '-74', 'fixture', NEW_YORK],
            ['40', 'inf', 'fixture', NEW_YORK], ['91', '-74', 'fixture', NEW_YORK],
            ['40', '-181', 'fixture', NEW_YORK], [40, '-74', 'fixture', NEW_YORK],
            ['40', '-74', 'fixture'], 'not an array',
        )
        for city in invalid:
            with self.subTest(city=city):
                self.city_prefs.write_bytes(plistlib.dumps({CITY_KEY: city}))
                result = sun.daylight(utc('2025-12-21T12:00'))
                self.assertEqual((result.day, result.source), ('2025-12-21', Source.ZONE))
                # timeanddate.com/sun/usa/new-york?month=12&year=2025: about 07:16/16:32 EST.
                self.assert_events(result, '2025-12-21T12:16', '2025-12-21T21:32', tolerance=180)

    def test_solar_noon_follows_civil_date_line_not_longitude_sign(self):
        zone = 'Pacific/Kiritimati'
        self.select_zone(zone)
        self.zone_tab.write_text(f'KI\t+0152-15720\t{zone}\n')
        result = sun.daylight(utc('2025-03-19T12:00'))
        self.assertEqual((result.day, result.source), ('2025-03-20', Source.ZONE))
        rise = datetime.fromtimestamp(result.sunrise, ZoneInfo(zone))
        setting = datetime.fromtimestamp(result.sunset, ZoneInfo(zone))
        self.assertEqual((rise.date().isoformat(), setting.date().isoformat()), (result.day, result.day))
        self.assertEqual((rise.hour, setting.hour), (6, 18))
        self.assertEqual(datetime.fromtimestamp(result.sunrise, UTC).date().isoformat(), '2025-03-19')

    def test_rereads_zone_before_computing_local_day_and_clock_fallback(self):
        now = utc('2025-03-09T07:30')
        self.select_zone(LOS_ANGELES)
        previous = sun.daylight(now)
        self.select_zone(NEW_YORK)
        current = sun.daylight(now)
        self.assertEqual((previous.day, previous.source), ('2025-03-08', Source.CLOCK))
        self.assert_events(previous, '2025-03-08T14:00', '2025-03-09T02:00')
        self.assertEqual((current.day, current.source), ('2025-03-09', Source.CLOCK))
        self.assert_events(current, '2025-03-09T10:00', '2025-03-09T22:00')

    def test_clock_events_use_dst_offset_at_event_not_at_sample(self):
        self.select_zone(LOS_ANGELES)
        for day, now, sunrise, sunset in (
            ('2025-03-09', '2025-03-09T09:00', '2025-03-09T13:00', '2025-03-10T01:00'),
            ('2025-11-02', '2025-11-02T08:00', '2025-11-02T14:00', '2025-11-03T02:00'),
        ):
            with self.subTest(day=day):
                result = sun.daylight(utc(now))
                self.assertEqual((result.day, result.source), (day, Source.CLOCK))
                self.assert_events(result, sunrise, sunset)

    def test_malformed_files_fall_back_without_raising(self):
        self.select_zone(LOS_ANGELES)
        self.city_prefs.write_bytes(b'<?xml version="1.0"?><plist><broken>')
        self.zone_tab.write_text('US\t+346008-1181434\tAmerica/Los_Angeles\n')
        result = sun.daylight(utc('2025-06-21T18:00'))
        self.assertEqual((result.day, result.source), ('2025-06-21', Source.CLOCK))
        self.assert_events(result, '2025-06-21T13:00', '2025-06-22T01:00')

    def test_localtime_copy_without_zone_name_still_controls_clock(self):
        zone_file = self.select_zone(LOS_ANGELES)
        self.localtime.unlink()
        self.localtime.write_bytes(zone_file.read_bytes())
        result = sun.daylight(utc('2025-06-22T03:00'))
        self.assertEqual((result.day, result.source), ('2025-06-21', Source.CLOCK))
        self.assert_events(result, '2025-06-21T13:00', '2025-06-22T01:00')

    def test_polar_day_and_night_use_clock(self):
        zone = 'Arctic/Longyearbyen'
        self.select_zone(zone)
        self.zone_tab.write_text(f'SJ\t+7800+01600\t{zone}\n')
        result = sun.daylight(utc('2025-06-21T12:00'))
        self.assertEqual((result.day, result.source), ('2025-06-21', Source.CLOCK))
        self.assert_events(result, '2025-06-21T04:00', '2025-06-21T16:00')
        result = sun.daylight(utc('2025-12-21T12:00'))
        self.assertEqual((result.day, result.source), ('2025-12-21', Source.CLOCK))
        self.assert_events(result, '2025-12-21T05:00', '2025-12-21T17:00')

    def test_polar_city_does_not_substitute_nonpolar_zone_location(self):
        zone = 'Europe/Oslo'
        self.select_zone(zone)
        self.set_city('69.65', '18.95', zone)  # Tromsø, not the representative Oslo.
        self.zone_tab.write_text(f'NO\t+5955+01045\t{zone}\n')
        result = sun.daylight(utc('2025-06-21T12:00'))
        self.assertEqual((result.day, result.source), ('2025-06-21', Source.CLOCK))
        self.assert_events(result, '2025-06-21T04:00', '2025-06-21T16:00')


if __name__ == '__main__':
    unittest.main()
