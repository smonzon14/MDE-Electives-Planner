"""MIT cross-registration listings and their meeting times.

my.harvard lists ~2,000 MIT courses under `school=NONH` (subject `MIT`) and
publishes a meeting time for **none** of them. This pass fills those times in
from MIT's own Registrar: the *Subject Listing & Schedule* at
https://student.mit.edu/catalog/index.cgi.

my.harvard also posts a term's MIT listings late -- for Spring 2027 it had
none in late November, while MIT's schedule was out and its pre-registration
opened Dec 1. For a term with NO Harvard MIT listings, this pass instead lists
every subject MIT offers that term as a PROVISIONAL row (key `mit:...`, linking
to MIT's listing; see publish_provisional). Once my.harvard lists any MIT
course for the term, the provisional rows are dropped and Harvard's are timed.

**Levels.** The listing marks every subject with exactly one level icon,
Graduate or Undergrad. This pass stores it in `courses.mit_level` ('G' / 'U';
NULL when MIT's listing doesn't have the subject), which the course card's level
badge shows and the search's "Hide undergrad" filter reads. A class MIT teaches
at both levels is two subjects, an undergraduate one that "meets with" a
graduate one, so the filter keeps its graduate number.

**Instructors.** my.harvard names no instructor for any MIT course either. The
listing does, per term where they differ ("Fall: ... Spring: ..."), so each
of Harvard's MIT listings gets the requested term's names. Placeholders
("Staff", "WHOI Staff") and contacts ("Consult: K. Scott") are left out.

Why the Registrar and not Hydrant: this used to read Hydrant's `latest.json`
(the student-run planner's one-file export). That had two structural problems.
It only ever carried MIT's CURRENT term, so the upcoming term -- the one
students are actually planning -- never got times until MIT's term had already
started; and it is a third party, whose TLS certificate expired on 2026-11-18
and failed every refresh after. The Registrar serves the upcoming term at the
catalog root as soon as it is published (IAP/Spring 2027 went up in November)
and keeps the previous fall and spring under `archive/`, so both terms this
site offers are covered.

Cost: ~94 department pages per term instead of one JSON request, at the same
polite delay as every other pass -- about a minute and a half.

Schedule notation (MIT's own; verified against Hydrant's times for every Fall
2026 listing both sources timed):

    <b>Lecture:</b> <i>TR11,F2</i> (<a>2-135</a>) or <i>MW9.30-11</i> (<a>4-163</a>)

`or` separates ALTERNATIVE sections; commas join the meetings of ONE section.
A bare hour is a one-hour meeting ("MWF10" = 10-11). Daytime hours 8-12 are
AM/noon and 1-7 are PM ("9-5" is 9am-5pm); `EVE (6-9 PM)` is explicit. A block
that opens "Begins Mar 29." / "Ends Mar 19." is a half-term subject, and a
meeting can carry its own "(BEGINS APR 8)".

**Only unambiguous times are stored.** A third of MIT classes either publish no
lecture time or publish several ALTERNATIVE ones (6.1010 offers five lecture
times). Writing every alternative into `meetings` would make the course collide
with everything and read as unschedulable, so a class is timed only when its
lecture sections agree on a single pattern. Everything else stays untimed --
exactly where it was, so this can only add information, never distort it.

    python -m ingest.mit_times                     # default term
    python -m ingest.mit_times --term "2027 Spring"
"""
from __future__ import annotations

import argparse
import html as htmllib
import json
import re
import ssl
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from config import (
    DAY_NAMES, DEFAULT_TERM, MAX_RETRIES, REQUEST_DELAY_SEC, REQUEST_TIMEOUT_SEC,
    USER_AGENT,
)
from ingest.db import connect, now_iso, record_run
from ingest.parse import minutes_to_label

CATALOG_URL = "https://student.mit.edu/catalog/"
# Where the Registrar keeps each listing: the upcoming/current term at the root,
# the previous fall and spring under archive/. Which is which is read from each
# index page's title, never assumed -- the root flips between Fall and Spring.
LISTING_PATHS = ("", "archive/fall/", "archive/spring/")
# The academic calendar as iCal: the only place MIT states when its terms start
# and end. The subject listing gives half-term boundaries but not these.
CALENDAR_URL = "https://registrar.mit.edu/calendar-ical/current/all/all/calendar.ics"

