#!/usr/bin/env python3
"""
Test script for the Google Stealth Worker.

Verifies the full pipeline integration before running batch production:
  1. Loads and validates accounts_cookies.json
  2. Checks Camoufox is installed and functional
  3. Tests a single image generation via Flow
  4. Tests a single video generation via Opal
  5. Verifies output files are valid and non-empty
  6. Tests the Provider integration (google_stealth provider)

Usage:
  python3 test_stealth_worker.py                           # validate setup only
  python3 test_stealth_worker.py --image "a red seal"      # test image generation
  python3 test_stealth_worker.py --video "a cat playing piano"  # test video generation
  python3 test_stealth_worker.py --full                    # test everything
"""
import json
import logging
import os
import sys
import time

# Add scripts/ to path for imports
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(SCRIPT_DIR, ".."))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("test_stealth")

PASS = "\033[92m✓ PASS\033[0m"
FAIL = "\033[91m✗ FAIL\033[0m"
WARN = "\033[93m⚠ WARN\033[0m"
SKIP = "\033[94m○ SKIP\033[0m"

results = []


def check(name, ok, detail=""):
    status = PASS if ok else FAIL
    results.append((name, ok))
    suffix = f" ({detail})" if detail else ""
    print(f"  {status} {name}{suffix}")
    return ok


# ======================================================================
# Test 1: Camoufox installation
# ======================================================================
def test_camoufox_installed():
    print("\n[1] Camoufox installation")
    try:
        import camoufox
        from camoufox.sync_api import Camoufox
        check("camoufox module importable", True, f"v{camoufox.__version__}")
    except ImportError as e:
        check("camoufox module importable", False, str(e))
        return False

    try:
        from playwright.sync_api import sync_playwright
        check("playwright dependency available", True)
    except ImportError as e:
        check("playwright dependency available", False, str(e))
        return False

    return True


# ======================================================================
# Test 2: accounts_cookies.json
# ======================================================================
def test_cookies_file(cookies_path):
    print(f"\n[2] Cookies file: {cookies_path}")
    if not os.path.exists(cookies_path):
        check("cookies file exists", False, f"not found: {cookies_path}")
        return False

    try:
        with open(cookies_path) as f:
            data = json.load(f)
        check("cookies file is valid JSON", True)
    except json.JSONDecodeError as e:
        check("cookies file is valid JSON", False, str(e))
        return False

    accounts = data.get("accounts", [])
    check("has 'accounts' array", bool(accounts), f"{len(accounts)} accounts")

    if not accounts:
        return False

    # Validate first account structure
    acct = accounts[0]
    check("account has 'account_id'", "account_id" in acct)
    check("account has 'cookies'", "cookies" in acct and isinstance(acct["cookies"], list))

    if acct.get("cookies"):
        cookie_names = [c.get("name") for c in acct["cookies"]]
        has_psid = any("PSID" in n for n in cookie_names if n)
        check("cookies include __Secure-1PSID (auth)", has_psid,
              f"found: {cookie_names[:5]}...")

    # Check for minimum accounts
    check("has >= 2 accounts (recommended 5-10)", len(accounts) >= 2,
          f"only {len(accounts)}")

    return True


# ======================================================================
# Test 3: AccountManager initialization
# ======================================================================
def test_account_manager(cookies_path):
    print("\n[3] AccountManager")
    try:
        from google_stealth_worker import GoogleAccountManager
        mgr = GoogleAccountManager(cookies_path)
        status = mgr.status()
        check("manager initialized", True)
        check("accounts loaded", status["total"] > 0, f"{status['total']} total")
        check("accounts available", status["available"] > 0, f"{status['available']} available")

        # Test rotation
        acct1 = mgr.get_account()
        acct2 = mgr.get_account()
        if acct1 and acct2:
            check("rotation gives different accounts",
                  acct1["account_id"] != acct2["account_id"],
                  f"{acct1['account_id']} -> {acct2['account_id']}")
        else:
            check("rotation gives different accounts", False, "not enough accounts")

        # Test throttling
        mgr.mark_throttled(acct1["account_id"])
        status_after = mgr.status()
        check("throttle reduces available count",
              status_after["available"] < status["available"])

        return True
    except Exception as e:
        check("manager initialization", False, str(e))
        return False


# ======================================================================
# Test 4: Provider integration
# ======================================================================
def test_provider_integration():
    print("\n[4] Provider integration")
    try:
        from provider import get_provider, _REGISTRY

        # Check google_stealth is registered
        check("google_stealth in registry",
              "google_stealth" in _REGISTRY,
              f"available: {list(_REGISTRY)}")

        # Check lazy import works
        try:
            import google_stealth_provider
            check("google_stealth_provider imports cleanly", True)
        except Exception as e:
            check("google_stealth_provider imports cleanly", False, str(e))

        # Verify the provider class hierarchy
        from google_stealth_provider import GoogleStealthProvider
        from provider import Provider
        check("GoogleStealthProvider extends Provider",
              issubclass(GoogleStealthProvider, Provider))

        return True
    except Exception as e:
        check("provider integration", False, str(e))
        return False


# ======================================================================
# Test 5: GoogleStealthProvider instantiation
# ======================================================================
def test_provider_instantiation(cookies_path):
    print("\n[5] Provider instantiation")
    try:
        os.environ["GOOGLE_COOKIES_PATH"] = os.path.abspath(cookies_path)
        from provider import get_provider

        prov = get_provider("google_stealth")
        check("get_provider('google_stealth') works", True, f"type={type(prov).__name__}")

        # Check interface methods exist
        methods = ["submit_image", "submit_video", "submit_audio",
                    "remove_bg", "get_status", "upload", "download"]
        for m in methods:
            check(f"has {m}()", hasattr(prov, m) and callable(getattr(prov, m)))

        return True
    except Exception as e:
        check("provider instantiation", False, str(e))
        return False


