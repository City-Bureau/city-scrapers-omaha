import re
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import (
    BOARD,
    CANCELLED,
    COMMITTEE,
    NOT_CLASSIFIED,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from scrapy import signals
from twisted.python.failure import Failure
from w3lib.html import remove_tags, replace_entities


class OmahaMudSourceError(Exception):
    """The board meetings page could not be read, so meetings would be missed."""


class OmahaMudSpider(CityScrapersSpider):
    name = "oma_mud"
    agency = "Omaha Metropolitan Utilities District"
    timezone = "America/Chicago"
    tzinfo = ZoneInfo("America/Chicago")
    # The page lists meetings only after its "Select a Year" form POSTs
    # meeting-year (two digits, e.g. "26") back to the same URL. A plain GET
    # shows "No meeting available". The site's REST API
    # (/wp-json/wp/v2/board_meetings) lists the meetings but not their times,
    # documents or videos, so this page is the source.
    base_url = "https://www.mudomaha.com/about-us/board-meetings/"
    # The page says the board meets "at the District headquarters at 7350
    # World Communications Drive"; the ZIP is from the site's contact page.
    location = {
        "name": "Metropolitan Utilities District Headquarters",
        "address": "7350 World Communications Drive, Omaha, NE 68122",
    }
    custom_settings = {"FEED_EXPORT_ENCODING": "utf-8"}

    # The 4-digit year is tried first, so "01-06-2027" isn't read as 2020
    date_re = re.compile(r"(\d{1,2})-(\d{1,2})-(\d{4}|\d{2})(?!\d)")
    # A label followed by its time, e.g. "Committee meetings 1 p.m.",
    # "Board meeting 1:45p.m.", "Public Hearing & Billing Price Book Updates
    # 8:15 a.m.". A line made only of these is a schedule line.
    schedule_re = re.compile(
        r"\s*(?P<label>[A-Za-z][^.\d]*?)\s*"
        r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>[ap])\.?\s*m\.?",
        re.I,
    )
    # A note such as "There will be a closed session starting at 12:30 p.m."
    closed_session_re = re.compile(
        r"closed session\D*?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
        r"(?P<meridiem>[ap])\.?\s*m\b",
        re.I,
    )
    # A label that names the plain meeting and nothing more. Any other
    # schedule line (e.g. one that adds a public hearing) is kept in the
    # meeting's description.
    plain_label_re = re.compile(r"^(committee meetings?|board meeting)$", re.I)
    # 11-03-21 has a stray "test" line, placeholder text left on the page
    placeholder_re = re.compile(r"^test$", re.I)
    sentence_re = re.compile(r"(?<=[.!?])\s+")
    cancel_re = re.compile(r"\bcancel|\bpostpone", re.I)
    video_re = re.compile(r"youtube\.com|youtu\.be", re.I)

    # Meeting kinds, in the order the label keywords are checked. A public
    # hearing is part of the Committee Meetings agenda ("Public Hearing &
    # Committee Meetings", May 2022, 2023 and 2025), so it isn't a meeting of
    # its own.
    kinds = {
        "closed": ("Closed Session", BOARD, re.compile(r"closed session", re.I)),
        "committee": (
            "Committee Meetings",
            COMMITTEE,
            re.compile(r"committee|hearing", re.I),
        ),
        "board": ("Board Meeting", BOARD, re.compile(r"\bboard\b", re.I)),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._failed_requests = 0
        self._meetings_parsed = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        yield scrapy.Request(
            self.base_url,
            callback=self._parse_years,
            errback=self._handle_error,
        )

    def _parse_years(self, response):
        """Request every year the page's "Select a Year" dropdown offers, so
        new years are picked up and the earliest one (2020) is kept."""
        years = [
            value.strip()
            for value in response.css(
                "select[name='meeting-year'] option::attr(value)"
            ).getall()
            if value.strip()
        ]
        if not years:
            self.logger.warning("No years found in the meeting-year dropdown")
        for year in years:
            yield scrapy.FormRequest(
                self.base_url,
                formdata={"meeting-year": year},
                callback=self.parse,
                errback=self._handle_error,
                dont_filter=True,
            )

    def parse(self, response):
        items = response.css("ul.meetings-list > li")
        if not items and not response.css("p.no-meeting"):
            # A year with no meetings yet shows "No meeting available."
            # Anything else without a list means the page changed or broke.
            self.logger.warning("No meetings list found on %s", response.url)
        for item in items:
            meeting_date = self._parse_date(item)
            if meeting_date is None:
                continue
            links = self._parse_links(item, response)
            for meeting, status_text in self._parse_row(item, meeting_date, links):
                meeting["status"] = self._get_status(meeting, text=status_text)
                meeting["id"] = self._get_id(meeting)
                self._meetings_parsed += 1
                yield meeting

    def _parse_row(self, item, meeting_date, links):
        """Split one row into its meetings: an optional closed session from a
        note, the Committee Meetings and the Board Meeting. Each meeting ends
        when the next one that day starts; the last one has no end. Yields
        each meeting with the text its status is checked against."""
        notes = []  # lines that apply to every meeting of the row
        extra = {}  # kind -> schedule lines that say more than the label
        starts = {}  # kind -> start time, None when the row gives none
        for line in self._parse_lines(item):
            if self.plain_label_re.match(line):
                # A meeting named without a time, e.g. "Board meeting"
                starts.setdefault(self._parse_kind(line, meeting_date), None)
                continue
            segments = self._parse_schedule(line)
            if segments is None:
                notes.append(line)
                closed = self.closed_session_re.search(line)
                closed_time = closed and self._to_time(closed, line)
                if closed_time:
                    starts.setdefault("closed", closed_time)
                continue
            for label, start_time in segments:
                kind = self._parse_kind(label, meeting_date)
                # Keep the earliest time, e.g. 05-03-23 lists the hearing and
                # the committees at the same 8:15 a.m.
                known = [t for t in (starts.get(kind), start_time) if t]
                starts[kind] = min(known) if known else None
                if not self.plain_label_re.match(label):
                    extra.setdefault(kind, []).append(line)
        if not starts:
            starts["board"] = None

        # Timed meetings in order, then any without a time, which never set
        # another meeting's end
        ordered = sorted(
            starts.items(), key=lambda kv: (kv[1] is None, kv[1] or time(0, 0))
        )
        for index, (kind, start_time) in enumerate(ordered):
            title, classification = self._kind_title(kind)
            if start_time is None:
                self.logger.warning("No start time for the %s %s", meeting_date, title)
            start = datetime.combine(meeting_date, start_time or time(0, 0))
            next_start = ordered[index + 1][1] if index + 1 < len(ordered) else None
            end = None
            if start_time is not None and next_start is not None:
                end = datetime.combine(meeting_date, next_start)
            own_lines = extra.get(kind, [])
            description = " ".join(notes + own_lines)
            meeting = Meeting(
                title=title,
                description=description,
                classification=classification,
                start=start,
                end=end,
                all_day=False,
                time_notes=(
                    "Please check the meeting attachment for start time details."
                    if start_time is None
                    else ""
                ),
                location=self.location,
                links=links,
                source=self.base_url,
            )
            yield meeting, " ".join(own_lines + self._notes_about(kind, notes))

    def _notes_about(self, kind, notes):
        """The note sentences a cancel word in them applies to for this
        meeting: those that name it, or name no meeting at all. "The committee
        meetings are cancelled. The board meeting will proceed." mustn't
        cancel the board meeting."""
        about = []
        for note in notes:
            for sentence in self.sentence_re.split(note):
                named = [
                    k for k, (_, _, kw) in self.kinds.items() if kw.search(sentence)
                ]
                if not named or kind in named:
                    about.append(sentence)
        return about

    def _parse_date(self, item):
        date_text = (item.css("p.date::text").get() or "").strip()
        match = self.date_re.search(date_text)
        if not match:
            self.logger.warning("Skipping a meeting with no date: %r", date_text)
            return None
        month, day, year = (int(part) for part in match.groups())
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            self.logger.warning("Skipping a meeting with a bad date: %r", date_text)
            return None

    def _parse_lines(self, item):
        """The row's text, one entry per paragraph or <br>-separated line."""
        html = item.css("article").get() or ""
        html = re.sub(r"<br\s*/?>|</p>", "\n", html, flags=re.I)
        lines = []
        for line in remove_tags(html).split("\n"):
            line = re.sub(r"\s+", " ", replace_entities(line)).strip()
            if line and not self.placeholder_re.match(line):
                lines.append(line)
        return lines

    def _parse_schedule(self, line):
        """The (label, time) pairs of a schedule line, or None when the line
        is a note (it has text that isn't a label and its time)."""
        matches = list(self.schedule_re.finditer(line))
        if not matches or "".join(m.group(0) for m in matches).strip() != line:
            return None
        return [(m.group("label").strip(), self._to_time(m, line)) for m in matches]

    def _parse_kind(self, label, meeting_date):
        for kind, (_, _, keyword_re) in self.kinds.items():
            if keyword_re.search(label):
                return kind
        self.logger.warning(
            "Unknown meeting %r on %s, kept with its own title", label, meeting_date
        )
        return label

    def _kind_title(self, kind):
        if kind in self.kinds:
            title, classification, _ = self.kinds[kind]
            return title, classification
        return kind[:1].upper() + kind[1:], NOT_CLASSIFIED

    def _to_time(self, match, line):
        hour = int(match.group("hour")) % 12
        if match.group("meridiem").lower() == "p":
            hour += 12
        try:
            return time(hour, int(match.group("minute") or 0))
        except ValueError:
            self.logger.warning("Bad time in %r", line)
            return None

    def _parse_links(self, item, response):
        links = []
        for href in item.css("div.meetings-media a::attr(href)").getall():
            href = href.strip()
            if not href:
                # Some older meetings have an empty document link
                continue
            title = "Video" if self.video_re.search(href) else "Documents"
            links.append({"href": response.urljoin(href), "title": title})
        return links

    def _get_status(self, item, text=""):
        """Checks the title and the given text, not the whole description:
        a row's notes are shared by its meetings, so a cancel word must only
        count for the meeting it is about. The core check also treats
        "rescheduled" as cancelled, but here that word describes the listed
        date itself ("The meeting was rescheduled to January 8 due to the New
        Year's Day holiday."), so only cancel and postpone words count."""
        if self.cancel_re.search(" ".join([item["title"], text])):
            return CANCELLED
        if item["start"] < datetime.now(self.tzinfo).replace(tzinfo=None):
            return PASSED
        return TENTATIVE

    def _handle_error(self, failure):
        """A failed request means a year of meetings is missing. It is
        counted and reported once when the spider closes."""
        self._failed_requests += 1
        self.logger.warning("Board meetings request failed: %r", failure.value)

    def _on_spider_closed(self, spider, reason):
        """Report one error per run if requests failed or no meetings were
        found, so a broken run doesn't finish as a quiet success with 0
        meetings. Follows City-Bureau/city-scrapers-colgo#39."""
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if reason == "finished" and self._meetings_parsed == 0:
            problems.append("0 meetings parsed")
        if not problems:
            return
        self._report_error(
            OmahaMudSourceError(
                f"{self.name}: {'; '.join(problems)} "
                f"(finish_reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Report an error outside a callback the way Scrapy reports callback
        errors: ERROR log, spider_exceptions stat, and the spider_error signal
        that scrapy_sentry_errors forwards to Sentry."""
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{exc.__class__.__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )
