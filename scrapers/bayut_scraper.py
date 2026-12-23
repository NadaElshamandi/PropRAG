"""
bayut_scraper.py
----------------
Enhanced scraper for Bayut.eg using Algolia API interception with pagination.

Bayut uses Algolia with offset/length pagination. This scraper:
1. Loads the initial page to get cookies/session
2. Intercepts Algolia requests and modifies offset to fetch multiple pages
3. Continues until target listing count is reached or no more results

Usage:
    uv run python -m scrapers.bayut_scraper
    uv run python -m scrapers.bayut_scraper --max-listings 200
    uv run python -m scrapers.bayut_scraper --district Smouha --max-listings 100
"""

import argparse
import asyncio
import json
import logging
import re
from typing import Any, Optional

from playwright.async_api import Browser, BrowserContext, Page, Request

from scrapers.base_scraper import BaseScraper, ScrapeBlockedError
from scrapers.neighborhoods import _ALEXANDRIA_DISTRICTS as DISTRICT_ALIASES, normalize_district

logger = logging.getLogger("BayutScraper")


class BayutAPIScraper(BaseScraper):
    """
    Scraper for Bayut.eg listings via Algolia API interception.
    Handles pagination by modifying Algolia request offsets.
    """

    source_name: str = "bayut"

    # Base URL patterns
    BASE_URL = "https://www.bayut.eg/en/alexandria/apartments-for-sale/"
    ALL_PROPERTIES_URL = "https://www.bayut.eg/en/alexandria/properties-for-sale/"
    DISTRICT_URL_TEMPLATE = "https://www.bayut.eg/en/alexandria/{district_slug}/apartments-for-sale/"

    # Configuration
    PAGE_LOAD_TIMEOUT = 60000   # ms
    HITS_PER_PAGE = 24          # Bayut returns 24 listings per Algolia call
    MAX_PAGES = 20              # Safety limit
    REQUEST_DELAY = 2000        # ms between paginated requests

    def __init__(self, district: Optional[str] = None, max_listings: int = 100):
        super().__init__()
        self.target_district = district
        self.max_listings = max_listings
        self.listings_data: list[dict] = []
        self._seen_ids: set[str] = set()
        self._algolia_url_pattern = None
        self._algolia_headers = None
        self._base_request_body = None

    @property
    def start_url(self) -> str:
        """Determine the starting URL based on configuration."""
        if self.target_district:
            slug = self.target_district.lower().replace(" ", "-")
            return self.DISTRICT_URL_TEMPLATE.format(district_slug=slug)
        return self.BASE_URL

    async def scrape(self):
        """
        Main entry point. Navigate Bayut, intercept Algolia responses,
        fetch multiple pages via offset manipulation, and upsert to DB.
        """
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser, context = await self._make_browser(p)
            page = await context.new_page()

            try:
                # Phase 1: Load page and capture the Algolia request template
                logger.info(f"Phase 1: Loading {self.start_url}")
                await self._capture_algolia_template(page)

                # Phase 2: Fetch paginated results
                if self._base_request_body:
                    await self._paginate(page)
                elif self.listings_data:
                    logger.warning("No Algolia template captured; using initial page only")
                else:
                    raise RuntimeError(
                        "No Algolia request or listings seen; the page may have changed"
                    )

                logger.info(f"Total listings collected: {len(self.listings_data)}")

                # Phase 3: Process and upsert
                await self._process_listings()
            finally:
                await browser.close()

    async def _paginate(self, page: Page):
        """Fetch pages until we have enough listings or run out of results."""
        for page_num in range(self.MAX_PAGES):
            if len(self.listings_data) >= self.max_listings:
                return
            if page_num:
                await asyncio.sleep(self.REQUEST_DELAY / 1000)

            offset = page_num * self.HITS_PER_PAGE
            logger.info(f"Fetching page {page_num + 1} (offset={offset})...")
            hits = await self._fetch_page(page, offset)
            new_count = self._add_listings(hits)
            logger.info(f"Page {page_num + 1}: Got {len(hits)} hits, {new_count} new")

            # Count raw hits: filtered or duplicate ones don't mean the last page
            if len(hits) < self.HITS_PER_PAGE:
                logger.info("Reached last page")
                return

    def _add_listings(self, hits: list[dict]) -> int:
        """Store valid, unseen hits. Returns how many were added."""
        added = 0
        for hit in hits:
            external_id = str(hit.get("id", ""))
            if not external_id or external_id in self._seen_ids:
                continue
            if self._is_valid_listing(hit):
                self._seen_ids.add(external_id)
                self.listings_data.append(hit)
                added += 1
        return added

    async def _capture_algolia_template(self, page: Page):
        """
        Load the page and record the first Algolia search request
        (URL, headers, body) so it can be replayed with other offsets.
        """
        template_captured = asyncio.Event()

        def handle_request(request: Request):
            if template_captured.is_set():
                return
            if "algolia" not in request.url.lower() or request.method != "POST":
                return
            post_data = request.post_data
            if post_data and "offset=0" in post_data:
                self._algolia_url_pattern = request.url
                self._algolia_headers = dict(request.headers)
                self._base_request_body = post_data
                logger.info("Captured Algolia request template")
                template_captured.set()

        page.on("request", handle_request)
        page.on("response", lambda resp: asyncio.create_task(
            self._intercept_response(resp)
        ))

        response = await page.goto(
            self.start_url, wait_until="domcontentloaded", timeout=self.PAGE_LOAD_TIMEOUT
        )
        title = await page.title()
        status = response.status if response else None
        if status in (403, 429) or "security check" in title.lower():
            raise ScrapeBlockedError(
                f"Bayut blocked the request (HTTP {status}, page title: {title!r})"
            )
        if status and status >= 400:
            raise RuntimeError(f"Bayut returned HTTP {status} for {self.start_url}")

        try:
            await asyncio.wait_for(template_captured.wait(), timeout=15)
        except asyncio.TimeoutError:
            logger.warning("Template capture timed out")

        # Wait a bit more for any responses
        await page.wait_for_timeout(5000)

    async def _intercept_response(self, response):
        """Capture listings from initial page load responses."""
        try:
            if "algolia" not in response.url.lower():
                return
            
            content_type = response.headers.get("content-type", "")
            if "json" not in content_type.lower():
                return
            
            body = await response.text()
            if len(body) < 1000:
                return
            
            data = json.loads(body)
            if not isinstance(data, dict) or "results" not in data:
                return
            
            for result in data["results"]:
                self._add_listings(result.get("hits", []))
                        
        except Exception:
            pass

    async def _fetch_page(self, page: Page, offset: int) -> list[dict]:
        """
        Replay the captured Algolia request at a different offset, from the
        page's own context. Returns the raw (unfiltered) hits.
        """
        body = re.sub(r"\boffset=0\b", f"offset={offset}", self._base_request_body)
        # Algolia may take its app id / API key from headers rather than the URL
        headers = {
            k: v for k, v in self._algolia_headers.items()
            if k.lower() == "content-type" or k.lower().startswith("x-algolia-")
        }

        result = await page.evaluate(
            """async ({url, headers, body}) => {
                const r = await fetch(url, {method: 'POST', headers, body});
                return {status: r.status, text: await r.text()};
            }""",
            {"url": self._algolia_url_pattern, "headers": headers, "body": body},
        )
        if result["status"] != 200:
            raise RuntimeError(f"Algolia returned HTTP {result['status']} at offset {offset}")

        data = json.loads(result["text"])
        return [hit for r in data.get("results", []) for hit in r.get("hits", [])]

    def _is_valid_listing(self, hit: dict) -> bool:
        """Check if an Algolia hit is a valid property listing."""
        if not hit.get("price"):
            return False
        if hit.get("purpose") and hit.get("purpose") != "for-sale":
            return False
        return True

    async def _process_listings(self):
        """Process collected listings and upsert to DB."""
        logger.info(f"Processing {len(self.listings_data)} raw listings...")
        
        success_count = 0
        error_count = 0
        
        for raw in self.listings_data:
            external_id = str(raw.get("id", ""))
            if success_count >= self.max_listings:
                break

            try:
                parsed = self._parse_listing(raw)
                if parsed:
                    self.stats["listings_found"] += 1
                    self._upsert_listing(parsed)
                    success_count += 1
            except Exception as e:
                logger.warning(f"Failed to process listing {external_id}: {e}")
                error_count += 1
        
        logger.info(f"Processed: {success_count} success, {error_count} errors")

    def _parse_listing(self, raw: dict) -> Optional[dict[str, Any]]:
        """Map a raw Bayut Algolia hit to our DB schema."""
        try:
            external_id = str(raw.get("id", ""))
            if not external_id:
                return None

            # Price
            price = raw.get("price")
            if isinstance(price, float):
                price = int(price)

            # Area
            area = raw.get("area")
            if isinstance(area, str):
                area = self._clean_area(area)
            elif isinstance(area, (int, float)):
                area = float(area)

            # Bedrooms / Bathrooms
            rooms = raw.get("rooms", 0)
            baths = raw.get("baths", 0)
            if isinstance(rooms, str):
                rooms = self._clean_int(rooms) or 0
            if isinstance(baths, str):
                baths = self._clean_int(baths) or 0

            # Location
            geo = raw.get("geography", {})
            lat = geo.get("lat")
            lng = geo.get("lng")

            # Title
            title = raw.get("title", "")

            # URL
            slug = raw.get("slug", "")
            ref = raw.get("referenceNumber", "")
            listing_url = None
            if slug:
                listing_url = f"https://www.bayut.eg/en/property/{slug}/"
            elif ref:
                listing_url = f"https://www.bayut.eg/en/property/{ref}/"

            # Photos
            photos = raw.get("photoList", [])
            media_urls = [p.get("url", "") for p in photos if p.get("url")]

            # Description
            description_parts = [title] if title else []
            if raw.get("amenities"):
                description_parts.append(f"Amenities: {', '.join(raw['amenities'])}")
            description = "\n".join(description_parts)

            # District extraction
            district = None
            neighborhood = None
            location_name = ""
            
            location_array = raw.get("location", [])
            if isinstance(location_array, list):
                for loc in location_array:
                    if isinstance(loc, dict):
                        level = loc.get("level")
                        name = loc.get("name", "")
                        if level == 1:
                            location_name = name
                        elif level == 2:
                            district = normalize_district(name) or name
                            neighborhood = name
            
            # Fallback: search title for district
            if not district and title:
                for canonical, aliases in DISTRICT_ALIASES.items():
                    for alias in aliases:
                        if alias.lower() in title.lower():
                            district = canonical
                            break
                    if district:
                        break

            return {
                "external_id": external_id,
                "listing_url": listing_url,
                "title": title,
                "description": description,
                "price_egp": price,
                "area_sqm": area,
                "bedrooms": rooms if rooms > 0 else None,
                "bathrooms": baths if baths > 0 else None,
                "location": {
                    "district": district or neighborhood or "Alexandria",
                    "neighborhood": neighborhood or "",
                    "latitude": lat,
                    "longitude": lng,
                    "raw_address": location_name,
                },
                "contacts": [],
                "media": media_urls,
                "status": "active",
            }

        except Exception as e:
            logger.warning(f"Failed to parse listing: {e}")
            return None


