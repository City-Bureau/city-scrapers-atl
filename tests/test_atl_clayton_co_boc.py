import base64
import json
import logging
from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock

import pytest
import scrapy
from city_scrapers_core.constants import BOARD, PASSED, TENTATIVE
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import signals
from scrapy.http import TextResponse
from twisted.python.failure import Failure

from city_scrapers.spiders.atl_clayton_co_boc import (
    AtlClaytonCoBocSourceError,
    AtlClaytonCoBocSpider,
)

PRIMEGOV_URL = "https://claytoncountyga.primegov.com/api/v2/PublicPortal/ListArchivedMeetings?year=2026"  # noqa
EVENT_PAGE = "https://www.claytoncountyga.gov/events/board-of-commissioners-regular-business-meeting-548/{day}/"  # noqa
PRIMEGOV_SOURCE = "https://claytoncountyga.primegov.com/public/portal?fromiframe=true"
BOARD_ROOM = {
    "name": "Board of Commissioners Board Room",
    "address": "112 Smith Street, Jonesboro, Georgia 30236",
}
TBD = {"name": "TBD", "address": ""}
WP_URL = "https://www.claytoncountyga.gov/wp-json/tribe/events/v1/events?search=Board+of+Commissioners+Regular&start_date=2023-01-01&end_date=2027-12-31&per_page=50&page={page}"  # noqa


# The events API's shape (checked in a browser on 2026-12-17): the venue in
# fields, `venue: []` when an event has none, an HTML description and HTML
# entities in titles.
WP_VENUE = {
    "id": 57037,
    "venue": "Board of Commissioners Board Room",
    "address": "112 Smith Street",
    "city": "Jonesboro",
    "state": "Georgia",
    "stateprovince": "Georgia",
    "zip": "30236",
}
WP_DESCRIPTION = (
    "<ul>\n<li>1<sup>st</sup> Tuesday of each month &#8211; Regular Business "
    "Meeting &#8211; 6:00 p.m.</li>\n<li>2<sup>nd</sup> Tuesday of each month "
    "&#8211; Committee of the Whole Meeting/Work Session &#8211; 5:30 p.m.</li>"
    '\n</ul>\n<p><a role="link" href="https://claytoncountyga.primegov.com/'
    'public/portal?fromiframe=true" target="_blank">View Board Meeting Agendas '
    "and Livestream</a></p>"
)


def wp_event(event_id, start, title, venue, url):
    return {
        "id": event_id,
        "title": title,
        "url": url,
        "all_day": False,
        "start_date": start,
        "end_date": start,
        "description": WP_DESCRIPTION,
        "venue": venue,
    }


def wp_response(events, page=1, total_pages=1):
    body = {"events": events, "total": len(events), "total_pages": total_pages}
    return TextResponse(
        url=WP_URL.format(page=page), body=json.dumps(body), encoding="utf-8"
    )


def json_response(items, url=PRIMEGOV_URL):
    return TextResponse(url=url, body=json.dumps(items), encoding="utf-8")


def run_merge(spider, primary_response, events_response):
    """Load PrimeGov meetings, then the calendar's only page, which yields
    the merged meetings."""
    spider._add_primary_meetings(primary_response)
    return list(spider._parse_wp_events(events_response, page=1))


@pytest.fixture(scope="module")
def primary_response():
    return file_response(
        join(dirname(__file__), "files", "atl_clayton_co_boc_meetings.json"),
        url=PRIMEGOV_URL,
    )


@pytest.fixture(scope="module")
def events_response():
    return file_response(
        join(dirname(__file__), "files", "atl_clayton_co_boc.json"),
        url=WP_URL.format(page=1),
    )


@pytest.fixture(scope="module")
def parsed_items(primary_response, events_response):
    spider = AtlClaytonCoBocSpider()
    with freeze_time("2026-04-27"):
        return run_merge(spider, primary_response, events_response)


@pytest.fixture(scope="module")
def merged_item(parsed_items):
    """Jan 6, 2026: in both PrimeGov and the county calendar."""
    return parsed_items[0]


