"""Optional, user-directed Playwright dashboard inspector.

No browser process runs in the background. When explicitly invoked by the user,
this module launches Chromium ephemerally, performs a strictly read-only page
check against an allowlisted URL, aborts immediately if authentication/MFA/CAPTCHA
is required, and closes the browser before returning.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from urllib.parse import urlparse

from app.config import Settings
from app.models import InspectionResult

logger = logging.getLogger(__name__)

_AUTH_WALL_HOST_KEYWORDS = ("login.live.com", "login.microsoftonline.com")
_AUTH_WALL_TEXT_MARKERS = (
    "sign in",
    "verify your identity",
    "enter password",
    "captcha",
    "two-step verification",
)


class InspectorDisabledError(RuntimeError):
    """Raised when inspection is requested while INSPECTOR_ENABLED=false."""


class InspectorUnavailableError(RuntimeError):
    """Raised when Chromium browser binaries are not installed."""


class DisallowedUrlError(ValueError):
    """Raised when the target URL violates the read-only host allowlist."""


def validate_inspection_url(url: str, allowed_hosts: list[str]) -> str:
    """Ensure the URL uses HTTPS, has no credentials, and matches an allowed host."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise DisallowedUrlError("Inspection URL must be a valid HTTPS URL")
    if parsed.username or parsed.password:
        raise DisallowedUrlError("Inspection URL must not contain embedded credentials")
    hostname = (parsed.hostname or "").lower()
    if hostname not in allowed_hosts:
        raise DisallowedUrlError(
            f"Host '{hostname}' is not in INSPECTOR_ALLOWED_HOSTS ({', '.join(allowed_hosts)})"
        )
    return url.strip()


async def inspect_dashboard_readonly(
    url: str, settings: Settings
) -> InspectionResult:
    """Run an ephemeral, read-only Playwright inspection of a user-specified page."""
    if not settings.inspector_enabled:
        raise InspectorDisabledError(
            "Dashboard inspector is disabled. Set INSPECTOR_ENABLED=true to enable on-demand checks."
        )

    validated_url = validate_inspection_url(url, settings.allowed_inspector_hosts)

    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    timeout_ms = settings.inspector_timeout_seconds * 1000
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True)
        except PlaywrightError as exc:
            raise InspectorUnavailableError(
                "Chromium browser binary is not installed. Rebuild Docker with INSTALL_PLAYWRIGHT=true."
            ) from exc
        try:
            context = await browser.new_context()
            page = await context.new_page()
            page.set_default_timeout(timeout_ms)

            await page.goto(validated_url, wait_until="domcontentloaded")
            final_url = page.url
            title = (await page.title()) or ""

            body_text = await page.inner_text("body")
            lower_body = body_text.lower()
            final_host = (urlparse(final_url).hostname or "").lower()

            is_auth_host = any(
                final_host == marker or final_host.endswith(f".{marker}")
                for marker in _AUTH_WALL_HOST_KEYWORDS
            )
            if final_host not in settings.allowed_inspector_hosts and not is_auth_host:
                raise DisallowedUrlError(
                    f"Redirected to non-allowlisted host '{final_host}'; aborting inspection"
                )

            auth_required = is_auth_host or any(
                marker in lower_body[:1500] for marker in _AUTH_WALL_TEXT_MARKERS
            )

            if auth_required:
                logger.info(
                    "Read-only inspection detected authentication gate; stopping without bypass",
                    extra={"final_host": final_host},
                )
                return InspectionResult(
                    url=validated_url,
                    final_url=final_url,
                    title=title,
                    status="auth_required",
                    auth_required=True,
                    headings=[],
                    visible_items=[],
                    inspected_at=datetime.now(timezone.utc),
                    note=(
                        "Sign-in or verification is required on this page. "
                        "Companion does not store credentials or bypass authentication."
                    ),
                )

            headings = await page.eval_on_selector_all(
                "h1, h2, h3",
                "els => els.map(e => (e.innerText || '').trim()).filter(Boolean).slice(0, 10)",
            )
            visible_items = await page.eval_on_selector_all(
                "[role='heading'], .c-heading, a[aria-label]",
                "els => els.map(e => (e.innerText || e.getAttribute('aria-label') || '').trim()).filter(Boolean).slice(0, 15)",
            )

            return InspectionResult(
                url=validated_url,
                final_url=final_url,
                title=title,
                status="ok",
                auth_required=False,
                headings=list(headings),
                visible_items=list(visible_items),
                inspected_at=datetime.now(timezone.utc),
                note="Read-only inspection complete; browser closed immediately.",
            )
        finally:
            await browser.close()
