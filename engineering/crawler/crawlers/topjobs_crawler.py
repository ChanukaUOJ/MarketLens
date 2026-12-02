import asyncio
import io
import logging
import re
import pytesseract
import httpx

from contextlib import aclosing
from typing import AsyncIterator, List
from urllib.parse import urlencode, urlsplit
from bs4 import BeautifulSoup
from PIL import Image
from playwright.async_api import Browser, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import ValidationError
from .base_crawler import BaseJobCrawler, CrawlResult
from .source_names import TOPJOBS
from utils import ThunderAuth
from parsers import TopJobsParser
from models import RawJobInput
from config import BATCH_SIZE, BROWSER_RECYCLE_AFTER


# pytesseract path setup in docker container
pytesseract.pytesseract.tesseract_cmd = "/usr/bin/tesseract"

# Configuration variable setup
LISTING_URL = "https://www.topjobs.lk/applicant/vacancybyfunctionalarea.jsp?FA=&jst=OPEN&sQut=&txtKeyWord=&chkGovt=&chkParttime=&chkWalkin=&chkNGO="
# The page a listing row's createAlert(...) opens in a popup
AD_URL = "https://www.topjobs.lk/employer/JobAdvertismentServlet"
AD_URL_PG = "applicant/vacancybyfunctionalarea.jsp"
TESSERACT_LANG = "eng+sin+tam"
AD_LOAD_TIMEOUT = 30000
IMAGE_WAIT_TIMEOUT = 15000
# Start a fresh browser session after this many failed jobs in a row, so one
# stuck session can't fail every job until the next BROWSER_RECYCLE_AFTER
MAX_CONSECUTIVE_FAILURES = 5
# True once the ad poster has loaded and is drawn large on the page. The site
# banner is wide but only ~200px tall, and a still-loading image is drawn only
# a few px tall, so neither counts.
AD_IMAGE_LOADED_JS = """
() => Array.from(document.images).some(img => {
    const box = img.getBoundingClientRect();
    return img.complete && img.naturalWidth > 0 && box.width > 500 && box.height > 500;
})
"""
# Ad pages sometimes stall for a while and then load fine, so a job that
# times out is tried once more before it counts as failed
AD_LOAD_ATTEMPTS = 2
LISTING_FETCH_TIMEOUT = 60
LISTING_FETCH_ATTEMPTS = 3
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
# Memory-saving Chromium flags for small containers. Playwright already passes
# --disable-dev-shm-usage, --no-sandbox and turns off extensions and background
# work, so these add only what it doesn't. Images stay on: each ad is an image
# that gets screenshotted for OCR.
BROWSER_ARGS = [
    "--disable-gpu",
    "--aggressive-cache-discard",
    "--js-flags=--max-old-space-size=512",
]

logger = logging.getLogger(__name__)