@pytest.fixture(scope="module")
def event_only_item(parsed_items):
    """May 5, 2026: on the county calendar, not yet in the PrimeGov fixture."""
    return next(i for i in parsed_items if i["start"] == datetime(2026, 5, 5, 18))


@pytest.fixture(scope="module")
def primary_only_item(parsed_items):
    """Jan 13, 2026 Work Session: PrimeGov only."""
    return next(i for i in parsed_items if i["start"] == datetime(2026, 1, 13, 17, 30))


def test_count(parsed_items):
    # 18 PrimeGov meetings plus the 16 calendar meetings from May to December
    assert len(parsed_items) == 34


def test_only_board_regular_meetings_come_from_calendar(parsed_items):
    # The fixture also lists Animal Control and Elections board meetings
    assert {i["title"] for i in parsed_items if "Animal" in i["title"]} == set()
    assert not any("Elections" in i["title"] for i in parsed_items)


def test_merged_keeps_primegov_title_start_and_id(merged_item):
    assert merged_item["title"] == "Regular Business Meeting"
    assert merged_item["start"] == datetime(2026, 1, 6, 18, 0)
    assert merged_item["id"] == (
        "atl_clayton_co_boc/202601061800/x/regular_business_meeting"
    )


def test_merged_location(merged_item):
    assert merged_item["location"] == BOARD_ROOM


def test_merged_source(merged_item):
    assert merged_item["source"] == EVENT_PAGE.format(day="2026-01-06")


def test_merged_description(merged_item):
    paragraphs = merged_item["description"].split("\n\n")
    assert paragraphs[0] == (
        "1st Tuesday of each month – Regular Business Meeting – 6:00 p.m."
    )
    assert "\xa0" not in merged_item["description"]
    assert "" not in paragraphs


def test_merged_links(merged_item):
    assert merged_item["links"] == [
        {
            "title": "Summary Minutes",
            "href": "https://claytoncountyga.primegov.com/Public/CompiledDocument?meetingTemplateId=4414&compileOutputType=1",  # noqa
        },
        {
            "title": "Minutes",
            "href": "https://claytoncountyga.primegov.com/Public/CompiledDocument?meetingTemplateId=4410&compileOutputType=1",  # noqa
        },
        {
            "title": "Video",
            "href": "https://claytoncountyga.granicus.com/MediaPlayer.php?clip_id=34",
        },
    ]


def test_merged_status(merged_item):
    assert merged_item["status"] == PASSED


def test_event_only_meeting(event_only_item):
    # Takes the title PrimeGov used for its latest regular meeting, so its id
    # won't change when PrimeGov lists it
    assert event_only_item["title"] == "Regular Business Meeting"
    assert event_only_item["id"] == (
        "atl_clayton_co_boc/202605051800/x/regular_business_meeting"
    )
    assert event_only_item["location"] == BOARD_ROOM
    assert event_only_item["source"] == EVENT_PAGE.format(day="2026-05-05")
    assert event_only_item["links"] == []
    assert event_only_item["status"] == TENTATIVE


def test_primary_only_meeting(primary_only_item):
    assert primary_only_item["title"] == "Work Session"
    assert primary_only_item["location"] == TBD
    assert primary_only_item["description"] == ""
    assert primary_only_item["source"] == PRIMEGOV_SOURCE


def test_common_fields(parsed_items):
    for item in parsed_items:
        assert item["classification"] == BOARD
        assert item["all_day"] is False
        assert item["end"] is None
        assert item["time_notes"] == (
            "For meeting's details, please refer to the source URL."
        )


def test_ids_are_unique(parsed_items):
    assert len({i["id"] for i in parsed_items}) == len(parsed_items)


@pytest.fixture(scope="module")
def shifted_items():
    """PrimeGov lists 2025 meetings 2 hours earlier than the calendar
    (Mar 4, 2025: 4:00 PM vs 6:00 PM); the spider corrects that, and they
    merge by date and title."""
    spider = AtlClaytonCoBocSpider()
    primary = json_response(
        [
            {
                "title": "Board of Commissioners - Special Called Meeting",
                "date": "Mar 04, 2025",
                "time": "09:00 AM",
            },
            {
                "title": "Board of Commissioners - Regular Business Meeting",
                "date": "Mar 04, 2025",
                "time": "04:00 PM",
            },
        ]
    )
    events = wp_response(
        [
            wp_event(
                1,
                "2025-03-04 18:00:00",
                "Board of Commissioners Regular Business Meeting",
                WP_VENUE,
                EVENT_PAGE.format(day="2025-03-04"),
            )
        ]
    )
    with freeze_time("2026-04-27"):
        return run_merge(spider, primary, events)


