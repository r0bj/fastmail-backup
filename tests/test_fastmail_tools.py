import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fastmail_tools as ft  # noqa: E402

VCARD_PHOTO = (
    b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Jan Kowalski\r\nUID:jan\r\n"
    b"PHOTO;ENCODING=b;TYPE=JPEG:/9j/4AAQSkZJRg\r\n AAAQABAAD\r\nEND:VCARD\r\n"
)
VCARD_LF = b"BEGIN:VCARD\nVERSION:3.0\nFN:Ola\nUID:ola\nitem1.EMAIL:ola@example.com\nEND:VCARD\n\n"
VCARD_GROUPED_PHOTO = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ewa\r\nitem2.PHOTO:https://x/y.jpg\r\nEND:VCARD\r\n"

TZ_WARSAW = """BEGIN:VTIMEZONE
TZID:Europe/Warsaw
BEGIN:STANDARD
DTSTART:19701025T030000
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
END:STANDARD
END:VTIMEZONE
"""


def ics(uid, extra="", tz=TZ_WARSAW):
    return (
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Fastmail//EN\n" + tz +
        f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:20260101T000000Z\n"
        "DTSTART;TZID=Europe/Warsaw:20260101T100000\n"
        "SUMMARY:A rather long summary that was\n  folded by the server\n"
        "BEGIN:VALARM\nACTION:DISPLAY\nTRIGGER:-PT5M\nEND:VALARM\n"
        "END:VEVENT\n" + extra + "END:VCALENDAR\n"
    ).encode()


OVERRIDE = (
    "BEGIN:VEVENT\nUID:e1\nRECURRENCE-ID;TZID=Europe/Warsaw:20260108T100000\n"
    "DTSTART;TZID=Europe/Warsaw:20260108T120000\nEND:VEVENT\n"
)


class MirrorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = ft.Paths(self.root)
        self.stderr = io.StringIO()
        self._redirect = redirect_stderr(self.stderr)
        self._redirect.__enter__()

    def tearDown(self):
        self._redirect.__exit__(None, None, None)
        self._tmp.cleanup()

    def put(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return path

    def mail(self, folder, name, sub="cur"):
        for d in ("cur", "new", "tmp"):
            (self.root / "maildir" / folder / d).mkdir(parents=True, exist_ok=True)
        self.put(f"maildir/{folder}/{sub}/{name}", b"Subject: x\r\n\r\nbody\r\n")

    def populate(self, messages=3, contacts=True, events=True):
        for i in range(messages):
            self.mail("INBOX" if i % 2 else "Sent", f"{i}:2,S")
        if contacts:
            self.put("dav/contacts/Default/jan.vcf", VCARD_PHOTO)
            self.put("dav/contacts/Default/ola.vcf", VCARD_LF)
        if events:
            self.put("dav/calendars/robert-id/e1.ics", ics("e1", OVERRIDE))
            self.put("dav/calendars/robert-id/e2.ics", ics("e2"))

    def run_verify(self, threshold=0.10):
        out = io.StringIO()
        rc = ft.verify(self.paths, threshold, out=out)
        return rc, out.getvalue()


class ExportContactsTest(MirrorTestCase):
    def test_concatenates_cards_with_crlf(self):
        self.populate()
        self.assertEqual(ft.export_contacts(self.paths), 2)
        data = (self.paths.export / "all-contacts.vcf").read_bytes()
        self.assertEqual(data.count(b"BEGIN:VCARD"), 2)
        self.assertEqual(data.count(b"END:VCARD\r\n"), 2)
        self.assertNotIn(b"\n\n", data.replace(b"\r\n", b"\n"))
        self.assertNotRegex(data, rb"[^\r]\n")
        # folded base64 photo kept intact
        self.assertIn(b"PHOTO;ENCODING=b;TYPE=JPEG:/9j/4AAQSkZJRg\r\n AAAQABAAD\r\n", data)

    def test_skips_malformed_card(self):
        self.populate()
        self.put("dav/contacts/Default/broken.vcf", b"garbage\n")
        self.assertEqual(ft.export_contacts(self.paths), 2)
        self.assertIn("skipping malformed vCard", self.stderr.getvalue())


class ExportCalendarTest(MirrorTestCase):
    def export(self):
        ft.export_calendar(self.paths, "Robert", "robert.ics")
        return (self.paths.export / "robert.ics").read_bytes().decode()

    def test_single_valid_vcalendar(self):
        self.populate()
        out = self.export()
        lines = out.split("\r\n")
        self.assertEqual(lines[0], "BEGIN:VCALENDAR")
        self.assertEqual(lines[-2], "END:VCALENDAR")
        self.assertEqual(lines[-1], "")
        self.assertIn("X-WR-CALNAME:Robert", lines)
        self.assertEqual(out.count("BEGIN:VCALENDAR"), 1)
        self.assertEqual(out.count("END:VCALENDAR"), 1)
        # balanced components
        begins = [line[6:] for line in lines if line.startswith("BEGIN:")]
        ends = [line[4:] for line in lines if line.startswith("END:")]
        self.assertEqual(sorted(begins), sorted(ends))

    def test_time_zones_deduplicated_events_kept(self):
        self.populate()
        out = self.export()
        self.assertEqual(out.count("BEGIN:VTIMEZONE"), 1)
        self.assertEqual(out.count("BEGIN:VEVENT"), 3)  # e1 + its override + e2
        self.assertEqual(out.count("BEGIN:VALARM"), 2)
        self.assertIn("RECURRENCE-ID;TZID=Europe/Warsaw:20260108T100000", out)
        self.assertIn("SUMMARY:A rather long summary that was\r\n  folded by the server", out)

    def test_distinct_time_zones_all_kept(self):
        self.populate()
        tz_ny = TZ_WARSAW.replace("Europe/Warsaw", "America/New_York")
        self.put("dav/calendars/robert-id/e3.ics", ics("e3", tz=tz_ny))
        out = self.export()
        self.assertEqual(out.count("BEGIN:VTIMEZONE"), 2)

    def test_skips_malformed_file(self):
        self.populate()
        self.put("dav/calendars/robert-id/bad.ics", b"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:bad\nEND:VCALENDAR\n")
        self.put("dav/calendars/robert-id/trunc.ics", b"BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:trunc\n")
        out = self.export()
        self.assertNotIn("UID:bad", out)
        self.assertNotIn("UID:trunc", out)
        self.assertEqual(self.stderr.getvalue().count("skipping malformed iCalendar"), 2)

    def test_empty_calendar(self):
        out = self.export()
        self.assertTrue(out.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(out.endswith("END:VCALENDAR\r\n"))


class VerifyTest(MirrorTestCase):
    def test_counts(self):
        self.populate(messages=5)
        self.mail("Archive/2019", "x", sub="new")
        self.put("maildir/INBOX/.uidvalidity", b"1\n")
        self.put("dav/contacts/Default/ewa.vcf", VCARD_GROUPED_PHOTO)
        self.assertEqual(ft.counts(self.paths), {
            "messages": 6, "contacts": 3, "contacts_with_photo": 2, "events": 2,
        })

    def test_first_run_previous_equals_current(self):
        self.populate()
        rc, out = self.run_verify()
        self.assertEqual(rc, 0)
        self.assertIn('fastmail_backup_items{kind="messages"} 3', out)
        self.assertIn('fastmail_backup_items_previous{kind="messages"} 3', out)
        self.assertEqual(json.loads(self.paths.state.read_text())["events"], 2)

    def test_drop_warns_but_succeeds(self):
        self.populate(messages=10)
        self.run_verify()
        for f in list((self.root / "maildir" / "Sent" / "cur").iterdir())[:3]:
            f.unlink()
        rc, out = self.run_verify()
        self.assertEqual(rc, 0)
        self.assertIn("WARN: messages: dropped from 10 to 7", self.stderr.getvalue())
        self.assertIn('fastmail_backup_items_previous{kind="messages"} 10', out)
        self.assertEqual(json.loads(self.paths.state.read_text())["messages"], 7)

    def test_small_drop_no_warning(self):
        self.populate(messages=20)
        self.run_verify()
        next((self.root / "maildir" / "Sent" / "cur").iterdir()).unlink()
        rc, _ = self.run_verify()
        self.assertEqual(rc, 0)
        self.assertNotIn("WARN", self.stderr.getvalue())

    def test_zero_count_fails_and_keeps_state(self):
        self.populate()
        self.run_verify()
        for f in (self.root / "dav" / "calendars" / "robert-id").iterdir():
            f.unlink()
        rc, out = self.run_verify()
        self.assertEqual(rc, 2)
        self.assertIn("ERROR: events: count is 0", self.stderr.getvalue())
        self.assertIn('fastmail_backup_items{kind="events"} 0', out)
        self.assertEqual(json.loads(self.paths.state.read_text())["events"], 2)


class CliTest(MirrorTestCase):
    def test_export_and_verify_via_main(self):
        self.populate()
        self.assertEqual(ft.main(["--data", str(self.root), "export",
                                  "--calendar-name", "Robert", "--ics-file", "robert.ics"]), 0)
        self.assertTrue((self.paths.export / "robert.ics").is_file())
        self.assertTrue((self.paths.export / "all-contacts.vcf").is_file())
        out = io.StringIO()
        sys_stdout, sys.stdout = sys.stdout, out
        try:
            self.assertEqual(ft.main(["--data", str(self.root), "verify"]), 0)
        finally:
            sys.stdout = sys_stdout
        self.assertIn("fastmail_backup_items", out.getvalue())


if __name__ == "__main__":
    unittest.main()
