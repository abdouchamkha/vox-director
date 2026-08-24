#!/usr/bin/env python3
"""
Google Stealth Provider — plugs the Camoufox-based Opal/Flow automation into
vox-director's Provider abstraction (scripts/provider.py).

This provider implements the full Provider interface:
  - submit_image → generates via Google Flow (Imagen) in-process, returns local path as URL
  - submit_video → generates via Google Opal (Veo Flash) in-process, returns local path as URL
  - submit_audio → falls back to Atlas Cloud (no stealth TTS alternative yet)
  - remove_bg    → falls back to Atlas Cloud (no stealth alternative yet)
  - get_status   → returns completed immediately (blocking generation)
  - upload       → no-op, returns local path
  - download     → local file copy if src is a local path, else delegates to Atlas Cloud

The key insight: Opal and Flow are blocking web-UI calls, not async APIs. So
submit_image/submit_video execute the full generation pipeline synchronously and
return a local file path (file://-style, just the absolute path). The provider
reports it as "completed" immediately. Downstream stages (keyframes.py, clips.py)
that call prov.download() just get a local copy.

Audio/TTS and background removal still use Atlas Cloud — those services don't
have web-UI equivalents we can automate, and the Atlas Cloud API calls for
those are cheap and reliable.

Set in beats.json:  "provider": "google_stealth"

Requires:
  - camoufox (pip install camoufox)
  - accounts_cookies.json in the project root (or absolute path in
    GOOGLE_COOKIES_PATH env var)
"""
import json
import logging
import os
import shutil

from provider import Provider, AtlasCloudProvider, _REGISTRY

log = logging.getLogger("google_stealth_provider")

# Default cookies path: project root / accounts_cookies.json
_DEFAULT_COOKIES = os.path.join(
    os.path.dirname(__file__), "..", "accounts_cookies.json"
)