def test_shifted_time_merges_into_primegov_meeting(shifted_items):
    assert len(shifted_items) == 2
    special, regular = shifted_items
    assert regular["start"] == datetime(2025, 3, 4, 18, 0)
    assert regular["id"] == (
        "atl_clayton_co_boc/202503041800/x/"
        "board_of_commissioners_regular_business_meeting"
    )
    assert regular["location"] == BOARD_ROOM
    assert regular["description"].startswith("1st Tuesday of each month")
    # The Special Called Meeting on the same day is left alone
    assert special["location"] == TBD
    assert special["source"] == PRIMEGOV_SOURCE


@pytest.fixture(scope="module")
def notice_items():
    """Shapes from the live calendar in January 2025: the Jan 21 meeting was
    cancelled (not in PrimeGov) and a notice moved it to Jan 29 (in PrimeGov).
    A Mar 4 event marked cancelled matches its PrimeGov meeting."""
    spider = AtlClaytonCoBocSpider()
    primary = json_response(
        [
            {
                "title": "Board of Commissioners - Regular Business Meeting",
                "date": "Jan 29, 2025",
                "time": "04:00 PM",
            },
            {
                "title": "Board of Commissioners - Regular Business Meeting",
                "date": "Mar 04, 2025",
                "time": "04:00 PM",
            },
        ]
    )
    events = wp_response(
        [
            wp_event(
                1,
                "2025-01-21 18:00:00",
                "Board of Commissioners Regular Business Meeting Cancelled",
                [],
                EVENT_PAGE.format(day="20250121"),
            ),
            wp_event(
                2,
                "2025-01-29 18:00:00",
                "New Date Notice: Regular Business Meeting Rescheduled",
                [],
                EVENT_PAGE.format(day="20250129"),
            ),
            wp_event(
                3,
                "2025-03-04 18:00:00",
                "Board of Commissioners Regular Business Meeting CANCELED",
                [],
                EVENT_PAGE.format(day="20250304"),
            ),
        ]
    )
    with freeze_time("2026-04-27"):
        return run_merge(spider, primary, events)


def test_cancelled_event_without_primegov_meeting_is_added(notice_items):
    (cancelled,) = [i for i in notice_items if i["start"].day == 21]
    assert cancelled["title"] == "Board of Commissioners - Regular Business Meeting"
    assert cancelled["status"] == "cancelled"
    assert cancelled["start"] == datetime(2025, 1, 21, 18, 0)
    assert cancelled["id"] == (
        "atl_clayton_co_boc/202501211800/x/"
        "board_of_commissioners_regular_business_meeting"
    )
    assert cancelled["location"] == TBD
    assert cancelled["source"] == EVENT_PAGE.format(day="20250121")


def test_cancelled_event_cancels_its_primegov_meeting(notice_items):
    (march,) = [i for i in notice_items if i["start"].month == 3]
    assert march["status"] == "cancelled"
    # Title, start and id stay PrimeGov's
    assert march["title"] == "Board of Commissioners - Regular Business Meeting"
    assert march["id"] == (
        "atl_clayton_co_boc/202503041800/x/"
        "board_of_commissioners_regular_business_meeting"
    )


def test_reschedule_notice_is_not_merged(notice_items):
    """'Rescheduled' counts as cancelled in core's _get_status, so merging the
    notice would cancel the real Jan 29 meeting."""
    (moved,) = [i for i in notice_items if i["start"].day == 29]
    assert moved["status"] == PASSED
    assert moved["location"] == TBD
    assert moved["source"] == PRIMEGOV_SOURCE
    assert len(notice_items) == 3


def test_primegov_location_name():
    # Jan 23, 2026: the only PrimeGov meeting with a location
    spider = AtlClaytonCoBocSpider()
    item = {"location": "Lake City Community Center"}
    assert spider._parse_primary_location(item) == {
        "name": "Lake City Community Center",
        "address": "",
    }