async def scrape_all_districts(max_listings_per_district: int = 50):
    """
    Scrape multiple Alexandria districts from Bayut.
    Focus on the most popular districts.
    """
    priority_districts = [
        "Smouha",
        "Sidi Gaber", 
        "Glym",
        "San Stefano",
        "Kafr Abdou",
        "Loran",
        "Miami",
        "Montaza",
        "Agami",
        "Ibrahimeya",
    ]
    
    total_new = 0
    total_found = 0
    
    for district in priority_districts:
        logger.info(f"\n{'='*50}")
        logger.info(f"Scraping district: {district}")
        logger.info(f"{'='*50}")
        
        try:
            scraper = BayutAPIScraper(district=district, max_listings=max_listings_per_district)
            await scraper.run()
            
            total_found += scraper.stats["listings_found"]
            total_new += scraper.stats["new_listings"]
            
            logger.info(f"District {district}: Found={scraper.stats['listings_found']} New={scraper.stats['new_listings']}")
            
            # Small delay between districts
            await asyncio.sleep(2)
            
        except ScrapeBlockedError as e:
            logger.error(f"Stopping, remaining districts skipped: {e}")
            break
        except Exception as e:
            logger.error(f"Failed to scrape {district}: {e}")
            continue
    
    logger.info(f"\n{'='*50}")
    logger.info(f"TOTAL: Found={total_found} New={total_new}")
    logger.info(f"{'='*50}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bayut property scraper")
    parser.add_argument("--district", help="Specific district to scrape (e.g., Smouha)")
    parser.add_argument("--max-listings", type=int, default=100, help="Max listings to scrape")
    parser.add_argument("--all-districts", action="store_true", help="Scrape all major districts")
    args = parser.parse_args()
    
    if args.all_districts:
        asyncio.run(scrape_all_districts(max_listings_per_district=args.max_listings))
    else:
        scraper = BayutAPIScraper(district=args.district, max_listings=args.max_listings)
        asyncio.run(scraper.run())