# MIT day letters. DAY_NAMES counts from Sunday = bit 0.
DAY_BITS = {"M": 1, "T": 2, "W": 3, "R": 4, "F": 5, "S": 6}
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def _ssl_context() -> ssl.SSLContext:
    """Certificate-verifying context restricted to ECDHE + AES-GCM.

    student.mit.edu prefers a DHE suite whose Diffie-Hellman key is too small
    for OpenSSL 3, so a default handshake fails with DH_KEY_TOO_SMALL. It also
    offers ECDHE, which this context forces. That is a STRICTER cipher list than
    the default, not a weaker one, and certificate checks are untouched.
    """
    ctx = ssl.create_default_context()
    ctx.set_ciphers("ECDHE+AESGCM")
    return ctx


_CTX = _ssl_context()


def fetch(url: str) -> str:
    """GET with retries; raises once every attempt has failed."""
    req = urllib.request.Request(url, headers={"user-agent": USER_AGENT})
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC, context=_CTX) as r:
                charset = r.headers.get_content_charset() or "utf-8"
                return r.read().decode(charset, errors="replace")
        except Exception as e:  # noqa: BLE001 - retry any transport/decode failure
            last_err = e
            if attempt < MAX_RETRIES:
                time.sleep(REQUEST_DELAY_SEC * 2 * attempt)
    raise RuntimeError(f"{url} failed after {MAX_RETRIES} attempts: {last_err}")


# ---------------------------------------------------------------------------
# Which listing, and when does its term run
# ---------------------------------------------------------------------------

def listing_term(index_html: str) -> str | None:
    """'MIT Subject Listing & Schedule IAP/Spring 2027' -> '2027 Spring'."""
    m = re.search(r"<title>[^<]*?(Fall|Spring)\s+(\d{4})\s*</title>", index_html, re.I)
    return f"{m.group(2)} {m.group(1).title()}" if m else None


def find_listing(term: str) -> tuple[str, str] | None:
    """(base URL, index HTML) of the Registrar listing for `term`, if MIT serves one."""
    for path in LISTING_PATHS:
        base = CATALOG_URL + path
        index = fetch(base + "index.cgi")
        if listing_term(index) == term:
            return base, index
    return None


def term_bounds(term: str, ics: str) -> tuple[str | None, str | None]:
    """First and last day of classes for `term`, from the Registrar's calendar.

    The summaries are exactly "First day of classes." / "Last day of classes.";
    the summer-session and half-term events say more after "classes", which is
    why the match is anchored on the period.
    """
    year, season = term.split()
    months = range(8, 13) if season == "Fall" else range(1, 7)
    first = last = None
    for ev in ics.replace("\r\n ", "").replace("\r\n", "\n").split("BEGIN:VEVENT")[1:]:
        s = re.search(r"^SUMMARY[^:\n]*:(.*)$", ev, re.M)
        d = re.search(r"^DTSTART[^:\n]*:(\d{4})(\d{2})(\d{2})", ev, re.M)
        if not (s and d) or d.group(1) != year or int(d.group(2)) not in months:
            continue
        iso = f"{d.group(1)}-{d.group(2)}-{d.group(3)}"
        summary = s.group(1).strip().lower()
        if summary == "first day of classes.":
            first = iso
        elif summary == "last day of classes.":
            last = iso
    return first, last


# ---------------------------------------------------------------------------
# Parsing the listing
# ---------------------------------------------------------------------------

def department_pages(base: str, index_html: str, delay: float = REQUEST_DELAY_SEC):
    """Yield (file name, HTML) for every department page: m1a.html, then
    m1b.html, m1c.html ... as linked."""
    todo = sorted(set(re.findall(r'href="(m[^"/]+a\.html)"', index_html)))
    seen: set[str] = set()
    while todo:
        name = todo.pop(0)
        if name in seen:
            continue
        seen.add(name)
        page = fetch(base + name)
        yield name, page
        stem = re.escape(name[:-len("a.html")])
        todo.extend(n for n in re.findall(rf'href="({stem}[a-z]\.html)"', page) if n not in seen)
        time.sleep(delay)


SUBJECT_NUMBER_RE = re.compile(r"[0-9A-Z]+\.[0-9A-Z]+")