PDF_URL = "https://claytoncountyga.primegov.com/Public/CompiledDocument?meetingTemplateId={}&compileOutputType=1"  # noqa
HTML_URL = "https://claytoncountyga.primegov.com/Portal/Meeting?meetingTemplateId={}"


def test_links_html_pages_and_repeats():
    # documentList of the Jan 13, 2026 Work Session, as PrimeGov lists it:
    # "Summary Minutes" 4442 twice, and HTML and PDF of each template
    spider = AtlClaytonCoBocSpider()
    item = {
        "documentList": [
            {"templateId": 4437, "templateName": "HTML Agenda"},
            {"templateId": 4437, "templateName": "Agenda"},
            {"templateId": 4442, "templateName": "HTML Summary Minutes"},
            {"templateId": 4442, "templateName": "Summary Minutes"},
            {"templateId": 4438, "templateName": "Minutes"},
            {"templateId": 4442, "templateName": "Summary Minutes"},
            {"templateId": 4438, "templateName": "HTML Minutes"},
        ],
        "videoUrl": "//claytoncountyga.granicus.com/MediaPlayer.php?clip_id=36",
    }
    assert spider._parse_links(item) == [
        {"title": "HTML Agenda", "href": HTML_URL.format(4437)},
        {"title": "Agenda", "href": PDF_URL.format(4437)},
        {"title": "HTML Summary Minutes", "href": HTML_URL.format(4442)},
        {"title": "Summary Minutes", "href": PDF_URL.format(4442)},
        {"title": "Minutes", "href": PDF_URL.format(4438)},
        {"title": "HTML Minutes", "href": HTML_URL.format(4438)},
        {
            "title": "Video",
            "href": "https://claytoncountyga.granicus.com/MediaPlayer.php?clip_id=36",
        },
    ]


def test_links_agenda_listed_twice():
    # May 19, 2026: PrimeGov lists "Agenda" 5351 twice
    spider = AtlClaytonCoBocSpider()
    item = {
        "documentList": [
            {"templateId": 5351, "templateName": "HTML Agenda"},
            {"templateId": 5351, "templateName": "Agenda"},
            {"templateId": 5351, "templateName": "Agenda"},
        ]
    }
    assert spider._parse_links(item) == [
        {"title": "HTML Agenda", "href": HTML_URL.format(5351)},
        {"title": "Agenda", "href": PDF_URL.format(5351)},
    ]


@freeze_time("2026-04-27")
def test_archived_years_are_chained_then_calendar():
    spider = AtlClaytonCoBocSpider()
    (next_year,) = spider._parse_archived_meetings(json_response([]), year=2024)
    assert next_year.url.endswith("ListArchivedMeetings?year=2025")
    assert next_year.errback == spider._handle_error
    (calendar,) = spider._parse_archived_meetings(json_response([]), year=2026)
    assert calendar.url == WP_URL.format(page=1)
    assert calendar.errback == spider._handle_error


def test_upcoming_starts_archived_chain():
    spider = AtlClaytonCoBocSpider()
    with freeze_time("2026-04-27"):
        (request,) = spider.parse(json_response([]))
    assert isinstance(request, scrapy.Request)
    assert request.url.endswith("ListArchivedMeetings?year=2023")


def test_non_json_primegov_page_stops_the_run(caplog):
    """caplog captures the spider's log records, so the test can check that
    the bad page was logged as a warning."""
    spider = AtlClaytonCoBocSpider()
    page = TextResponse(url=PRIMEGOV_URL, body=b"<html>Error</html>")
    with caplog.at_level(logging.WARNING):
        assert list(spider.parse(page)) == []
    assert spider._failed_requests == 1
    assert "PrimeGov response is not JSON" in caplog.text


