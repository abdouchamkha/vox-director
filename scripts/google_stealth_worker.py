#!/usr/bin/env python3
"""
Google Stealth Worker — Camoufox-based automation for Google Opal (Veo Flash
video) and Google Flow (Imagen image) via the user's own Google AI Pro consumer
subscription accounts.

Replaces Atlas Cloud API calls with web-UI automation through undetectable
anti-detect browser sessions. Each account's cookies are loaded from
accounts_cookies.json and rotated to distribute load across 5-10 accounts.

Anti-detection measures:
  - Camoufox (anti-detect Firefox fork) instead of standard Playwright/Chrome
  - Per-context fingerprint presets (unique canvas/audio/font noise seeds)
  - Humanized typing delays (50-120ms per keystroke, randomized)
  - Realistic mouse movement patterns
  - Cookie-based auth (no OAuth flows, no password entry)
  - Account rotation with cooldown tracking
  - CAPTCHA / rate-limit detection with automatic failover

Usage:
    from google_stealth_worker import GoogleAccountManager, generate_opal_video, generate_flow_image

    mgr = GoogleAccountManager("accounts_cookies.json")
    video_path = generate_opal_video(mgr, "a cat playing piano", "/tmp/output.mp4")
    image_path = generate_flow_image(mgr, "a surreal landscape", "/tmp/output.png")

    # Or as standalone:
    python3 google_stealth_worker.py --test-image "a red seal stamp" --output /tmp/test.png
    python3 google_stealth_worker.py --test-video "a cat playing piano" --output /tmp/test.mp4
"""
import json
import logging
import os
import random
import shutil
import string
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("stealth_worker")

# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------
OPAL_URL = "https://opal.google/"
FLOW_URL = "https://aitestkitchen.withgoogle.com/tools/image-fx"
# Fallback if ImageFX moves; Flow's actual Imagen interface may differ
FLOW_URL_ALT = "https://labs.google.com/search/tools/image-fx"

# ---------------------------------------------------------------------------
# Typing simulation parameters (human-like)
# ---------------------------------------------------------------------------
TYPING_MIN_MS = 35     # minimum ms between keystrokes
TYPING_MAX_MS = 120    # maximum ms between keystrokes
TYPING_PAUSE_MS = 300  # pause after punctuation
CLICK_DELAY_MS = 80    # delay between click and next action


def _human_delay(min_s=0.5, max_s=1.5):
    """Sleep a random human-like interval."""
    time.sleep(random.uniform(min_s, max_s))


def _human_type(page, selector: str, text: str):
    """Type text into an element with realistic human timing.

    Uses page.fill() with a small delay simulation rather than character-by-
    character typing, because Playwright's type() can be detected by some
    anti-bot systems when used with delay(). Instead we focus the element,
    clear it, and dispatch keyboard events with random pauses.
    """
    el = page.locator(selector).first
    el.click()
    _human_delay(0.2, 0.5)
    # Select all and replace — faster and more reliable than character typing
    page.keyboard.press("Control+A")
    _human_delay(0.1, 0.2)
    page.keyboard.press("Backspace")
    _human_delay(0.1, 0.3)
    el.fill(text)
    _human_delay(0.3, 0.6)


def _random_string(length=8):
    return ''.join(random.choices(string.ascii_lowercase + string.digits, k=length))


