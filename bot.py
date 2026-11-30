"""
VEXA - payment requests for Discord.

  /setup   add your payment method + connect your email (so payments are detected automatically)
  /bill    post a payment card

Animated emojis in ./emojis (vx_*.gif) are uploaded to the bot automatically on first start.
"""
import asyncio
import email
import hashlib
import imaplib
import logging
import os
import random
import re
import sqlite3
import threading
import time
from decimal import Decimal, ROUND_HALF_UP
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import discord
from cryptography.fernet import Fernet
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vexa")

TOKEN = os.getenv("DISCORD_TOKEN")
# Access: you must be in the hub server AND approved by the owner to use /setup and /bill.
HUB_ID = 1577092817447292988            # the "dev" server (https://discord.gg/yeAzNrVr5j)
OWNER_ID = 1555570569703858269
INVITE = "https://discord.gg/yeAzNrVr5j"
HERE = Path(__file__).parent
DB_PATH = HERE / "vexa.db"
EMOJI_DIR = HERE / "emojis"
EXPIRY_MIN = 60      # invoices expire after this long
POLL_SECONDS = 20    # how often inboxes are checked (only while invoices are open)
MAX_OPEN = 20        # open invoices per person
BRAND = 0x8B5CF6


# --------------------------------------------------------------------------- #
# Encryption for stored app passwords
# --------------------------------------------------------------------------- #
def load_fernet() -> Fernet:
    kp = HERE / "secret.key"
    if not kp.exists():
        kp.write_bytes(Fernet.generate_key())
        try:
            kp.chmod(0o600)
        except OSError:
            pass
    return Fernet(kp.read_text().strip().encode())


FERNET = load_fernet()

# --------------------------------------------------------------------------- #
# Custom emojis (uploaded as *application emojis*; plain symbols if missing)
# --------------------------------------------------------------------------- #
FALLBACK = {"logo": "◆", "wallet": "▪", "user": "▪", "tag": "#", "send": "›", "inbox": "›", "shield": "›",
            "clock": "◷", "info": "ⓘ", "mail": "✉", "check": "✓", "cross": "✕", "card": "▪", "trash": "✕",
            "plus": "+", "key": "•", "dot_pending": "○", "dot_matching": "◐", "dot_paid": "●",
            "dot_expired": "○", "dot_cancelled": "✕"}
CUSTOM: dict = {}


def E(name: str) -> str:
    """Emoji for use inside message text."""
    return CUSTOM.get(name) or FALLBACK.get(name, "•")


def EC(name: str) -> Optional[str]:
    """Emoji for buttons / dropdown options (None if not uploaded)."""
    return CUSTOM.get(name)


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #
METHODS = {
    "cashapp": dict(name="Cash App", hint="Your $Cashtag", senders=["@square.com", "@cash.app"], keywords=[],
                    link=lambda h, a: f"https://cash.app/${quote(h.lstrip('$@ '))}/{a}"),
    "venmo": dict(name="Venmo", hint="Your Venmo username", senders=["@venmo.com"], keywords=[],
                  link=lambda h, a: f"https://venmo.com/{quote(h.lstrip('$@ '))}?txn=pay&amount={a}"),
    "paypal": dict(name="PayPal", hint="PayPal.me name or email", senders=["@paypal.com"], keywords=[],
                   link=lambda h, a: f"https://paypal.me/{quote(h.lstrip('$@ '))}/{a}" if "@" not in h else None),
    "zelle": dict(name="Zelle", hint="Zelle email or phone", senders=[], keywords=["zelle"], link=None),
    "chime": dict(name="Chime", hint="Your $ChimeSign", senders=["@chime.com"], keywords=[], link=None),
    "wise": dict(name="Wise", hint="Wise email or @wisetag", senders=["@wise.com"], keywords=[], link=None),
    "revolut": dict(name="Revolut", hint="Revolut tag or phone", senders=["@revolut.com"], keywords=[], link=None),
    "googlepay": dict(name="Google Pay", hint="Google Pay phone or email",
                      senders=["payments-noreply@google.com"], keywords=[], link=None),
    "skrill": dict(name="Skrill", hint="Skrill email", senders=["@skrill.com"], keywords=[], link=None),
    "payoneer": dict(name="Payoneer", hint="Payoneer email", senders=["@payoneer.com"], keywords=[], link=None),
}

IMAP_HOSTS = {"gmail.com": "imap.gmail.com", "googlemail.com": "imap.gmail.com",
              "outlook.com": "outlook.office365.com", "hotmail.com": "outlook.office365.com",
              "live.com": "outlook.office365.com", "yahoo.com": "imap.mail.yahoo.com",
              "icloud.com": "imap.mail.me.com", "me.com": "imap.mail.me.com", "mac.com": "imap.mail.me.com",
              "aol.com": "imap.aol.com", "fastmail.com": "imap.fastmail.com", "zoho.com": "imap.zoho.com",
              "gmx.com": "imap.gmx.com"}

INCOMING = ("paid you", "sent you", "received", "you got", "you've got", "you’ve got",
            "deposit", "payment from", "money from")
OUTGOING = ("you paid", "you sent", "your payment to", "you've sent", "you’ve sent")


def imap_host(addr: str) -> str:
    dom = addr.split("@")[-1].strip().lower()
    return IMAP_HOSTS.get(dom, f"imap.{dom}")


def money(x) -> str:
    return f"${Decimal(x):,.2f}"


def mask_email(e: str) -> str:
    name, _, dom = e.partition("@")
    return f"{name[:2]}***@{dom}"


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_id INTEGER PRIMARY KEY, imap_host TEXT, imap_user TEXT, imap_pass TEXT, last_uid INTEGER, uidv INTEGER);
CREATE TABLE IF NOT EXISTS methods (user_id INTEGER, key TEXT, handle TEXT, PRIMARY KEY(user_id, key));
CREATE TABLE IF NOT EXISTS invoices (
    ref TEXT PRIMARY KEY, biller_id INTEGER, amount TEXT, payable TEXT,
    channel_id INTEGER, message_id INTEGER, method TEXT, status TEXT,
    created REAL, expires REAL, paid_at REAL);