def test_undated_primegov_meeting_is_skipped(caplog):
    spider = AtlClaytonCoBocSpider()
    rows = [
        {"title": "Work Session", "date": "", "time": ""},
        {"title": "Work Session", "date": "Jan 13, 2026", "time": "not a time"},
        {"title": "Work Session", "date": "Jan 13, 2026", "time": "05:30 PM"},
    ]
    with caplog.at_level(logging.WARNING):
        with freeze_time("2026-04-27"):
            spider._add_primary_meetings(json_response(rows))
    assert [m["start"] for m in spider._meetings] == [datetime(2026, 1, 13, 17, 30)]
    assert "Could not parse PrimeGov start" in caplog.text
    assert caplog.text.count("Skipping PrimeGov meeting with no start") == 2


def reported_errors(spider):
    """Errors sent through Scrapy's spider_error signal, which
    scrapy_sentry_errors forwards to Sentry in production."""
    return [
        c.kwargs["failure"].value
        for c in spider.crawler.signals.send_catch_log.call_args_list
        if c.kwargs.get("signal") is signals.spider_error
    ]


def closed_spider(
    failed_requests=0, meetings_parsed=0, reason="finished", guard_tripped=None
):
    """A spider with a mock crawler, closed after a run with these counts.
    `guard_tripped` is the value of core's diff_guard/tripped stat."""
    spider = AtlClaytonCoBocSpider()
    spider.crawler = MagicMock()
    spider.crawler.stats.get_value.return_value = guard_tripped
    spider._failed_requests = failed_requests
    spider._meetings_parsed = meetings_parsed
    spider._on_spider_closed(spider, reason)
    return spider


def test_failed_request_is_counted(caplog):
    spider = AtlClaytonCoBocSpider()
    with caplog.at_level(logging.WARNING):
        spider._handle_error(Failure(Exception("503 Service Unavailable")))
    assert spider._failed_requests == 1
    assert "Request failed" in caplog.text


def test_blocked_run_reports_one_error():
    errors = reported_errors(closed_spider(failed_requests=1))
    assert len(errors) == 1
    assert isinstance(errors[0], AtlClaytonCoBocSourceError)
    assert str(errors[0]) == (
        "atl_clayton_co_boc: 1 failed request(s); 0 meetings parsed "
        "(finish_reason=finished, meetings=0)"
    )


def test_run_already_reported_by_the_diff_guard_is_not_reported_twice():
    """In production core's diff guard sends its own spider_error for a run
    with no meetings and sets the diff_guard/tripped stat."""
    spider = closed_spider(failed_requests=1, guard_tripped=1)
    assert reported_errors(spider) == []


def test_good_run_reports_nothing():
    assert reported_errors(closed_spider(meetings_parsed=212)) == []


def test_parsed_meetings_are_counted(primary_response, events_response):
    spider = AtlClaytonCoBocSpider()
    with freeze_time("2026-04-27"):
        items = run_merge(spider, primary_response, events_response)
    assert spider._meetings_parsed == len(items)


@pytest.fixture(scope="module")
def wp_items():
    """Shapes from the API's 2025 results: a regular meeting merged into its
    PrimeGov meeting (2 hours apart), the Jan 21 cancellation with no venue,
    a holiday the search also returns, and a Work Session title with
    '&#8211;'."""
    spider = AtlClaytonCoBocSpider()
    primary = json_response(
        [
            {
                "title": "Board of Commissioners - Regular Business Meeting",
                "date": "Feb 04, 2025",
                "time": "04:00 PM",
            }
        ]
    )
    events = wp_response(
        [
            wp_event(
                543,
                "2025-01-21 18:00:00",
                "Board of Commissioners Regular Business Meeting Cancelled",
                [],
                "https://www.claytoncountyga.gov/events/board-of-commissioners-regular-business-meeting-cancelled-2/",  # noqa
            ),
            wp_event(
                544,
                "2025-02-04 18:00:00",
                "Board of Commissioners Regular Business Meeting",
                WP_VENUE,
                EVENT_PAGE.format(day="2025-02-04"),
            ),
            wp_event(
                545,
                "2025-06-19 00:00:00",
                "Juneteenth Closure",
                [],
                "https://www.claytoncountyga.gov/events/juneteenth-closure/",
            ),
            wp_event(
                546,
                "2024-01-09 18:30:00",
                "Board of Commissioners &#8211; Work Session",
                WP_VENUE,
                "https://www.claytoncountyga.gov/events/board-of-commissioners-work-session-266/",  # noqa
            ),
        ]
    )
    with freeze_time("2026-04-27"):
        spider._add_primary_meetings(primary)
        return list(spider._parse_wp_events(events, page=1))