class TopJobsCrawler(BaseJobCrawler):
    SOURCE_NAME = TOPJOBS

    def __init__(self):
        super().__init__()
        self._parser = TopJobsParser(self.SOURCE_NAME)

    async def _get_total_pages(self, html: str) -> int:
        soup = BeautifulSoup(html, "html.parser")
        # "page-show" is added to this div by the page's JavaScript, so it isn't
        # in the HTML as served
        pagination_div = soup.find("div", class_="pagin-block")

        if pagination_div:
            text = pagination_div.get_text(strip=True)
            match = re.search(r"(\d+)\s*page\(s\)", text)
            if match:
                return int(match.group(1))

        self._mark_page_failure("TopJobs: Could not find the pagination text.")
        return 1

    async def _parse_listing_html(self, html: str) -> list[dict]:
        soup = BeautifulSoup(html, "html.parser")
        jobs = []
        rows = soup.find_all("tr", attrs={"onclick": re.compile(r"createAlert")})

        for row in rows:
            row_id = row.get("id")
            tds = row.find_all("td", recursive=False)
            if len(tds) < 6:
                continue

            # createAlert('<rid>','<agent code>','<job number>','<employer code>',...)
            # does window.open(<ad url>, 1098, ...). The 2nd argument is the
            # window *name*, so every row opens into the same window "1098":
            # once one popup is left open, later clicks reuse it and no new page
            # ever appears. So the ad URL is built here and opened directly.
            onclick_args = re.findall(r"'([^']*)'", row.get("onclick", ""))
            if len(onclick_args) < 4:
                logger.warning(
                    f"TopJobs: Skipping row {row_id}: unexpected onclick "
                    f"{row.get('onclick')!r}"
                )
                continue
            rid, agent_code, job_number, employer_code = onclick_args[:4]
            ad_url = f"{AD_URL}?" + urlencode(
                {
                    "rid": rid,
                    "ac": agent_code,
                    "jc": job_number,
                    "ec": employer_code,
                    "pg": AD_URL_PG,
                }
            )

            jobs.append(
                {
                    "row_id": row_id,
                    "job_number": job_number,
                    "ad_url": ad_url,
                    "title": tds[2].find("h2").text.strip()
                    if tds[2].find("h2")
                    else "",
                    "employer": tds[2].find("h1").text.strip()
                    if tds[2].find("h1")
                    else "",
                    "location": tds[6].text.strip()
                    if len(tds) > 6
                    else (tds[5].text.strip() if len(tds) > 5 else ""),
                    "ocr_text": None,
                    "error": None,
                }
            )
        return jobs

    # Yields each job as soon as its OCR finishes, so the caller can send
    # batches to the backend while scraping continues instead of at the end.
    async def _iter_jobs(self) -> AsyncIterator[dict]:
        # A client of its own: the one passed to crawl_jobs is for the backend
        async with (
            httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT},
                timeout=LISTING_FETCH_TIMEOUT,
                follow_redirects=True,
            ) as http,
            async_playwright() as p,
        ):
            browser = await p.chromium.launch(headless=True, args=BROWSER_ARGS)
            try:
                async for job in self._iter_jobs_in_browser(browser, http):
                    yield job
            finally:
                await browser.close()

    async def _new_session(self, browser: Browser):
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.route("**/*", self._block_unneeded_requests)
        return context

    # Only topjobs' own pages, scripts, styles and ad images (/logo/...) are
    # needed. Trackers and other images sometimes hang for minutes, holding up
    # the page and one of Chromium's 6 connections to the site.
    @staticmethod
    async def _block_unneeded_requests(route):
        request = route.request
        host = urlsplit(request.url).hostname or ""
        if (
            not host.endswith("topjobs.lk")
            or request.resource_type in ("font", "media")
            or (request.resource_type == "image" and "/logo/" not in request.url)
        ):
            await route.abort()
        else:
            await route.continue_()

    async def _load_ad(self, ad_page: Page, job: dict, listing_url: str):
        # Waits only for the HTML and then the ad image itself: "load" and
        # "networkidle" also wait on every script, font and tracker on the page
        for attempt in range(1, AD_LOAD_ATTEMPTS + 1):
            try:
                await ad_page.goto(
                    job["ad_url"],
                    wait_until="domcontentloaded",
                    referer=listing_url,
                    timeout=AD_LOAD_TIMEOUT,
                )
                await ad_page.wait_for_function(
                    AD_IMAGE_LOADED_JS, timeout=IMAGE_WAIT_TIMEOUT
                )
                return
            except PlaywrightTimeoutError as e:
                if attempt == AD_LOAD_ATTEMPTS:
                    raise
                logger.warning(
                    f"TopJobs: Ad for {job['job_number']} timed out "
                    f"(attempt {attempt}/{AD_LOAD_ATTEMPTS}), retrying: "
                    f"{str(e).splitlines()[0]}"
                )

    # The listing is plain HTML (about 2 MB, ~950 rows), so it's fetched without
    # the browser: over HTTP it takes a few seconds, while Chromium often
    # couldn't finish loading and laying it out within 30s on Choreo.
    async def _fetch_listing(self, http: httpx.AsyncClient, page_num: int) -> str:
        url = f"{LISTING_URL}&pageNo={page_num}"
        for attempt in range(1, LISTING_FETCH_ATTEMPTS + 1):
            try:
                response = await http.get(url)
                response.raise_for_status()
                return response.text
            except httpx.HTTPError as e:
                if attempt == LISTING_FETCH_ATTEMPTS:
                    raise
                logger.warning(
                    f"TopJobs: Fetching listing page {page_num} failed "
                    f"(attempt {attempt}/{LISTING_FETCH_ATTEMPTS}), retrying: {e!r}"
                )
                await asyncio.sleep(5)

    async def _iter_jobs_in_browser(
        self, browser: Browser, http: httpx.AsyncClient
    ) -> AsyncIterator[dict]:
        context = await self._new_session(browser)

        # `context` is replaced as the crawl goes (see below); the finally
        # closes whichever session is current when the crawl ends
        try:
            try:
                first_listing_html = await self._fetch_listing(http, 1)
                total_pages = await self._get_total_pages(first_listing_html)
            except Exception as e:
                self._mark_page_failure(
                    f"TopJobs: Failed to load the first listing page: {e}"
                )
                return

            logger.info(f"TopJobs: Total pages detected: {total_pages}")

            # Over thousands of jobs a browser session keeps growing until the
            # container is OOM-killed. A fresh session every
            # BROWSER_RECYCLE_AFTER jobs frees what the old one held. A run of
            # failures also gets a fresh session, in case the session itself
            # is what's broken.
            jobs_in_session = 0
            consecutive_failures = 0

            for page_num in range(1, total_pages + 1):
                listing_url = f"{LISTING_URL}&pageNo={page_num}"
                logger.info(f"TopJobs: Scraping page {page_num} of {total_pages}...")
                try:
                    content = (
                        first_listing_html
                        if page_num == 1
                        else await self._fetch_listing(http, page_num)
                    )
                except Exception as e:
                    self._mark_page_failure(
                        f"TopJobs: Failed to load listing page {page_num}: {e}"
                    )
                    continue

                jobs = await self._parse_listing_html(content)
                if not jobs:
                    self._mark_page_failure(
                        f"TopJobs: No jobs found on listing page {page_num}"
                    )
                    continue
                logger.info(
                    f"TopJobs: Found {len(jobs)} jobs. Starting ad processing..."
                )

                for i, job in enumerate(jobs, start=1):
                    if (
                        jobs_in_session >= BROWSER_RECYCLE_AFTER
                        or consecutive_failures >= MAX_CONSECUTIVE_FAILURES
                    ):
                        reason = (
                            f"{consecutive_failures} failed jobs in a row"
                            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES
                            else f"{jobs_in_session} jobs"
                        )
                        logger.info(
                            f"TopJobs: Starting a fresh browser session after {reason}"
                        )
                        await context.close()
                        context = await self._new_session(browser)
                        jobs_in_session = 0
                        consecutive_failures = 0
                    jobs_in_session += 1

                    logger.info(
                        f"TopJobs: Processing job {i}/{len(jobs)} on page {page_num} "
                        f"({job['job_number']}): "
                        f"{job['title']} at {job['employer']}"
                    )
                    ad_page = None
                    succeeded = False
                    try:
                        await asyncio.sleep(3)

                        # A tab of our own, so it can always be closed (a popup
                        # missed by expect_page could not be, see
                        # _parse_listing_html)
                        ad_page = await context.new_page()
                        await self._load_ad(ad_page, job, listing_url)

                        # The largest wide image is the ad. The first wide one
                        # is usually the site's 1280x200 banner at the top.
                        all_images = ad_page.locator("img")
                        img_locator = None
                        largest_area = 0

                        for count in range(await all_images.count()):
                            candidate = all_images.nth(count)
                            box = await candidate.bounding_box()
                            if not box or box["width"] <= 500:
                                continue
                            area = box["width"] * box["height"]
                            if area > largest_area:
                                img_locator = candidate
                                largest_area = area

                        if not img_locator:
                            logger.error(
                                "TopJobs: Could not find a large advertisement image."
                            )
                            self._count_jobs(failed=1)
                            continue

                        await img_locator.wait_for(
                            state="visible", timeout=IMAGE_WAIT_TIMEOUT
                        )
                        screenshot_bytes = await img_locator.screenshot()
                        # Close before OCR so the tab isn't held during Tesseract
                        await ad_page.close()
                        ad_page = None

                        # OCR Processing
                        image = Image.open(io.BytesIO(screenshot_bytes)).convert("L")
                        if image.width < 1400:
                            scale = 1400 / image.width
                            image = image.resize(
                                (int(image.width * scale), int(image.height * scale))
                            )

                        image = image.point(lambda x: 0 if x < 180 else 255, "1")
                        job["ocr_text"] = " ".join(
                            pytesseract.image_to_string(
                                image, lang=TESSERACT_LANG
                            ).split()
                        )

                        self._count_jobs()
                        succeeded = True

                    except Exception as e:
                        logger.error(
                            f"TopJobs: Failed to process {job['job_number']}: {e}"
                        )
                        self._count_jobs(failed=1)
                        job["error"] = str(e)
                    else:
                        # Outside the try so a failure while the caller handles
                        # the job isn't logged and counted as a scraping failure
                        yield job
                    finally:
                        # Also reached by the "no large image" `continue` above
                        consecutive_failures = (
                            0 if succeeded else consecutive_failures + 1
                        )
                        # A tab left open by a failed step would stay alive
                        # for the rest of the session, one more per failed job
                        if ad_page is not None:
                            try:
                                await ad_page.close()
                            except Exception as e:
                                logger.warning(
                                    f"TopJobs: Could not close ad tab for "
                                    f"{job['job_number']}: {e}"
                                )
        finally:
            await context.close()

    async def crawl_jobs(
        self,
        crawler_run_id: int,
        async_client: httpx.AsyncClient,
        thunder_auth: ThunderAuth,
    ) -> CrawlResult:

        logger.info("TopJobs: Top jobs crawl started.")

        job_batch: List[RawJobInput] = []
        usable_jobs = 0

        # aclosing makes sure the browser is closed even if this loop raises
        async with aclosing(self._iter_jobs()) as jobs:
            async for result in jobs:
                try:
                    job_input = self._parser.parse_rule_based_fields(
                        result, crawler_run_id
                    )
                except ValidationError as e:
                    logger.warning(f"TopJobs: Skipping malformed job: {e}")
                    continue

                usable_jobs += self._is_usable(job_input)
                job_batch.append(job_input)

                if len(job_batch) >= BATCH_SIZE:
                    logger.info(
                        f"TopJobs: Flushing full batch of {len(job_batch)} job records to backend."
                    )
                    await self._flush_batch(async_client, thunder_auth, job_batch)

        if job_batch:
            logger.info(
                f"TopJobs: Flushing remaining {len(job_batch)} job records to backend."
            )
            await self._flush_batch(async_client, thunder_auth, job_batch)

        result = self._finish_crawl(usable_jobs)
        logger.info("TopJobs: Top jobs crawl pass concluded.")
        return result