CREATE TABLE IF NOT EXISTS access (
    user_id INTEGER PRIMARY KEY, status TEXT, requested REAL, decided REAL, dm_message_id INTEGER,
    name TEXT, username TEXT, avatar TEXT, info TEXT, color INTEGER);
"""


class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.c.executescript(SCHEMA)
            for col in ("app_id INTEGER", "token TEXT", "token_at REAL", "matched_uid INTEGER"):      # added in a later version
                try:
                    self.c.execute(f"ALTER TABLE invoices ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            self.c.commit()

    def run(self, sql, args=()):
        with self.lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return cur

    def all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, args)]

    def one(self, sql, args=()):
        rows = self.all(sql, args)
        return rows[0] if rows else None

    # profile / inbox
    def profile(self, uid):
        self.run("INSERT OR IGNORE INTO profiles(user_id) VALUES(?)", (uid,))
        return self.one("SELECT * FROM profiles WHERE user_id=?", (uid,))

    def imap(self, uid):
        p = self.profile(uid)
        if not (p["imap_host"] and p["imap_user"] and p["imap_pass"]):
            return None
        return p["imap_host"], p["imap_user"], FERNET.decrypt(p["imap_pass"].encode()).decode()

    def save_imap(self, uid, host, user, pw, last_uid, uv):
        self.profile(uid)
        self.run("UPDATE profiles SET imap_host=?, imap_user=?, imap_pass=?, last_uid=?, uidv=? WHERE user_id=?",
                 (host, user, FERNET.encrypt(pw.encode()).decode(), last_uid, uv, uid))

    def set_cursor(self, uid, last_uid, uv):
        self.run("UPDATE profiles SET last_uid=?, uidv=? WHERE user_id=?", (last_uid, uv, uid))

    def wipe(self, uid):
        cancelled = [self.update(i["ref"], status="cancelled") for i in self.active(uid)]
        self.run("DELETE FROM methods WHERE user_id=?", (uid,))
        self.run("DELETE FROM profiles WHERE user_id=?", (uid,))
        return cancelled

    # access requests
    def access(self, uid):
        return self.one("SELECT * FROM access WHERE user_id=?", (uid,))

    def access_by_message(self, mid):
        return self.one("SELECT * FROM access WHERE dm_message_id=?", (mid,))

    def save_access(self, uid, **f):
        cols = ["user_id"] + list(f)
        self.run(f"INSERT OR REPLACE INTO access({','.join(cols)}) VALUES({','.join('?' * len(cols))})", (uid, *f.values()))

    def set_access(self, uid, **f):
        cols = ", ".join(f"{k}=?" for k in f)
        self.run(f"UPDATE access SET {cols} WHERE user_id=?", (*f.values(), uid))
        return self.access(uid)

    # payment methods
    def methods(self, uid) -> dict:
        rows = {r["key"]: r["handle"] for r in self.all("SELECT key, handle FROM methods WHERE user_id=?", (uid,))}
        return {k: rows[k] for k in METHODS if k in rows}

    def set_method(self, uid, key, handle):
        if handle:
            self.run("INSERT INTO methods(user_id,key,handle) VALUES(?,?,?) "
                     "ON CONFLICT(user_id,key) DO UPDATE SET handle=excluded.handle", (uid, key, handle))
        else:
            self.run("DELETE FROM methods WHERE user_id=? AND key=?", (uid, key))

    # invoices
    def active(self, uid=None):
        if uid is None:
            return self.all("SELECT * FROM invoices WHERE status IN ('pending','matching') ORDER BY created")
        return self.all("SELECT * FROM invoices WHERE biller_id=? AND status IN ('pending','matching') "
                        "ORDER BY created", (uid,))

    def invoice(self, ref):
        return self.one("SELECT * FROM invoices WHERE ref=?", (ref,))

    def by_message(self, mid):
        return self.one("SELECT * FROM invoices WHERE message_id=?", (mid,))

    def update(self, ref, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        self.run(f"UPDATE invoices SET {cols} WHERE ref=?", (*fields.values(), ref))
        return self.invoice(ref)

    def create_invoice(self, uid, amount: Decimal, channel_id):
        while True:
            ref = f"VX-{random.randint(0, 9999):04d}"
            if not self.invoice(ref):
                break
        # every open invoice of one biller gets a different amount (+1c steps) so payments match unambiguously
        used = {Decimal(i["payable"]) for i in self.active(uid)}
        payable = next((amount + Decimal("0.01") * k for k in range(100)
                        if amount + Decimal("0.01") * k not in used), amount)
        now = time.time()
        self.run("INSERT INTO invoices(ref,biller_id,amount,payable,channel_id,status,created,expires) "
                 "VALUES(?,?,?,?,?,?,?,?)",
                 (ref, uid, str(amount), str(payable), channel_id, "pending", now, now + EXPIRY_MIN * 60))
        return self.invoice(ref)


# --------------------------------------------------------------------------- #
# Email + IMAP (blocking; run via asyncio.to_thread)
# --------------------------------------------------------------------------- #
def _dec(raw) -> str:
    try:
        return str(make_header(decode_header(raw or "")))
    except Exception:
        return raw or ""


def extract_text(msg) -> str:
    parts = []
    for part in msg.walk():
        ct = part.get_content_type()
        if ct in ("text/plain", "text/html") and not part.get_filename():
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
            if ct == "text/html":
                text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
                text = unescape(re.sub(r"<[^>]+>", " ", text))
            parts.append(text)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def parse_message(uid, msg) -> dict:
    try:
        ts = parsedate_to_datetime(msg.get("Date")).timestamp()
    except Exception:
        ts = time.time()
    return dict(uid=uid, ts=ts, sender=parseaddr(msg.get("From", ""))[1].lower(),
                subject=_dec(msg.get("Subject")), body=extract_text(msg),
                auth=" ".join(msg.get_all("Authentication-Results") or []))


def _connect(host, user, pw):
    M = imaplib.IMAP4_SSL(host, 993, timeout=30)
    M.login(user, pw)
    typ, _ = M.select("INBOX", readonly=True)
    if typ != "OK":
        raise RuntimeError("Could not open INBOX")
    return M


def _uids(M, query):
    typ, data = M.uid("SEARCH", None, *query)
    return [int(x) for x in data[0].split()] if data and data[0] else []


def _uidvalidity(M):
    typ, data = M.response("UIDVALIDITY")
    return int(data[0]) if data and data[0] else 0


def _fetch(M, uid):
    typ, data = M.uid("FETCH", str(uid), "(BODY.PEEK[])")
    for item in data or []:
        if isinstance(item, tuple):
            return parse_message(uid, email.message_from_bytes(item[1]))
    return None


def _logout(M):
    try:
        M.logout()
    except Exception:
        pass


def imap_baseline(host, user, pw):
    """Log in (proves the password works) and remember where the inbox is now."""
    M = _connect(host, user, pw)
    try:
        return max(_uids(M, ["ALL"]), default=0), _uidvalidity(M)
    finally:
        _logout(M)


def imap_scan(host, user, pw, n=40):
    """The latest n emails, for an on-demand check."""
    M = _connect(host, user, pw)
    try:
        return [m for m in (_fetch(M, u) for u in _uids(M, ["ALL"])[-n:]) if m]
    finally:
        _logout(M)


def imap_poll(host, user, pw, last_uid, last_uv):
    M = _connect(host, user, pw)
    try:
        uv = _uidvalidity(M)
        if last_uid is None or uv != last_uv:
            return [], max(_uids(M, ["ALL"]), default=0), uv
        new = sorted(u for u in _uids(M, ["UID", f"{last_uid + 1}:*"]) if u > last_uid)
        emails = [m for m in (_fetch(M, u) for u in new[-50:]) if m]
        return emails, max(new, default=last_uid), uv
    finally:
        _logout(M)


def parse_amounts(text: str) -> set:
    out = set()
    for pat in (r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)", r"(\d[\d,]*\.\d{2})\s?USD"):
        for m in re.findall(pat, text, flags=re.I):
            try:
                out.add(Decimal(m.replace(",", "")).quantize(Decimal("0.01"), ROUND_HALF_UP))
            except Exception:
                pass
    return out


def is_incoming(subject: str, body: str) -> bool:
    low = f"{subject} {body[:1500]}".lower()
    return any(k in low for k in INCOMING) and not any(k in subject.lower() for k in OUTGOING)


def detect_method(methods: dict, em: dict) -> Optional[str]:
    low = f"{em['subject']} {em['body'][:2000]}".lower()
    for key in methods:
        m = METHODS[key]
        if any(s in em["sender"] for s in m["senders"]) or any(k in low for k in m["keywords"]):
            return key
    return None


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
STATUS = {  # title, status line, accent colour
    "pending": ("AWAITING PAYMENT", "Waiting for your payment", None),
    "matching": ("MATCHING PAYMENT", "Payment sent, matching…", BRAND),
    "paid": ("PAID", "Payment received", 0x3DDC97),
    "expired": ("EXPIRED", "This request expired", None),
    "cancelled": ("CANCELLED", "Request cancelled", None),
}


class Panel(discord.ui.LayoutView):
    """A dark VEXA container. Items: str -> text, None -> divider, or any ui item (e.g. an ActionRow)."""

    def __init__(self, items, accent=None, owner_id=None, timeout=600):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        c = discord.ui.Container(accent_color=accent)
        for it in items:
            if it is None:
                c.add_item(discord.ui.Separator())
            elif isinstance(it, str):
                c.add_item(discord.ui.TextDisplay(it))
            else:
                c.add_item(it)
        self.add_item(c)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return self.owner_id is None or interaction.user.id == self.owner_id


def button(label, emoji, cb, style=discord.ButtonStyle.secondary, **kw):
    b = discord.ui.Button(label=label, emoji=emoji, style=style, **kw)
    if cb:
        b.callback = cb
    return b


class CardView(discord.ui.LayoutView):
    """The invoice card: interactive while open, plain text once closed."""

    def __init__(self, bot: "VexaBot", inv: Optional[dict] = None):
        super().__init__(timeout=None)
        self.bot = bot
        st = inv["status"] if inv else "pending"
        title, status_line, accent = STATUS[st]
        active = st in ("pending", "matching")

        c = discord.ui.Container(accent_color=accent)
        c.add_item(discord.ui.TextDisplay(f"-# {E('dot_' + st)}  **{title}**"))
        c.add_item(discord.ui.TextDisplay(f"# {money(inv['payable']) if inv else '$0.00'}"))
        lines = [f"{E('wallet')}  {status_line}"]
        if inv:
            lines.append(f"{E('user')}  Requested by <@{inv['biller_id']}>")
            if inv["method"] and active:
                lines.append(f"{E('m_' + inv['method'])}  Paying with {METHODS[inv['method']]['name']}")
        c.add_item(discord.ui.TextDisplay("\n".join(lines)))
        c.add_item(discord.ui.Separator())

        if active:
            keys = list(self.bot.db.methods(inv["biller_id"])) if inv else []
            opts = [discord.SelectOption(label=METHODS[k]["name"], value=k, emoji=EC("m_" + k)) for k in keys]
            sel = discord.ui.Select(custom_id="vx:method", placeholder="Choose how you'll pay",
                                    options=opts or [discord.SelectOption(label="No methods", value="none")])
            sel.callback = self.on_select
            c.add_item(discord.ui.ActionRow(sel))
        steps = {"pending": f"{E('send')} **Send**  ──  {E('inbox')} Matching  ──  {E('shield')} Paid",
                 "matching": f"{E('send')} Send  ──  {E('inbox')} **Matching**  ──  {E('shield')} Paid",
                 "paid": f"{E('send')} Send  ──  {E('inbox')} Matching  ──  {E('shield')} **Paid**"}
        if st in steps:
            c.add_item(discord.ui.TextDisplay(steps[st] + (
                f"\n-# {E('info')}  Pick a method, then send the exact amount." if st == "pending" else "")))
        if active:
            c.add_item(discord.ui.ActionRow(
                button("Mark paid", EC("check"), self.on_markpaid, custom_id="vx:paid"),
                button("Cancel", EC("cross"), self.on_cancel, custom_id="vx:cancel")))
        tail = f"-# {E('tag')}  Ref {inv['ref'] if inv else 'VX-0000'}"
        if inv and active:
            tail += f"  ·  {E('clock')}  Expires <t:{int(inv['expires'])}:R>"
        elif inv and st == "paid":
            tail += f"  ·  <t:{int(inv['paid_at'])}:f>"
        c.add_item(discord.ui.TextDisplay(tail))
        self.add_item(c)

    async def on_select(self, interaction: discord.Interaction):
        db = self.bot.db
        inv = db.by_message(interaction.message.id)
        if not inv or inv["status"] not in ("pending", "matching"):
            return await interaction.response.send_message("This request is no longer active.", ephemeral=True)
        key = interaction.data["values"][0]
        handle = db.methods(inv["biller_id"]).get(key)
        if not handle:
            return await interaction.response.send_message("That method isn't available.", ephemeral=True)
        inv = db.update(inv["ref"], method=key)
        await interaction.response.send_message(view=PayView(self.bot, inv, key, handle), ephemeral=True)
        await self.bot.refresh_message(inv)

    async def on_markpaid(self, interaction: discord.Interaction):
        bot = self.bot
        inv = bot.db.by_message(interaction.message.id)
        if not inv or inv["status"] not in ("pending", "matching"):
            return await interaction.response.send_message("Already closed.", ephemeral=True)
        if interaction.user.id != inv["biller_id"]:
            return await interaction.response.send_message("Only the person who billed can do this.", ephemeral=True)
        if not bot.db.imap(inv["biller_id"]):          # no inbox connected, nothing to check
            await interaction.response.defer()
            return await bot.mark_paid(inv)
        await interaction.response.defer(ephemeral=True, thinking=True)
        em, err = await bot.scan_for_payment(inv)
        if em:
            await bot.mark_paid(inv, email_uid=em["uid"])
            return await interaction.followup.send(view=Panel(
                [f"-# {E('dot_paid')}  **PAYMENT FOUND**", f"# {money(inv['payable'])}",
                 f"Matched your email \"{em['subject'][:80]}\" and marked this paid."], accent=0x3DDC97), ephemeral=True)

        async def anyway(i: discord.Interaction):
            cur = bot.db.invoice(inv["ref"])
            if cur["status"] in ("pending", "matching"):
                await bot.mark_paid(cur)
            await i.response.edit_message(view=Panel([f"-# {E('dot_paid')}  **MARKED PAID**", "Done."], accent=0x3DDC97))

        why = err or "I didn't find a payment for this amount in your email yet. Emails can take a minute to arrive."
        await interaction.followup.send(view=Panel(
            [f"-# {E('dot_matching')}  **NOT FOUND YET**", f"# {money(inv['payable'])}", why,
             discord.ui.ActionRow(button("Mark paid anyway", EC("check"), anyway))],
            accent=BRAND, owner_id=inv["biller_id"]), ephemeral=True)

    async def on_cancel(self, interaction: discord.Interaction):
        inv = self.bot.db.by_message(interaction.message.id)
        if not inv or inv["status"] not in ("pending", "matching"):
            return await interaction.response.send_message("Already closed.", ephemeral=True)
        if interaction.user.id != inv["biller_id"]:
            return await interaction.response.send_message("Only the person who billed can do this.", ephemeral=True)
        inv = self.bot.db.update(inv["ref"], status="cancelled")
        await interaction.response.edit_message(view=CardView(self.bot, inv))


class PayView(discord.ui.LayoutView):
    """What the payer sees after choosing a method (private to them)."""

    def __init__(self, bot, inv, key, handle):
        super().__init__(timeout=900)
        self.bot, self.ref = bot, inv["ref"]
        amt = f"{Decimal(inv['payable']):.2f}"
        m = METHODS[key]
        c = discord.ui.Container(accent_color=BRAND)
        c.add_item(discord.ui.TextDisplay(f"-# {E('m_' + key)}  **PAY WITH {m['name'].upper()}**"))
        c.add_item(discord.ui.TextDisplay(f"# {money(amt)}\n-# Send exactly this amount"))
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(f"**Send to**\n```{handle}```"))
        row = discord.ui.ActionRow()
        url = m["link"](handle, amt) if m["link"] else None
        if url:
            row.add_item(discord.ui.Button(label=f"Open {m['name']}", url=url, emoji=EC("m_" + key)))
        row.add_item(button("I've sent it", EC("send"), self.on_sent, style=discord.ButtonStyle.success))
        c.add_item(row)
        c.add_item(discord.ui.TextDisplay(f"-# {E('info')}  The exact amount is how VEXA finds your payment."))
        self.add_item(c)

    async def on_sent(self, interaction: discord.Interaction):
        inv = self.bot.db.invoice(self.ref)
        if inv and inv["status"] == "pending":
            await self.bot.refresh_message(self.bot.db.update(self.ref, status="matching"))
        await interaction.response.edit_message(view=Panel(
            [f"-# {E('dot_matching')}  **MATCHING**", "# Got it", "Watching for your payment. The card updates by itself."],
            accent=BRAND))


# ---- /setup ---------------------------------------------------------------- #
class MethodModal(discord.ui.Modal):
    def __init__(self, bot, uid, key):
        super().__init__(title=f"{METHODS[key]['name']}"[:45])
        self.bot, self.uid, self.key = bot, uid, key
        self.handle = discord.ui.TextInput(label=METHODS[key]["hint"][:45], required=False, max_length=100,
                                           default=bot.db.methods(uid).get(key),
                                           placeholder="Leave empty to remove")
        self.add_item(self.handle)

    async def on_submit(self, interaction: discord.Interaction):
        self.bot.db.set_method(self.uid, self.key, self.handle.value.strip().replace("`", ""))
        await interaction.response.edit_message(view=setup_view(self.bot, self.uid))


class InboxModal(discord.ui.Modal, title="Connect your email"):
    def __init__(self, bot, uid):
        super().__init__()
        self.bot, self.uid = bot, uid
        self.addr = discord.ui.TextInput(label="Email address", placeholder="you@gmail.com")
        self.pw = discord.ui.TextInput(label="App password (not your login password)",
                                       placeholder="Gmail: myaccount.google.com/apppasswords")
        self.add_item(self.addr)
        self.add_item(self.pw)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        addr, pw = self.addr.value.strip(), self.pw.value.replace(" ", "")
        host = imap_host(addr)
        try:
            top, uv = await asyncio.to_thread(imap_baseline, host, addr, pw)
        except Exception:
            return await interaction.followup.send(
                "Couldn't sign in. Make sure you used an **app password** (not your normal password) and that "
                "IMAP is turned on in your email settings.", ephemeral=True)
        self.bot.db.save_imap(self.uid, host, addr, pw, top, uv)
        await interaction.edit_original_response(view=setup_view(self.bot, self.uid))


def setup_view(bot: "VexaBot", uid: int) -> Panel:
    db = bot.db
    methods = db.methods(uid)
    inbox = db.imap(uid)

    async def on_pick(i: discord.Interaction):
        await i.response.send_modal(MethodModal(bot, uid, i.data["values"][0]))

    async def on_inbox(i: discord.Interaction):
        await i.response.send_modal(InboxModal(bot, uid))

    async def on_wipe(i: discord.Interaction):
        await i.response.edit_message(view=wipe_view(bot, uid))

    sel = discord.ui.Select(placeholder="Pick a payment method to add or edit", options=[
        discord.SelectOption(label=m["name"], value=k, emoji=EC("m_" + k),
                             description=f"Added · {methods[k]}"[:100] if k in methods else None)
        for k, m in METHODS.items()])
    sel.callback = on_pick

    added = "\n".join(f"{E('m_' + k)}  **{METHODS[k]['name']}**  `{h}`" for k, h in methods.items()) \
        or "-# Nothing added yet"
    mail = (f"{E('mail')}  `{mask_email(inbox[1])}`" if inbox else
            "-# Not connected. You'll tap **Mark paid** yourself.")
    return Panel([
        f"-# {E('logo')}  **VEXA**\n# Setup\n-# Only you can see this.",
        None,
        f"**1 · Add how you get paid**\n{added}",
        discord.ui.ActionRow(sel),
        None,
        f"**2 · Connect your email**\n-# VEXA reads payment emails to confirm payments for you.\n{mail}",
        discord.ui.ActionRow(button("Connect email" if not inbox else "Change email", EC("mail"), on_inbox,
                                    style=discord.ButtonStyle.primary),
                             button("Delete my data", EC("trash"), on_wipe)),
    ], accent=BRAND, owner_id=uid)


def wipe_view(bot, uid) -> Panel:
    async def yes(i: discord.Interaction):
        cancelled = bot.db.wipe(uid)
        await i.response.edit_message(view=Panel(
            [f"-# {E('logo')}  **VEXA**", "# Deleted", "Your methods and email login are gone."], owner_id=uid))
        for inv in cancelled:
            await bot.refresh_message(inv)

    async def no(i: discord.Interaction):
        await i.response.edit_message(view=setup_view(bot, uid))

    return Panel([f"-# {E('logo')}  **VEXA**", "# Delete everything?",
                  "This removes your payment methods and email login, and cancels your open invoices.",
                  discord.ui.ActionRow(button("Yes, delete", EC("trash"), yes, style=discord.ButtonStyle.danger),
                                       button("Back", None, no))], owner_id=uid)


# --------------------------------------------------------------------------- #
# Bot
# --------------------------------------------------------------------------- #
# ---- access: profile check, request panel, owner approval ------------------------ #
RISK = {"LOW": 0x3DDC97, "MEDIUM": 0xF0B232, "HIGH": 0xED4245}


def human_age(delta) -> str:
    d = delta.total_seconds() / 86400
    if d < 1:
        return f"{max(1, int(delta.total_seconds() // 3600))} hours"
    if d < 60:
        return f"{int(d)} days"
    if d < 730:
        return f"{int(d // 30)} months"
    return f"{int(d // 365)} years"


def assess(user, member) -> tuple:
    """Return (risk level, reasons, info text) for the owner's approval panel."""
    now = discord.utils.utcnow()
    age = now - user.created_at
    days = age.total_seconds() / 86400
    score, reasons = 0, []
    if days < 7:
        score += 3; reasons.append("Fresh account, created less than a week ago")
    elif days < 30:
        score += 2; reasons.append("Account is less than a month old")
    elif days < 90:
        score += 1; reasons.append("Account is less than 3 months old")
    joined = getattr(member, "joined_at", None)
    if joined:
        jd = (now - joined).total_seconds() / 86400
        if jd < 1:
            score += 2; reasons.append("Just joined this server")
        elif jd < 7:
            score += 1; reasons.append("Joined this server this week")
    if user.avatar is None:
        score += 1; reasons.append("Default profile picture")
    if user.bot:
        score += 5; reasons.append("This account is a bot")
    level = "HIGH" if score >= 4 else "MEDIUM" if score >= 2 else "LOW"
    if not reasons:
        reasons.append("Established account, nothing unusual")
    created = f"<t:{int(user.created_at.timestamp())}:D>  ·  **{human_age(age)} old**"
    lines = [f"**Account created**  {created}"]
    if joined:
        lines.append(f"**Joined server**  <t:{int(joined.timestamp())}:D>  ·  <t:{int(joined.timestamp())}:R>")
    lines.append(f"**Profile picture**  {'Custom' if user.avatar else 'Default'}")
    tag = "  ·  FRESH ACCOUNT" if days < 7 else ""
    lines.append(f"\n**Risk level**  **{level}**{tag}")
    lines += [f"-# • {r}" for r in reasons]
    return level, reasons, "\n".join(lines)