def test_wp_only_regular_meetings_are_used(wp_items):
    # The holiday and the Work Session are left out
    assert len(wp_items) == 2


def test_wp_merged_meeting(wp_items):
    (merged,) = [i for i in wp_items if i["start"].month == 2]
    # Title and links stay PrimeGov's; the start is PrimeGov's, corrected
    assert merged["start"] == datetime(2025, 2, 4, 18, 0)
    assert merged["id"] == (
        "atl_clayton_co_boc/202502041800/x/"
        "board_of_commissioners_regular_business_meeting"
    )
    assert merged["location"] == BOARD_ROOM
    assert merged["source"] == EVENT_PAGE.format(day="2025-02-04")
    assert merged["description"] == (
        "1st Tuesday of each month – Regular Business Meeting – 6:00 p.m."
        "\n\n2nd Tuesday of each month – Committee of the Whole "
        "Meeting/Work Session – 5:30 p.m."
        "\n\nView Board Meeting Agendas and Livestream"
    )


def test_wp_cancelled_event_without_venue(wp_items):
    (cancelled,) = [i for i in wp_items if i["start"].month == 1]
    assert cancelled["title"] == "Board of Commissioners - Regular Business Meeting"
    assert cancelled["status"] == "cancelled"
    assert cancelled["location"] == TBD
    assert cancelled["source"].endswith("regular-business-meeting-cancelled-2/")


def test_wp_title_entities_are_decoded():
    event = AtlClaytonCoBocSpider()._parse_wp_event(
        wp_event(1, "2024-01-09 18:30:00", "Board &#8211; Work Session", [], "")
    )
    assert event["title"] == "Board – Work Session"


@freeze_time("2026-04-27")
def test_wp_next_page_is_requested():
    spider = AtlClaytonCoBocSpider()
    (request,) = spider._parse_wp_events(wp_response([], total_pages=2), page=1)
    assert request.url == WP_URL.format(page=2)
    assert request.errback == spider._handle_error


def sucuri_challenge(status=307, var="h"):
    """Sucuri's challenge page, shaped like the live one: the script is base64
    and only joins String.fromCharCode pieces and quoted characters."""
    script = (
        f"{var}=String.fromCharCode(50) + String.fromCharCode(99) + \"7\" + 'd' + '';"
        f"document.cookie='s'+'u'+'c'+'u'+'r'+'i'+'_'+'x'+'1'+\"=\" + {var} + "
        "';path=/;max-age=86400;SameSite=Lax;Secure'; location.reload();"
    )
    body = (
        "<html><title>You are being redirected...</title><script>var s={},u,"
        "sucuri_cloudproxy_js='',S='%s';L=S.length;</script></html>"
        % base64.b64encode(script.encode()).decode()
    )
    return TextResponse(url=WP_URL.format(page=1), status=status, body=body.encode())


@pytest.mark.parametrize("var", ["h", "i", "r"])
def test_sucuri_cookie_is_read_from_the_challenge(var):
    """Sucuri renames the script's variable on each request."""
    cookie = AtlClaytonCoBocSpider()._sucuri_cookie(sucuri_challenge(var=var).text)
    assert cookie == ("sucuri_x1", "2c7d")


@pytest.mark.parametrize(
    "text", ["<html>Hi</html>", "sucuri_cloudproxy_js='',S='!!!!'", ""]
)
def test_sucuri_cookie_ignores_other_pages(text, caplog):
    with caplog.at_level(logging.WARNING):
        assert AtlClaytonCoBocSpider()._sucuri_cookie(text) is None
    assert "Sucuri script" in caplog.text


def test_sucuri_script_in_an_unknown_format_is_logged(caplog):
    script = base64.b64encode(b"alert(1)").decode()
    text = f"sucuri_cloudproxy_js='',S='{script}'"
    with caplog.at_level(logging.WARNING):
        assert AtlClaytonCoBocSpider()._sucuri_cookie(text) is None
    assert "unknown cookie format" in caplog.text


