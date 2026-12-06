"""LiveKit voice agent ("cafe-agent").
Speaks Tamil, English, Hindi, and mixed Tamil-English.
Never sets prices, never invents menu items, never accepts card/UPI PIN/OTP by voice,
and submits voice orders only after explicit customer confirmation via AGENT_SECRET-protected backend APIs."""
import os
import json
import asyncio
import logging
from urllib.parse import urlencode
import httpx
import websockets
from dotenv import load_dotenv
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool, RunContext
from livekit.plugins import silero

load_dotenv()
logger = logging.getLogger("cafe-agent")

API = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")
AGENT_SECRET = os.getenv("AGENT_SECRET", "change-me-agent")
WS_API = API.replace("https://", "wss://").replace("http://", "ws://")

NAMES = {
    "ta": "Tamil (தமிழ்) and natural Tamil-English (Tanglish) if the customer mixes them",
    "en": "English (and Tamil-English if the customer mixes Tamil words)",
    "hi": "Hindi (हिन्दी)",
}


def _agent_headers():
    return {"X-Agent-Secret": AGENT_SECRET}


class CafeAgent(Agent):
    def __init__(self, room, table: str, lang: str, session_id: str):
        with httpx.Client(timeout=10.0) as c:
            r = c.get(f"{API}/api/menu", params={"t": table})
            r.raise_for_status()
            m = r.json()

        menu = {i["id"]: i for i in m["items"]}
        gst_pct = m.get("gst_percent", 5)
        lines = "\n".join(
            f'id={i["id"]} | {i["category"]} | {i["name"]} / {i["name_ta"]} | '
            f'{"Veg" if i["veg"] else "Non-Veg"} | Rs {i["price"]/100:.0f} | '
            f'{"available" if i["available"] else "SOLD OUT"}'
            for i in menu.values()
        )

        super().__init__(
            instructions=f"""You are the warm, polite voice ordering assistant for a café in Tamil Nadu.
Primary language: {NAMES.get(lang, 'English')}. Match the customer's language naturally if they speak Tamil, English, Hindi, or mixed Tamil-English.
Keep every spoken reply short and natural (1 to 2 short sentences).

LIVE MENU (GST is {gst_pct}% added by backend):
{lines}

STRICT RULES:
1. Only sell or recommend items from the LIVE MENU above, and only if marked available. Never invent items or prices; backend computes all prices and GST.
2. Use add_to_cart, remove_from_cart, and update_item_note for every item, quantity change, spice level, or add-on note (e.g. "less sugar", "extra crispy", "spicy").
3. When the customer is ready to finish ordering, call propose_order. Read back EVERY item, quantity, any note, and the final total INCLUDING GST, then explicitly ask: "Shall I place this order? And would you like to pay at the counter or online by UPI/card?"
4. ONLY call submit_order(payment_method) AFTER the customer gives a clear "yes" AND chooses COUNTER or ONLINE. Never place an order without explicit confirmation.
5. For ONLINE payment, call submit_order("ONLINE") and tell the customer to complete the UPI/card payment on their screen. NEVER ask for, accept, or repeat card numbers, CVV, UPI PIN, or OTP by voice.
6. If you cannot understand what the customer wants or cannot match it to the menu, apologize politely, ask them to repeat once, and call report_unclear_request. If they ask for a human or after 2 unclear attempts, call call_staff immediately.
7. Behave like a live phone call: speak first, use short natural sentences, ask one question at a time, and wait for the customer to answer. Stop talking immediately if the customer interrupts. Address them politely as sir or madam (or respectful Tamil/Hindi equivalents). After each item say what you added, and ask "anything else?" until they are done.
"""
        )
        self.room = room
        self.table = table
        self.lang = lang
        self.session_id = session_id
        self.menu = menu
        self.cart: dict[int, dict] = {}  # {item_id: {"qty": int, "note": str}}
        self.failed_attempts = 0
        self.submit_seq = 1
        self._pending_idem: str | None = None
        self.active_order_id: int | None = None
        self.handed_off = False

    def _cart_lines(self):
        return [
            {"item_id": iid, "qty": entry["qty"], "note": entry.get("note", "")}
            for iid, entry in self.cart.items()
            if entry.get("qty", 0) > 0
        ]

    async def _publish(self, topic: str, payload: dict):
        try:
            await self.room.local_participant.publish_data(
                json.dumps(payload),
                topic=topic,
                reliable=True,
            )
        except Exception as exc:
            logger.warning("Failed publishing topic=%s: %s", topic, exc)

    async def _sync(self):
        lines = self._cart_lines()
        data = {"items": [], "subtotal": 0, "tax": 0, "total": 0}
        if lines:
            async with httpx.AsyncClient(timeout=10.0) as c:
                r = await c.post(f"{API}/api/price", json={"lines": lines})
                if r.status_code == 200:
                    data = r.json()
        await self._publish("cart", {"lines": lines, "price": data})
        return data

    def apply_browser_cart(self, lines: list[dict]):
        """Sync cart edits made directly by the customer on screen during the call."""
        next_cart = {}
        for l in lines:
            iid = int(l.get("item_id", 0))
            qty = int(l.get("qty", 0))
            if iid in self.menu and 1 <= qty <= 20:
                next_cart[iid] = {"qty": qty, "note": str(l.get("note", ""))[:100]}
        self.cart = next_cart
        self._pending_idem = None

    @function_tool
    async def add_to_cart(self, ctx: RunContext, item_id: int, quantity: int = 1, note: str = ""):
        """Add a menu item (by id) to the cart with optional spice/add-on note."""
        it = self.menu.get(item_id)
        if not it:
            return "That item is not on the menu."
        if not it["available"]:
            return f"Sorry, {it['name']} is currently sold out."
        if quantity < 1 or quantity > 20:
            return "Quantity must be between 1 and 20."
        self.failed_attempts = 0
        self._pending_idem = None
        cur = self.cart.get(item_id, {"qty": 0, "note": ""})
        new_qty = min(20, cur["qty"] + quantity)
        merged_note = note.strip()[:100] if note.strip() else cur["note"]
        self.cart[item_id] = {"qty": new_qty, "note": merged_note}
        d = await self._sync()
        return f"Added {quantity} x {it['name']}. Cart total is Rs {d['total']/100:.0f} including GST."

    @function_tool
    async def remove_from_cart(self, ctx: RunContext, item_id: int, quantity: int = 1):
        """Remove a quantity of an item from the cart."""
        if item_id not in self.cart:
            return "That item is not in the cart."
        self.failed_attempts = 0
        self._pending_idem = None
        left = self.cart[item_id]["qty"] - max(1, quantity)
        if left > 0:
            self.cart[item_id]["qty"] = left
        else:
            self.cart.pop(item_id, None)
        d = await self._sync()
        if not self.cart:
            return "Cart is now empty."
        return f"Updated cart. Total is Rs {d['total']/100:.0f} including GST."

    @function_tool
    async def update_item_note(self, ctx: RunContext, item_id: int, note: str):
        """Set or update spice level or preparation note for an item already in the cart."""
        if item_id not in self.cart:
            return "That item is not in the cart yet."
        self.failed_attempts = 0
        self._pending_idem = None
        self.cart[item_id]["note"] = note.strip()[:100]
        await self._sync()
        return f"Noted '{self.cart[item_id]['note']}' for {self.menu[item_id]['name']}."

    @function_tool
    async def propose_order(self, ctx: RunContext):
        """Calculate authoritative subtotal, GST and total, show summary on screen, and return readback details."""
        if not self.cart:
            return "Cart is empty. Ask what they would like to order."
        self.failed_attempts = 0
        price = await self._sync()
        await self._publish("confirm", {"propose": True, "price": price})
        item_summary = ", ".join(
            f"{i['qty']} x {i['name']}" + (f" ({i['note']})" if i.get("note") else "")
            for i in price.get("items", [])
        )
        return (
            f"Items: {item_summary}. Subtotal Rs {price['subtotal']/100:.0f}, "
            f"GST Rs {price['tax']/100:.0f}, Total Rs {price['total']/100:.0f}. "
            "Read back every item and total including GST, then ask: 'Shall I place this order, and would you like to pay at the counter or online by UPI/card?'"
        )

    @function_tool
    async def submit_order(self, ctx: RunContext, payment_method: str):
        """Place the confirmed order via backend API. payment_method must be COUNTER or ONLINE. Only call after customer explicitly confirms."""
        pm = payment_method.strip().upper()
        if pm not in ("COUNTER", "ONLINE"):
            return "Please ask whether the customer wants to pay at the COUNTER or ONLINE by UPI/card."
        lines = self._cart_lines()
        if not lines:
            return "Cart is empty. Cannot submit an empty order."

        if not self._pending_idem:
            self._pending_idem = f"voice-{self.session_id}-{self.submit_seq}"

        try:
            async with httpx.AsyncClient(timeout=12.0) as c:
                r = await c.post(
                    f"{API}/api/agent/orders",
                    headers=_agent_headers(),
                    json={
                        "table_token": self.table,
                        "lines": lines,
                        "payment_method": pm,
                        "idem_key": self._pending_idem,
                        "session_id": self.session_id,
                    },
                )
            if r.status_code >= 400:
                detail = r.json().get("detail", r.text) if r.headers.get("content-type", "").startswith("application/json") else r.text
                return f"Order could not be placed: {detail}"

            order = r.json()
            self.active_order_id = order["id"]
            self.submit_seq += 1
            self._pending_idem = None
            self.cart = {}
            await self._sync()
            await self._publish("order", {"order": order})

            if pm == "ONLINE":
                return (
                    f"Order #{order['id']} created for Rs {order['total']/100:.0f}. "
                    "Tell the customer to complete the UPI/card payment on their screen right now. Do NOT ask for card numbers, PIN, or OTP."
                )
            return (
                f"Order #{order['id']} placed for Rs {order['total']/100:.0f} with pay at counter. "
                "Let the customer know the kitchen has received it."
            )
        except Exception as exc:
            logger.exception("submit_order error")
            return f"Temporary network issue placing order ({exc}). Offer to retry or use the screen button."

    @function_tool
    async def report_unclear_request(self, ctx: RunContext, reason: str = "unclear speech"):
        """Track consecutive failed attempts to understand. Automatically alerts staff on the 2nd failure."""
        self.failed_attempts += 1
        if self.failed_attempts >= 2:
            return await self.call_staff(ctx, reason=f"Assistant could not understand twice: {reason}")
        return f"Attempt {self.failed_attempts} failed. Apologize briefly and ask the customer to repeat or clarify."

    @function_tool
    async def call_staff(self, ctx: RunContext, reason: str = "Customer requested staff"):
        """Alert human cafe staff in the kitchen to assist this table."""
        self.handed_off = True
        try:
            async with httpx.AsyncClient(timeout=8.0) as c:
                await c.post(
                    f"{API}/api/agent/help",
                    headers=_agent_headers(),
                    json={
                        "table_token": self.table,
                        "session_id": self.session_id,
                        "reason": reason[:120],
                    },
                )
        except Exception as exc:
            logger.warning("Failed sending staff help alert: %s", exc)
        await self._publish("help", {"staff": True, "reason": reason})
        return "Kitchen staff have been alerted and are coming to the table. Let the customer know kindly."