class GoogleStealthProvider(Provider):
    """Provider backed by Camoufox automation for Opal (video) + Flow (image),
    with Atlas Cloud fallback for audio and background removal."""

    name = "google_stealth"

    def __init__(self):
        self._manager = None
        self._atlas_fallback = None  # lazy — only created if needed

    def _get_manager(self):
        """Lazy-init the account manager (avoids crashing at import time if
        cookies file doesn't exist yet)."""
        if self._manager is None:
            from google_stealth_worker import GoogleAccountManager
            cookies_path = os.environ.get(
                "GOOGLE_COOKIES_PATH",
                os.path.abspath(_DEFAULT_COOKIES)
            )
            self._manager = GoogleAccountManager(cookies_path)
            log.info("GoogleStealthProvider: loaded %d accounts from %s",
                     self._manager.status()["total"], cookies_path)
        return self._manager

    def _get_atlas(self):
        """Lazy-init Atlas Cloud fallback for audio/remove_bg."""
        if self._atlas_fallback is None:
            self._atlas_fallback = AtlasCloudProvider()
        return self._atlas_fallback

    # ------------------------------------------------------------------
    # Image generation (Google Flow / Imagen)
    # ------------------------------------------------------------------
    def submit_image(self, model, prompt, **params):
        """Generate image via Google Flow. Returns a local file path as the
        'job id' (which is also the download URL)."""
        from google_stealth_worker import generate_flow_image

        mgr = self._get_manager()

        # Build output path — use a temp location; the caller will call
        # download() to move it to the final destination.
        tmp_dir = os.path.join(os.path.dirname(__file__), "..", "_stealth_tmp")
        os.makedirs(tmp_dir, exist_ok=True)

        # Extract aspect ratio from params
        aspect = params.get("aspect_ratio", "1:1")

        # Generate a unique filename
        import uuid
        tmp_path = os.path.join(tmp_dir, f"img_{uuid.uuid4().hex[:12]}.png")

        log.info("[stealth] Submitting image: '%s' (aspect=%s)", prompt[:60], aspect)

        try:
            result = generate_flow_image(
                mgr, prompt, tmp_path,
                aspect_ratio=aspect,
                headless=False,  # Camoufox needs display
            )
        except Exception as e:
            log.error("[stealth] Flow image generation failed: %s", e)
            # Fall back to Atlas Cloud
            log.info("[stealth] Falling back to Atlas Cloud for image")
            return self._get_atlas().submit_image(model, prompt, **params)

        if result:
            # Return the local path as the "URL" — download() will handle it
            log.info("[stealth] Image generated: %s", result)
            return result

        # If stealth failed, try Atlas as fallback
        log.warning("[stealth] Flow returned no result, falling back to Atlas Cloud")
        return self._get_atlas().submit_image(model, prompt, **params)

    # ------------------------------------------------------------------
    # Video generation (Google Opal / Veo Flash)
    # ------------------------------------------------------------------
    def submit_video(self, model, prompt, **params):
        """Generate video via Google Opal. Returns a local file path as the
        'job id' (which is also the download URL)."""
        from google_stealth_worker import generate_opal_video

        mgr = self._get_manager()

        tmp_dir = os.path.join(os.path.dirname(__file__), "..", "_stealth_tmp")
        os.makedirs(tmp_dir, exist_ok=True)

        aspect = params.get("aspect_ratio", params.get("ratio", "16:9"))
        duration = params.get("duration", 5)

        import uuid
        tmp_path = os.path.join(tmp_dir, f"vid_{uuid.uuid4().hex[:12]}.mp4")

        log.info("[stealth] Submitting video: '%s' (aspect=%s, dur=%ds)",
                 prompt[:60], aspect, duration)

        try:
            result = generate_opal_video(
                mgr, prompt, tmp_path,
                duration=duration,
                aspect_ratio=aspect,
                headless=False,
            )
        except Exception as e:
            log.error("[stealth] Opal video generation failed: %s", e)
            log.info("[stealth] Falling back to Atlas Cloud for video")
            return self._get_atlas().submit_video(model, prompt, **params)

        if result:
            log.info("[stealth] Video generated: %s", result)
            return result

        log.warning("[stealth] Opal returned no result, falling back to Atlas Cloud")
        return self._get_atlas().submit_video(model, prompt, **params)

    # ------------------------------------------------------------------
    # Audio (Atlas Cloud fallback — no stealth alternative)
    # ------------------------------------------------------------------
    def submit_audio(self, model, **params):
        """Audio/TTS/music — still routed through Atlas Cloud."""
        log.debug("[stealth] Audio routed to Atlas Cloud (model=%s)", model)
        return self._get_atlas().submit_audio(model, **params)

    # ------------------------------------------------------------------
    # Background removal (Atlas Cloud fallback)
    # ------------------------------------------------------------------
    def remove_bg(self, model, image_url, **params):
        """Background removal — still routed through Atlas Cloud."""
        log.debug("[stealth] remove_bg routed to Atlas Cloud")
        return self._get_atlas().remove_bg(model, image_url, **params)

    # ------------------------------------------------------------------
    # Status — always "completed" (blocking generation)
    # ------------------------------------------------------------------
    def get_status(self, job_id):
        """Stealth generation is blocking — by the time submit_image/video
        returns, the file is already on disk. Return completed with the
        local path as the output URL."""
        # job_id IS the local file path
        if os.path.exists(job_id):
            return {"status": "completed", "output": job_id, "error": None}

        # Might be a remote URL (fell back to Atlas)
        if job_id.startswith("http"):
            return self._get_atlas().get_status(job_id)

        return {"status": "failed", "output": None,
                "error": f"File not found: {job_id}"}

    # ------------------------------------------------------------------
    # Upload — no-op for local paths, delegate for remote
    # ------------------------------------------------------------------
    def upload(self, path):
        """Upload a local file. For stealth provider, we just return the
        local path (Opal/Flow automate the browser, not a file server).
        If the path is local, just return it. Atlas needs a URL."""
        if os.path.exists(path):
            # For stealth provider, local files are uploaded to the
            # browser context directly — just return the path
            return os.path.abspath(path)
        # If it's already a URL, just return it
        if path.startswith("http"):
            return path
        raise FileNotFoundError(f"Upload failed: {path} not found")

    # ------------------------------------------------------------------
    # Download — handle local paths and remote URLs
    # ------------------------------------------------------------------
    def download(self, url, dest):
        """Download file to dest. If url is a local path, just copy.
        If url is an HTTP URL, delegate to Atlas Cloud (curl download)."""
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)

        if os.path.exists(url):
            # Local file — just copy
            shutil.copy2(url, dest)
            log.debug("[stealth] Local copy: %s -> %s", url, dest)
            return dest

        if url.startswith("http"):
            # Remote URL — use Atlas Cloud's curl-based download
            log.debug("[stealth] Remote download via Atlas: %s", url[:80])
            return self._get_atlas().download(url, dest)

        raise FileNotFoundError(f"Cannot download: {url}")


# Register this provider
_REGISTRY["google_stealth"] = GoogleStealthProvider


# Convenience: allow provider selection via env var
def _patch_default():
    """If GOOGLE_PROVIDER=google_stealth, make it the default."""
    env_default = os.environ.get("GOOGLE_PROVIDER", "").lower()
    if env_default == "google_stealth":
        from provider import get_provider as _orig_gp
        def patched_get_provider(name=None):
            name = (name or env_default).lower()
            from provider import _REGISTRY as reg
            if name not in reg:
                raise ValueError(f"unknown provider '{name}'; available: {list(reg)}")
            return reg[name]()
        import provider
        provider.get_provider = patched_get_provider

_patch_default()