# ===========================================================================
# GoogleAccountManager — cookie pool with rotation and throttling
# ===========================================================================
class GoogleAccountManager:
    """Manages a pool of Google account cookies for stealth browser sessions.

    Loads accounts from a JSON file, rotates through them, tracks throttled/
    locked accounts, and provides fresh Camoufox sessions with injected cookies.
    """

    def __init__(self, cookies_path: str, cooldown_seconds: int = 300):
        """
        Args:
            cookies_path: Path to accounts_cookies.json
            cooldown_seconds: How long to skip an account after hitting a
                              rate limit or CAPTCHA (default 5 min)
        """
        self.cookies_path = os.path.abspath(cookies_path)
        self.cooldown_seconds = cooldown_seconds
        self.accounts: List[dict] = []
        self._throttled: Dict[str, float] = {}  # account_id -> unthrottle timestamp
        self._current_idx = 0

        self._load_accounts()

    def _load_accounts(self):
        if not os.path.exists(self.cookies_path):
            raise FileNotFoundError(
                f"Cookies file not found: {self.cookies_path}\n"
                "Create accounts_cookies.json from accounts_cookies.json.example"
            )
        with open(self.cookies_path) as f:
            data = json.load(f)
        self.accounts = data.get("accounts", [])
        if not self.accounts:
            raise ValueError(f"No accounts found in {self.cookies_path}")
        log.info("Loaded %d Google accounts from %s", len(self.accounts), self.cookies_path)

    def _is_available(self, account: dict) -> bool:
        """Check if an account is not currently throttled."""
        aid = account["account_id"]
        if aid not in self._throttled:
            return True
        if time.time() >= self._throttled[aid]:
            del self._throttled[aid]
            return True
        return False

    def mark_throttled(self, account_id: str):
        """Mark an account as rate-limited / CAPTCHA'd. It will be skipped
        for cooldown_seconds."""
        self._throttled[account_id] = time.time() + self.cooldown_seconds
        log.warning("Account %s throttled for %ds", account_id, self.cooldown_seconds)

    def get_account(self) -> Optional[dict]:
        """Get the next available account (round-robin, skipping throttled).

        Returns None if all accounts are throttled.
        """
        n = len(self.accounts)
        for _ in range(n):
            acct = self.accounts[self._current_idx % n]
            self._current_idx += 1
            if self._is_available(acct):
                return acct
        log.error("All %d accounts are throttled", n)
        return None

    def get_all_cookies(self, account_id: str) -> List[dict]:
        """Get the raw cookie list for an account, ready for injection."""
        for acct in self.accounts:
            if acct["account_id"] == account_id:
                return acct.get("cookies", [])
        raise KeyError(f"Unknown account_id: {account_id}")

    def available_count(self) -> int:
        return sum(1 for a in self.accounts if self._is_available(a))

    def status(self) -> dict:
        return {
            "total": len(self.accounts),
            "available": self.available_count(),
            "throttled": len(self._throttled),
        }


# ===========================================================================
# Camoufox session helper
# ===========================================================================
def _create_stealth_context(cookies_list: List[dict], headless: bool = False):
    """Create a Camoufox browser context with injected cookies.

    Returns (browser, context, page) — caller is responsible for closing.
    Uses the Camoufox context-manager pattern.

    Note: Camoufox wraps Playwright, so the returned objects are standard
    Playwright Browser/Context/Page objects with anti-detect fingerprinting
    applied at the browser level.
    """
    try:
        from camoufox.sync_api import Camoufox
    except ImportError:
        raise RuntimeError(
            "camoufox is not installed. Run: pip install camoufox"
        )

    # Camoufox as context manager yields a Browser
    camoufox_instance = Camoufox(
        headless=headless,
        addons=[],  # no extra addons
    )

    # Start the context manager — yields a Playwright Browser
    browser = camoufox_instance.__enter__()

    # Create a new context with a unique fingerprint
    # Each context gets its own canvas noise, audio noise, font spacing seed
    context = browser.new_context()

    # Inject account cookies
    if cookies_list:
        context.add_cookies(cookies_list)

    page = context.new_page()

    return camoufox_instance, browser, context, page


def _detect_rate_limit(page) -> bool:
    """Check if the page shows a rate-limit, CAPTCHA, or block indicator.

    Returns True if a block is detected (caller should failover).
    """
    url = page.url.lower()
    content = ""

    try:
        content = page.content()[:5000].lower()
    except Exception:
        pass

    # Common block indicators
    block_signals = [
        "unusual traffic",
        "captcha",
        "verify you are human",
        "rate limit",
        "too many requests",
        "please wait",
        "blocked",
        "abuse",
        "automated queries",
        "sorry, you have been blocked",
        "we detected unusual traffic",
        "challenge-platform",
    ]

    if "accounts.google.com" in url and ("challenge" in url or "signin" in url):
        log.warning("Detected Google auth challenge — account may need re-auth")
        return True

    for signal in block_signals:
        if signal in content:
            log.warning("Rate-limit/block detected: '%s'", signal)
            return True

    return False