def split_subjects(page: str) -> dict[str, str]:
    """{subject number: its HTML block} for one department page.

    Each subject opens with `<a name="6.1010">` and closes with `<!--end-->`.
    Some entries stack several anchors on one block -- "15.S20-15.S26" opens
    `<a name="15.S20"></a><a name="15.S21"></a>...` -- and each of those
    numbers gets the shared block, cut down to its own schedule lines (see
    _own_schedule). Splitting on the anchor alone used to give all but the last
    an empty block, so they read as unlisted and of no level, and give the last
    every number's times. Anchors that are not subject numbers (section headers
    like "PIP") are dropped.

    A stack can also repeat once per number, each copy headed by one of them
    ("15.S10 ...", "15.S11 ...", "15.S12 ...", all three anchored 15.S10-12).
    A number then takes the copy headed by it, not merely the first.
    """
    out: dict[str, str] = {}
    headed: set[str] = set()            # numbers holding the entry headed by them
    stacked: list[str] = []
    for chunk in re.split(r'<a name="', page)[1:]:
        number = chunk[:chunk.find('"')]
        if not SUBJECT_NUMBER_RE.fullmatch(number):
            stacked = []
            continue
        if re.fullmatch(r'[^"]*">\s*</a>\s*', chunk):
            stacked.append(number)      # its block follows the next anchor
            continue
        block = chunk[:chunk.find("<!--end-->")]
        numbers = (*stacked, number)
        heading = re.search(r"<h3>\s*([0-9A-Z]+\.[0-9A-Z]+)", block)
        for n in numbers:
            own = _own_schedule(block, n, numbers) if stacked else block
            if heading and heading.group(1) == n and n not in headed:
                out[n] = own
                headed.add(n)
            else:
                out.setdefault(n, own)
        stacked = []
    return out


SCHEDULE_OWNER_RE = re.compile(r"<b>([0-9A-Z]+\.[0-9A-Z]+):</b>")


def _own_schedule(block: str, number: str, numbers: tuple[str, ...]) -> str:
    """A stacked entry's block with the other numbers' schedule lines removed.

    A stacked entry gives each number its own line -- `<b>15.S23:</b>
    <b>Lecture:</b> <i>M EVE (4-7 PM)</i>` -- and the time parser reads every
    line in a block, so without this all seven numbers would take 15.S23's
    time. The header (title, level) and description are shared and kept. Text
    before a removed line (a term label like "<i>Spring:</i>") is carried onto
    the next kept line rather than left as a line of its own, which would read
    as a schedule.
    """
    parts = block.split("<!--s-->")
    kept: list[str] = []
    carry = ""
    for seg in parts[:-1]:
        cut = seg.rfind("<br>")
        line = seg[cut:] if cut >= 0 else seg
        owner = SCHEDULE_OWNER_RE.search(line)
        if owner and owner.group(1) in numbers and owner.group(1) != number:
            carry += seg[:cut] if cut >= 0 else ""
            continue
        kept.append(carry + seg)
        carry = ""
    return "".join(s + "<!--s-->" for s in kept) + carry + parts[-1]


def joint_numbers(block: str) -> list[str]:
    """The other numbers of a joint subject: "(Same subject as 2.650[J], ...)".

    Read from the link targets, because the link text carries a "[J]" suffix.
    my.harvard lists a joint subject ONCE, under any one of its numbers.
    """
    same = re.search(r"\(Same subject as (.*?)\)", block, re.S)
    return re.findall(r'#([^"]+)"', same.group(1)) if same else []


GRADUATE, UNDERGRAD = "G", "U"


def subject_level(block: str) -> str | None:
    """'G' if MIT's listing marks the subject Graduate, 'U' if Undergrad, else None.

    Each subject carries one level icon, `<img alt="Graduate" ...>` or
    `<img alt="Undergrad" ...>` (in IAP/Spring 2027 no subject had both or
    neither, and the numbers of a joint subject always agreed). A subject marked
    with both would be open at the graduate level, so it counts as graduate.
    """
    alts = set(re.findall(r'<img[^>]*\balt="(Graduate|Undergrad)"', block))
    if "Graduate" in alts:
        return GRADUATE
    if "Undergrad" in alts:
        return UNDERGRAD
    return None