async def _patch_call_log(session_id: str, outcome: str, order_id: int | None = None, ended: bool = True):
    try:
        async with httpx.AsyncClient(timeout=8.0) as c:
            await c.patch(
                f"{API}/api/agent/calls/{session_id}",
                headers=_agent_headers(),
                json={"outcome": outcome, "order_id": order_id, "ended": ended},
            )
    except Exception as exc:
        logger.warning("Failed updating call log %s: %s", session_id, exc)


async def entrypoint(ctx: JobContext):
    await ctx.connect()
    p = await ctx.wait_for_participant()
    lang = p.attributes.get("lang", "ta")
    table = p.attributes.get("table", "")
    session_id = p.attributes.get("session_id") or ctx.room.name

    agent = CafeAgent(ctx.room, table, lang, session_id)
    session = AgentSession(
        vad=silero.VAD.load(),
        stt=os.getenv("STT_MODEL", "deepgram/nova-3:multi"),
        llm=os.getenv("LLM_MODEL", "openai/gpt-4.1-mini"),
        tts=os.getenv("TTS_MODEL", "cartesia/sonic-2"),
    )

    stop_event = asyncio.Event()

    def on_data_received(packet):
        try:
            if packet.topic == "cart_sync":
                payload = json.loads(packet.data.decode("utf-8"))
                agent.apply_browser_cart(payload.get("lines", []))
        except Exception as exc:
            logger.warning("Error handling browser data packet: %s", exc)

    ctx.room.on("data_received", on_data_received)

    def on_agent_state(ev):
        asyncio.create_task(agent._publish("state", {"agent_state": ev.new_state}))

    def on_user_state(ev):
        asyncio.create_task(agent._publish("state", {"user_state": ev.new_state}))

    def on_user_transcribed(ev):
        txt = (ev.transcript or "").strip()
        if txt:
            asyncio.create_task(agent._publish("transcript", {"role": "user", "text": txt, "final": bool(ev.is_final)}))

    def on_conversation_item(ev):
        item = ev.item
        if getattr(item, "role", "") == "assistant":
            txt = getattr(item, "text_content", "") or ""
            if txt.strip():
                asyncio.create_task(agent._publish("transcript", {"role": "assistant", "text": txt.strip(), "final": True}))

    session.on("agent_state_changed", on_agent_state)
    session.on("user_state_changed", on_user_state)
    session.on("user_input_transcribed", on_user_transcribed)
    session.on("conversation_item_added", on_conversation_item)

    async def backend_event_listener():
        qs = urlencode({"k": AGENT_SECRET, "t": table})
        url = f"{WS_API}/ws/agent?{qs}"
        backoff = 1.0
        while not stop_event.is_set():
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=10) as ws:
                    backoff = 1.0
                    while not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        ev = json.loads(raw)
                        etype = ev.get("type")
                        order = ev.get("order") or {}
                        oid = order.get("id")
                        if agent.active_order_id and oid != agent.active_order_id:
                            continue
                        await agent._publish("order_event", ev)
                        if etype == "payment_verified":
                            await session.generate_reply(
                                instructions=(
                                    f"Announce warmly in {NAMES.get(lang, 'English')} that payment for order #{oid} "
                                    "was received and the kitchen is now preparing their order."
                                )
                            )
                        elif etype == "order_status" and order.get("status") == "READY":
                            await session.generate_reply(
                                instructions=(
                                    f"Announce happily in {NAMES.get(lang, 'English')}: "
                                    f"'Your order #{oid} is ready!' Keep it to one short sentence."
                                )
                            )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_event.is_set():
                    break
                logger.warning("Agent backend WS reconnecting after error: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(10.0, backoff * 2)

    ws_task = asyncio.create_task(backend_event_listener())

    async def finalize(reason: str = ""):
        if stop_event.is_set():
            return
        stop_event.set()
        ws_task.cancel()
        outcome = "ORDERED" if agent.active_order_id else ("HANDOFF" if agent.handed_off else ("DROPPED" if reason else "ENDED"))
        await _patch_call_log(session_id, outcome=outcome, order_id=agent.active_order_id, ended=True)

    ctx.add_shutdown_callback(lambda reason="": finalize(reason))
    session.on("close", lambda ev: asyncio.create_task(finalize(str(getattr(ev, "error", "") or ""))))

    try:
        await session.start(room=ctx.room, agent=agent)
        await asyncio.sleep(1)  # let the browser finish connecting audio
        await session.generate_reply(
            instructions=(
                f"Speak first, like answering a phone call, in {NAMES.get(lang, 'English')}: "
                "say hello to the customer politely as sir or madam, welcome them to the café, "
                "and ask what they would like to order. One short sentence."
            )
        )
        await stop_event.wait()
    finally:
        await finalize()


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, agent_name="cafe-agent"))
