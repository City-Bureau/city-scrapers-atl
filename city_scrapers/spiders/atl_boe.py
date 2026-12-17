import re
import time
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import (
    ADVISORY_COMMITTEE,
    BOARD,
    COMMISSION,
    COMMITTEE,
    FORUM,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from curl_cffi import requests as cffi_requests
from dateutil.relativedelta import relativedelta
from scrapy import signals
from scrapy.http import HtmlResponse
from twisted.python.failure import Failure


class AtlBoeSourceError(Exception):
    """A source could not be read, so meetings would be missed."""


class AtlBoeSpider(CityScrapersSpider):
    """Meetings come from the APS Board of Education calendar (Finalsite).
    Simbli, the board's agenda system, only adds each meeting's agenda link.

    The calendar is behind Cloudflare, which answers Scrapy, curl and a Chrome
    TLS fingerprint with a JavaScript challenge, so it is fetched with
    curl-cffi using a Firefox fingerprint, as atl_water_and_sewer_appeals_board
    does for Akamai.
    """

    name = "atl_boe"
    agency = "Atlanta Board of Education"
    timezone = "America/New_York"
    tzinfo = ZoneInfo(timezone)

    calendar_url = "https://www.atlantapublicschools.us/boe/boe-calendar"
    # The calendar on the page above loads each month from this element
    calendar_element_url = "https://www.atlantapublicschools.us/fs/elements/110257"
    calendar_element_params = {
        "is_draft": "false",
        "is_load_more": "true",
        "page_id": "17848",
        "parent_id": "110257",
    }
    # Calendar months read before and after the current one; set with -a,
    # e.g. -a months_back=3
    months_back = 12
    months_ahead = 6
    # curl-cffi 0.15.0 (Pipfile.lock)'s default Firefox target
    cloudflare_impersonate = "firefox147"
    cloudflare_timeout = 30
    cloudflare_challenge_re = re.compile(r"Just a moment|_cf_chl_opt", re.I)
    # Cloudflare challenged about a third of back-to-back requests from a
    # GitHub runner (Dec 2026). Requests share one session, so its cookies
    # are kept, and are spaced out; a challenged request is retried after
    # retry_delay seconds, doubling each time. All can be set with -a.
    request_delay = 2
    retry_delay = 15
    max_retries = 2
    excluded_title_re = re.compile(r"community (?:conversation|meeting)", re.I)
    crim_center_re = re.compile(
        r"\bCenter for Learning and Leadership\b|\b130 Trinity\b", re.I
    )
    # "Pittsburgh Yards (352 University Ave Atlanta, GA 30310) - North
    # Conference Room"
    name_address_re = re.compile(r"^(.*?)\s*\((\d+[^)]*)\)\s*(?:-\s*(.*))?$")
    # Words that don't tell two meetings apart when matching Simbli agendas
    generic_title_words = {
        "a",
        "and",
        "atlanta",
        "board",
        "commission",
        "committee",
        "education",
        "meeting",
        "monthly",
        "of",
        "regular",
        "the",
    }

    # The listing page renders its newest 50 meetings, about 13 months. Its
    # API and each meeting's page are behind bot checks that Scrapy can't
    # pass, so only the listing is read.
    simbli_school_id = "36031014"
    simbli_url = (
        "https://simbli.eboardsolutions.com/SB_Meetings/SB_MeetingListing.aspx"
        "?S={school_id}"
    )
    simbli_meeting_url = (
        "https://simbli.eboardsolutions.com/SB_Meetings/ViewMeeting.aspx"
        "?S={school_id}&MID={meeting_id}"
    )
    simbli_date_format = "%m/%d/%Y - %I:%M %p"
    view_meeting_re = re.compile(r'ViewMeeting\(\s*"[^"]*"\s*,\s*"(\d+)"')
    simbli_bot_check_re = re.compile(r"Pardon Our Interruption", re.I)

    custom_settings = {
        "ROBOTSTXT_OBEY": False,
        "COOKIES_ENABLED": True,
        "DEFAULT_REQUEST_HEADERS": {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",  # noqa
            "Accept-Language": "en-US,en;q=0.5",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0",  # noqa
        },
    }

    default_location = {
        "name": "Alonzo A. Crim Center for Learning and Leadership",
        "address": "130 Trinity Ave SW, Atlanta, GA 30303",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.months_back = int(self.months_back)
        self.months_ahead = int(self.months_ahead)
        self.request_delay = float(self.request_delay)
        self.retry_delay = float(self.retry_delay)
        self.max_retries = int(self.max_retries)
        self._session = None
        self._last_request_time = None
        self._failed_requests = 0
        self._meetings_parsed = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        yield scrapy.Request(
            self.simbli_url.format(school_id=self.simbli_school_id),
            callback=self.parse,
            errback=self._handle_simbli_error,
            dont_filter=True,
        )

    def parse(self, response):
        """Read Simbli's agenda links, then the calendar's meetings."""
        yield from self._parse_calendar_meetings(self._parse_simbli(response))

    def _handle_simbli_error(self, failure):
        """Without Simbli the meetings are still read, without agenda links."""
        self._count_failure(failure.value)
        yield from self._parse_calendar_meetings({})

    def _parse_calendar_meetings(self, simbli_links):
        seen = set()
        for month in self._calendar_months():
            response = self._cloudflare_get(
                self._element_url(cal_date=f"{month:%Y-%m-%d}")
            )
            if response is None:
                continue
            for event in self._calendar_events(response):
                # A month's grid also shows the first and last days of the
                # months around it
                link = event.css("a.fsCalendarEventLink")
                key = link.attrib.get("data-occur-id") or event.get()
                if key in seen:
                    continue
                seen.add(key)
                meeting = self._parse_event(event, simbli_links)
                if meeting:
                    self._meetings_parsed += 1
                    yield meeting

    def _calendar_months(self):
        this_month = datetime.now(self.tzinfo).date().replace(day=1)
        for offset in range(-self.months_back, self.months_ahead + 1):
            yield this_month + relativedelta(months=offset)

    def _element_url(self, **params):
        return (
            f"{self.calendar_element_url}?"
            f"{urlencode({**params, **self.calendar_element_params})}"
        )

    def _cloudflare_get(self, url):
        """GET a page behind Cloudflare, retrying a challenge or error.
        Returns an HtmlResponse, or None after counting the failure. Blocks
        the reactor while it runs."""
        reason = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                delay = self.retry_delay * 2 ** (attempt - 1)
                self.logger.info("Retrying in %ds (%s): %s", delay, reason, url)
                time.sleep(delay)
            response, reason = self._cloudflare_attempt(url)
            if response is not None:
                return response
        self._count_failure(f"{url}: {reason} after {self.max_retries + 1} attempts")
        return None

    def _cloudflare_attempt(self, url):
        if self._session is None:
            self._session = cffi_requests.Session(
                impersonate=self.cloudflare_impersonate,
                timeout=self.cloudflare_timeout,
            )
        if self._last_request_time is not None:
            wait = self._last_request_time + self.request_delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        try:
            r = self._session.get(url)
        except Exception as e:
            return None, repr(e)
        finally:
            self._last_request_time = time.monotonic()
        if self.cloudflare_challenge_re.search(r.text):
            return None, f"HTTP {r.status_code} (Cloudflare challenge)"
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        response = HtmlResponse(url=url, body=r.content, encoding="utf-8")
        # An empty month still renders day cells
        if not response.css(".fsCalendarDaybox"):
            return None, "no calendar grid"
        return response, None

    def _calendar_events(self, response):
        """The events of a month, without all-day events (holidays and breaks,
        which have an "All Day" label instead of times) and excluded titles."""
        for event in response.css(".fsCalendarDaybox .fsCalendarInfo"):
            if event.css(".fsAllDayEvent"):
                continue
            title = self._clean(
                event.css("a.fsCalendarEventLink::attr(title)").get(default="")
            )
            if title and not self.excluded_title_re.search(title):
                yield event

    def _parse_event(self, event, simbli_links):
        """Parse a meeting from its entry in the month's grid. Each event's
        own page has a description, but it's not requested: most are empty or
        only say dates are subject to change, and each would be another
        request through Cloudflare."""
        title = self._clean(
            event.css("a.fsCalendarEventLink::attr(title)").get(default="")
        )
        start = self._parse_iso(event.css("time.fsStartTime::attr(datetime)").get())
        if not start:
            self.logger.warning("Skipping calendar event %r with no start", title)
            return None
        end = self._parse_iso(event.css("time.fsEndTime::attr(datetime)").get())
        meeting = Meeting(
            title=title,
            description="",
            classification=self._parse_classification(title),
            start=start,
            end=end if end and end > start else None,
            all_day=False,
            time_notes="",
            location=self._parse_location(
                self._clean(" ".join(event.css(".fsLocation ::text").getall()))
            ),
            links=self._match_simbli_links(start, title, simbli_links),
            source=f"{self.calendar_url}?cal_date={start:%Y-%m-%d}",
        )
        meeting["status"] = self._get_status(meeting)
        meeting["id"] = self._get_id(meeting)
        return meeting

    def _parse_iso(self, value):
        """ "2026-12-07T14:30:00-05:00" as a naive Atlanta time."""
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            self.logger.warning("Unparseable calendar time %r", value)
            return None
        if dt.tzinfo:
            dt = dt.astimezone(self.tzinfo).replace(tzinfo=None)
        return dt

    def _parse_location(self, text):
        """The calendar writes locations as "Name - Street, City, ST ZIP",
        "Name (Street, City, ST ZIP)" or "Name (Street...) - Room". The
        board's own building gets one address."""
        if not text:
            return {"name": "TBD", "address": ""}
        if self.crim_center_re.search(text):
            return self.default_location
        room = ""
        match = self.name_address_re.match(text)
        if match:
            name, address, room = match.groups()
        else:
            name, sep, rest = text.partition(" - ")
            address = ""
            if re.match(r"^\d+\s", rest):
                address = rest
            elif sep:
                room = rest
            elif re.match(r"^\d+\s", text):
                name, address = "", text
        if room:
            name = f"{name}, {room}"
        return {"name": name.strip(), "address": address.strip()}

    def _parse_classification(self, title):
        text = title.lower()
        if "advisory" in text:
            return ADVISORY_COMMITTEE
        if "commission" in text:
            return COMMISSION
        if "committee" in text or re.search(r"policy review|board development", text):
            return COMMITTEE
        if "hearing" in text:
            return FORUM
        return BOARD

    def _parse_simbli(self, response):
        """Simbli's agenda links by meeting date:
        {date: [(start, title, links), ...]}"""
        rows = response.css("table#ContentPlaceHolder1_MeetingGrid tbody tr")
        if not rows:
            if self.simbli_bot_check_re.search(response.text):
                reason = "bot check page"
            else:
                reason = "no meetings table"
            self._count_failure(f"Simbli listing: {reason}")
            return {}
        links_by_date = {}
        for row in rows:
            date_text = self._clean(
                " ".join(row.css("td:nth-child(1) ::text").getall())
            )
            try:
                start = datetime.strptime(date_text, self.simbli_date_format)
            except ValueError:
                self.logger.warning("Skipping Simbli row with date %r", date_text)
                continue
            links = self._parse_simbli_links(row)
            if not links:
                continue
            # The type column ("Board Organizational Meeting") helps matching
            title = self._clean(
                " ".join(
                    row.css("td:nth-child(2) a ::text").getall()
                    + row.css("td:nth-child(4) ::text").getall()
                )
            )
            links_by_date.setdefault(start.date(), []).append((start, title, links))
        return links_by_date

    def _parse_simbli_links(self, row):
        onclick = row.css("td:nth-child(2) a::attr(onclick)").get() or ""
        match = self.view_meeting_re.search(onclick)
        if not match:
            return []
        return [
            {
                "title": "Agenda",
                "href": self.simbli_meeting_url.format(
                    school_id=self.simbli_school_id, meeting_id=match.group(1)
                ),
            }
        ]

    def _match_simbli_links(self, start, title, simbli_links):
        """The Simbli meeting at the same start time, or else the only one
        that day whose title shares a distinctive word ("Policy Committee
        Meeting" and "Policy Review Committee Meeting"), since the two
        sources' times sometimes differ."""
        candidates = simbli_links.get(start.date(), [])
        for simbli_start, _, links in candidates:
            if simbli_start == start:
                return links
        words = self._title_words(title)
        similar = [
            links
            for _, simbli_title, links in candidates
            if self._similar_titles(words, self._title_words(simbli_title))
        ]
        if len(similar) == 1:
            return similar[0]
        return []

    def _similar_titles(self, words, other_words):
        """Titles share a distinctive word, or neither has one ("Monthly Board
        Meeting" and "Atlanta Board of Education Meeting")."""
        return bool(words & other_words) or not (words or other_words)

    def _title_words(self, title):
        return set(re.findall(r"[a-z]+", title.lower())) - self.generic_title_words

    def _clean(self, text):
        return re.sub(r"\s+", " ", text or "").strip()

    def _count_failure(self, reason):
        self._failed_requests += 1
        self.logger.warning("Request failed: %s", reason)

    def _on_spider_closed(self, spider, reason):
        """Report one error per run if requests failed or no meetings were
        found, so a blocked run doesn't finish as a quiet success. Follows
        City-Bureau/city-scrapers-colgo#39."""
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if reason == "finished" and self._meetings_parsed == 0:
            problems.append("0 meetings parsed")
        if not problems:
            return
        self._report_error(
            AtlBoeSourceError(
                f"{self.name}: {'; '.join(problems)} "
                f"(finish_reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Report the way Scrapy reports callback errors: ERROR log,
        spider_exceptions stat, and the spider_error signal that
        scrapy_sentry_errors forwards to Sentry."""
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
