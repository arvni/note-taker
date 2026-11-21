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
        "--hide-crash-restore-bubble",  # no "Restore pages?" after a killed run
    ]
    if silence_wav is not None:
        args.append(f"--use-file-for-fake-audio-capture={silence_wav}")
    return args


def clear_stale_locks(profile: Path) -> None:
    """Remove Chromium's profile lock left by a bot that was killed.

    Chromium refuses a locked profile (exit code 21). Each profile directory is
    used by one bot at a time (the pool gives every slot its own copy), so a
    lock found at launch is always stale.
    """
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        path = profile / name
        if path.is_symlink() or path.exists():
            path.unlink()


@asynccontextmanager
async def launch_page(settings: Settings, account: str):
    from playwright.async_api import async_playwright

    profile = settings.bot_profiles_dir / account
    profile.mkdir(parents=True, exist_ok=True)
    clear_stale_locks(profile)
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


def login_command(executable: str, profile: Path, url: str) -> list[str]:
    """A plain Chromium window on the bot's profile: no automation attached.

    Google refuses to sign in to browsers driven by automation ("This browser
    or app may not be secure"), so the person signs in to an ordinary window.
    ``--no-sandbox`` matches how Playwright already runs Chromium in the
    container (no user namespaces there).
    """
    return [
        executable,
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-sandbox",
        "--window-size=1280,720",
        url,
    ]


async def interactive_login(
    settings: Settings, account: str, platform: str, *, minutes: int
) -> bool:
    """Open the sign-in page in the bot's profile and wait for a human.

    A person signs in (password and any 2-step check) in the window, over VNC
    to the bot's virtual screen, then closes the window. Afterwards the profile
    is checked on the Meet page. Returns True when it is signed in.
    """
    import asyncio
    import subprocess

    from playwright.async_api import async_playwright

    profile = settings.bot_profiles_dir / account
    profile.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        executable = p.chromium.executable_path
    process = subprocess.Popen(login_command(executable, profile, SIGN_IN_URLS[platform]))
    try:
        await asyncio.wait_for(asyncio.to_thread(process.wait), timeout=minutes * 60)
    except TimeoutError:
        process.terminate()
        process.wait(timeout=10)
    return await is_signed_in(settings, account, platform)


async def is_signed_in(settings: Settings, account: str, platform: str) -> bool:
    """Whether the stored profile is signed in (Meet only for now)."""
    if platform != "google_meet":
        return False
    from meetings.bot.adapters.meet import SELECTORS

    async with launch_page(settings, account) as page:
        cookies = await page.context.cookies("https://accounts.google.com")
        if not any(c["name"] in ("SID", "__Secure-1PSID") for c in cookies):
            return False
        await page.goto("https://meet.google.com/", wait_until="domcontentloaded")
        return not await page.locator(SELECTORS["signed_out"]).first.is_visible()
