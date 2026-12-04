#!/usr/bin/env python3
"""Fastmail backup helper.

Works on the local mirror written by vdirsyncer and mbsync:

  <data>/maildir/                      mbsync Maildir
  <data>/dav/contacts/<collection>/    vdirsyncer, one .vcf per contact
  <data>/dav/calendars/<collection>/   vdirsyncer, one .ics per event
  <data>/dav/export/                   aggregate files written by `export`
  <data>/state/counts.json             counts of the previous `verify` run

Commands:
  export  write all-contacts.vcf and <calendar>.ics (one VCALENDAR with all
          events and time zones) into <data>/dav/export/
  verify  count messages, contacts, contacts with photo and events, warn when a
          count dropped by more than the threshold since the previous run,
          fail when a count is 0; print Prometheus metrics on stdout
"""

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

PHOTO_RE = re.compile(rb"^(?:[A-Za-z0-9-]+\.)?PHOTO[;:]", re.I | re.M)
CRLF = b"\r\n"


class Paths:
    def __init__(self, data):
        data = Path(data)
        self.maildir = data / "maildir"
        self.contacts = data / "dav" / "contacts"
        self.calendars = data / "dav" / "calendars"
        self.export = data / "dav" / "export"
        self.state = data / "state" / "counts.json"


def log(level, msg):
    print(f"{level}: {msg}", file=sys.stderr, flush=True)


def collection_items(root, ext):
    """Item files of all collections below root (root/<collection>/<item><ext>), sorted for stable output."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob(f"*/*{ext}") if p.is_file())


def split_lines(data):
    lines = data.replace(b"\r\n", b"\n").split(b"\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def write_atomic(path, chunks):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            for chunk in chunks:
                f.write(chunk)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def top_level_components(lines, source):
    """Return [(NAME, lines)] for each component directly inside VCALENDAR.

    Folded continuation lines start with whitespace, so they never look like BEGIN:/END:.
    A structurally broken file is skipped as a whole (with a warning).
    """
    result = []
    stack = []
    current = None
    for line in lines:
        upper = line.upper().strip()
        if upper.startswith(b"BEGIN:"):
            stack.append(upper[6:])
            if len(stack) == 2:
                current = []
        if current is not None:
            current.append(line)
        if upper.startswith(b"END:"):
            if not stack or stack[-1] != upper[4:]:
                log("WARN", f"skipping malformed iCalendar {source}: unexpected {line!r}")
                return []
            if len(stack) == 2:
                result.append((stack[-1], current))
                current = None
            stack.pop()
    if stack or not lines or lines[0].upper().strip() != b"BEGIN:VCALENDAR":
        log("WARN", f"skipping malformed iCalendar {source}")
        return []
    return result


def tzid_of(component):
    for line in component:
        if line.upper().startswith(b"TZID"):
            return line.split(b":", 1)[-1].strip()
    return None


def export_contacts(paths, filename="all-contacts.vcf"):
    out = []
    for path in collection_items(paths.contacts, ".vcf"):
        lines = split_lines(path.read_bytes())
        if not lines or lines[0].strip().upper() != b"BEGIN:VCARD":
            log("WARN", f"skipping malformed vCard {path}")
            continue
        out.append(CRLF.join(lines) + CRLF)
    target = paths.export / filename
    write_atomic(target, out)
    log("INFO", f"wrote {target}: {len(out)} contacts")
    return len(out)


def export_calendar(paths, name, filename):
    timezones = {}
    components = []
    for path in collection_items(paths.calendars, ".ics"):
        for comp_name, comp in top_level_components(split_lines(path.read_bytes()), path):
            if comp_name == b"VTIMEZONE":
                tzid = tzid_of(comp)
                if tzid is not None and tzid not in timezones:
                    timezones[tzid] = comp
            else:
                components.append((comp_name, comp))

    header = [
        b"BEGIN:VCALENDAR",
        b"VERSION:2.0",
        b"PRODID:-//r0bj//fastmail-backup//EN",
        b"CALSCALE:GREGORIAN",
        b"X-WR-CALNAME:" + name.encode(),
    ]
    out = [CRLF.join(header) + CRLF]
    out += [CRLF.join(c) + CRLF for _, c in sorted(timezones.items())]
    out += [CRLF.join(c) + CRLF for _, c in components]
    out.append(b"END:VCALENDAR" + CRLF)
    target = paths.export / filename
    write_atomic(target, out)
    events = sum(1 for n, _ in components if n == b"VEVENT")
    log("INFO", f"wrote {target}: {len(timezones)} time zones, {events} VEVENT components")
    return events


def count_messages(maildir):
    total = 0
    for root, _dirs, files in os.walk(maildir):
        if os.path.basename(root) in ("cur", "new"):
            total += sum(1 for f in files if not f.startswith("."))
    return total


def counts(paths):
    contacts = collection_items(paths.contacts, ".vcf")
    return {
        "messages": count_messages(paths.maildir),
        "contacts": len(contacts),
        "contacts_with_photo": sum(1 for p in contacts if PHOTO_RE.search(p.read_bytes())),
        "events": len(collection_items(paths.calendars, ".ics")),
    }


def verify(paths, threshold, out=None):
    current = counts(paths)
    try:
        previous = json.loads(paths.state.read_text())
    except FileNotFoundError:
        previous = {}

    failed = False
    for kind, value in current.items():
        prev = previous.get(kind)
        log("INFO", f"{kind}: {value} (previous: {prev if prev is not None else 'n/a'})")
        if value == 0:
            log("ERROR", f"{kind}: count is 0, the mirror looks broken")
            failed = True
        elif prev and value < prev * (1 - threshold):
            log("WARN", f"{kind}: dropped from {prev} to {value} ({(value - prev) / prev:+.1%}), "
                        f"more than {threshold:.0%} since the previous run")

    lines = [
        "# HELP fastmail_backup_items Items in the local Fastmail mirror",
        "# TYPE fastmail_backup_items gauge",
        *(f'fastmail_backup_items{{kind="{k}"}} {v}' for k, v in current.items()),
        "# HELP fastmail_backup_items_previous Items in the local Fastmail mirror at the previous run",
        "# TYPE fastmail_backup_items_previous gauge",
        *(f'fastmail_backup_items_previous{{kind="{k}"}} {previous.get(k, v)}' for k, v in current.items()),
    ]
    print("\n".join(lines), file=out or sys.stdout)

    if failed:
        # Keep the last good state so the next run compares against it.
        return 2
    write_atomic(paths.state, [json.dumps(current, indent=2).encode() + b"\n"])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="fastmail-tools", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=os.environ.get("FMB_DATA", "/data"),
                        help="mirror root directory (default: $FMB_DATA or /data)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_export = sub.add_parser("export", help="write aggregate .vcf and .ics files")
    p_export.add_argument("--calendar-name", required=True, help="X-WR-CALNAME of the aggregate calendar")
    p_export.add_argument("--ics-file", required=True, help="aggregate calendar file name, e.g. robert.ics")
    p_verify = sub.add_parser("verify", help="count items and compare with the previous run")
    p_verify.add_argument("--drop-threshold", type=float, default=0.10,
                          help="warn when a count drops by more than this fraction (default: 0.10)")
    args = parser.parse_args(argv)

    paths = Paths(args.data)
    if args.cmd == "export":
        export_contacts(paths)
        export_calendar(paths, args.calendar_name, args.ics_file)
        return 0
    return verify(paths, args.drop_threshold)


if __name__ == "__main__":
    sys.exit(main())