# ======================================================================
# Test 6: Image generation (optional)
# ======================================================================
def test_image_generation(cookies_path, prompt="a tiny red seal stamp on white paper, minimalist"):
    print(f"\n[6] Image generation: '{prompt[:50]}...'")
    try:
        from google_stealth_worker import GoogleAccountManager, generate_flow_image

        mgr = GoogleAccountManager(cookies_path)
        out = "/tmp/stealth_test_image.png"

        t0 = time.time()
        result = generate_flow_image(mgr, prompt, out, headless=False, timeout_s=180)
        elapsed = time.time() - t0

        if result and os.path.exists(result):
            size = os.path.getsize(result)
            check("image file created", True, f"{result} ({size} bytes, {elapsed:.1f}s)")
            check("image file is non-empty", size > 1000, f"{size} bytes")
            # Quick sanity: check PNG header
            with open(result, "rb") as f:
                header = f.read(8)
            check("file has PNG header", header[:4] == b'\x89PNG',
                  f"header: {header[:4].hex()}")
            return True
        else:
            check("image generation returned result", False,
                  f"result={result}, elapsed={elapsed:.1f}s")
            return False

    except Exception as e:
        check("image generation", False, str(e))
        return False


# ======================================================================
# Test 7: Video generation (optional)
# ======================================================================
def test_video_generation(cookies_path, prompt="a tiny cat playing a piano, slow motion"):
    print(f"\n[7] Video generation: '{prompt[:50]}...'")
    try:
        from google_stealth_worker import GoogleAccountManager, generate_opal_video

        mgr = GoogleAccountManager(cookies_path)
        out = "/tmp/stealth_test_video.mp4"

        t0 = time.time()
        result = generate_opal_video(mgr, prompt, out, duration=5, headless=False, timeout_s=300)
        elapsed = time.time() - t0

        if result and os.path.exists(result):
            size = os.path.getsize(result)
            check("video file created", True, f"{result} ({size} bytes, {elapsed:.1f}s)")
            check("video file is non-empty", size > 10000, f"{size} bytes")
            # Quick sanity: check MP4 header
            with open(result, "rb") as f:
                header = f.read(12)
            has_ftyp = b'ftyp' in header
            check("file has MP4 ftyp box", has_ftyp,
                  f"header: {header[:8].hex()}")
            return True
        else:
            check("video generation returned result", False,
                  f"result={result}, elapsed={elapsed:.1f}s")
            return False

    except Exception as e:
        check("video generation", False, str(e))
        return False


# ======================================================================
# Main
# ======================================================================
def main():
    import argparse
    parser = argparse.ArgumentParser(description="Test Google Stealth Worker")
    parser.add_argument("--cookies", default="accounts_cookies.json",
                        help="Path to accounts_cookies.json")
    parser.add_argument("--image", nargs="?", const="a tiny red seal stamp on white paper",
                        help="Test image generation with this prompt")
    parser.add_argument("--video", nargs="?", const="a tiny cat playing a piano",
                        help="Test video generation with this prompt")
    parser.add_argument("--full", action="store_true",
                        help="Run all tests including generation")
    args = parser.parse_args()

    cookies_path = args.cookies
    if not os.path.isabs(cookies_path):
        cookies_path = os.path.join(os.path.dirname(__file__), "..", cookies_path)

    print("=" * 60)
    print("Google Stealth Worker — Integration Test")
    print("=" * 60)

    # Phase 1: Setup validation
    camoufox_ok = test_camoufox_installed()
    cookies_ok = test_cookies_file(cookies_path) if camoufox_ok else False
    mgr_ok = test_account_manager(cookies_path) if cookies_ok else False
    prov_ok = test_provider_integration()
    inst_ok = test_provider_instantiation(cookies_path) if mgr_ok else False

    # Phase 2: Generation tests (optional)
    do_image = args.full or args.image is not None
    do_video = args.full or args.video is not None

    img_ok = False
    vid_ok = False
    if do_image and cookies_ok:
        prompt = args.image if args.image != True else None
        img_ok = test_image_generation(cookies_path, prompt or "a tiny red seal stamp on white paper")
    elif do_image:
        print(f"\n[6] {SKIP} Image generation (skipped: no cookies)")

    if do_video and cookies_ok:
        prompt = args.video if args.video != True else None
        vid_ok = test_video_generation(cookies_path, prompt or "a tiny cat playing a piano")
    elif do_video:
        print(f"\n[7] {SKIP} Video generation (skipped: no cookies)")

    # Summary
    print("\n" + "=" * 60)
    passed = sum(1 for _, ok in results if ok)
    failed = sum(1 for _, ok in results if not ok)
    total = len(results)

    if failed == 0:
        print(f"  \033[92mAll {total} checks passed\033[0m")
    else:
        print(f"  {passed}/{total} passed, \033[91m{failed} failed\033[0m")
        print("\n  Failed checks:")
        for name, ok in results:
            if not ok:
                print(f"    {FAIL} {name}")

    if not args.full and not args.image and not args.video:
        print("\n  Run with --image or --video to test actual generation.")
        print("  Run with --full to test everything.")

    print("=" * 60)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
