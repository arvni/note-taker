"""What every browser-based adapter shares (Meet, Teams, Zoom).

A subclass sets ``platform`` and ``SELECTORS`` and implements ``matches``,
``open``, ``chat_messages``, ``roster`` and ``active_speakers``. Selector keys
used here: ``in_call``, ``lobby``, ``denied``, ``removed``, ``ended``,
``leave``, ``leave_confirm`` (optional), ``mic_on``, ``cam_on``, ``chat_open``,
``chat_input``, ``chat_send``.

Lessons from real Meet calls that hold for every platform:

* controls exist twice (one hidden): only *visible* matches count;
* a waiting room can show call controls: "in call" needs the lobby text gone;
* the platform does not reliably say a chat message is the bot's own, and the
  bot's notice contains "stop recording": its own lines are known by content;
* the camera/mic toggle before joining does not always hold: re-checked in the call.
"""

from __future__ import annotations

import logging
import re

from meetings.bot.adapters.base import ChatMessage, EndStatus, JoinStatus

logger = logging.getLogger(__name__)


def norm(text: str) -> str:
    return " ".join(text.split()).casefold()


# "(Guest)", "(External)", "(You)"… that platforms append to names in tiles.
_NAME_TAGS = re.compile(
    r"\s*[(\[](?:guest|external|unverified|you|me|host|co-host|organi[sz]er|presenter)"
    r"(?:\s*,\s*(?:guest|external|unverified|you|me|host|co-host|organi[sz]er|presenter))*"
    r"[)\]]\s*$",
    re.IGNORECASE,
)
_SELF_TAG = re.compile(r"[(\[][^)\]]*\b(you|me)\b[^)\]]*[)\]]", re.IGNORECASE)


def clean_name(raw: str) -> tuple[str, bool]:
    """Display name without platform tags; True if a tag marks it as the bot itself."""
    raw = " ".join((raw or "").split())
    is_self = bool(_SELF_TAG.search(raw))
    name = raw
    while (stripped := _NAME_TAGS.sub("", name)) != name:
        name = stripped
    return name, is_self


# Tiles described by selectors: the tile, the name inside it (or the tile's
# aria-label up to the first comma), a speaking marker on or inside the tile,
# and a marker that the tile is the bot's own.
JS_TILES = """
([tileSel, nameSel, speakingSel, selfSel]) => [...document.querySelectorAll(tileSel)].map(t => {
  const has = (sel) => !!sel && (t.matches(sel) || !!t.querySelector(sel));
  const n = nameSel ? t.querySelector(nameSel) : null;
  const name = n ? (n.getAttribute('title') || n.textContent || '')
                 : (t.getAttribute('aria-label') || '').split(',')[0];
  return {name: name.trim(), speaking: has(speakingSel), self: has(selfSel)};
})
"""

# Chat rows described by selectors. Consecutive messages of one person are
# grouped with the name shown once, so a row without a name takes it from its
# group. Ids: the platform's own when present, else author + text + occurrence.
JS_CHAT = """
([msgSel, authorSel, textSel, groupSel, idAttrs]) => {
  const counts = new Map();
  const out = [];
  for (const m of document.querySelectorAll(msgSel)) {
    let a = m.querySelector(authorSel);
    if (!a && groupSel) { const g = m.closest(groupSel); a = g && g.querySelector(authorSel); }
    const author = a ? (a.textContent || '').trim() : '';
    const c = (m.querySelector(textSel) || m).cloneNode(true);
    c.querySelectorAll('i, button, [role="button"], [aria-hidden="true"]').forEach(e => e.remove());
    if (authorSel) c.querySelectorAll(authorSel).forEach(e => e.remove());
    const text = (c.innerText || c.textContent || '').trim();
    if (!text) continue;
    let id = '';
    for (const attr of idAttrs) { id = m.getAttribute(attr) || ''; if (id) break; }
    if (!id) {
      const k = author + '\\u0000' + text;
      counts.set(k, (counts.get(k) || 0) + 1);
      id = 'h:' + k + '\\u0000' + counts.get(k);
    }
    out.push({id, author, text});
  }
  return out;
}
"""