class PanelView(discord.ui.LayoutView):
    """The 'Request access' panel posted with !panel. Persistent."""

    def __init__(self, bot: "VexaBot"):
        super().__init__(timeout=None)
        self.bot = bot
        c = discord.ui.Container(accent_color=BRAND)
        c.add_item(discord.ui.TextDisplay(f"-# {E('logo')}  **VEXA**\n# Request access"))
        c.add_item(discord.ui.TextDisplay("Tap the button to ask the owner for access to VEXA.\n"
                                          "You'll get a DM as soon as you're approved."))
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.ActionRow(button("Request access", EC("key"), self.on_request,
                                               style=discord.ButtonStyle.primary, custom_id="vx:access:request")))
        self.add_item(c)

    async def on_request(self, interaction: discord.Interaction):
        uid, db = interaction.user.id, self.bot.db
        row = db.access(uid)
        if uid == OWNER_ID or (row and row["status"] == "approved"):
            return await interaction.response.send_message("You already have access.", ephemeral=True)
        if row and row["status"] == "pending":
            return await interaction.response.send_message("Your request is already with the owner. Hang tight.", ephemeral=True)
        if row and row["status"] == "declined" and time.time() - (row["decided"] or 0) < 86400:
            return await interaction.response.send_message("Your last request was declined. Try again tomorrow.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        user = interaction.user
        level, _, info = assess(user, user if isinstance(user, discord.Member) else None)
        db.save_access(uid, status="pending", requested=time.time(), name=user.display_name, username=user.name,
                       avatar=user.display_avatar.url, info=info, color=RISK[level])
        try:
            owner = await self.bot.fetch_user(OWNER_ID)
            msg = await owner.send(view=RequestView(self.bot, db.access(uid)))
        except discord.HTTPException:
            db.run("DELETE FROM access WHERE user_id=?", (uid,))
            return await interaction.followup.send("I couldn't reach the owner right now. Try again in a bit.", ephemeral=True)
        db.set_access(uid, dm_message_id=msg.id)
        await interaction.followup.send("Request sent. You'll get a DM when the owner answers.", ephemeral=True)


class RequestView(discord.ui.LayoutView):
    """What the owner receives in DMs. Persistent; buttons only while pending."""

    def __init__(self, bot: "VexaBot", req: Optional[dict] = None):
        super().__init__(timeout=None)
        self.bot = bot
        st = req["status"] if req else "pending"
        c = discord.ui.Container(accent_color=req["color"] if req else BRAND)
        label = {"pending": "ACCESS REQUEST", "approved": "APPROVED", "declined": "DECLINED", "revoked": "REVOKED"}[st]
        c.add_item(discord.ui.TextDisplay(f"-# {E('logo')}  **{label}**"))
        if req:
            head = discord.ui.TextDisplay(f"# {req['name']}\n@{req['username']}  ·  `{req['user_id']}`")
            c.add_item(discord.ui.Section(head, accessory=discord.ui.Thumbnail(req["avatar"])))
            c.add_item(discord.ui.Separator())
            c.add_item(discord.ui.TextDisplay(req["info"]))
            c.add_item(discord.ui.Separator())
        if st == "pending":
            c.add_item(discord.ui.ActionRow(
                button("Accept", EC("check"), self.on_accept, style=discord.ButtonStyle.success, custom_id="vx:req:accept"),
                button("Decline", EC("cross"), self.on_decline, style=discord.ButtonStyle.danger, custom_id="vx:req:decline")))
        if req:
            c.add_item(discord.ui.TextDisplay(f"-# Requested <t:{int(req['requested'])}:R>"
                                              + (f"  ·  {st.capitalize()} <t:{int(req['decided'])}:R>" if req["decided"] else "")))
        self.add_item(c)

    async def _decide(self, interaction: discord.Interaction, status: str):
        if interaction.user.id != OWNER_ID:
            return await interaction.response.send_message("Only the owner can do this.", ephemeral=True)
        req = self.bot.db.access_by_message(interaction.message.id)
        if not req or req["status"] != "pending":
            return await interaction.response.send_message("Already handled.", ephemeral=True)
        req = self.bot.db.set_access(req["user_id"], status=status, decided=time.time())
        self.bot.access_cache.pop(req["user_id"], None)
        await interaction.response.edit_message(view=RequestView(self.bot, req))
        ok = status == "approved"
        try:
            user = await self.bot.fetch_user(req["user_id"])
            await user.send(view=Panel(
                [f"-# {E('logo')}  **VEXA**", "# You're in" if ok else "# Not this time",
                 "The owner approved your request. You can now use `/setup` and `/bill`." if ok
                 else "The owner declined your request. You can ask again in 24 hours."],
                accent=0x3DDC97 if ok else 0xED4245))
        except discord.HTTPException:
            pass   # their DMs are closed; they'll see it when they try a command

    async def on_accept(self, interaction: discord.Interaction):
        await self._decide(interaction, "approved")

    async def on_decline(self, interaction: discord.Interaction):
        await self._decide(interaction, "declined")


class AccessTree(app_commands.CommandTree):
    """Every command needs: be in the hub server + be approved (the owner always can)."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        ok, why = await self.client.access_state(interaction.user.id)
        if not ok:
            await interaction.response.send_message(why, ephemeral=True)
        return ok


INTENTS = discord.Intents.default()
INTENTS.message_content = True      # needed for the !panel command (turn it on in the Developer Portal)


class VexaBot(discord.Client):
    def __init__(self):
        super().__init__(intents=INTENTS,
                         activity=discord.Activity(type=discord.ActivityType.watching, name="for payments"))
        self.tree = AccessTree(self)
        self.access_cache = {}
        self.db = DB(DB_PATH)
        self.sem = asyncio.Semaphore(5)

    async def load_emojis(self):
        """Find the VEXA emojis. Order: the bot's own emojis (auto-uploaded from ./emojis),
        then any vx_* emojis already uploaded to a server the bot is in."""
        files = {f.stem: f for f in sorted(EMOJI_DIR.glob("vx_*.png"))}
        files.update({f.stem: f for f in sorted(EMOJI_DIR.glob("vx_*.gif"))})   # GIF wins
        if files:
            try:
                existing = {e.name: e for e in await self.fetch_application_emojis()}
            except Exception as ex:
                existing = None
                log.warning("Could not use the bot's own emojis (%s).", ex)
            if existing is not None:
                # if the emoji files changed since the last upload, replace the bot's copies
                digest = hashlib.sha1(b"".join(f.read_bytes() for f in files.values())).hexdigest()
                vfile = HERE / "emoji_version.txt"
                stale = not vfile.exists() or vfile.read_text().strip() != digest
                todo = [n for n, f in files.items()
                        if stale or n not in existing or (f.suffix == ".gif" and not existing[n].animated)]
                if todo:
                    log.info("Uploading %d emojis to the bot (about a minute)...", len(todo))
                failed = False
                for name, f in files.items():
                    e = existing.get(name)
                    if e is not None and (stale or (f.suffix == ".gif" and not e.animated)):
                        try:
                            await e.delete()
                        except discord.HTTPException:
                            pass
                        e = None
                    if e is None:
                        try:
                            e = await self.create_application_emoji(name=name, image=f.read_bytes())
                        except discord.HTTPException as ex:
                            log.warning("Emoji %s failed: %s", name, ex)
                            failed = True
                            continue
                    CUSTOM[name[3:]] = str(e)
                if not failed:
                    vfile.write_text(digest)
        if not files:
            log.warning("No emoji files found in %s. Put the 'emojis' folder (from vexa_emojis.zip) next to bot.py, "
                        "or upload the emojis to your server.", EMOJI_DIR)
        log.info("Bot emojis ready: %d", len(CUSTOM))

    def load_server_emojis(self):
        """Use vx_* emojis that were uploaded by hand to a server the bot is in (needs the server list, so run after connect)."""
        n = 0
        for e in self.emojis:
            if e.name.startswith("vx_") and e.name[3:] not in CUSTOM and e.available:
                CUSTOM[e.name[3:]] = str(e)
                n += 1
        if n:
            log.info("Using %d emojis from your server", n)
        if not CUSTOM:
            log.warning("No VEXA emojis found, using plain symbols.")

    async def setup_hook(self):
        await self.load_emojis()
        self.add_view(CardView(self))
        self.add_view(PanelView(self))
        self.add_view(RequestView(self))
        synced = await self.tree.sync()
        log.info("Discord accepted %d commands", len(synced))
        for c in self.tree.get_commands():
            ctx, inst = c.allowed_contexts, c.allowed_installs
            log.info("Command /%s | DMs and group chats: %s | installable on your account: %s", c.name,
                     "yes" if ctx and ctx.dm_channel and ctx.private_channel else "NO",
                     "yes" if inst and inst.user else "NO")
        self.poll.start()
        self.expirer.start()

    async def on_ready(self):
        if not self.get_guild(HUB_ID):
            log.warning("The bot is not in the access server (%s). Add it there so access checks can work.", HUB_ID)
        self.load_server_emojis()
        log.info("Logged in as %s  |  emojis loaded: %d", self.user, len(CUSTOM))
        log.info("INSTALL ON YOUR ACCOUNT (DMs): https://discord.com/oauth2/authorize?client_id=%s&integration_type=1&scope=applications.commands",
                 self.application_id)
        log.info("INSTALL IN A SERVER: https://discord.com/oauth2/authorize?client_id=%s&integration_type=0&scope=bot+applications.commands",
                 self.application_id)

    # -- access --
    async def in_hub(self, uid: int) -> bool:
        hit = self.access_cache.get(uid)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        hub = self.get_guild(HUB_ID)
        if hub is None:
            return False
        try:
            await hub.fetch_member(uid)
            ok = True
        except discord.NotFound:
            ok = False
        except discord.HTTPException:
            return False
        self.access_cache[uid] = (time.time(), ok)
        return ok

    async def access_state(self, uid: int):
        """(allowed, message to show if not)."""
        if uid == OWNER_ID:
            return True, ""
        if not await self.in_hub(uid):
            return False, f"You need to be in the VEXA server to use this bot.\n{INVITE}"
        row = self.db.access(uid)
        if row and row["status"] == "approved":
            return True, ""
        if row and row["status"] == "pending":
            return False, "Your access request is waiting for the owner. You'll get a DM when it's answered."
        return False, f"You need access first. Tap **Request access** on the panel in the VEXA server.\n{INVITE}"

    async def on_message(self, m: discord.Message):
        if m.author.id != OWNER_ID or not m.guild or m.guild.id != HUB_ID:
            return
        parts = m.content.strip().split()
        if not parts:
            return
        cmd = parts[0].lower()
        if cmd == "!panel":
            await m.channel.send(view=PanelView(self))
            try:
                await m.delete()
            except discord.HTTPException:
                pass
        elif cmd == "!revoke":
            uid = m.mentions[0].id if m.mentions else (int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None)
            if not uid or not self.db.access(uid):
                return await m.reply("Usage: `!revoke @user` (they must have requested access before).", mention_author=False)
            self.db.set_access(uid, status="revoked", decided=time.time())
            self.access_cache.pop(uid, None)
            await m.reply(f"Access removed for <@{uid}>.", mention_author=False,
                          allowed_mentions=discord.AllowedMentions.none())

    async def on_guild_emojis_update(self, guild, before, after):
        self.load_server_emojis()

    async def _channel(self, cid):
        return self.get_channel(cid) or await self.fetch_channel(cid)

    async def refresh_message(self, inv) -> bool:
        """Redraw an invoice card. Returns False if it couldn't be edited."""
        if not inv or not inv["message_id"]:
            return False
        try:
            msg = await (await self._channel(inv["channel_id"])).fetch_message(inv["message_id"])
            await msg.edit(view=CardView(self, inv))
            return True
        except (discord.HTTPException, AttributeError):
            pass
        # The bot isn't in this channel (DM / group chat / app installed on a person). Discord only allows
        # editing through the command's token, which works for 15 minutes.
        if inv.get("token") and time.time() - (inv.get("token_at") or 0) < 14 * 60:
            try:
                wh = discord.Webhook.partial(inv["app_id"], inv["token"], client=self)
                await wh.edit_message(inv["message_id"], view=CardView(self, inv))
                return True
            except (discord.HTTPException, TypeError):
                pass
        log.warning("Could not edit card %s", inv["ref"])
        return False

    async def mark_paid(self, inv, email_uid=None):
        inv = self.db.update(inv["ref"], status="paid", paid_at=time.time(), matched_uid=email_uid)
        await self.refresh_message(inv)
        text = f"{E('dot_paid')}  **{money(inv['payable'])}** received  ·  `{inv['ref']}`"
        try:
            ch = await self._channel(inv["channel_id"])
            await ch.get_partial_message(inv["message_id"]).reply(
                f"<@{inv['biller_id']}> {text}",
                mention_author=False, allowed_mentions=discord.AllowedMentions(users=True))
        except (discord.HTTPException, AttributeError):
            try:    # couldn't post in that channel, so tell the biller privately
                await (await self.fetch_user(inv["biller_id"])).send(text)
            except discord.HTTPException:
                pass

    def find_match(self, uid, em, invoices):
        """Which of these open invoices does this email pay? (None if none)."""
        key = detect_method(self.db.methods(uid), em)
        if not key or not is_incoming(em["subject"], em["body"]):
            return None
        if em["auth"] and "dkim=pass" not in em["auth"].lower():
            log.warning("Ignored a %s email that failed DKIM", key)   # likely spoofed
            return None
        amounts = parse_amounts(f"{em['subject']} {em['body']}")
        now = time.time()
        for inv in invoices:
            if inv["expires"] > now and em["ts"] >= inv["created"] - 300 and Decimal(inv["payable"]) in amounts:
                return inv
        return None

    async def handle_email(self, uid, em):
        inv = self.find_match(uid, em, self.db.active(uid))
        if inv:
            await self.mark_paid(inv, email_uid=em["uid"])

    async def scan_for_payment(self, inv):
        """Look through the biller's latest emails for this invoice's payment.
        Returns (found_email or None, error text or None)."""
        creds = self.db.imap(inv["biller_id"])
        try:
            emails = await asyncio.to_thread(imap_scan, *creds)
        except Exception as ex:
            log.error("Inbox scan failed for %s: %s", inv["biller_id"], ex)
            return None, "I couldn't read your email."
        used = {r["matched_uid"] for r in self.db.all(
            "SELECT matched_uid FROM invoices WHERE biller_id=? AND matched_uid IS NOT NULL", (inv["biller_id"],))}
        for em in sorted(emails, key=lambda e: -e["ts"]):
            if em["uid"] not in used and self.find_match(inv["biller_id"], em, [inv]):
                return em, None
        return None, None

    async def poll_profile(self, uid):
        async with self.sem:
            creds, p = self.db.imap(uid), self.db.profile(uid)
            try:
                emails, top, uv = await asyncio.to_thread(imap_poll, *creds, p["last_uid"], p["uidv"])
            except Exception as ex:
                return log.error("Inbox check failed for %s: %s", uid, ex)
            self.db.set_cursor(uid, top, uv)
            for em in emails:
                try:
                    await self.handle_email(uid, em)
                except Exception:
                    log.exception("Failed handling email")

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll(self):
        uids = [u for u in {i["biller_id"] for i in self.db.active()} if self.db.imap(u)]
        if uids:
            await asyncio.gather(*(self.poll_profile(u) for u in uids))

    @tasks.loop(seconds=30)
    async def expirer(self):
        now = time.time()
        for inv in self.db.active():
            if inv["expires"] <= now:
                await self.refresh_message(self.db.update(inv["ref"], status="expired"))

    @poll.before_loop
    @expirer.before_loop
    async def _ready(self):
        await self.wait_until_ready()


bot = VexaBot()


@bot.tree.command(name="setup", description="Set up how you get paid")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def setup(interaction: discord.Interaction):
    await interaction.response.send_message(view=setup_view(bot, interaction.user.id), ephemeral=True)


@bot.tree.command(name="bill", description="Request a payment")
@app_commands.describe(amount="Amount in USD")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def bill(interaction: discord.Interaction, amount: app_commands.Range[float, 0.01, 100000.0]):
    uid = interaction.user.id
    if not bot.db.methods(uid):
        return await interaction.response.send_message("Run `/setup` first and add a payment method.", ephemeral=True)
    if len(bot.db.active(uid)) >= MAX_OPEN:
        return await interaction.response.send_message("You have too many open requests. Cancel or finish some first.",
                                                       ephemeral=True)
    amt = Decimal(str(amount)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    inv = bot.db.create_invoice(uid, amt, interaction.channel_id)
    await interaction.response.send_message(view=CardView(bot, inv), allowed_mentions=discord.AllowedMentions.none())
    msg = await interaction.original_response()
    bot.db.update(inv["ref"], message_id=msg.id, app_id=interaction.application_id, token=interaction.token, token_at=time.time())
    tips = []
    if inv["payable"] != inv["amount"]:
        tips.append(f"Another open request already uses {money(inv['amount'])}, so this one asks for "
                    f"**{money(inv['payable'])}**.")
    if not bot.db.imap(uid):
        tips.append("No email connected, so tap **Mark paid** on the card when it arrives (or connect one in `/setup`).")
    if tips:
        await interaction.followup.send("\n".join(tips), ephemeral=True)


@bot.tree.error
async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    if isinstance(error, app_commands.CheckFailure):
        return   # the access check already told the user
    log.exception("Command error", exc_info=error)
    await send("Something went wrong. Try again.", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Put your bot token in .env as DISCORD_TOKEN=...")
    try:
        bot.run(TOKEN)
    except discord.PrivilegedIntentsRequired:
        raise SystemExit("\nTurn on 'Message Content Intent': Discord Developer Portal -> your app -> Bot -> "
                         "Privileged Gateway Intents -> Message Content Intent -> Save, then start again.")