def _mit_order(number: str) -> tuple:
    """Sort key putting "2.650" before "10.291": departments numerically."""
    dept, _, rest = number.partition(".")
    return (0, int(dept), rest) if dept.isdigit() else (1, dept, rest)


def subject_details(block: str, season: str) -> tuple[str, str, list[str]]:
    """(title, description, instructors) of a subject, for provisional listings.

    Instructors may be per term ("Fall: <I>A. Wang</I><br>Spring: <I>...</I>");
    when they are, only `season`'s are kept.
    """
    # A stacked entry's heading is "10.80 (10.82, 10.84, 10.86) Title"; the
    # parenthesized numbers are not part of the title.
    h3 = re.search(r"<h3>\s*\S+\s+(?:\([0-9A-Z., ]+\)\s+)?(.*?)\s*<br>", block, re.S)
    title = htmllib.unescape(re.sub(r"\s+", " ", h3.group(1))).strip() if h3 else ""
    tail = block.split('<img alt="______" src="/icns/hr.gif">')[-1]
    staff = re.search(r"<br>\s*(?:(?:Fall|IAP|Spring|Summer):\s*)?<I>", tail)
    text = tail[:staff.start()] if staff else tail
    description = htmllib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))).strip()
    instructors: list[str] = []
    if staff:
        pairs = re.findall(r"(?:(Fall|IAP|Spring|Summer):\s*)?<I>([^<]*)</I>", tail[staff.start():])
        seasoned = [names for s, names in pairs if s == season]
        chosen = seasoned or [names for s, names in pairs if not s]
        for names in chosen:
            # "J.P. How (Consult with M. Stuppard)": the note is a contact.
            instructors += [re.sub(r"\s+", " ", re.sub(r"\(\s*consult[^)]*\)", "", n,
                                                       flags=re.I)).strip()
                            for n in htmllib.unescape(names).split(",")
                            if _is_instructor(n)]
    return title, description, list(dict.fromkeys(instructors))


def _is_instructor(name: str) -> bool:
    """Does this entry of MIT's instructor line name someone who teaches?

    The line also holds placeholders -- "Staff", "staff", "WHOI Staff", "Consult
    Staff" -- and contacts rather than teachers: "Consult: K. Scott",
    "Information: J. Scheib". Showing a contact as the professor would mislead,
    so both are left out. ("G. Staffilani" is a name.)
    """
    name = name.strip()
    return bool(name) and not re.search(r"\bstaff$", name, re.I) \
        and not re.match(r"(?:consult|information)\b", name, re.I)


@dataclass(frozen=True)
class Meeting:
    day_mask: int
    start_min: int
    end_min: int
    start_date: str | None
    end_date: str | None


def _clock(text: str, evening: bool) -> int | None:
    """'9.30' -> minutes past midnight, with MIT's daytime AM/PM convention."""
    m = re.fullmatch(r"(\d{1,2})(?:\.(\d{2}))?", text)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    if hour > 12 or minute >= 60:
        return None
    if hour != 12 and (evening or hour < 8):
        hour += 12
    return hour * 60 + minute


def _date(text: str, year: int) -> str | None:
    """'Mar 29' / 'APR 8' -> ISO date in the term's year."""
    m = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})", text.strip())
    if not m or m.group(1).upper() not in MONTHS:
        return None
    try:
        return date(year, MONTHS[m.group(1).upper()], int(m.group(2))).isoformat()
    except ValueError:
        return None


PIECE_RE = re.compile(
    r"(?P<days>[MTWRFS]+)\s*"
    r"(?:EVE\s*\(\s*(?P<eve>[\d.]+(?:\s*-\s*[\d.]+)?)\s*PM\s*\)|(?P<day>[\d.]+(?:-[\d.]+)?))"
    r"\s*(?:\(\s*(?P<note>[^)]*)\))?"
)