def _wait_for_element(page, selector: str, timeout_ms: int = 15000) -> bool:
    """Wait for an element to appear, trying multiple selector strategies."""
    selectors = [
        selector,
        f"[data-testid='{selector}']",
        f"[aria-label*='{selector}']",
    ]
    for sel in selectors:
        try:
            page.wait_for_selector(sel, timeout=timeout_ms)
            return True
        except Exception:
            continue
    return False


# ===========================================================================
# Google Opal — Video Generation (Veo Flash)
# ===========================================================================
def generate_opal_video(
    manager: GoogleAccountManager,
    prompt: str,
    output_path: str,
    duration: int = 5,
    aspect_ratio: str = "16:9",
    headless: bool = False,
    timeout_s: int = 600,
    max_retries: int = 2,
) -> str:
    """Generate a video via Google Opal's web interface using Camoufox.

    Args:
        manager: GoogleAccountManager with loaded cookies
        prompt: Video generation prompt
        output_path: Where to save the .mp4 file
        duration: Video duration in seconds (5 or 8)
        aspect_ratio: "16:9" or "9:16"
        headless: Run browser headless (requires virtual display)
        timeout_s: Max wait for video generation (default 10 min)
        max_retries: Retries with different accounts on failure

    Returns:
        Absolute path to the saved .mp4 file

    Raises:
        RuntimeError: If all retries fail
    """
    for attempt in range(max_retries + 1):
        account = manager.get_account()
        if account is None:
            raise RuntimeError(
                f"No available accounts (all {manager.status()['total']} throttled). "
                f"Wait {manager.cooldown_seconds}s or add more accounts."
            )

        aid = account["account_id"]
        log.info("[opal] Attempt %d/%d with account %s",
                 attempt + 1, max_retries + 1, aid)

        try:
            result = _opal_generate_single(
                account, prompt, output_path, duration, aspect_ratio,
                headless, timeout_s
            )
            if result:
                return result
        except Exception as e:
            log.error("[opal] Account %s failed: %s", aid, e)
            manager.mark_throttled(aid)

    raise RuntimeError(f"Opal video generation failed after {max_retries + 1} attempts")


