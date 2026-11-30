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

from meetings.bot.adapters.base import AdapterError, BotSignedOut, ChatMessage, JoinStatus
from meetings.bot.adapters.web import WebAdapter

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
    "chat_text": '[jsname="dTKtvb"], [data-message-text]',
    # tiles (real Meet, verified against a 2026-11-22 page snapshot): one per
    # participant ([data-participant-id]); the display name is a
    # `span.notranslate` inside the tile (read in _JS_TILES); only the bot's own
    # tile carries a "Backgrounds and effects" button. Meet's class names change
    # over time: when names or speakers stop showing up, re-check these against
    # a page snapshot (MEETINGS_BOT_DUMP_DOM) and override them in policy.
    "tile": "[data-participant-id]",
    "tile_speaking": '[jsname="QgSmzd"].sxlEM',
    "tile_self": '[aria-label="Backgrounds and effects"]',
}


SELF_AUTHORS = {"you"}  # Meet labels the bot's own chat messages "You"

_JS_TILES = """
([tileSel, speakingSel, selfSel]) => [...document.querySelectorAll(tileSel)].map(t => {
  // The name: Meet marks the participant's display name with class
  // "notranslate" (so Google Translate leaves it alone). Take the first
  // non-empty one in the tile; fall back to the older tooltip-echo markup.
  let name = '';
  for (const s of t.querySelectorAll('span.notranslate')) {
    const txt = (s.textContent || '').trim();
    if (txt) { name = txt; break; }
  }
  if (!name) {
    for (const tip of t.querySelectorAll('[role="tooltip"]')) {
      const wrap = tip.parentElement;
      const label = (tip.textContent || '').trim();
      if (!wrap || !label || wrap.querySelector('button, [role="button"]')) continue;
      const shown = [...wrap.querySelectorAll('span')].some(
        s => !tip.contains(s) && (s.textContent || '').trim() === label);
      if (shown) { name = label; break; }
    }
  }
  return {name, speaking: !!t.querySelector(speakingSel), self: !!t.querySelector(selfSel)};
})
"""

_JS_CHAT = """
([msgSel, senderSel, textSel]) => {
  // Sender: Meet heads each group of messages with the sender's name followed
  // by the time ("Arvin Izadi" "11:13 AM"); the bot's own groups have no name.
  // The nearest ancestor holding such a time element is the message's group.
  const TIME = /^\\d{1,2}:\\d{2}(\\s*[AP]M)?$/i;
  const senderOf = (m, senderSel) => {
    const g = m.closest(senderSel);
    if (g) return g.getAttribute('data-sender-name') || '';
    for (let a = m.parentElement, i = 0; a && i < 8; a = a.parentElement, i++) {
      const time = [...a.querySelectorAll('div, span')].find(
        e => !m.contains(e) && !e.children.length && TIME.test((e.textContent || '').trim()));
      if (time) {
        const prev = time.previousElementSibling;
        return prev ? (prev.textContent || '').trim() : '';
      }
    }
    return '';
  };
  // One row per message id. Real Meet puts the id on the text AND on the pin
  // button (icon font text "keep"): icons and buttons are dropped, copies merged.
  const rows = new Map();
  for (const m of document.querySelectorAll(msgSel)) {
    const id = m.getAttribute('data-message-id');
    if (!id) continue;
    const c = (m.querySelector(textSel) || m).cloneNode(true);
    c.querySelectorAll('i, button, [role="button"], [aria-hidden="true"]').forEach(e => e.remove());
    const text = (c.textContent || '').trim();
    const author = senderOf(m, senderSel);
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


class MeetAdapter(WebAdapter):
    platform = "google_meet"
    SELECTORS = SELECTORS
    SELF_AUTHORS = SELF_AUTHORS
    needs_account = True  # joins as the signed-in Google bot account

    def matches(self, url: str) -> bool:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and parts.netloc == "meet.google.com"
            and bool(re.fullmatch(r"/[a-z]{3}-[a-z]{4}-[a-z]{3}", parts.path))
        )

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
            _JS_TILES, [self.sel["tile"], self.sel["tile_speaking"], self.sel["tile_self"]]
        )

    def _is_self(self, tile: dict) -> bool:
        # Signed in, Meet shows the Google account's name, not display_name.
        return tile.get("self") or tile.get("name") in (self.display_name, "You")