@freeze_time("2026-04-27")
def test_wp_challenge_is_answered_with_its_cookie_once(caplog):
    """The 307 challenge page is answered by repeating the same request with
    the cookie it hands out. A second challenge means the cookie didn't work,
    so it counts as a failed request rather than looping."""
    spider = AtlClaytonCoBocSpider()
    (retry,) = spider._parse_wp_events(sucuri_challenge(), page=1)
    assert retry.url == WP_URL.format(page=1)
    assert retry.cookies == {"sucuri_x1": "2c7d"}
    assert retry.dont_filter
    assert retry.cb_kwargs == {"page": 1}
    assert retry.meta["handle_httpstatus_list"] == [307]
    with caplog.at_level(logging.WARNING):
        assert list(spider._parse_wp_events(sucuri_challenge(), page=1)) == []
    assert spider._failed_requests == 1
    assert "Events API did not return events" in caplog.text


@freeze_time("2026-04-27")
def test_wp_non_json_page_is_a_failed_request(caplog):
    spider = AtlClaytonCoBocSpider()
    page = TextResponse(url=WP_URL.format(page=1), body=b"<html>Hi</html>")
    with caplog.at_level(logging.WARNING):
        assert list(spider._parse_wp_events(page, page=1)) == []
    assert spider._failed_requests == 1
    assert "Events API did not return events" in caplog.text


@freeze_time("2026-04-27")
def test_wp_failed_second_page_yields_no_meetings(caplog):
    """Meetings are held until every page loads, so a page that fails after
    the first one means nothing is yielded and the previous feed is kept."""
    spider = AtlClaytonCoBocSpider()
    spider._add_primary_meetings(
        json_response(
            [{"title": "Work Session", "date": "Jan 13, 2026", "time": "05:30 PM"}]
        )
    )
    event = wp_event(1, "2026-01-06 18:00:00", "Regular Business Meeting", [], "")
    (request,) = spider._parse_wp_events(wp_response([event], total_pages=2), page=1)
    assert request.url == WP_URL.format(page=2)
    page_two = TextResponse(url=request.url, body=b"<html>Hi</html>")
    with caplog.at_level(logging.WARNING):
        assert list(spider._parse_wp_events(page_two, page=2)) == []
    assert spider._failed_requests == 1
    assert spider._meetings_parsed == 0


def test_wp_window_is_fixed_for_the_whole_crawl():
    """A crawl that crosses New Year's Eve keeps the window of its first
    request, so page 2 doesn't start a year later and skip events."""
    spider = AtlClaytonCoBocSpider()
    with freeze_time("2026-12-31 23:59:00"):
        first = spider._wp_events_request(1)
    with freeze_time("2027-01-01 00:01:00"):
        second = spider._wp_events_request(2)
    assert first.url == WP_URL.format(page=1)
    assert second.url == WP_URL.format(page=2)


def test_wp_unparseable_start_is_skipped(caplog):
    spider = AtlClaytonCoBocSpider()
    with caplog.at_level(logging.WARNING):
        assert spider._parse_wp_event(wp_event(1, "soon", "Board", [], "")) is None
    assert "Could not parse start" in caplog.text


@pytest.mark.parametrize(
    "venue,expected",
    [
        (WP_VENUE, BOARD_ROOM),
        ([], TBD),
        ({"venue": "Board Room", "address": ""}, TBD),
    ],
)
def test_parse_venue(venue, expected):
    assert AtlClaytonCoBocSpider()._parse_venue(venue) == expected


def test_browser_user_agent():
    # The manager asked for a browser User-Agent (2026-12-15)
    assert AtlClaytonCoBocSpider.custom_settings["USER_AGENT"].startswith("Mozilla/5.0")


def test_cookies_are_enabled_for_the_sucuri_token():
    # The project default is COOKIES_ENABLED False, which drops the token
    assert AtlClaytonCoBocSpider.custom_settings["COOKIES_ENABLED"] is True


def merge_events(primary_rows, events):
    spider = AtlClaytonCoBocSpider()
    with freeze_time("2026-04-27"):
        spider._add_primary_meetings(json_response(primary_rows))
        return list(spider._parse_wp_events(wp_response(events), page=1))


