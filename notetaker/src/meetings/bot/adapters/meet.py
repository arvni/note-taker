"""Google Meet web client (spec §3.1).

Every selector is in :data:`SELECTORS`, so when Meet changes its markup this
block is the only thing to update. They prefer stable accessibility labels and
visible text over generated class names. **They are verified only against the
fake page in the tests; confirm each one on a real call (plan M7, manual
acceptance) and fix them here.**
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from meetings.bot.adapters.base import (
    AdapterError,
    BotSignedOut,
    ChatMessage,
    EndStatus,
    JoinStatus,
)

logger = logging.getLogger(__name__)

SELECTORS: dict[str, str] = {
    # pre-join screen
    "signed_out": 'a:has-text("Sign in"), button:has-text("Sign in")',
    "name_input": 'input[aria-label="Your name"]',
    "mic_on": ':is(button, [role="button"])[aria-label^="Turn off microphone"]',
    "cam_on": ':is(button, [role="button"])[aria-label^="Turn off camera"]',
    "ask_to_join": 'button:has-text("Ask to join")',
    "join_now": 'button:has-text("Join now")',
    # waiting / outcome
    # Meet's waiting room also shows a "Leave call" button, so "in call" is only
    # ever decided together with the absence of this text (seen on real Meet).
    "lobby": "text=/Asking to be let in|Waiting for (someone|the host) to let you in"
    "|Please wait until a meeting host brings you into the call/i",
    "denied": "text=/denied your request|You can.t join this (call|video call)|No one responded/i",
    "in_call": '[role="button"][aria-label="Leave call"]',
    "removed": "text=/You.ve been removed from the meeting|removed you from the meeting/i",
    "ended": "text=/You left the meeting|The call has ended|This call has ended|Meeting ended/i",
    "leave": '[role="button"][aria-label="Leave call"]',
    # chat
    "chat_open": '[role="button"][aria-label^="Chat with everyone"]',
    "chat_panel": '[aria-label="Chat with everyone"][role="region"], [data-panel-id="chat"]',
    "chat_input": 'textarea[aria-label^="Send a message"]',
    "chat_send": 'button[aria-label^="Send a message"]',
    "chat_message": "[data-message-id]",  # carries the message id
    "chat_sender": "[data-sender-name]",  # ancestor group; attribute holds the sender
    "chat_text": "[data-message-text]",
    # tiles: one per participant, name inside, speaking indicator when talking
    "tile": "[data-participant-id]",
    "tile_name": "[data-self-name], [data-tile-name]",
    "tile_speaking": "[data-speaking='true']",
}


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


SELF_AUTHORS = {"you"}  # Meet labels the bot's own chat messages "You"

_JS_TILES = """
([tileSel, nameSel, speakingSel]) => [...document.querySelectorAll(tileSel)].map(t => {
  const n = t.querySelector(nameSel);
  const name = n ? (n.getAttribute('data-self-name') || n.getAttribute('data-tile-name')
                    || n.textContent || '').trim() : '';
  return {name, speaking: !!t.querySelector(speakingSel) || t.matches(speakingSel),
          self: t.hasAttribute('data-self')};
})
"""

_JS_CHAT = """
([msgSel, senderSel, textSel]) => {
  // One row per message id. Real Meet puts the id on the text AND on the pin
  // button (icon font text "keep"): icons and buttons are dropped, copies merged.
  const rows = new Map();
  for (const m of document.querySelectorAll(msgSel)) {
    const id = m.getAttribute('data-message-id');
    if (!id) continue;
    const c = (m.querySelector(textSel) || m).cloneNode(true);
    c.querySelectorAll('i, button, [role="button"], [aria-hidden="true"]').forEach(e => e.remove());
    const text = (c.textContent || '').trim();
    const g = m.closest(senderSel);
    const author = g ? (g.getAttribute('data-sender-name') || '') : '';
    const pending = m.getAttribute('data-pending') === 'true';
    const prev = rows.get(id) || {id, author: '', text: '', pending: false};
    rows.set(id, {
      id,
      author: prev.author || author,
      text: text.length > prev.text.length ? text : prev.text,
      pending: prev.pending || pending,
    });
  }
  return [...rows.values()].filter(r => r.text);
}
"""


class MeetAdapter:
    platform = "google_meet"

    def __init__(self, selectors: dict[str, str] | None = None) -> None:
        self.sel = {**SELECTORS, **(selectors or {})}
        self.display_name = ""
        self._posted: set[str] = set()  # what the bot itself wrote in the chat

    def matches(self, url: str) -> bool:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and parts.netloc == "meet.google.com"
            and bool(re.fullmatch(r"/[a-z]{3}-[a-z]{4}-[a-z]{3}", parts.path))
        )

    async def _visible(self, page, key: str) -> bool:
        try:
            return await self._loc(page, key).is_visible()
        except Exception:  # detached page, navigation in progress
            return False

    def _loc(self, page, key: str):
        """The first *visible* match: Meet keeps hidden copies of some controls."""
        return page.locator(self.sel[key]).filter(visible=True).first

    async def open(self, page, url: str, display_name: str) -> JoinStatus:
        self.display_name = display_name
        await page.goto(url, wait_until="domcontentloaded")
        ask, join = page.locator(self.sel["ask_to_join"]), page.locator(self.sel["join_now"])
        denied = page.locator(self.sel["denied"])
        try:
            await ask.or_(join).or_(denied).filter(visible=True).first.wait_for(timeout=45_000)
        except Exception as exc:
            raise AdapterError("Meet join screen did not load") from exc
        if await self._visible(page, "denied"):
            return "denied"
        if await self._visible(page, "signed_out"):
            raise BotSignedOut("the Google profile is signed out; sign the bot account in again")
        # Microphone and camera off before entering; they stay off.
        for key in ("mic_on", "cam_on"):
            toggle = self._loc(page, key)
            if await toggle.is_visible():
                await toggle.click()
        name = self._loc(page, "name_input")
        if await name.is_visible():
            await name.fill(display_name)
        if await ask.first.is_visible():
            await ask.first.click()
            return "lobby"
        # "Join now" without asking: nobody admitted us. Gate 2 applies.
        await join.first.click()
        await self._loc(page, "in_call").wait_for(state="visible", timeout=30_000)
        return "in_call" if await self._in_call(page) else "lobby"

    async def _in_call(self, page) -> bool:
        """Admitted: the call controls are up AND the waiting-room text is gone."""
        return await self._visible(page, "in_call") and not await self._visible(page, "lobby")

    async def admission(self, page) -> JoinStatus:
        if await self._visible(page, "denied"):
            return "denied"
        if await self._in_call(page):
            return "in_call"
        return "lobby"

    async def _open_chat(self, page) -> None:
        if await self._visible(page, "chat_input"):
            return
        button = self._loc(page, "chat_open")
        if await button.is_visible():
            await button.click()
            await self._loc(page, "chat_input").wait_for(state="visible", timeout=10_000)

    def _own_text(self, text: str) -> bool:
        """Whether a chat message is the bot's own notice (or one of its lines).

        Real Meet does not reliably label the sender, and the bot's notice says
        "type 'stop recording'": read back as someone else's message it would
        stop the recording it just started (seen on the first real call).
        """
        lines = [_norm(line) for line in text.splitlines() if line.strip()]
        if not lines:
            return False
        return _norm(text) in self._posted or all(x in self._posted for x in lines)

    def remember_posted(self, text: str) -> None:
        self._posted.add(_norm(text))
        self._posted.update(_norm(line) for line in text.splitlines() if line.strip())

    async def post_chat(self, page, text: str) -> None:
        self.remember_posted(text)  # before sending: it may be read back at once
        await self._open_chat(page)
        box = self._loc(page, "chat_input")
        await box.fill(text)
        send = self._loc(page, "chat_send")
        if await send.is_visible() and await send.is_enabled():
            await send.click()
        else:
            await box.press("Enter")

    async def chat_messages(self, page) -> list[ChatMessage]:
        await self._open_chat(page)
        rows = await page.evaluate(
            _JS_CHAT, [self.sel["chat_message"], self.sel["chat_sender"], self.sel["chat_text"]]
        )
        out = []
        for row in rows:
            if not row.get("id"):
                continue
            author = (row.get("author") or "").strip()
            text = row.get("text", "")
            mine = (
                row.get("pending", False)  # only this browser's own sends are pending
                or author.casefold() in SELF_AUTHORS
                or author == self.display_name
                or self._own_text(text)
            )
            out.append(ChatMessage(row["id"], author, text, mine))
        return out

    async def _tiles(self, page) -> list[dict]:
        return await page.evaluate(
            _JS_TILES, [self.sel["tile"], self.sel["tile_name"], self.sel["tile_speaking"]]
        )

    def _is_self(self, tile: dict) -> bool:
        return tile.get("self") or tile.get("name") in (self.display_name, "You")

    async def roster(self, page) -> list[str]:
        return sorted(
            {t["name"] for t in await self._tiles(page) if t["name"] and not self._is_self(t)}
        )

    async def active_speakers(self, page) -> list[str]:
        return sorted(
            {
                t["name"]
                for t in await self._tiles(page)
                if t["speaking"] and t["name"] and not self._is_self(t)
            }
        )

    async def has_ended(self, page) -> EndStatus | None:
        if await self._visible(page, "removed"):
            return "removed"
        if await self._visible(page, "ended"):
            return "ended"
        return None

    async def leave(self, page) -> None:
        button = self._loc(page, "leave")
        try:
            if await button.is_visible():
                await button.click()
        except Exception:
            logger.debug("leave button not clickable; closing the page instead")