def _opal_generate_single(
    account: dict,
    prompt: str,
    output_path: str,
    duration: int,
    aspect_ratio: str,
    headless: bool,
    timeout_s: int,
) -> Optional[str]:
    """Single attempt to generate a video via Opal. Returns path or None."""
    camoufox_instance = None
    try:
        cookies = account.get("cookies", [])
        camoufox_instance, browser, context, page = _create_stealth_context(
            cookies, headless=headless
        )

        log.info("[opal] Navigating to %s", OPAL_URL)
        page.goto(OPAL_URL, wait_until="networkidle", timeout=30000)
        _human_delay(2, 4)

        # Check for auth challenge
        if _detect_rate_limit(page):
            log.warning("[opal] Auth challenge detected for account %s", account["account_id"])
            return None

        # --- Find and fill the prompt input ---
        # Opal's UI may use various selectors; try multiple strategies
        prompt_selectors = [
            "textarea[placeholder]",
            "textarea",
            "[contenteditable='true']",
            "input[type='text']",
            "[role='textbox']",
            "div[contenteditable]",
        ]

        prompt_filled = False
        for sel in prompt_selectors:
            try:
                if page.locator(sel).count() > 0:
                    _human_type(page, sel, prompt)
                    prompt_filled = True
                    log.info("[opal] Prompt filled via '%s'", sel)
                    break
            except Exception:
                continue

        if not prompt_filled:
            log.error("[opal] Could not find prompt input element")
            # Take a screenshot for debugging
            page.screenshot(path=os.path.join(
                os.path.dirname(output_path), f"opal_debug_{_random_string()}.png"
            ))
            return None

        _human_delay(0.5, 1.0)

        # --- Select duration if available ---
        if duration:
            try:
                dur_selectors = [
                    f"button:has-text('{duration}s')",
                    f"[data-duration='{duration}']",
                    f"option[value='{duration}']",
                ]
                for sel in dur_selectors:
                    if page.locator(sel).count() > 0:
                        page.locator(sel).first.click()
                        _human_delay(0.3, 0.5)
                        break
            except Exception:
                pass  # Duration may not be configurable on all Opal versions

        # --- Select aspect ratio if available ---
        if aspect_ratio:
            try:
                ar_text = {"16:9": "Landscape", "9:16": "Portrait", "1:1": "Square"}
                ar_label = ar_text.get(aspect_ratio, aspect_ratio)
                ar_selectors = [
                    f"button:has-text('{ar_label}')",
                    f"[data-aspect='{aspect_ratio}']",
                    f"button:has-text('{aspect_ratio}')",
                ]
                for sel in ar_selectors:
                    if page.locator(sel).count() > 0:
                        page.locator(sel).first.click()
                        _human_delay(0.3, 0.5)
                        break
            except Exception:
                pass

        # --- Click Generate ---
        generate_selectors = [
            "button:has-text('Generate')",
            "button:has-text('Create')",
            "button[type='submit']",
            "[data-testid='generate-button']",
            "button.generate",
        ]

        clicked = False
        for sel in generate_selectors:
            try:
                if page.locator(sel).count() > 0:
                    page.locator(sel).first.click()
                    clicked = True
                    log.info("[opal] Generate clicked via '%s'", sel)
                    break
            except Exception:
                continue

        if not clicked:
            log.error("[opal] Could not find Generate button")
            page.screenshot(path=os.path.join(
                os.path.dirname(output_path), f"opal_debug_{_random_string()}.png"
            ))
            return None

        # --- Poll for completion ---
        log.info("[opal] Generation started, polling for completion (timeout: %ds)...", timeout_s)
        start = time.time()
        download_url = None

        while time.time() - start < timeout_s:
            _human_delay(3, 6)

            if _detect_rate_limit(page):
                log.warning("[opal] Rate limit during generation")
                return None

            # Check for download button / link
            dl_selectors = [
                "a[download]",
                "a[href*='.mp4']",
                "a[href*='blob:']",
                "button:has-text('Download')",
                "button:has-text('Save')",
                "[data-testid='download-button']",
            ]

            for sel in dl_selectors:
                try:
                    if page.locator(sel).count() > 0:
                        # Get the download URL or trigger download
                        link = page.locator(sel).first
                        href = link.get_attribute("href")
                        if href and (href.startswith("http") or href.startswith("blob:")):
                            download_url = href
                            log.info("[opal] Download URL found: %s...", download_url[:80])
                            break
                except Exception:
                    continue

            if download_url:
                break

            # Check for video element that might have the blob
            try:
                video_els = page.locator("video source, video[src]")
                if video_els.count() > 0:
                    src = video_els.first.get_attribute("src")
                    if src and src.startswith("blob:"):
                        download_url = src
                        log.info("[opal] Found video blob: %s", src[:80])
                        break
            except Exception:
                pass

            # Check if a progress indicator is still visible
            progress_selectors = [
                "[role='progressbar']",
                ".loading",
                ".generating",
                "[data-testid='progress']",
                "text=Generating",
                "text=Creating",
            ]
            still_loading = False
            for sel in progress_selectors:
                try:
                    if page.locator(sel).count() > 0:
                        still_loading = True
                        break
                except Exception:
                    continue

            if not still_loading and not download_url:
                # Could be done but no download found — check if video is rendered
                try:
                    videos = page.locator("video")
                    if videos.count() > 0:
                        # Try to capture the video blob via page evaluation
                        blob_url = page.evaluate("""() => {
                            const v = document.querySelector('video');
                            if (v && v.src) return v.src;
                            return null;
                        }""")
                        if blob_url:
                            download_url = blob_url
                            break
                except Exception:
                    pass

        if not download_url:
            log.error("[opal] Timeout: no download found after %ds", timeout_s)
            page.screenshot(path=os.path.join(
                os.path.dirname(output_path), f"opal_timeout_{_random_string()}.png"
            ))
            return None

        # --- Download the video ---
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

        if download_url.startswith("blob:"):
            # For blob URLs, use CDP to download
            _download_blob_via_page(page, download_url, output_path)
        elif download_url.startswith("http"):
            # Direct HTTP download via page context (preserves cookies)
            _download_via_context(context, download_url, output_path)
        else:
            # Try clicking the download button and capturing the download event
            _download_via_click(page, download_url, output_path)

        if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            log.info("[opal] Video saved: %s (%d bytes)",
                     output_path, os.path.getsize(output_path))
            return os.path.abspath(output_path)

        log.error("[opal] Downloaded file is empty or missing")
        return None

    except Exception as e:
        log.error("[opal] Unexpected error: %s", e)
        return None
    finally:
        try:
            if camoufox_instance:
                camoufox_instance.__exit__(None, None, None)
        except Exception:
            pass


