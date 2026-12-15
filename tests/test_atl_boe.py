from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock, patch

import pytest
from city_scrapers_core.constants import (
    BOARD,
    CANCELLED,
    COMMISSION,
    COMMITTEE,
    FORUM,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import signals
from scrapy.http import HtmlResponse, Request

from city_scrapers.spiders.atl_boe import AtlBoeSourceError, AtlBoeSpider

simbli_url = (
    "https://simbli.eboardsolutions.com/SB_Meetings/SB_MeetingListing.aspx?S=36031014"
)
calendar_url = "https://www.atlantapublicschools.us/boe/boe-calendar"
simbli_response = file_response(
    join(dirname(__file__), "files", "atl_boe_simbli.html"), url=simbli_url
)
calendar_response = file_response(
    join(dirname(__file__), "files", "atl_boe_calendar.html"), url=calendar_url
)
december_url = (
    "https://www.atlantapublicschools.us/fs/elements/110257?cal_date=2026-12-01"
    "&is_draft=false&is_load_more=true&page_id=17848&parent_id=110257"
)


def _fake_cloudflare_get(url):
    """The saved December 2026 month"""
    return calendar_response if url == december_url else None


def _crawl(spider, response=simbli_response):
    with freeze_time("2026-12-14"), patch.object(
        spider, "_cloudflare_get", side_effect=_fake_cloudflare_get
    ):
        return list(spider.parse(response))


spider = AtlBoeSpider(months_back=0, months_ahead=0)
parsed_items = _crawl(spider)


def test_count():
    """December's 4 meetings: its community conversation and 32 all-day
    entries are skipped."""
    assert len(parsed_items) == 4


def test_title():
    assert [item["title"] for item in parsed_items] == [
        "Monthly Board Meeting",
        "Board Development Committee Meeting",
        "Policy Committee Meeting",
        "Budget Commission Meeting",
    ]


def test_description():
    assert all(item["description"] == "" for item in parsed_items)


def test_only_month_pages_requested():
    test_spider = AtlBoeSpider(months_back=0, months_ahead=0)
    with freeze_time("2026-12-14"), patch.object(
        test_spider, "_cloudflare_get", side_effect=_fake_cloudflare_get
    ) as get:
        list(test_spider.parse(simbli_response))
    assert [call.args[0] for call in get.call_args_list] == [december_url]


def test_cancelled_title():
    meeting = {
        "title": "Policy Committee Meeting - CANCELLED",
        "description": "",
        "start": datetime(2027, 1, 20, 12, 15),
    }
    assert spider._get_status(meeting) == CANCELLED


def test_start():
    assert parsed_items[0]["start"] == datetime(2026, 12, 7, 14, 30)


def test_end():
    assert parsed_items[0]["end"] == datetime(2026, 12, 7, 20, 0)


def test_time_notes():
    assert parsed_items[0]["time_notes"] == ""


def test_id():
    assert parsed_items[0]["id"] == "atl_boe/202612071430/x/monthly_board_meeting"


def test_status():
    assert [item["status"] for item in parsed_items] == [
        PASSED,
        TENTATIVE,
        TENTATIVE,
        TENTATIVE,
    ]


def test_location():
    assert parsed_items[0]["location"] == {
        "name": "Alonzo A. Crim Center for Learning and Leadership",
        "address": "130 Trinity Ave SW, Atlanta, GA 30303",
    }


def test_source():
    assert parsed_items[0]["source"] == f"{calendar_url}?cal_date=2026-12-07"


def test_links():
    assert parsed_items[0]["links"] == [
        {
            "title": "Agenda",
            "href": "https://simbli.eboardsolutions.com/SB_Meetings/ViewMeeting.aspx?S=36031014&MID=136383",  # noqa
        }
    ]
    # Not in Simbli yet
    assert parsed_items[1]["links"] == []


def test_classification():
    assert [item["classification"] for item in parsed_items] == [
        BOARD,
        COMMITTEE,
        COMMITTEE,
        COMMISSION,
    ]


@pytest.mark.parametrize("item", parsed_items)
def test_all_day(item):
    assert item["all_day"] is False


def test_match_simbli_links():
    simbli_links = {
        datetime(2026, 3, 13).date(): [
            (datetime(2026, 3, 13, 16, 0), "2- Day Board Retreat", ["retreat"]),
        ],
        datetime(2026, 11, 18).date(): [
            (datetime(2026, 11, 18, 14, 30), "Budget Commission Meeting", ["budget"]),
            (datetime(2026, 11, 18, 18, 30), "Policy Review Committee", ["policy"]),
        ],
    }
    # Same start time
    assert spider._match_simbli_links(
        datetime(2026, 3, 13, 16, 0), "Board Retreat - Day 1", simbli_links
    ) == ["retreat"]
    # Same day, a different time, and a shared title word
    assert spider._match_simbli_links(
        datetime(2026, 11, 18, 12, 15), "Policy Committee Meeting", simbli_links
    ) == ["policy"]
    # Same day, but nothing in common
    assert (
        spider._match_simbli_links(
            datetime(2026, 3, 13, 12, 0), "Personnel Hearing", simbli_links
        )
        == []
    )
    assert (
        spider._match_simbli_links(
            datetime(2026, 11, 18, 16, 0), "Audit Committee Meeting", simbli_links
        )
        == []
    )


@pytest.mark.parametrize(
    "text,location",
    [
        (
            "Alonzo A. Crim Center for Learning and Leadership - 130 Trinity Ave, SW Atlanta, GA 30303",  # noqa
            AtlBoeSpider.default_location,
        ),
        (
            "Alonzo A. Crim Center for Learning and Leadership",
            AtlBoeSpider.default_location,
        ),
        (
            "Booker T. Washington High School - 45 Whitehouse Dr SW, Atlanta, GA 30314",  # noqa
            {
                "name": "Booker T. Washington High School",
                "address": "45 Whitehouse Dr SW, Atlanta, GA 30314",
            },
        ),
        (
            "Pittsburgh Yards (352 University Ave Atlanta, GA 30310) - North Conference Room",  # noqa
            {
                "name": "Pittsburgh Yards, North Conference Room",
                "address": "352 University Ave Atlanta, GA 30310",
            },
        ),
        (
            "Cascade Elementary School (2326 Venetian Dr. SW Atlanta, GA 30311)",
            {
                "name": "Cascade Elementary School",
                "address": "2326 Venetian Dr. SW Atlanta, GA 30311",
            },
        ),
        (
            "Center for Learning and Leadership",
            AtlBoeSpider.default_location,
        ),
        ("Zoom", {"name": "Zoom", "address": ""}),
        ("", {"name": "TBD", "address": ""}),
    ],
)
def test_parse_location(text, location):
    assert spider._parse_location(text) == location


@pytest.mark.parametrize(
    "title",
    [
        "District 5 Community Conversation (Virtual)",
        "District 3 Virtual Community Meeting",
        "Joint District 5 & District 6 Community Meeting",
        "District 6 Community Meeting featuring City Councilman Antonio Lewis",
    ],
)
def test_excluded_titles(title):
    assert AtlBoeSpider.excluded_title_re.search(title)


def test_calendar_month_urls():
    test_spider = AtlBoeSpider()
    with freeze_time("2026-12-14"):
        urls = [
            test_spider._element_url(cal_date=f"{m:%Y-%m-%d}")
            for m in test_spider._calendar_months()
        ]
    assert len(urls) == 19
    assert urls[0] == (
        "https://www.atlantapublicschools.us/fs/elements/110257"
        "?cal_date=2025-12-01&is_draft=false&is_load_more=true"
        "&page_id=17848&parent_id=110257"
    )
    assert urls[12] == december_url


def _spider_with_crawler(**kwargs):
    test_spider = AtlBoeSpider(**kwargs)
    test_spider.crawler = MagicMock()
    return test_spider


def _reported_errors(test_spider):
    return [
        call.kwargs["failure"].value
        for call in test_spider.crawler.signals.send_catch_log.call_args_list
        if call.kwargs.get("signal") is signals.spider_error
    ]


def test_no_report_after_good_crawl():
    test_spider = _spider_with_crawler(months_back=0, months_ahead=0)
    _crawl(test_spider)
    test_spider._on_spider_closed(test_spider, "finished")
    assert _reported_errors(test_spider) == []


def test_simbli_bot_check_reported():
    test_spider = _spider_with_crawler(months_back=0, months_ahead=0)
    bot_check = HtmlResponse(
        url=simbli_url,
        body=b"<html><body><h1>Pardon Our Interruption</h1></body></html>",
        encoding="utf-8",
        request=Request(simbli_url),
    )
    items = _crawl(test_spider, bot_check)
    assert len(items) == 4
    assert all(item["links"] == [] for item in items)
    test_spider._on_spider_closed(test_spider, "finished")
    errors = _reported_errors(test_spider)
    assert len(errors) == 1
    assert isinstance(errors[0], AtlBoeSourceError)
    assert "1 failed request(s)" in str(errors[0])
    test_spider.crawler.stats.inc_value.assert_called_once_with(
        "spider_exceptions/AtlBoeSourceError", spider=test_spider
    )


def _fake_session(*responses):
    session = MagicMock()
    session.get.side_effect = list(responses)
    return session


challenge = MagicMock(
    status_code=403, text="<title>Just a moment...</title>", content=b""
)
grid = b'<div class="fsCalendarDaybox"></div>'
ok = MagicMock(status_code=200, text=grid.decode(), content=grid)
no_grid = MagicMock(status_code=200, text="<html></html>", content=b"<html></html>")


def _no_wait_spider(**kwargs):
    return _spider_with_crawler(request_delay=0, retry_delay=0, **kwargs)


def test_cloudflare_challenge_reported():
    test_spider = _no_wait_spider(months_back=0, months_ahead=1)
    test_spider._session = _fake_session(*[challenge] * 6)
    with freeze_time("2026-12-14"):
        assert list(test_spider.parse(simbli_response)) == []
    # 2 months, 3 attempts each
    assert test_spider._session.get.call_count == 6
    test_spider._on_spider_closed(test_spider, "finished")
    errors = _reported_errors(test_spider)
    assert len(errors) == 1
    assert "2 failed request(s); 0 meetings parsed" in str(errors[0])


def test_month_without_grid_retried_and_counted():
    test_spider = _no_wait_spider()
    test_spider._session = _fake_session(no_grid, no_grid, no_grid)
    with patch("city_scrapers.spiders.atl_boe.time.sleep"):
        assert test_spider._cloudflare_get(calendar_url) is None
    assert test_spider._session.get.call_count == 3
    assert test_spider._failed_requests == 1


def test_challenge_retried():
    test_spider = _no_wait_spider()
    test_spider._session = _fake_session(challenge, challenge, ok)
    with patch("city_scrapers.spiders.atl_boe.time.sleep") as sleep:
        assert test_spider._cloudflare_get(calendar_url) is not None
    assert test_spider._failed_requests == 0
    assert [call.args[0] for call in sleep.call_args_list] == [0, 0]


def test_retry_delay_doubles():
    test_spider = _spider_with_crawler(request_delay=0, retry_delay=15, max_retries=2)
    test_spider._session = _fake_session(challenge, challenge, challenge)
    with patch("city_scrapers.spiders.atl_boe.time.sleep") as sleep:
        assert test_spider._cloudflare_get(calendar_url) is None
    assert [call.args[0] for call in sleep.call_args_list] == [15, 30]
    assert test_spider._failed_requests == 1


def test_requests_spaced_out():
    test_spider = _spider_with_crawler(request_delay=2)
    test_spider._session = _fake_session(ok, ok)
    with patch("city_scrapers.spiders.atl_boe.time.sleep") as sleep:
        test_spider._cloudflare_get(calendar_url)
        test_spider._cloudflare_get(calendar_url)
    assert len(sleep.call_args_list) == 1
    assert 0 < sleep.call_args.args[0] <= 2


def test_session_uses_firefox():
    test_spider = AtlBoeSpider(request_delay=0)
    with patch("city_scrapers.spiders.atl_boe.cffi_requests.Session") as session:
        session.return_value.get.return_value = ok
        test_spider._cloudflare_get(calendar_url)
        test_spider._cloudflare_get(calendar_url)
    session.assert_called_once_with(impersonate="firefox147", timeout=30)


def test_match_simbli_links_from_live_run():
    """Cases from the Dec 2026 debug run: times that differ from Simbli's,
    matched by the titles and Simbli's type column."""
    simbli_links = spider._parse_simbli(simbli_response)

    def agenda_id(start, title):
        links = spider._match_simbli_links(start, title, simbli_links)
        return links[0]["href"].rsplit("=", 1)[-1] if links else None

    assert agenda_id(datetime(2025, 12, 3, 14, 30), "Monthly Board Meeting") == (
        "123427"
    )
    assert (
        agenda_id(
            datetime(2026, 1, 12, 10, 0),
            "Board of Education Swearing-In Ceremony and Organizational Meeting",
        )
        == "131821"
    )
    assert agenda_id(datetime(2026, 1, 12, 14, 30), "Monthly Board Meeting") == (
        "130690"
    )
    assert agenda_id(datetime(2026, 10, 28, 10, 0), "Personnel Hearing") is None


@pytest.mark.parametrize(
    "title,classification",
    [
        ("Monthly Board Meeting", BOARD),
        ("Policy Review Meeting", COMMITTEE),
        ("Board Development Meeting", COMMITTEE),
        ("Ethics Commission Meeting", COMMISSION),
        ("PERSONNEL HEARING: APS VS Derhonda Ward", FORUM),
        ("Civil Service Hearing for Tawanda McGahey", FORUM),
    ],
)
def test_parse_classification(title, classification):
    assert spider._parse_classification(title) == classification
