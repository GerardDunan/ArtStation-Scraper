import asyncio
import json
import os
from playwright.async_api import async_playwright

START_URL = "https://www.artstation.com/search/artists?sort_by=followers&skill_ids_include=19,20,22,25,42&countries_include=US"
JSON_PATH = "artstation_artists.json"

# Updated selector to support both List view (artist-view-list-item) and Grid view (artist-view-card)
PROFILE_LINK_SELECTOR = "artist-view-list-item .artists-list-name > a:not(.pro-badge), artist-view-card a.hover-card-avatar"


def load_existing_urls():
    """Load already-saved profile URLs from JSON file."""
    if not os.path.exists(JSON_PATH):
        return set(), []
    
    try:
        with open(JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            urls = data if isinstance(data, list) else []
    except Exception:
        urls = []
    
    return set(urls), urls


def save_url_immediately(url):
    """Append a single URL to JSON file immediately after discovery."""
    existing_set, existing_list = load_existing_urls()
    
    if url not in existing_set:
        existing_list.append(url)
        with open(JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(existing_list, f, ensure_ascii=False, indent=2)
        return True
    return False


async def extract_new_profiles(page, known_urls):
    """Extract any new profile URLs visible on the page."""
    elements = await page.query_selector_all(PROFILE_LINK_SELECTOR)
    new_count = 0
    
    for el in elements:
        href = await el.get_attribute("href")
        if not href:
            continue
        
        # Normalize URL
        if href.startswith("/"):
            profile_url = "https://www.artstation.com" + href
        else:
            profile_url = href
            
        # Filter out non-profile URLs (like /subscribe, /search, etc.)
        if "/subscribe" in profile_url or "/search" in profile_url:
            continue
        
        # Save immediately if new
        if profile_url not in known_urls:
            if save_url_immediately(profile_url):
                known_urls.add(profile_url)
                new_count += 1
                print(f"✓ New profile saved: {profile_url}")
    
    return new_count


async def scroll_and_wait(page):
    """Scroll to bottom and wait for new content to load."""
    # Force heavy scroll event sequence
    # 1. Scroll to absolute bottom
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await page.wait_for_timeout(1000)
    
    # 2. Scroll up a significant amount to trigger 'in-view' observers
    await page.evaluate("window.scrollBy(0, -2000)")
    await page.wait_for_timeout(500)
    
    # 3. Scroll back down to bottom
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await page.wait_for_timeout(2000)
    
    # 4. Try clicking the "Load More" button if it exists (sometimes it switches from scroll to button)
    try:
        load_more = await page.query_selector("button.load-more-btn, .infinite-scroll-component button")
        if load_more and await load_more.is_visible():
            print("  > Found 'Load More' button, clicking...")
            await load_more.click()
            await page.wait_for_timeout(2000)
    except:
        pass


async def cleanup_dom(page):
    """Remove old list items to free up memory, keeping only the last 300."""
    try:
        # Check count first
        count = await page.evaluate(f"document.querySelectorAll('{PROFILE_LINK_SELECTOR}').length")
        if count > 500:
            print(f"  [cleanup] Removing {count - 300} old items to free memory...")
            await page.evaluate(f"""
                const items = document.querySelectorAll('artist-view-list-item, artist-view-card');
                const removeCount = items.length - 300;
                for (let i = 0; i < removeCount; i++) {{
                    items[i].remove();
                }}
            """)
            return True
    except Exception as e:
        print(f"  [cleanup] Warning: {e}")
    return False

async def main():
    existing_set, existing_list = load_existing_urls()
    print(f"Starting with {len(existing_list)} existing profile URLs")
    
    async with async_playwright() as p:
        print("Launching browser... (Please solve any Cloudflare CAPTCHA if it appears)")
        browser = await p.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
        )
        page = await context.new_page()
        
        # Add init script to mask webdriver
        await page.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            })
        """)
        
        # BLOCK HEAVY RESOURCES to prevent memory leaks and speed up scrolling
        await page.route("**/*", lambda route: route.abort() 
            if route.request.resource_type in ["image", "media", "font", "stylesheet"] 
            else route.continue_())

        print(f"Navigating to: {START_URL}")
        try:
            await page.goto(START_URL, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_load_state("networkidle", timeout=60000)
        except Exception as e:
            print(f"Navigation warning: {e}")
            
        # Wait for artist cards to load - Increased timeout for manual CAPTCHA solving
        try:
            await page.wait_for_selector(PROFILE_LINK_SELECTOR, timeout=60000)
        except Exception as e:
            print("Timeout waiting for artist cards. Cloudflare might be blocking access.")
            await page.screenshot(path="error_screenshot.png")
            raise e
        
        # Extract initial batch
        await extract_new_profiles(page, existing_set)
        
        # Track when to stop scrolling
        last_card_count = 0
        no_change_rounds = 0
        max_no_change = 500  # Increased to 20 to fight hard blocks (approx 60-80s of trying)
        
        print("\nStarting infinite scroll extraction...")
        
        while True:
            # Scroll down
            await scroll_and_wait(page)
            
            # Count current cards on page
            # Re-query elements to ensure we have fresh handles
            current_cards = await page.query_selector_all(PROFILE_LINK_SELECTOR)
            current_count = len(current_cards)
            
            # Check if DOM is getting too heavy (> 1500 elements)
            # ArtStation might be unmounting elements or browser might be lagging
            if current_count > 500:
                await cleanup_dom(page)
            
            # Extract any new profiles
            new_profiles = await extract_new_profiles(page, existing_set)
            
            print(f"Cards on page: {current_count} | Total saved: {len(existing_set)}")
            
            # Check if we're getting new content
            if current_count == last_card_count:
                no_change_rounds += 1
                print(f"⚠ No new cards loaded ({no_change_rounds}/{max_no_change})")
                
                # Debugging info
                if no_change_rounds == 1:
                    print("  [DEBUG] Page height:", await page.evaluate("document.body.scrollHeight"))
                    print("  [DEBUG] Scroll Y:", await page.evaluate("window.scrollY"))
                    print("  [DEBUG] Loading spinner visible:", await page.is_visible(".infinite-scroll-component .spinner"))
                
                # Progressive recovery strategy
                if no_change_rounds > 3:
                     print("  > Attempting recovery scroll (Up/Down)...")
                     # Scroll up significantly to trigger 'view' events
                     await page.evaluate("window.scrollTo(0, document.body.scrollHeight - 3000)")
                     await page.wait_for_timeout(1000)
                     await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                     await page.wait_for_timeout(2000)
                
                # Force refresh elements list if stuck for a while
                if no_change_rounds == 10:
                    print("  [DEBUG] Attempting hard jiggle (top/bottom)")
                    await page.evaluate("window.scrollTo(0, 0)")
                    await page.wait_for_timeout(1000)
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")

                if no_change_rounds >= max_no_change:
                    print("Max no-change rounds reached. Stopping.")
                    # Take screenshot of stuck state
                    await page.screenshot(path="stuck_state.png")
                    print("  [DEBUG] Saved screenshot to stuck_state.png")
                    break
            else:
                if no_change_rounds > 0:
                    print(f"  [DEBUG] Recovered! Found new cards after {no_change_rounds} retries.")
                no_change_rounds = 0
            
            last_card_count = current_count
        
        await browser.close()
    
    print(f"\n{'='*50}")
    print(f"Extraction complete!")
    print(f"Total profile URLs collected: {len(existing_set)}")
    print(f"Saved to: {JSON_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
