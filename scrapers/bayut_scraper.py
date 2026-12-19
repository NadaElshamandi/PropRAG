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
from typing import Any, Optional

from playwright.async_api import Browser, BrowserContext, Page, Request, Route

from scrapers.base_scraper import BaseScraper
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
        self._current_offset = 0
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

            # Phase 1: Load page and capture the Algolia request template
            logger.info(f"Phase 1: Loading {self.start_url}")
            await self._capture_algolia_template(page)
            
            if not self._base_request_body:
                logger.error("Failed to capture Algolia request template")
                await browser.close()
                return
            
            logger.info(f"Captured Algolia template. Starting pagination...")
            
            # Phase 2: Fetch paginated results
            page_num = 0
            while len(self.listings_data) < self.max_listings and page_num < self.MAX_PAGES:
                offset = page_num * self.HITS_PER_PAGE
                logger.info(f"Fetching page {page_num + 1} (offset={offset})...")
                
                listings = await self._fetch_page(page, offset)
                if not listings:
                    logger.info(f"No more listings at offset {offset}")
                    break
                
                # Filter and add new listings
                new_count = 0
                for hit in listings:
                    if self._is_valid_listing(hit):
                        self.listings_data.append(hit)
                        new_count += 1
                
                logger.info(f"Page {page_num + 1}: Got {len(listings)} listings, {new_count} valid")
                
                if len(listings) < self.HITS_PER_PAGE:
                    # Last page
                    logger.info("Reached last page")
                    break
                
                page_num += 1
                await asyncio.sleep(self.REQUEST_DELAY / 1000)

            logger.info(f"Total listings collected: {len(self.listings_data)}")

            # Phase 3: Process and upsert
            await self._process_listings()
            
            await browser.close()

    async def _capture_algolia_template(self, page: Page):
        """
        Load the page and intercept the first Algolia request to capture
        the request template (URL, headers, body).
        """
        template_captured = asyncio.Event()
        
        async def handle_route(route: Route, request: Request):
            if "algolia" in request.url.lower() and request.method == "POST":
                try:
                    post_data = request.post_data
                    if post_data and "offset=0" in post_data:
                        # Capture template
                        self._algolia_url_pattern = request.url
                        self._algolia_headers = dict(request.headers)
                        self._base_request_body = post_data
                        logger.info("Captured Algolia request template")
                        template_captured.set()
                except Exception as e:
                    logger.warning(f"Error capturing template: {e}")
            
            await route.continue_()
        
        # Intercept all requests
        await page.route("**/*", handle_route)
        
        # Also capture responses for initial page load
        page.on("response", lambda resp: asyncio.create_task(
            self._intercept_response(resp)
        ))
        
        # Navigate
        await page.goto(self.start_url, wait_until="domcontentloaded", timeout=self.PAGE_LOAD_TIMEOUT)
        
        # Wait for template capture or timeout
        try:
            await asyncio.wait_for(template_captured.wait(), timeout=15)
        except asyncio.TimeoutError:
            logger.warning("Template capture timed out, trying fallback...")
        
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
                hits = result.get("hits", [])
                for hit in hits:
                    if self._is_valid_listing(hit):
                        self.listings_data.append(hit)
                        
        except Exception:
            pass

    async def _fetch_page(self, page: Page, offset: int) -> list[dict]:
        """
        Fetch a specific page by modifying the Algolia request offset.
        Uses page.evaluate() to make the request via browser context.
        """
        try:
            if not self._base_request_body:
                return []
            
            # Modify the request body to change offset
            modified_body = self._base_request_body.replace(
                "offset=0", f"offset={offset}"
            )
            
            # Make the request via browser fetch API
            script = f"""
            async () => {{
                const response = await fetch('{self._algolia_url_pattern}', {{
                    method: 'POST',
                    headers: {{
                        'Content-Type': 'application/json',
                        'Accept': 'application/json'
                    }},
                    body: '{modified_body}'
                }});
                return await response.text();
            }}
            """
            
            result = await page.evaluate(script)
            
            if not result or len(result) < 100:
                return []
            
            data = json.loads(result)
            listings = []
            
            if isinstance(data, dict) and "results" in data:
                for result in data["results"]:
                    hits = result.get("hits", [])
                    for hit in hits:
                        if self._is_valid_listing(hit):
                            listings.append(hit)
            
            return listings
            
        except Exception as e:
            logger.warning(f"Error fetching page at offset {offset}: {e}")
            return []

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
        
        processed_ids = set()
        success_count = 0
        error_count = 0
        
        for raw in self.listings_data:
            external_id = str(raw.get("id", ""))
            if not external_id or external_id in processed_ids:
                continue
            processed_ids.add(external_id)
            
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bayut property scraper")
    parser.add_argument("--district", help="Specific district to scrape (e.g., Smouha)")
    parser.add_argument("--max-listings", type=int, default=100, help="Max listings to scrape")
    args = parser.parse_args()
    
    scraper = BayutAPIScraper(district=args.district, max_listings=args.max_listings)
    asyncio.run(scraper.run())