class WebAdapter:
    platform = ""
    SELECTORS: dict[str, str] = {}
    SELF_AUTHORS: set[str] = {"you", "me"}
    # Meet joins with a signed-in Google account; Teams and Zoom join as guests.
    needs_account = False

    def __init__(self, selectors: dict[str, str] | None = None) -> None:
        self.sel = {**self.SELECTORS, **(selectors or {})}
        self.display_name = ""
        self._posted: set[str] = set()  # what the bot itself wrote in the chat

    # -------------------------------------------------------------- lookups
    def _loc(self, page, key: str):
        """The first *visible* match."""
        return page.locator(self.sel[key]).filter(visible=True).first

    async def _visible(self, page, key: str) -> bool:
        if not self.sel.get(key):
            return False
        try:
            return await self._loc(page, key).is_visible()
        except Exception:  # detached page, navigation in progress
            return False

    async def _click_if_visible(self, page, key: str, *, timeout: int = 2_000) -> bool:
        if not await self._visible(page, key):
            return False
        try:
            await self._loc(page, key).click(timeout=timeout)
            return True
        except Exception as exc:
            logger.debug("could not click %s: %s", key, exc)
            return False

    # ------------------------------------------------------------ admission
    async def _in_call(self, page) -> bool:
        """Admitted: the call controls are up AND the waiting-room text is gone."""
        return await self._visible(page, "in_call") and not await self._visible(page, "lobby")

    async def admission(self, page) -> JoinStatus:
        if await self._visible(page, "denied"):
            return "denied"
        if await self._in_call(page):
            return "in_call"
        return "lobby"

    async def _after_join(self, page, *, timeout_ms: int = 30_000) -> JoinStatus:
        """Once "Join" is clicked: lobby, straight in, or refused."""
        loc = page.locator(self.sel["in_call"]).or_(page.locator(self.sel["lobby"]))
        loc = loc.or_(page.locator(self.sel["denied"]))
        try:
            await loc.filter(visible=True).first.wait_for(timeout=timeout_ms)
        except Exception:
            return "lobby"  # still connecting: the runner keeps checking admission()
        return await self.admission(page)

    # ----------------------------------------------------------------- chat
    def _own_text(self, text: str) -> bool:
        lines = [norm(line) for line in text.splitlines() if line.strip()]
        if not lines:
            return False
        return norm(text) in self._posted or all(x in self._posted for x in lines)

    def remember_posted(self, text: str) -> None:
        self._posted.add(norm(text))
        self._posted.update(norm(line) for line in text.splitlines() if line.strip())

    def _is_mine(self, author: str, text: str) -> bool:
        name, tagged_self = clean_name(author)
        return (
            tagged_self
            or name.casefold() in self.SELF_AUTHORS
            or name == self.display_name
            or self._own_text(text)
        )

    async def _open_chat(self, page) -> None:
        if await self._visible(page, "chat_input"):
            return
        if await self._click_if_visible(page, "chat_open"):
            await self._loc(page, "chat_input").wait_for(state="visible", timeout=10_000)

    async def post_chat(self, page, text: str) -> None:
        self.remember_posted(text)  # before sending: it may be read back at once
        await self._open_chat(page)
        box = self._loc(page, "chat_input")
        await box.fill(text)
        send = self._loc(page, "chat_send") if self.sel.get("chat_send") else None
        if send is not None and await send.is_visible() and await send.is_enabled():
            await send.click()
        else:
            await box.press("Enter")

    async def _chat_rows(self, page) -> list[ChatMessage]:
        rows = await page.evaluate(
            JS_CHAT,
            [
                self.sel["chat_message"],
                self.sel.get("chat_author", ""),
                self.sel.get("chat_text", ":scope"),
                self.sel.get("chat_group", ""),
                [a for a in self.sel.get("chat_id_attrs", "").split(",") if a],
            ],
        )
        out = []
        for row in rows:
            author = clean_name(row.get("author") or "")[0]
            text = row.get("text", "")
            out.append(ChatMessage(row["id"], author, text, self._is_mine(row["author"], text)))
        return out

    async def chat_messages(self, page) -> list[ChatMessage]:
        await self._open_chat(page)
        return await self._chat_rows(page)

    # ---------------------------------------------------------------- tiles
    async def _tiles(self, page) -> list[dict]:
        rows = await page.evaluate(
            JS_TILES,
            [
                self.sel["tile"],
                self.sel.get("tile_name", ""),
                self.sel.get("tile_speaking", ""),
                self.sel.get("tile_self", ""),
            ],
        )
        for row in rows:
            row["name"], tagged_self = clean_name(row.get("name", ""))
            row["self"] = bool(row.get("self")) or tagged_self
        return rows

    def _is_self(self, tile: dict) -> bool:
        return bool(tile.get("self")) or tile.get("name") in (self.display_name, "You", "Me")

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

    # ------------------------------------------------------------- in call
    async def keep_devices_off(self, page) -> None:
        for key in ("cam_on", "mic_on"):
            if await self._click_if_visible(page, key):
                logger.info("turned off %s in the call", key.removesuffix("_on"))

    async def has_ended(self, page) -> EndStatus | None:
        if await self._visible(page, "removed"):
            return "removed"
        if await self._visible(page, "ended"):
            return "ended"
        return None

    async def leave(self, page) -> None:
        if await self._click_if_visible(page, "leave"):
            if self.sel.get("leave_confirm"):  # Zoom asks "Leave meeting?"
                try:
                    await self._loc(page, "leave_confirm").click(timeout=3_000)
                except Exception:
                    logger.debug("no leave confirmation shown")
        else:
            logger.debug("leave button not clickable; closing the page instead")