def parse_section(times: str, year: int, begins: str | None, ends: str | None
                  ) -> tuple[Meeting, ...] | None:
    """One section's '<i>' text, e.g. 'TR11,F2' -> its meetings. None if untimed.

    `begins`/`ends` are the block's half-term dates (or the term's own bounds);
    a meeting's own "(BEGINS APR 8)" overrides them.
    """
    meetings = []
    for piece in times.split(","):
        m = PIECE_RE.fullmatch(piece.strip())
        if not m:
            return None                 # TBA, or notation we do not understand
        evening = m.group("eve") is not None
        span = (m.group("eve") or m.group("day")).replace(" ", "").split("-")
        start = _clock(span[0], evening)
        end = _clock(span[1], evening) if len(span) > 1 else (start + 60 if start is not None else None)
        if start is None or end is None or end <= start:
            return None
        mask = 0
        for d in m.group("days"):
            mask |= 1 << DAY_BITS[d]
        start_date, end_date = begins, ends
        note = (m.group("note") or "").upper()
        if note.startswith("BEGINS "):
            start_date = _date(note[len("BEGINS "):], year) or start_date
        elif note.startswith("ENDS "):
            end_date = _date(note[len("ENDS "):], year) or end_date
        elif note:
            return None                 # an annotation we cannot interpret
        meetings.append(Meeting(mask, start, end, start_date, end_date))
    # Meetings sharing a span collapse into ONE row with a combined day mask,
    # which is the shape ingest/parse.py produces for my.harvard courses --
    # "MW 9:00-10:30" is a single meeting, not two.
    merged: dict[tuple, int] = {}
    for m in meetings:
        span = (m.start_min, m.end_min, m.start_date, m.end_date)
        merged[span] = merged.get(span, 0) | m.day_mask
    return tuple(sorted((Meeting(mask, s, e, sd, ed) for (s, e, sd, ed), mask in merged.items()),
                        key=lambda x: (x.start_min, x.day_mask))) or None


SECTION_RE = re.compile(r"<i>([^<]*)</i>\s*(?:\(\s*(?:<a[^>]*>)?([^<)]*)(?:</a>)?\s*\))?")


def regular_schedules(block: str) -> list[str]:
    """The subject's schedule blocks for the REGULAR term (not IAP), uncancelled.

    A subject's schedule is one or more `...<!--s-->` blocks, and a subject the
    term does not offer has none. Blocks marked with the "Pre-register for IAP"
    button are January (IAP) offerings and are skipped: attaching them to the
    spring listing would put a January intensive on every week of the spring
    term. Archived listings carry no buttons at all, but they also drop IAP
    schedules entirely, so there is nothing to skip there.
    """
    out = []
    for raw in block.split("<!--s-->")[:-1]:
        sched = raw[raw.rfind("<br>"):] if "<br>" in raw else raw
        if "iapprereg" in sched or re.search(r"<i>\s*IAP:\s*</i>", sched):
            continue
        if "Subject Cancelled" in sched:
            continue
        out.append(sched)
    return out


def lecture_sections(block: str, year: int, term_start: str | None, term_end: str | None
                     ) -> list[tuple[tuple[Meeting, ...] | None, str]]:
    """Every lecture section the subject offers in the regular term, as
    (meetings or None if untimed, room)."""
    out = []
    for sched in regular_schedules(block):
        text = re.sub(r"<[^>]+>", " ", sched)
        begins = re.search(r"\bBegins ([A-Z][a-z]{2} \d{1,2})\.", text)
        ends = re.search(r"\bEnds ([A-Z][a-z]{2} \d{1,2})\.", text)
        b = (_date(begins.group(1), year) if begins else None) or term_start
        e = (_date(ends.group(1), year) if ends else None) or term_end
        for kind, body in re.findall(r"<b>([^<:]+):</b>(.*?)(?=<b>[^<:]+:</b>|$)", sched, re.S):
            if kind.strip() != "Lecture":
                continue
            for times, room in SECTION_RE.findall(body):
                times = htmllib.unescape(times).strip()
                if times.startswith("+"):
                    continue            # "+final" marker, not a section
                out.append((parse_section(times, year, b, e), htmllib.unescape(room).strip()))
    return out


def lecture_pattern(sections) -> tuple[tuple[Meeting, ...], str] | None:
    """The class's one agreed lecture pattern and room, or None if ambiguous.

    Any untimed (TBA) lecture section makes the class ambiguous too: "TR9 or
    TBA" does not tell a student when they will be in class. The room is
    dropped when the agreeing sections disagree about it.
    """
    if not sections or any(m is None for m, _ in sections):
        return None
    patterns = {m for m, _ in sections}
    if len(patterns) != 1:
        return None
    rooms = {room for _, room in sections}
    return patterns.pop(), (rooms.pop() if len(rooms) == 1 else "")