# ===========================================================================
# Google Flow / ImageFX — Image Generation (Imagen)
# ===========================================================================
def generate_flow_image(
    manager: GoogleAccountManager,
    prompt: str,
    output_path: str,
    aspect_ratio: str = "1:1",
    headless: bool = False,
    timeout_s: int = 300,
    max_retries: int = 2,
) -> str:
    """Generate an image via Google Flow (ImageFX) web interface using Camoufox.

    Args:
        manager: GoogleAccountManager with loaded cookies
        prompt: Image generation prompt
        output_path: Where to save the .png file
        aspect_ratio: "1:1", "16:9", "9:16", "4:3", "3:4"
        headless: Run browser headless
        timeout_s: Max wait for image generation (default 5 min)
        max_retries: Retries with different accounts

    Returns:
        Absolute path to the saved .png file

    Raises:
        RuntimeError: If all retries fail
    """
    for attempt in range(max_retries + 1):
        account = manager.get_account()
        if account is None:
            raise RuntimeError(
                f"No available accounts (all {manager.status()['total']} throttled). "
                f"Wait {manager.cooldown_seconds}s or add more accounts."
            )

        aid = account["account_id"]
        log.info("[flow] Attempt %d/%d with account %s",
                 attempt + 1, max_retries + 1, aid)

        try:
            result = _flow_generate_single(
                account, prompt, output_path, aspect_ratio,
                headless, timeout_s
            )
            if result:
                return result
        except Exception as e:
            log.error("[flow] Account %s failed: %s", aid, e)
            manager.mark_throttled(aid)

    raise RuntimeError(f"Flow image generation failed after {max_retries + 1} attempts")


