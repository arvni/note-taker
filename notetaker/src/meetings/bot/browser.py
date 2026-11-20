"""Start Chromium for one meeting (spec §3.1, §11).

A persistent profile per bot account keeps it signed in to Google/Microsoft.
Camera and microphone are fake devices playing silence (and the adapter turns
them off before joining anyway); call audio is routed to the PulseAudio null
sink that :class:`~meetings.bot.capture.PulseCapture` records.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from meetings.config import Settings


def chromium_args(silence_wav: Path | None) -> list[str]:
    args = [
        "--use-fake-ui-for-media-stream",  # auto-accept the camera/mic prompt
        "--use-fake-device-for-media-stream",
        "--autoplay-policy=no-user-gesture-required",  # call audio plays without a click
        "--disable-features=Translate,MediaRouter",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if silence_wav is not None:
        args.append(f"--use-file-for-fake-audio-capture={silence_wav}")
    return args


@asynccontextmanager
async def launch_page(settings: Settings, account: str):
    from playwright.async_api import async_playwright

    profile = settings.bot_profiles_dir / account
    profile.mkdir(parents=True, exist_ok=True)
    silence = profile / "silence.wav"
    if not silence.exists():
        _write_silence(silence)
    env = {**os.environ, "PULSE_SINK": settings.pulse_sink}
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            str(profile),
            headless=settings.bot_headless,
            args=chromium_args(silence),
            env=env,
            viewport={"width": 1280, "height": 720},
            permissions=["microphone", "camera"],
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            yield page
        finally:
            await context.close()


def _write_silence(path: Path, seconds: int = 2) -> None:
    import wave

    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * seconds)


SIGN_IN_URLS = {
    "google_meet": "https://accounts.google.com/",
    "teams": "https://login.microsoftonline.com/",
}


async def interactive_login(
    settings: Settings, account: str, platform: str, *, minutes: int
) -> bool:
    """Open the sign-in page in the bot's profile and wait for a human to sign in.

    Returns True once the profile is signed in (checked on the Meet join page),
    False if time runs out. Nothing is automated: a person types the password
    and passes any 2-step check, over VNC to the bot's virtual screen.
    """
    import asyncio

    from meetings.bot.adapters.meet import SELECTORS

    async with launch_page(settings, account) as page:
        await page.goto(SIGN_IN_URLS[platform])
        deadline = asyncio.get_running_loop().time() + minutes * 60
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(5)
            if platform != "google_meet":
                continue
            cookies = await page.context.cookies("https://accounts.google.com")
            if any(c["name"] in ("SID", "__Secure-1PSID") for c in cookies):
                check = await page.context.new_page()
                await check.goto("https://meet.google.com/", wait_until="domcontentloaded")
                signed_out = await check.locator(SELECTORS["signed_out"]).first.is_visible()
                await check.close()
                if not signed_out:
                    return True
        return False