# ---------------------------------------------------------------------------
# The pass
# ---------------------------------------------------------------------------

# Key prefix of a provisional listing (see publish_provisional). Harvard's keys
# start with a numeric course id, so this can never collide with one. Mirrored
# in server/main.py and public/app.js.
PROVISIONAL_PREFIX = "mit:"
# Harvard's own spelling, so the department filter groups both kinds together.
MIT_DEPARTMENT = "Mass Institute of Technology"
# MIT-internal programs, not courses: UROP research slots ("6.UR", "6.URG",
# "SP.35UR") and UPOP ("2.EPE"). Every department schedules them, and my.harvard
# listed none of them in 2026 Fall, so neither do provisional listings.
NOT_CROSS_REGISTRABLE_RE = re.compile(r"[^.]+\.(?:\d*UR|URG|EPE)")


def _write_meetings(conn, key: str, pattern, room: str) -> int:
    # Replace rather than append, so a re-run is idempotent.
    conn.execute("DELETE FROM meetings WHERE course_key = ?", (key,))
    for m in pattern:
        conn.execute(
            """INSERT INTO meetings (course_key, day_mask, start_min, end_min,
                                     raw_time, start_date, end_date, date_source,
                                     location)
               VALUES (?,?,?,?,?,?,?,'mit_feed',?)""",
            (key, m.day_mask, m.start_min, m.end_min,
             _label(m.day_mask, m.start_min, m.end_min), m.start_date, m.end_date,
             room or None),
        )
    return len(pattern)


def time_harvard_listings(conn, term: str, rows, lookup: dict[str, str], year: int,
                          term_start: str | None, term_end: str | None) -> dict:
    """Give my.harvard's own MIT listings their Registrar times, levels and
    instructors."""
    # Clear this pass's own earlier output for the term first, so a subject MIT
    # has since cancelled, or given a second alternative time, loses its stale
    # meeting instead of keeping it until the next full crawl happens to
    # rewrite it. Only 'mit_feed' rows: nothing else is this pass's to delete.
    conn.execute(
        """DELETE FROM meetings WHERE date_source = 'mit_feed' AND course_key IN
           (SELECT key FROM courses WHERE term = ? AND school = 'NONH' AND subject = 'MIT')""",
        (term,),
    )
    matched = timed = ambiguous = unmatched = roomed = meetings_written = taught = 0
    levels = {GRADUATE: 0, UNDERGRAD: 0, None: 0}
    season = term.split()[1]
    for r in rows:
        # my.harvard renders the MIT number as the code with an "MIT" prefix:
        # "MIT1.000" is the Registrar's "1.000".
        number = r["code"][3:] if r["code"].startswith("MIT") else r["code"]
        block = lookup.get(number)
        # Written for every listing, NULL included: a subject MIT has since
        # dropped from its listing must not keep a stale level.
        level = subject_level(block) if block is not None else None
        conn.execute("UPDATE courses SET mit_level = ? WHERE key = ?", (level, r["key"]))
        levels[level] += 1
        if block is None:
            unmatched += 1
            continue
        matched += 1
        # my.harvard lists no instructor for any MIT course; MIT's listing
        # names them, per term where it differs ("Fall: ... Spring: ...").
        # Only written when MIT names someone; otherwise the listing keeps
        # whatever my.harvard gave it. The crawl rewrites this column from
        # my.harvard every run, and this pass runs after it, so nothing goes
        # stale.
        _, _, instructors = subject_details(block, season)
        if instructors:
            conn.execute("UPDATE courses SET instructors = ? WHERE key = ?",
                         (json.dumps(instructors), r["key"]))
            taught += 1
        found = lecture_pattern(lecture_sections(block, year, term_start, term_end))
        if found is None:
            ambiguous += 1
            continue
        meetings_written += _write_meetings(conn, r["key"], *found)
        timed += 1
        roomed += bool(found[1])
    print(f"done: {len(rows)} MIT listing(s)  matched={matched}  timed={timed}  "
          f"({meetings_written} meetings, {roomed} with a room)  "
          f"no-single-pattern={ambiguous}  unmatched={unmatched}")
    print(f"      levels: graduate={levels[GRADUATE]}  undergrad={levels[UNDERGRAD]}  "
          f"unknown={levels[None]}  with instructors={taught}")
    return {"listings": len(rows), "matched": matched, "timed": timed,
            "ambiguous": ambiguous, "unmatched": unmatched,
            "meetings": meetings_written, "roomed": roomed,
            "graduate": levels[GRADUATE], "undergrad": levels[UNDERGRAD],
            "level_unknown": levels[None], "taught": taught}