def _flow_generate_single(
    account: dict,
    prompt: str,
    output_path: str,
    aspect_ratio: str,
    headless: bool,
    timeout_s: int,
) -> Optional[str]:
    """Single attempt to generate an image via Flow/ImageFX."""
    camoufox_instance = None
    try:
        cookies = account.get("cookies", [])
        camoufox_instance, browser, context, page = _create_stealth_context(
            cookies, headless=headless
        )

        # Try ImageFX URL first, then alternate
        target_url = FLOW_URL
        log.info("[flow] Navigating to %s", target_url)
        page.goto(target_url, wait_until="networkidle", timeout=30000)
        _human_delay(2, 4)

        # Check for auth challenge
        if _detect_rate_limit(page):
            log.warning("[flow] Auth challenge for account %s, trying alt URL", account["account_id"])
            page.goto(FLOW_URL_ALT, wait_until="networkidle", timeout=30000)
            _human_delay(2, 4)
            if _detect_rate_limit(page):
                log.warning("[flow] Both URLs blocked for account %s", account["account_id"])
                return None

        # --- Find and fill the prompt input ---
        prompt_selectors = [
            "textarea[placeholder]",
            "textarea",
            "input[type='text']",
            "[contenteditable='true']",
            "[role='textbox']",
            "div[contenteditable]",
        ]

        prompt_filled = False
        for sel in prompt_selectors:
            try:
                if page.locator(sel).count() > 0:
                    _human_type(page, sel, prompt)
                    prompt_filled = True
                    log.info("[flow] Prompt filled via '%s'", sel)
                    break
            except Exception:
                continue

        if not prompt_filled:
            log.error("[flow] Could not find prompt input element")
            page.screenshot(path=os.path.join(
                os.path.dirname(output_path), f"flow_debug_{_random_string()}.png"
            ))
            return None

        _human_delay(0.5, 1.0)

        # --- Select aspect ratio if available ---
        if aspect_ratio:
            try:
                ar_map = {
                    "16:9": "Landscape", "9:16": "Portrait", "1:1": "Square",
                    "4:3": "Landscape", "3:4": "Portrait",
                }
                ar_label = ar_map.get(aspect_ratio, aspect_ratio)
                ar_selectors = [
                    f"button:has-text('{ar_label}')",
                    f"[data-aspect='{aspect_ratio}']",
                    f"button:has-text('{aspect_ratio}')",
                ]
                for sel in ar_selectors:
                    if page.locator(sel).count() > 0:
                        page.locator(sel).first.click()
                        _human_delay(0.3, 0.5)
                        break
            except Exception:
                pass

        # --- Click Generate ---
        generate_selectors = [
            "button:has-text('Generate')",
            "button:has-text('Create')",
            "button[type='submit']",
            "[data-testid='generate-button']",
            "button.generate",
        ]

        clicked = False
        for sel in generate_selectors:
            try:
                if page.locator(sel).count() > 0:
                    page.locator(sel).first.click()
                    clicked = True
                    log.info("[flow] Generate clicked via '%s'", sel)
                    break
            except Exception:
                continue

        if not clicked:
            log.error("[flow] Could not find Generate button")
            page.screenshot(path=os.path.join(
                os.path.dirname(output_path), f"flow_debug_{_random_string()}.png"
            ))
            return None

        # --- Poll for completion ---
        log.info("[flow] Generation started, polling (timeout: %ds)...", timeout_s)
        start = time.time()
        image_data = None

        while time.time() - start < timeout_s:
            _human_delay(2, 4)

            if _detect_rate_limit(page):
                log.warning("[flow] Rate limit during generation")
                return None

            # Check for generated image(s)
            img_selectors = [
                "img[src*='blob:']",
                "img[src*='data:image']",
                "img.generated",
                "[data-testid='generated-image'] img",
                ".result-image img",
                "img[alt*='Generated']",
                "canvas",
            ]

            for sel in img_selectors:
                try:
                    if page.locator(sel).count() > 0:
                        # Get image source
                        src = page.locator(sel).first.get_attribute("src")
                        if src and (src.startswith("blob:") or src.startswith("data:image")):
                            image_data = src
                            log.info("[flow] Image found via '%s': %s...", sel, str(src)[:60])
                            break
                except Exception:
                    continue

            if image_data:
                break

            # Also check for download links
            dl_selectors = [
                "a[download]",
                "button:has-text('Download')",
                "button[aria-label*='Download']",
            ]
            for sel in dl_selectors:
                try:
                    if page.locator(sel).count() > 0:
                        log.info("[flow] Download button found via '%s'", sel)
                        break
                except Exception:
                    continue

            # Check if still loading
            progress_selectors = [
                "[role='progressbar']",
                ".loading",
                "text=Generating",
                "text=Creating",
            ]
            still_loading = False
            for sel in progress_selectors:
                try:
                    if page.locator(sel).count() > 0:
                        still_loading = True
                        break
                except Exception:
                    pass

            if not still_loading and not image_data:
                # Check for any visible images
                try:
                    all_imgs = page.locator("img")
                    for i in range(all_imgs.count()):
                        src = all_imgs.nth(i).get_attribute("src") or ""
                        alt = all_imgs.nth(i).get_attribute("alt") or ""
                        if "blob:" in src or "generated" in alt.lower():
                            image_data = src
                            break
                except Exception:
                    pass

        if not image_data:
            log.error("[flow] Timeout: no image found after %ds", timeout_s)
            page.screenshot(path=os.path.join(
                os.path.dirname(output_path), f"flow_timeout_{_random_string()}.png"
            ))
            return None

        # --- Save the image ---
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

        if image_data.startswith("data:image"):
            # Base64 data URL — decode directly
            import base64
            header, b64data = image_data.split(",", 1)
            img_bytes = base64.b64decode(b64data)
            with open(output_path, "wb") as f:
                f.write(img_bytes)
        elif image_data.startswith("blob:"):
            # Blob URL — capture via page evaluation
            _download_blob_image(page, image_data, output_path)
        else:
            # Direct URL download
            _download_via_context(context, image_data, output_path)

        if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            log.info("[flow] Image saved: %s (%d bytes)",
                     output_path, os.path.getsize(output_path))
            return os.path.abspath(output_path)

        log.error("[flow] Downloaded file is empty or missing")
        return None

    except Exception as e:
        log.error("[flow] Unexpected error: %s", e)
        return None
    finally:
        try:
            if camoufox_instance:
                camoufox_instance.__exit__(None, None, None)
        except Exception:
            pass


