import logging
from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock

import pytest
from city_scrapers_core.constants import (
    BOARD,
    CANCELLED,
    COMMITTEE,
    NOT_CLASSIFIED,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import signals
from scrapy.http import HtmlResponse
from twisted.python.failure import Failure

from city_scrapers.spiders.oma_mud import OmahaMudSourceError, OmahaMudSpider

SOURCE_URL = "https://www.mudomaha.com/about-us/board-meetings/"


@pytest.fixture(scope="module")
def response():
    # The 2026 year view: the page after POSTing meeting-year=26
    return file_response(
        join(dirname(__file__), "files", "oma_mud.html"), url=SOURCE_URL
    )


@pytest.fixture(scope="module")
def parsed_items(response):
    with freeze_time("2026-12-04"):
        return list(OmahaMudSpider().parse(response))


def parse_snippet(li_html, now="2026-12-04"):
    """Parse one meetings-list entry, built like the real page's markup."""
    body = f'<ul class="meetings-list"><li>{li_html}</li></ul>'
    response = HtmlResponse(url=SOURCE_URL, body=body.encode(), encoding="utf-8")
    with freeze_time(now):
        return list(OmahaMudSpider().parse(response))


def meeting_li(date, *lines, links=""):
    article = "".join(f"<p>{line}</p>" for line in lines)
    return (
        f'<p class="date">{date}</p><article>{article}</article>'
        f'<div class="meetings-media">{links}</div>'
    )


def test_count(parsed_items):
    # 12 rows, each split into its Committee Meetings and Board Meeting
    assert len(parsed_items) == 24


def test_year_requests(response):
    """Every year in the dropdown is POSTed back to the page, newest first."""
    requests = list(OmahaMudSpider()._parse_years(response))
    assert [r.body.decode() for r in requests] == [
        f"meeting-year={year}" for year in range(27, 19, -1)
    ]
    assert all(r.method == "POST" and r.url == SOURCE_URL for r in requests)
    assert all(r.dont_filter for r in requests)


def test_no_years_logs_warning(caplog):
    """caplog captures log records, so this checks that a page without the
    year dropdown is logged instead of silently requesting nothing."""
    response = HtmlResponse(url=SOURCE_URL, body=b"<form></form>", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert list(OmahaMudSpider()._parse_years(response)) == []
    assert "No years found" in caplog.text


def test_page_without_list_logs_warning(caplog):
    response = HtmlResponse(url=SOURCE_URL, body=b"<html></html>", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert list(OmahaMudSpider().parse(response)) == []
    assert "No meetings list found" in caplog.text


def test_year_without_meetings_is_quiet(caplog):
    # The 2027 year view before its first meeting is posted
    body = b'<p class="no-meeting">No meeting available.</p>'
    response = HtmlResponse(url=SOURCE_URL, body=body, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert list(OmahaMudSpider().parse(response)) == []
    assert caplog.text == ""


def test_row_split(parsed_items):
    # 12-02-26: "Committee meetings 1 p.m." then "Board meeting 1:45p.m."
    committee, board = parsed_items[:2]
    assert committee["title"] == "Committee Meetings"
    assert committee["classification"] == COMMITTEE
    assert committee["start"] == datetime(2026, 12, 2, 13, 0)
    # The committees end when the board meeting starts
    assert committee["end"] == datetime(2026, 12, 2, 13, 45)
    assert committee["id"] == "oma_mud/202612021300/x/committee_meetings"
    assert board["title"] == "Board Meeting"
    assert board["classification"] == BOARD
    assert board["start"] == datetime(2026, 12, 2, 13, 45)
    assert board["end"] is None
    assert board["id"] == "oma_mud/202612021345/x/board_meeting"


def test_titles(parsed_items):
    assert [item["title"] for item in parsed_items] == [
        "Committee Meetings",
        "Board Meeting",
    ] * 12


def test_last_row(parsed_items):
    assert [item["start"] for item in parsed_items[-2:]] == [
        datetime(2026, 1, 7, 13, 0),
        datetime(2026, 1, 7, 13, 45),
    ]


def test_description(parsed_items):
    # The 2026 rows have no notes
    for item in parsed_items:
        assert item["description"] == ""


def test_time_notes(parsed_items):
    for item in parsed_items:
        assert item["time_notes"] == ""


def test_status(parsed_items):
    for item in parsed_items:
        assert item["status"] == PASSED


def test_tentative_status():
    items = parse_snippet(meeting_li("01-06-27", "Committee meetings 1 p.m."))
    assert items[0]["status"] == TENTATIVE


def test_location(parsed_items):
    for item in parsed_items:
        assert item["location"] == {
            "name": "Metropolitan Utilities District Headquarters",
            "address": "7350 World Communications Drive, Omaha, NE 68122",
        }


def test_source(parsed_items):
    for item in parsed_items:
        assert item["source"] == SOURCE_URL


def test_links(parsed_items):
    # Both meetings of a row share its documents and video
    expected = [
        {
            "href": "https://www.mudomaha.com/wp-content/uploads/2026/12/Dec_Documents-for-Website_POST-BOARD.pdf",  # noqa
            "title": "Documents",
        },
        {"href": "https://youtu.be/DxPlzytUN8k", "title": "Video"},
    ]
    assert parsed_items[0]["links"] == expected
    assert parsed_items[1]["links"] == expected


def test_all_day(parsed_items):
    for meeting in parsed_items:
        assert meeting["all_day"] is False


def test_br_separated_lines():
    # 2020-2024 rows put both times in one paragraph split by <br />
    items = parse_snippet(
        '<p class="date">04-03-24</p><article><p>Committee meetings 8:15 a.m.'
        "<br />\nBoard meeting 9:00 a.m.</p></article>"
    )
    assert [(i["title"], i["start"], i["end"]) for i in items] == [
        (
            "Committee Meetings",
            datetime(2024, 4, 3, 8, 15),
            datetime(2024, 4, 3, 9, 0),
        ),
        ("Board Meeting", datetime(2024, 4, 3, 9, 0), None),
    ]
    assert items[0]["id"] == "oma_mud/202404030815/x/committee_meetings"


def test_closed_session_note():
    # 10-01-25: a note adds a 12:30 closed session before the committees
    note = (
        "Update: There will be a closed session starting at 12:30 p.m. The "
        "committee meetings will begin after the session."
    )
    items = parse_snippet(
        meeting_li(
            "10-01-25", note, "Committee meetings 1 p.m. Board meeting 1:45 p.m."
        )
    )
    assert [(i["title"], i["start"], i["end"]) for i in items] == [
        (
            "Closed Session",
            datetime(2025, 10, 1, 12, 30),
            datetime(2025, 10, 1, 13, 0),
        ),
        (
            "Committee Meetings",
            datetime(2025, 10, 1, 13, 0),
            datetime(2025, 10, 1, 13, 45),
        ),
        ("Board Meeting", datetime(2025, 10, 1, 13, 45), None),
    ]
    assert items[0]["classification"] == BOARD
    assert items[0]["id"] == "oma_mud/202510011230/x/closed_session"
    # The note is kept on every meeting of the day
    assert all(i["description"] == note for i in items)


def test_public_hearing_line_joins_committees():
    # 05-03-23: the agenda is "Public Hearing & Committee Meetings", 8:15 a.m.
    items = parse_snippet(
        meeting_li(
            "05-03-23",
            "Committee meetings 8:15 a.m.",
            "Public Hearing &amp; Billing Price Book Updates 8:15 a.m.",
            "Board meeting 9:00 a.m.",
        )
    )
    assert [(i["title"], i["start"]) for i in items] == [
        ("Committee Meetings", datetime(2023, 5, 3, 8, 15)),
        ("Board Meeting", datetime(2023, 5, 3, 9, 0)),
    ]
    assert items[0]["description"] == (
        "Public Hearing & Billing Price Book Updates 8:15 a.m."
    )
    assert items[1]["description"] == ""


def test_combined_hearing_label():
    # 05-07-25 names the hearing in the committee line
    line = "Committee meetings and public hearing on Billing Price Book 1:00 p.m."
    items = parse_snippet(meeting_li("05-07-25", line, "Board meeting 2:00 p.m."))
    assert items[0]["title"] == "Committee Meetings"
    assert items[0]["start"] == datetime(2025, 5, 7, 13, 0)
    assert items[0]["end"] == datetime(2025, 5, 7, 14, 0)
    assert items[0]["description"] == line


def test_board_only_row():
    # 03-07-22: an emergency board meeting with no committees
    note = "Emergency board meeting. Agenda item is approval of revised maps."
    items = parse_snippet(meeting_li("03-07-22", "Board meeting 9:00 a.m.", note))
    assert len(items) == 1
    assert items[0]["title"] == "Board Meeting"
    assert items[0]["end"] is None
    assert items[0]["description"] == note


def test_placeholder_line_dropped():
    # 11-03-21 has a stray "test" line after the times
    items = parse_snippet(
        '<p class="date">11-03-21</p><article><p>Committee meeting 8:15 a.m.<br />'
        "Board meeting 9:00 a.m.<br />test</p></article>"
    )
    assert [i["description"] for i in items] == ["", ""]


def test_hour_only_time():
    items = parse_snippet(meeting_li("01-06-27", "Board meeting 9 a.m."))
    assert items[0]["start"] == datetime(2027, 1, 6, 9, 0)
    assert items[0]["time_notes"] == ""


def test_noon_time():
    # 04-02-25: "Committee meetings 12:00 p.m." is noon
    items = parse_snippet(meeting_li("04-02-25", "Committee meetings 12:00 p.m."))
    assert items[0]["start"] == datetime(2025, 4, 2, 12, 0)


def test_rescheduled_note_is_not_cancelled():
    # 01-08-25: the note explains the listed date, the meetings took place
    items = parse_snippet(
        meeting_li(
            "01-08-25",
            "The meeting was rescheduled to January 8 due to the New Year's Day "
            "holiday.",
            "Committee meetings 8:15 a.m.",
            "Board meeting 9:00 a.m.",
        )
    )
    assert [i["status"] for i in items] == [PASSED, PASSED]


def test_cancelled_note():
    items = parse_snippet(
        meeting_li(
            "01-06-27",
            "These meetings have been cancelled.",
            "Committee meetings 1 p.m.",
            "Board meeting 1:45 p.m.",
        )
    )
    assert [i["status"] for i in items] == [CANCELLED, CANCELLED]


def test_cancel_note_only_cancels_its_meeting():
    # A note that names one meeting doesn't cancel the other
    items = parse_snippet(
        meeting_li(
            "01-06-27",
            "The committee meetings are cancelled.",
            "Committee meetings 1 p.m.",
            "Board meeting 1:45 p.m.",
        )
    )
    assert [i["status"] for i in items] == [CANCELLED, TENTATIVE]


def test_cancel_sentence_only_cancels_its_meeting():
    # One note naming both meetings: each sentence counts only for its own
    items = parse_snippet(
        meeting_li(
            "01-06-27",
            "The committee meetings are cancelled. The board meeting will "
            "proceed as scheduled.",
            "Committee meetings 1 p.m.",
            "Board meeting 1:45 p.m.",
        )
    )
    assert [i["status"] for i in items] == [CANCELLED, TENTATIVE]


def test_unknown_label_is_kept(caplog):
    with caplog.at_level(logging.WARNING):
        items = parse_snippet(
            meeting_li("01-06-27", "Board meeting 1 p.m.", "Annual retreat 3 p.m.")
        )
    assert [(i["title"], i["classification"]) for i in items] == [
        ("Board Meeting", BOARD),
        ("Annual retreat", NOT_CLASSIFIED),
    ]
    assert "Unknown meeting 'Annual retreat' on 2027-01-06" in caplog.text


def test_no_time(caplog):
    with caplog.at_level(logging.WARNING):
        items = parse_snippet(meeting_li("01-06-27", "Board meeting"))
    assert len(items) == 1
    assert items[0]["title"] == "Board Meeting"
    assert items[0]["start"] == datetime(2027, 1, 6, 0, 0)
    assert items[0]["time_notes"] == (
        "Please check the meeting attachment for start time details."
    )
    assert "No start time for the 2027-01-06 Board Meeting" in caplog.text


def test_row_without_any_label_or_time(caplog):
    with caplog.at_level(logging.WARNING):
        items = parse_snippet(meeting_li("01-06-27", "Details to follow."))
    assert [(i["title"], i["start"]) for i in items] == [
        ("Board Meeting", datetime(2027, 1, 6, 0, 0))
    ]
    assert "No start time for the 2027-01-06 Board Meeting" in caplog.text


def test_untimed_meeting_is_kept(caplog):
    # An untimed meeting is kept with a time note, isn't put in another
    # meeting's description, and doesn't set the committees' end
    with caplog.at_level(logging.WARNING):
        items = parse_snippet(
            meeting_li("01-06-27", "Committee meetings 1 p.m.", "Board meeting")
        )
    assert [(i["title"], i["start"], i["end"]) for i in items] == [
        ("Committee Meetings", datetime(2027, 1, 6, 13, 0), None),
        ("Board Meeting", datetime(2027, 1, 6, 0, 0), None),
    ]
    assert items[0]["description"] == ""
    assert items[0]["time_notes"] == ""
    assert items[1]["time_notes"] == (
        "Please check the meeting attachment for start time details."
    )
    assert "No start time for the 2027-01-06 Board Meeting" in caplog.text


def test_four_and_two_digit_years():
    # "01-06-2027" must not be read as 2020
    for date_text in ("01-06-2027", "01-06-27"):
        items = parse_snippet(meeting_li(date_text, "Board meeting 1 p.m."))
        assert items[0]["start"] == datetime(2027, 1, 6, 13, 0)


def test_no_date_is_skipped(caplog):
    with caplog.at_level(logging.WARNING):
        assert parse_snippet(meeting_li("", "Board meeting 1 p.m.")) == []
    assert "Skipping a meeting with no date" in caplog.text


def test_empty_and_attachment_page_links():
    # Older meetings link a WordPress attachment page, which redirects to
    # the PDF, and a youtube.com video. An empty href is dropped.
    links = (
        '<a href=""></a>'
        '<a href="https://www.mudomaha.com/news/board_meetings/10-1-2020/'
        'approveddocs100120/"></a>'
        '<a href="https://www.youtube.com/watch?v=ilWox8ZmCLw"></a>'
    )
    items = parse_snippet(meeting_li("10-01-20", "Board 9:00 a.m.", links=links))
    assert items[0]["links"] == [
        {
            "href": "https://www.mudomaha.com/news/board_meetings/10-1-2020/approveddocs100120/",  # noqa
            "title": "Documents",
        },
        {"href": "https://www.youtube.com/watch?v=ilWox8ZmCLw", "title": "Video"},
    ]


def reported_errors(spider):
    """The exceptions the spider sent through Scrapy's spider_error signal,
    which scrapy_sentry_errors forwards to Sentry in production."""
    return [
        c.kwargs["failure"].value
        for c in spider.crawler.signals.send_catch_log.call_args_list
        if c.kwargs.get("signal") is signals.spider_error
    ]


def closed_spider(failed_requests=0, meetings_parsed=0, reason="finished"):
    """A spider with a mock crawler, closed after a run with these counts."""
    spider = OmahaMudSpider()
    spider.crawler = MagicMock()
    spider._failed_requests = failed_requests
    spider._meetings_parsed = meetings_parsed
    spider._on_spider_closed(spider, reason)
    return spider


def test_failed_request_is_counted(caplog):
    spider = OmahaMudSpider()
    with caplog.at_level(logging.WARNING):
        spider._handle_error(Failure(Exception("503 Service Unavailable")))
    assert spider._failed_requests == 1
    assert "Board meetings request failed" in caplog.text


def test_blocked_run_reports_one_error():
    errors = reported_errors(closed_spider(failed_requests=8))
    assert len(errors) == 1
    assert isinstance(errors[0], OmahaMudSourceError)
    assert str(errors[0]) == (
        "oma_mud: 8 failed request(s); 0 meetings parsed "
        "(finish_reason=finished, meetings=0)"
    )


def test_empty_run_reports_one_error():
    # Today's bug: the plain page shows no meetings and the run "succeeds"
    errors = reported_errors(closed_spider())
    assert [str(e) for e in errors] == [
        "oma_mud: 0 meetings parsed (finish_reason=finished, meetings=0)"
    ]


def test_good_run_reports_nothing():
    assert reported_errors(closed_spider(meetings_parsed=85)) == []


def test_parsed_meetings_are_counted(response):
    spider = OmahaMudSpider()
    with freeze_time("2026-12-04"):
        list(spider.parse(response))
    assert spider._meetings_parsed == 24