def publish_provisional(conn, term: str, subjects: dict[str, tuple[str, str]], base: str,
                        year: int, term_start: str | None, term_end: str | None) -> dict:
    """List the term's MIT subjects straight from the Registrar.

    my.harvard posts its MIT cross-registration listings for a term well after
    MIT publishes the schedule (Spring 2027: none by late November, while MIT
    pre-registration opens Dec 1). Until it does, every subject MIT offers in
    the regular term is listed here as a PROVISIONAL row -- school NONH, shaped
    like Harvard's own MIT rows, keyed `mit:<numbers>|1|<term>` and linking to
    MIT's listing -- so students can plan around MIT now. The UI marks them as
    not yet listed by Harvard: some may turn out not to be open to
    cross-registration.

    A joint subject is one row, as on my.harvard, keyed by all of its numbers so
    a plan entry can be matched to whichever number Harvard later lists it
    under. Provisional rows are dropped as soon as my.harvard lists any MIT
    course for the term (see backfill).
    """
    season = term.split()[1]
    ts = now_iso()
    keep: set[str] = set()
    seen_groups: set[frozenset] = set()
    timed = roomed = meetings_written = 0
    for number in sorted(subjects, key=_mit_order):
        page, block = subjects[number]
        if NOT_CROSS_REGISTRABLE_RE.fullmatch(number):
            continue
        group = frozenset([number, *joint_numbers(block)])
        if group in seen_groups or not regular_schedules(block):
            continue                    # already listed, or not offered this term
        seen_groups.add(group)
        numbers = sorted(group, key=_mit_order)
        primary = numbers[0]
        key = f"{PROVISIONAL_PREFIX}{'/'.join(numbers)}|1|{term}"
        keep.add(key)

        title, description, instructors = subject_details(block, season)
        if len(numbers) > 1:
            description = f"Same subject as {', '.join(numbers[1:])}. {description}".strip()
        primary_page = subjects.get(primary, (page, block))[0]
        conn.execute(
            """INSERT INTO courses (key, course_id, crse_offer_nbr, code, subject, catalog,
                                    section, term, title, school, department, description,
                                    session, detail_url, instructors, first_seen, last_seen,
                                    mit_level)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                   code=excluded.code, catalog=excluded.catalog, title=excluded.title,
                   description=excluded.description, detail_url=excluded.detail_url,
                   instructors=excluded.instructors, last_seen=excluded.last_seen,
                   mit_level=excluded.mit_level""",
            (key, key.split("|", 1)[0], "1", f"MIT{primary}", "MIT", primary.split(".")[0],
             "1", term, title, "NONH", MIT_DEPARTMENT, description, "Full Term",
             f"{base}{primary_page}#{primary}", json.dumps(instructors), ts, ts,
             subject_level(block)),
        )
        found = lecture_pattern(lecture_sections(block, year, term_start, term_end))
        if found is None:
            conn.execute("DELETE FROM meetings WHERE course_key = ?", (key,))
            continue
        meetings_written += _write_meetings(conn, key, *found)
        timed += 1
        roomed += bool(found[1])

    # Subjects MIT has since cancelled or stopped offering this term.
    stale = [r[0] for r in conn.execute(
        "SELECT key FROM courses WHERE term = ? AND key GLOB ?",
        (term, PROVISIONAL_PREFIX + "*")) if r[0] not in keep]
    for key in stale:
        conn.execute("DELETE FROM courses WHERE key = ?", (key,))
    print(f"done: my.harvard lists no MIT courses for {term!r} yet -- {len(keep)} provisional "
          f"listing(s) from the MIT Registrar, {timed} timed ({meetings_written} meetings, "
          f"{roomed} with a room), {len(stale)} dropped")
    return {"provisional": len(keep), "timed": timed, "meetings": meetings_written,
            "roomed": roomed, "dropped": len(stale)}


