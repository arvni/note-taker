"""Microsoft Teams web client, joined as a guest (no Microsoft account).

Links: ``teams.microsoft.com/l/meetup-join/…`` (work), ``teams.microsoft.com/meet/<id>?p=…``
(short form) and ``teams.live.com/meet/<id>?p=…`` (personal Teams). Opened in
the browser they first offer the desktop app; the launcher is skipped with
``msLaunch=false`` and, if it still shows, "Continue on this browser" is clicked.
The guest then types a name, turns mic and camera off and clicks "Join now";
the organiser's lobby settings decide whether someone must let it in.

The organisation can switch off anonymous join: the bot then fails with a
clear reason instead of waiting.

**Selectors come from Teams' public web client markup (``data-tid`` attributes
and accessibility labels) and are verified only against the fake page in the
tests. Confirm them on a real call (``MEETINGS_BOT_DUMP_DOM``) and fix them here
or override them in policy.**
"""

from __future__ import annotations

import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from meetings.bot.adapters.base import AdapterError, JoinStatus
from meetings.bot.adapters.web import WebAdapter

logger = logging.getLogger(__name__)

HOSTS = {"teams.microsoft.com", "teams.live.com"}

SELECTORS: dict[str, str] = {
    # launcher ("How do you want to join?") and pre-join
    "launcher_web": '[data-tid="joinOnWeb"], button:has-text("Continue on this browser"), '
    'a:has-text("Continue on this browser"), button:has-text("Join on the web instead")',
    "name_input": 'input[data-tid="prejoin-display-name-input"], '
    'input[placeholder="Type your name"]',
    "join_now": 'button[data-tid="prejoin-join-button"], button:has-text("Join now")',
    "guests_blocked": "text=/Sign in to join this meeting|anonymous users can.t join"
    "|isn.t available for (guests|anonymous)|Only people with access/i",
    # microphone/camera while on (pre-join switches and in-call buttons)
    "mic_on": '[data-tid="toggle-mute"][aria-checked="true"], '
    '[role="switch"][aria-label^="Microphone"][aria-checked="true"], '
    'button#microphone-button[aria-label^="Mute"], button[aria-label^="Mute mic"]',
    "cam_on": '[data-tid="toggle-video"][aria-checked="true"], '
    '[role="switch"][aria-label^="Camera"][aria-checked="true"], '
    'button#video-button[aria-label^="Turn camera off"], button[aria-label^="Turn camera off"]',
    # waiting / outcome
    "lobby": "text=/Someone in the meeting should let you in soon|let people in the meeting know"
    " you.re waiting|Waiting for (someone|the organi[sz]er) to let you in/i",
    "denied": "text=/denied access to the meeting|request to join was (declined|denied)"
    "|No one responded to your request/i",
    "in_call": '#hangup-button, [data-tid="hangup-main-btn"], button[aria-label="Leave"]',
    "removed": "text=/You.ve been removed from this meeting|Someone removed you|removed you from"
    " the meeting/i",
    "ended": "text=/The meeting has ended|This meeting has ended|You left the meeting|Call ended/i",
    "leave": '#hangup-button, [data-tid="hangup-main-btn"], button[aria-label="Leave"]',
    # chat
    "chat_open": '#chat-button, [data-tid="chat-button"], button[aria-label="Chat"]',
    "chat_input": '[data-tid="ckeditor"][contenteditable="true"], '
    '[role="textbox"][aria-label^="Type a message"]',
    "chat_send": 'button[data-tid="newMessageCommands-send"], button[aria-label^="Send"]',
    "chat_message": '[data-tid="chat-pane-message"]',
    "chat_author": '[data-tid="message-author-name"]',
    "chat_text": '[data-tid="message-body-content"], [id^="content-"]',
    "chat_group": '[data-tid="chat-pane-item"]',
    "chat_id_attrs": "data-mid,id",
    # video tiles: name inside, speaking outline lit while the person talks
    "tile": '[data-cid="calling-participant-stream"], [data-tid="calling-participant-stream"]',
    "tile_name": '[data-tid="participant-name"], [data-tid="display-name"]',
    "tile_speaking": '[data-tid="voice-level-stream-outline"].vdi-frame-occlusion, '
    '[data-is-speaking="true"]',
    "tile_self": '[data-tid="self-video-tile"], [data-is-self="true"]',
}

# Asked for the browser client directly instead of the "open the app?" launcher.
_SKIP_LAUNCHER = {"msLaunch": "false", "directDl": "true", "suppressPrompt": "true"}


def web_url(url: str) -> str:
    """The meeting link with the app-launcher prompt switched off."""
    parts = urlsplit(url)
    if parts.netloc not in HOSTS:
        return url
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update({k: v for k, v in _SKIP_LAUNCHER.items() if k not in query or k == "msLaunch"})
    return urlunsplit(parts._replace(query=urlencode(query)))


class TeamsAdapter(WebAdapter):
    platform = "teams"
    SELECTORS = SELECTORS

    def matches(self, url: str) -> bool:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and parts.netloc in HOSTS
            and (parts.path.startswith("/l/meetup-join/") or parts.path.startswith("/meet/"))
            and len(parts.path.rstrip("/").split("/")) > 2
        )

    async def open(self, page, url: str, display_name: str) -> JoinStatus:
        self.display_name = display_name
        await page.goto(web_url(url), wait_until="domcontentloaded")
        screen = page.locator(self.sel["name_input"]).or_(page.locator(self.sel["join_now"]))
        screen = screen.or_(page.locator(self.sel["launcher_web"]))
        screen = screen.or_(page.locator(self.sel["guests_blocked"]))
        try:
            await screen.filter(visible=True).first.wait_for(timeout=60_000)
            if await self._click_if_visible(page, "launcher_web", timeout=5_000):
                join = page.locator(self.sel["join_now"]).or_(
                    page.locator(self.sel["guests_blocked"])
                )
                await join.filter(visible=True).first.wait_for(timeout=60_000)
        except Exception as exc:
            raise AdapterError("Teams join screen did not load") from exc
        if await self._visible(page, "guests_blocked"):
            raise AdapterError(
                "this Teams meeting does not let guests join; the organiser must allow "
                "anonymous users (Teams admin: meeting policy)"
            )
        for key in ("mic_on", "cam_on"):  # off before entering; they stay off
            await self._click_if_visible(page, key)
        name = self._loc(page, "name_input")
        if await name.is_visible():
            await name.fill(display_name)
        await self._loc(page, "join_now").click()
        return await self._after_join(page)
