import base64
import html
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import BOARD
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.parser import parse as dateparser
from scrapy import signals
from twisted.python.failure import Failure


class AtlClaytonCoBocSourceError(Exception):
    """A run that lost a source request or parsed no meetings."""


class AtlClaytonCoBocSpider(CityScrapersSpider):
    name = "atl_clayton_co_boc"
    agency = "Clayton County Board of Commissioners"
    timezone = "America/New_York"
    tzinfo = ZoneInfo(timezone)
    source_url = "https://claytoncountyga.primegov.com/public/portal?fromiframe=true"
    archived_url = "https://claytoncountyga.primegov.com/api/v2/PublicPortal/ListArchivedMeetings?year={year}"  # noqa
    upcoming_url = (
        "https://claytoncountyga.primegov.com/api/v2/PublicPortal/ListUpcomingMeetings"
    )
    attachment_url = "https://claytoncountyga.primegov.com/Public/CompiledDocument?meetingTemplateId={template_id}&compileOutputType=1"  # noqa
    html_url = "https://claytoncountyga.primegov.com/Portal/Meeting?meetingTemplateId={template_id}"  # noqa

    # Secondary source: the county site's events calendar (The Events Calendar
    # plugin), read from its JSON API (manager, 2026-12-15 and 2026-12-18).
    # Sucuri answers the first request with a 307 page whose script sets the
    # access cookie (the "token"); the spider reads the cookie from that page
    # and repeats the request with it.
    wp_events_url = "https://www.claytoncountyga.gov/wp-json/tribe/events/v1/events?search=Board+of+Commissioners+Regular&start_date={start_date}&end_date={end_date}&per_page=50&page={page}"  # noqa
    # Only this event series is taken from the secondary source (Airtable)
    events_title = "Board of Commissioners Regular Business Meeting"
    lookback_years = 3

    tbd_location = {"name": "TBD", "address": ""}
    early_start_years = (2023, 2025)
    early_start_shift = timedelta(hours=2)
    time_notes = "For meeting's details, please refer to the source URL."

    title_noise_re = re.compile(r"board of commissioners|[^a-z]+")
    # 'Board of Commissioners Regular Business Meeting Cancelled' (Jan 21, 2025)
    cancel_word_re = re.compile(r"\bcancell?ed\b", re.I)
    # The challenge script builds the cookie value from String.fromCharCode(n)
    # and quoted pieces, and the name from quoted characters
    sucuri_script_re = re.compile(r"sucuri_cloudproxy_js='',S='([A-Za-z0-9+/=]+)'")
    # The variable holding the value changes per request (h, i, r, ...)
    sucuri_cookie_re = re.compile(
        r"^(\w+)=(.*?);document\.cookie=(.*?)\s*\+\s*\1\s*\+", re.S
    )
    sucuri_piece_re = re.compile(
        r"String\.fromCharCode\((\d+)\)|'([^']*)'|\"([^\"]*)\""
    )
    html_block_re = re.compile(r"<(?:br|/?p|/?li|/?div|/?h\d|/?ul|/?ol)\b[^>]*>", re.I)
    html_tag_re = re.compile(r"<[^>]+>")

    custom_settings = {
        "ROBOTSTXT_OBEY": False,
        "FEED_EXPORT_ENCODING": "utf-8",
        # The project turns cookies off; the events API needs Sucuri's cookie
        "COOKIES_ENABLED": True,
        # A browser User-Agent, as the manager asked (2026-12-15)
        "USER_AGENT": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Meetings are held until every source has loaded, so a run that
        # loses a request yields nothing and the previous feed is kept
        self._meetings = []
        self._events = {}
        self._failed_requests = 0
        self._meetings_parsed = 0
        self._sucuri_tried = False
        self._wp_window = None

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        yield self._request(self.upcoming_url, self.parse)

    def _request(self, url, callback, errback=None, meta=None, **cb_kwargs):
        return scrapy.Request(
            url,
            callback=callback,
            errback=errback or self._handle_error,
            cb_kwargs=cb_kwargs,
            meta=meta,
        )

    def _first_year(self):
        return datetime.now(self.tzinfo).year - self.lookback_years

    def parse(self, response):
        """Entry callback: PrimeGov's upcoming meetings, then the archive."""
        if not self._add_primary_meetings(response):
            return
        yield self._archived_request(self._first_year())

    def _archived_request(self, year):
        return self._request(
            self.archived_url.format(year=year),
            self._parse_archived_meetings,
            year=year,
        )

    def _parse_archived_meetings(self, response, year):
        """Archived years are requested one after another, then the events
        calendar, so the meetings are merged only once all of them loaded."""
        if not self._add_primary_meetings(response):
            return
        if year < datetime.now(self.tzinfo).year:
            yield self._archived_request(year + 1)
        else:
            yield self._wp_events_request(1)

    def _add_primary_meetings(self, response):
        try:
            items = response.json()
        except ValueError as e:
            self._failed_requests += 1
            self.logger.warning("PrimeGov response is not JSON: %s %s", response.url, e)
            return False
        meetings = (self._parse_meeting(item) for item in items)
        self._meetings.extend(meeting for meeting in meetings if meeting)
        return True

    def _wp_events_request(self, page):
        # One window per crawl, so a run that crosses New Year's Eve doesn't
        # shift the start between pages and skip events
        if self._wp_window is None:
            now = datetime.now(self.tzinfo)
            self._wp_window = (f"{self._first_year()}-01-01", f"{now.year + 1}-12-31")
        start_date, end_date = self._wp_window
        return self._request(
            self.wp_events_url.format(
                start_date=start_date, end_date=end_date, page=page
            ),
            self._parse_wp_events,
            # Let the 307 challenge page reach the callback to read the cookie
            meta={"handle_httpstatus_list": [307]},
            page=page,
        )

    def _sucuri_cookie(self, text):
        """Read the cookie from Sucuri's challenge page without running its
        JavaScript. The page holds a base64 script that only joins pieces:
        <var> = String.fromCharCode(50) + "7" + ...; document.cookie =
        's'+'u'+... + "=" + <var> + ';path=/...'. Returns (name, value), or
        None when the page is not that challenge."""
        match = self.sucuri_script_re.search(text)
        if not match:
            self.logger.warning("No Sucuri script in the 307 page")
            return None
        try:
            script = base64.b64decode(match.group(1)).decode()
        except (ValueError, UnicodeDecodeError):
            self.logger.warning("Sucuri script is not valid base64")
            return None
        parts = self.sucuri_cookie_re.search(script)
        if not parts:
            self.logger.warning("Sucuri script has an unknown cookie format")
            return None

        def join(source):
            return "".join(
                chr(int(code)) if code else (single or double or "")
                for code, single, double in self.sucuri_piece_re.findall(source)
            )

        value = join(parts.group(2))
        name = join(parts.group(3)).rstrip("=")
        return (name, value) if name and value else None

    def _parse_wp_events(self, response, page=1):
        """Collect calendar events from the JSON API, page by page. A Sucuri
        challenge page is answered once with the cookie it hands out; the
        cookie jar then keeps it for the next pages. Any other page that isn't
        the API's JSON is a failed request."""
        cookie = self._sucuri_cookie(response.text) if response.status == 307 else None
        if cookie and not self._sucuri_tried:
            self._sucuri_tried = True
            request = self._wp_events_request(page)
            request = request.replace(cookies=dict([cookie]), dont_filter=True)
            yield request
            return
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or "events" not in data:
            self._failed_requests += 1
            self.logger.warning("Events API did not return events: %s", response.url)
            return
        for item in data["events"]:
            event = self._parse_wp_event(item)
            if event:
                self._events[f"wp-{item.get('id')}-{event['start']}"] = event
        if page < (data.get("total_pages") or 1):
            yield self._wp_events_request(page + 1)
        else:
            yield from self._merge_meetings()

    def _parse_wp_event(self, item):
        value = item.get("start_date", "")
        try:
            start = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            self.logger.warning(
                "Could not parse start %r of calendar event %r",
                value,
                item.get("title"),
            )
            return None
        return {
            "title": html.unescape(item.get("title") or ""),
            "start": start,
            "location": self._parse_venue(item.get("venue")),
            "description": self._parse_html_description(item.get("description")),
            "url": item.get("url") or "",
        }

    def _parse_venue(self, venue):
        """The API gives the venue in fields; an event with no venue has
        `venue: []` and is TBD."""
        if not isinstance(venue, dict) or not venue.get("address"):
            return dict(self.tbd_location)
        state_zip = " ".join(
            part
            for part in (venue.get("state") or venue.get("province"), venue.get("zip"))
            if part
        )
        address = [venue.get("address"), venue.get("city"), state_zip]
        return {
            "name": html.unescape(venue.get("venue") or "") or "TBD",
            "address": ", ".join(part.strip() for part in address if part),
        }

    def _parse_html_description(self, value):
        """Each paragraph and list item becomes one line; inline tags such as
        <sup> and <a> keep only their text."""
        text = self.html_tag_re.sub("", self.html_block_re.sub("\n", value or ""))
        lines = [" ".join(line.split()) for line in html.unescape(text).splitlines()]
        return "\n\n".join(line for line in lines if line)

    def _merge_meetings(self):
        """Add each calendar event's location, description and source to the
        PrimeGov meeting with the same date and title. PrimeGov keeps the
        title, start and links; its 2023 and 2025 times are corrected in
        _parse_start, and start times only choose between meetings on the
        same date. A PrimeGov meeting takes one event
        at most, and only PrimeGov meetings are matched, never calendar-only
        ones added in this loop. An event with no match is added as its own
        meeting. A cancelled event cancels the meeting it matches."""
        events = sorted(
            (
                e
                for e in self._events.values()
                if self._series_title(e["title"]) == self.events_title
            ),
            key=lambda e: e["start"],
        )
        title_key = self._title_key(self.events_title)
        primegov = list(self._meetings)
        taken = set()
        calendar_title = self._calendar_title(primegov)
        for event in events:
            matches = [
                m
                for m in primegov
                if m["id"] not in taken
                and m["start"].date() == event["start"].date()
                and self._title_key(m["title"]) == title_key
            ]
            if matches:
                match = min(matches, key=lambda m: abs(m["start"] - event["start"]))
                taken.add(match["id"])
                self._apply_event(match, event)
                self._apply_event_status(match, event)
                continue
            meeting = self._parse_event_meeting(event, calendar_title)
            if any(m["id"] == meeting["id"] for m in self._meetings):
                self.logger.warning(
                    "Skipping calendar event with a duplicate id: %s", meeting["id"]
                )
                continue
            self._meetings.append(meeting)

        for meeting in self._meetings:
            self._meetings_parsed += 1
            yield meeting

    def _calendar_title(self, primegov):
        """Title for a meeting that is only on the calendar: the one PrimeGov
        used for its latest regular meeting, so when PrimeGov lists this
        meeting later it gets the same id instead of replacing it (PrimeGov
        wrote 'Board of Commissioners - Regular Business Meeting' until 2025
        and 'Regular Business Meeting' in 2026)."""
        title_key = self._title_key(self.events_title)
        regular = [m for m in primegov if self._title_key(m["title"]) == title_key]
        if not regular:
            return self.events_title
        return max(regular, key=lambda m: m["start"])["title"]

    def _title_key(self, title):
        """'Board of Commissioners - Regular Business Meeting' and
        'Regular Business Meeting ' both become 'regularbusinessmeeting'."""
        return self.title_noise_re.sub("", title.lower())

    def _series_title(self, summary):
        """The event title without a cancel word, so a cancelled meeting is
        still recognised as part of the series. Notices such as 'New Date
        Notice: Regular Business Meeting Rescheduled' don't match."""
        return " ".join(self.cancel_word_re.sub("", summary).split())

    def _apply_event_status(self, meeting, event):
        """The raw event title goes to _get_status, so a cancel word in it
        cancels the meeting; the meeting's title and id don't change."""
        if self.cancel_word_re.search(event["title"]):
            meeting["status"] = self._get_status(meeting, text=event["title"])

    def _apply_event(self, meeting, event):
        """Calendar fields win over PrimeGov's for every meeting in both,
        future ones included; title, start and links stay PrimeGov's."""
        meeting["location"] = event["location"]
        meeting["description"] = event["description"]
        meeting["source"] = event["url"] or self.source_url

    def _parse_event_meeting(self, event, title):
        meeting = Meeting(
            title=title,
            description="",
            classification=BOARD,
            start=event["start"],
            end=None,
            all_day=False,
            time_notes=self.time_notes,
            location=dict(self.tbd_location),
            links=[],
            source=self.source_url,
        )
        # Status comes from the title only: the calendar's description is the
        # same meeting-schedule text on every event
        meeting["status"] = self._get_status(meeting)
        meeting["id"] = self._get_id(meeting)
        self._apply_event(meeting, event)
        self._apply_event_status(meeting, event)
        return meeting

    def _handle_error(self, failure):
        """A failed request means meetings are missing. The run yields nothing
        and one error is reported when the spider closes."""
        self._failed_requests += 1
        response = getattr(failure.value, "response", None)
        self.logger.warning(
            "Request failed (status %s): %r",
            getattr(response, "status", None),
            failure.value,
        )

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
        # Core's diff guard already sent spider_error for this run (it keeps the
        # previous feed when a run yields nothing), so don't send a second one
        if self.crawler.stats.get_value("diff_guard/tripped"):
            self.logger.info("Diff guard already reported this run: %s", problems)
            return
        self._report_error(
            AtlClaytonCoBocSourceError(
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

    def _parse_meeting(self, item):
        title = item.get("title", "")
        start = self._parse_start(item)
        if start is None:
            self.logger.warning("Skipping PrimeGov meeting with no start: %r", item)
            return None
        meeting = Meeting(
            title=title,
            description="",
            classification=BOARD,
            start=start,
            end=None,
            all_day=False,
            time_notes=self.time_notes,
            location=self._parse_primary_location(item),
            links=self._parse_links(item),
            source=self.source_url,
        )

        meeting["status"] = self._get_status(meeting)
        meeting["id"] = self._get_id(meeting)

        return meeting

    def _parse_primary_location(self, item):
        """PrimeGov rarely names a place ('Lake City Community Center') and
        never gives an address; otherwise the location is TBD."""
        name = (item.get("location") or "").strip()
        return {"name": name, "address": ""} if name else dict(self.tbd_location)

    def _parse_start(self, item):
        """Parse start datetime as a naive datetime object. PrimeGov lists
        2023 and 2025 meetings 2 hours earlier than the county's agendas and
        calendar (e.g. regular meetings at 4:00 PM, held at 6:00 PM), so those
        years are shifted before the id is built (manager request, 2026-12-23).
        """
        date = item.get("date", "")
        time = item.get("time", "")
        parsed_start = None
        try:
            if date and time:
                dt_str = f"{date} {time}"
                parsed_start = dateparser(dt_str)
            elif date:
                parsed_start = dateparser(date)
        except (ValueError, OverflowError):
            self.logger.warning("Could not parse PrimeGov start %r %r", date, time)
        if parsed_start and parsed_start.year in self.early_start_years:
            parsed_start += self.early_start_shift
        return parsed_start

    def _parse_links(self, item):
        """'HTML Agenda', 'HTML Minutes' and 'HTML Summary Minutes' open the
        template's web page; other documents open its PDF. PrimeGov sometimes
        lists a document twice (Jan 13, 2026 Work Session: 'Summary Minutes'),
        so each URL is kept once."""
        links = []
        seen_hrefs = set()
        parsed_links = item.get("documentList", [])
        parsed_video_link = item.get("videoUrl", "")

        for link in parsed_links:
            title = link.get("templateName", "")
            url = self.html_url if title.startswith("HTML") else self.attachment_url
            href_link = url.format(template_id=link.get("templateId", ""))
            if href_link in seen_hrefs:
                continue
            seen_hrefs.add(href_link)

            links.append(
                {
                    "title": link.get("templateName", ""),
                    "href": href_link,
                }
            )

        if parsed_video_link:
            links.append(
                {
                    "title": "Video",
                    "href": (
                        "https:" + parsed_video_link
                        if parsed_video_link.startswith("//")
                        else parsed_video_link
                    ),
                }
            )
        return links