def regular(event_id, start, title="Board of Commissioners Regular Business Meeting"):
    return wp_event(event_id, start, title, WP_VENUE, EVENT_PAGE.format(day=start))


def test_calendar_only_meeting_gets_the_id_primegov_will_give_it():
    """A calendar-only meeting is titled like PrimeGov's latest regular
    meeting, so once PrimeGov lists it the id is the same."""
    row = {"title": "Regular Business Meeting", "date": "Jan 06, 2026"}
    row["time"] = "06:00 PM"
    calendar_only = merge_events([row], [regular(1, "2026-02-03 18:00:00")])[1]
    listed = merge_events(
        [row, {**row, "date": "Feb 03, 2026"}], [regular(1, "2026-02-03 18:00:00")]
    )[1]
    assert calendar_only["id"] == listed["id"]
    assert calendar_only["title"] == listed["title"] == "Regular Business Meeting"


def test_calendar_only_meeting_without_primegov_regular_meeting_uses_series_title():
    (item,) = merge_events([], [regular(1, "2026-02-03 18:00:00")])
    assert item["title"] == "Board of Commissioners Regular Business Meeting"


def test_two_same_day_events_do_not_share_one_meeting():
    """One PrimeGov meeting takes one event; the other becomes its own
    meeting and a later event never overwrites an earlier calendar-only one."""
    row = {"title": "Regular Business Meeting", "date": "Feb 03, 2026"}
    row["time"] = "06:00 PM"
    items = merge_events(
        [row],
        [
            regular(1, "2026-02-03 18:00:00"),
            regular(
                2,
                "2026-02-03 20:00:00",
                "Board of Commissioners Regular Business Meeting Cancelled",
            ),
        ],
    )
    assert [(i["start"].hour, i["status"]) for i in items] == [
        (18, PASSED),
        (20, "cancelled"),
    ]


def test_event_matches_the_closest_meeting_on_its_date():
    morning = {"title": "Regular Business Meeting", "date": "Feb 03, 2026"}
    morning["time"] = "09:00 AM"
    evening = {**morning, "time": "06:00 PM"}
    items = merge_events(
        [morning, evening],
        [
            regular(
                1,
                "2026-02-03 18:00:00",
                "Board of Commissioners Regular Business Meeting Cancelled",
            )
        ],
    )
    assert [i["status"] for i in items] == [PASSED, "cancelled"]


def test_calendar_event_with_a_duplicate_id_is_skipped(caplog):
    events = [regular(1, "2026-02-03 18:00:00"), regular(2, "2026-02-03 18:00:00")]
    with caplog.at_level(logging.WARNING):
        items = merge_events([], events)
    assert len(items) == 1
    assert "duplicate id" in caplog.text


@pytest.mark.parametrize(
    "date,time,expected",
    [
        # PrimeGov's 2023 and 2025 times are 2 hours early, for every type
        ("Feb 07, 2023", "04:30 PM", datetime(2023, 2, 7, 18, 30)),
        ("Mar 04, 2025", "04:00 PM", datetime(2025, 3, 4, 18, 0)),
        ("Apr 30, 2025", "07:00 AM", datetime(2025, 4, 30, 9, 0)),
        # 2024 and 2026 are right as listed
        ("Feb 06, 2024", "06:00 PM", datetime(2024, 2, 6, 18, 0)),
        ("Jan 06, 2026", "06:00 PM", datetime(2026, 1, 6, 18, 0)),
    ],
)
def test_primegov_start_is_corrected_for_2023_and_2025(date, time, expected):
    spider = AtlClaytonCoBocSpider()
    assert spider._parse_start({"date": date, "time": time}) == expected


def test_corrected_start_builds_the_id():
    meeting = AtlClaytonCoBocSpider()._parse_meeting(
        {
            "title": "Clayton Performance Review",
            "date": "Apr 30, 2025",
            "time": "07:00 AM",
        }
    )
    assert meeting["start"] == datetime(2025, 4, 30, 9, 0)
    assert meeting["id"] == (
        "atl_clayton_co_boc/202504300900/x/clayton_performance_review"
    )