def backfill(term: str = DEFAULT_TERM, delay: float = REQUEST_DELAY_SEC) -> dict:
    conn = connect()
    rows = conn.execute(
        "SELECT key, code FROM courses WHERE term = ? AND school = 'NONH' AND subject = 'MIT' "
        "AND key NOT GLOB ?",
        (term, PROVISIONAL_PREFIX + "*"),
    ).fetchall()
    conn.close()

    # A fetch failure has to be recorded, not just raised: the workflow lets
    # this pass fail without failing the run, so an unrecorded failure would
    # leave the UI showing whatever timestamp the last good run wrote. Existing
    # rows, provisional ones included, are left exactly as they were.
    try:
        found = find_listing(term)
        if found is None:
            print(f"term={term!r}: the MIT Registrar does not list this term")
            conn = connect()
            record_run(conn, "mit_times", term, "skipped",
                       detail="the MIT Registrar does not list this term")
            conn.close()
            return {}
        base, index = found
        subjects: dict[str, tuple[str, str]] = {}      # number -> (page, block)
        pages = 0
        for name, page in department_pages(base, index, delay):
            pages += 1
            for number, block in split_subjects(page).items():
                subjects.setdefault(number, (name, block))
    except Exception as e:  # noqa: BLE001
        conn = connect()
        record_run(conn, "mit_times", term, f"error: {e}"[:200])
        conn.close()
        raise
    print(f"listing: {base} -> {term!r}, {pages} pages, {len(subjects)} subjects")

    # Term bounds are an enrichment of an enrichment: without them meetings are
    # stored undated, which the conflict check treats as "always running" -- the
    # same as before this pass existed. Never worth failing over.
    try:
        term_start, term_end = term_bounds(term, fetch(CALENDAR_URL))
    except Exception as e:  # noqa: BLE001
        print(f"warning: MIT calendar unavailable ({e}); meetings stay undated")
        term_start = term_end = None
    print(f"MIT term runs {term_start} .. {term_end}")
    year = int(term.split()[0])

    conn = connect()
    if rows:
        # my.harvard has posted its own MIT listings, which are what students
        # actually register against: they supersede every provisional row, all
        # at once. (Meetings go with them: ON DELETE CASCADE.)
        dropped = conn.execute("DELETE FROM courses WHERE term = ? AND key GLOB ?",
                               (term, PROVISIONAL_PREFIX + "*")).rowcount
        lookup = {n: block for n, (_, block) in subjects.items()}
        for n, (_, block) in subjects.items():
            for alias in joint_numbers(block):
                lookup.setdefault(alias, block)
        stats = time_harvard_listings(conn, term, rows, lookup, year, term_start, term_end)
        detail = (f"{stats['timed']} timed, {stats['roomed']} with a room, "
                  f"{stats['taught']} with instructors; levels for {stats['graduate']} "
                  f"graduate and {stats['undergrad']} undergraduate subjects; from the "
                  f"MIT Registrar's {term} subject listing")
        if dropped:
            detail += f"; replaced {dropped} provisional listing(s)"
        courses = stats["timed"]
    else:
        stats = publish_provisional(conn, term, subjects, base, year, term_start, term_end)
        detail = (f"my.harvard lists no MIT courses for {term} yet: {stats['provisional']} "
                  f"provisional listings from the MIT Registrar, {stats['timed']} timed")
        courses = stats["provisional"]
    conn.commit()
    record_run(conn, "mit_times", term, "ok", courses=courses, detail=detail)
    conn.close()
    return stats


def _label(mask: int, start: int, end: int) -> str:
    days = "".join(DAY_NAMES[i][:3] + " " for i in range(7) if mask & (1 << i)).strip()
    return f"{days} {minutes_to_label(start)} - {minutes_to_label(end)}"


def main() -> None:
    ap = argparse.ArgumentParser(description="Backfill MIT meeting times from the MIT Registrar")
    ap.add_argument("--term", default=DEFAULT_TERM)
    ap.add_argument("--delay", type=float, default=REQUEST_DELAY_SEC)
    args = ap.parse_args()
    backfill(args.term, args.delay)


if __name__ == "__main__":
    main()