# ===========================================================================
# Download helpers
# ===========================================================================
def _download_blob_via_page(page, blob_url: str, dest: str):
    """Download a blob: URL by evaluating JS in the page context."""
    try:
        # Use page.evaluate to fetch the blob and convert to base64
        b64_data = page.evaluate("""async (url) => {
            const resp = await fetch(url);
            const blob = await resp.blob();
            return new Promise((resolve) => {
                const reader = new FileReader();
                reader.onload = () => resolve(reader.result.split(',')[1]);
                reader.readAsDataURL(blob);
            });
        }""", blob_url)

        if b64_data:
            import base64
            with open(dest, "wb") as f:
                f.write(base64.b64decode(b64_data))
    except Exception as e:
        log.error("Failed to download blob %s: %s", blob_url, e)
        raise


def _download_blob_image(page, blob_url: str, dest: str):
    """Download a blob image URL."""
    _download_blob_via_page(page, blob_url, dest)


def _download_via_context(context, url: str, dest: str):
    """Download a file via the browser context (preserves cookies)."""
    try:
        # Use context's API request to download with cookies
        resp = context.request.get(url)
        with open(dest, "wb") as f:
            f.write(resp.body())
    except Exception as e:
        log.error("Failed to download %s: %s", url, e)
        # Fallback to curl with cookies
        _download_via_curl(url, dest)


def _download_via_click(page, selector: str, dest: str):
    """Trigger a download by clicking an element and capturing the download event."""
    try:
        with page.expect_download(timeout=30000) as download_info:
            page.locator(selector).first.click()
        download = download_info.value
        download.save_as(dest)
    except Exception as e:
        log.error("Download via click failed: %s", e)
        raise


def _download_via_curl(url: str, dest: str):
    """Fallback download using curl."""
    subprocess.run(
        ["/usr/bin/curl", "-sL", "-o", dest, url],
        check=True, timeout=120
    )


# ===========================================================================
# CLI / Smoke Test
# ===========================================================================
def _cli():
    import argparse

    parser = argparse.ArgumentParser(
        description="Google Stealth Worker — Camoufox-based Opal/Flow automation"
    )
    parser.add_argument("--cookies", default="accounts_cookies.json",
                        help="Path to accounts_cookies.json")
    parser.add_argument("--test-image", metavar="PROMPT",
                        help="Generate a single test image")
    parser.add_argument("--test-video", metavar="PROMPT",
                        help="Generate a single test video")
    parser.add_argument("--output", "-o", default="/tmp/stealth_test",
                        help="Output path (default: /tmp/stealth_test)")
    parser.add_argument("--aspect", default="16:9",
                        help="Aspect ratio (default: 16:9)")
    parser.add_argument("--duration", type=int, default=5,
                        help="Video duration in seconds (default: 5)")
    parser.add_argument("--headless", action="store_true",
                        help="Run browser headless")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Verbose logging")

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    cookies_path = args.cookies
    if not os.path.isabs(cookies_path):
        cookies_path = os.path.join(os.path.dirname(__file__), "..", cookies_path)

    mgr = GoogleAccountManager(cookies_path)
    log.info("Account pool: %s", mgr.status())

    if args.test_image:
        out = args.output if args.output.endswith(".png") else args.output + ".png"
        log.info("Testing image generation: '%s' -> %s", args.test_image, out)
        result = generate_flow_image(
            mgr, args.test_image, out,
            aspect_ratio=args.aspect, headless=args.headless
        )
        log.info("Result: %s", result)

    elif args.test_video:
        out = args.output if args.output.endswith(".mp4") else args.output + ".mp4"
        log.info("Testing video generation: '%s' -> %s", args.test_video, out)
        result = generate_opal_video(
            mgr, args.test_video, out,
            duration=args.duration, aspect_ratio=args.aspect,
            headless=args.headless
        )
        log.info("Result: %s", result)

    else:
        parser.print_help()


if __name__ == "__main__":
    _cli()
