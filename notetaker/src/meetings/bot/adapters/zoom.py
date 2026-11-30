"""Zoom web client, joined as a guest (no Zoom account).

Invite links (``https://<company>.zoom.us/j/<id>?pwd=…``) open the desktop app;
the bot goes to the browser client instead (``app.zoom.us/wc/<id>/join``,
keeping the passcode). It types a name, turns mic and camera off and clicks
"Join"; the host's waiting room decides whether someone must let it in.

Two Zoom specifics:

* audio is only received after "Join Audio by Computer": clicked as soon as it
  shows (the microphone stays muted);
* "Leave" asks for confirmation ("Leave Meeting").

Meetings limited to signed-in Zoom users, and links without the passcode,
fail with a clear reason.

**Selectors come from Zoom's web client markup and are verified only against the
fake page in the tests. Confirm them on a real call (``MEETINGS_BOT_DUMP_DOM``)
and fix them here or override them in policy.**
"""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from meetings.bot.adapters.base import AdapterError, JoinStatus
from meetings.bot.adapters.web import WebAdapter

logger = logging.getLogger(__name__)

_MEETING_PATH = re.compile(r"/(?:j|wc/join|wc)/(\d{9,12})(?:/join)?/?")

SELECTORS: dict[str, str] = {
    # pre-join
    "cookies": "#onetrust-accept-btn-handler",
    "name_input": "#input-for-name, input[placeholder='Your Name']",
    "passcode_input": "#input-for-pwd",
    "join_now": "button.preview-join-button, button:has-text('Join')",
    "agree": "#wc_agree1, button:has-text('I Agree')",
    "sign_in_required": "text=/authorized attendees only|Sign in to join this meeting"
    "|only signed.in users/i",
    "mic_on": "#preview-audio-control-button[aria-label='Mute'], "
    "button[aria-label='mute my microphone']",
    "cam_on": "#preview-video-control-button[aria-label='Stop Video'], "
    "button[aria-label='stop my video']",
    "join_audio": "button.join-audio-by-voip__join-btn, button:has-text('Join Audio by Computer')",
    # waiting / outcome
    "lobby": "text=/the meeting host will let you in soon|Waiting for the host to start"
    "|We.ve let them know you.re here/i",
    "denied": "text=/host has not admitted you|cannot join this meeting"
    "|Unable to join this meeting/i",
    "in_call": "button.footer__leave-btn, button[aria-label='Leave']",
    "removed": "text=/You have been removed from this meeting|host has removed you/i",
    "ended": "text=/This meeting has been ended by host|The meeting has ended"
    "|You left the meeting/i",
    "leave": "button.footer__leave-btn, button[aria-label='Leave']",
    "leave_confirm": "button.leave-meeting-options__btn, button:has-text('Leave Meeting')",
    # chat
    "chat_open": "button[aria-label^='open the chat panel'], button.footer-button__chat-icon, "
    "button:has-text('Chat')",
    "chat_input": ".chat-rtf-box__editor-outer [contenteditable='true'], textarea#chatTextarea",
    "chat_send": "",  # Enter sends
    "chat_message": ".new-chat-message__container, .chat-message__container",
    "chat_author": ".chat-item__sender, .chat-message__sender",
    "chat_text": ".new-chat-message__text-content, .chat-message__text-content",
    "chat_group": ".chat-item-container",
    "chat_id_attrs": "id,data-msg-id",
    # video frames: a name footer; the active-speaker frame marks who talks
    "tile": ".video-avatar__avatar, .gallery-video-container__video-frame, "
    ".speaker-bar-container__video-frame, .speaker-active-container__video-frame",
    "tile_name": ".video-avatar__avatar-footer, .video-avatar__avatar-name",
    "tile_speaking": ".gallery-video-container__video-frame--active, "
    ".speaker-active-container__video-frame, [data-active-speaker='true']",
    "tile_self": "[data-is-self='true']",
}


def web_url(url: str) -> str:
    """The browser-client address of a Zoom invite link, passcode kept."""
    parts = urlsplit(url)
    match = _MEETING_PATH.fullmatch(parts.path)
    if not match or not _is_zoom_host(parts.netloc):
        return url
    query = {k: v for k, v in parse_qsl(parts.query) if k == "pwd"}
    tail = f"?{urlencode(query)}" if query else ""
    return f"https://app.zoom.us/wc/{match.group(1)}/join{tail}"


def _is_zoom_host(host: str) -> bool:
    return host == "zoom.us" or host.endswith(".zoom.us")


class ZoomAdapter(WebAdapter):
    platform = "zoom"
    SELECTORS = SELECTORS

    def matches(self, url: str) -> bool:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and _is_zoom_host(parts.netloc)
            and bool(_MEETING_PATH.fullmatch(parts.path))
        )

    async def open(self, page, url: str, display_name: str) -> JoinStatus:
        self.display_name = display_name
        await page.goto(web_url(url), wait_until="domcontentloaded")
        screen = page.locator(self.sel["name_input"]).or_(page.locator(self.sel["join_now"]))
        screen = screen.or_(page.locator(self.sel["sign_in_required"]))
        try:
            await screen.filter(visible=True).first.wait_for(timeout=60_000)
        except Exception as exc:
            raise AdapterError("Zoom join screen did not load") from exc
        await self._click_if_visible(page, "cookies")
        if await self._visible(page, "sign_in_required"):
            raise AdapterError("this Zoom meeting only admits signed-in Zoom users")
        passcode = self._loc(page, "passcode_input")
        if await self._visible(page, "passcode_input") and not await passcode.input_value():
            raise AdapterError("Zoom asks for the passcode: use the full invite link (with pwd=)")
        for key in ("mic_on", "cam_on"):  # off before entering; they stay off
            await self._click_if_visible(page, key)
        name = self._loc(page, "name_input")
        if await name.is_visible():
            await name.fill(display_name)
        await self._loc(page, "join_now").click()
        await self._click_if_visible(page, "agree", timeout=3_000)
        return await self._after_join(page)

    async def keep_devices_off(self, page) -> None:
        """Also joins computer audio (nothing is heard without it) and accepts terms."""
        await self._click_if_visible(page, "agree")
        if await self._click_if_visible(page, "join_audio"):
            logger.info("joined Zoom audio by computer")
        await super().keep_devices_off(page)
