"""Connected Cafe API: menu, orders, kitchen, QR tables, Razorpay, LiveKit tokens, call logs, and real-time events.
All prices are computed HERE (paise). The voice agent and frontend never set prices."""
import os, hmac, hashlib, secrets, json, io, datetime as dt
from dotenv import load_dotenv
import httpx
from fastapi import FastAPI, Depends, HTTPException, Header, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import create_engine, String, Integer, Boolean, ForeignKey, DateTime, Text, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker, Session

load_dotenv()
E_ = os.getenv
GST = float(E_("GST_PERCENT", "5"))
DBU = E_("DATABASE_URL", "sqlite:///./cafe.db")
engine = create_engine(DBU, connect_args={"check_same_thread": False} if DBU.startswith("sqlite") else {})
SessionLocal = sessionmaker(engine)


class Base(DeclarativeBase):
    pass


class Outlet(Base):
    __tablename__ = "outlets"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(default=1)
    name: Mapped[str] = mapped_column(String(100))
    gstin: Mapped[str] = mapped_column(String(20), default="")


class DiningTable(Base):
    __tablename__ = "tables"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(default=1)
    outlet_id: Mapped[int] = mapped_column(default=1)
    label: Mapped[str] = mapped_column(String(20))
    token: Mapped[str] = mapped_column(String(40), unique=True, index=True)


class MenuItem(Base):
    __tablename__ = "menu_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(default=1)
    outlet_id: Mapped[int] = mapped_column(default=1)
    category: Mapped[str] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(100))
    name_ta: Mapped[str] = mapped_column(String(100), default="")
    price: Mapped[int] = mapped_column(Integer)  # paise
    veg: Mapped[bool] = mapped_column(Boolean, default=True)
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    image_url: Mapped[str] = mapped_column(String(255), default="")


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(default=1)
    outlet_id: Mapped[int] = mapped_column(default=1)
    table_id: Mapped[int] = mapped_column(ForeignKey("tables.id"))
    status: Mapped[str] = mapped_column(String(20), default="NEW")  # AWAITING_PAYMENT NEW PREPARING READY SERVED CANCELLED
    payment_method: Mapped[str] = mapped_column(String(10))
    payment_status: Mapped[str] = mapped_column(String(10), default="PENDING")
    subtotal: Mapped[int] = mapped_column(Integer)
    tax: Mapped[int] = mapped_column(Integer)
    total: Mapped[int] = mapped_column(Integer)
    items_json: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(10), default="WEB")
    idem_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    rzp_order_id: Mapped[str] = mapped_column(String(40), default="")
    created: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)


class CallLog(Base):
    """Stores voice-call metadata only; no audio is ever recorded or persisted."""
    __tablename__ = "call_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(default=1)
    outlet_id: Mapped[int] = mapped_column(default=1)
    table_id: Mapped[int] = mapped_column(ForeignKey("tables.id"))
    session_id: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    language: Mapped[str] = mapped_column(String(10), default="ta")
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True)
    outcome: Mapped[str] = mapped_column(String(30), default="ACTIVE")


def db():
    with SessionLocal() as s:
        yield s


def admin(x_admin_key: str = Header("")):
    if not secrets.compare_digest(x_admin_key, E_("ADMIN_KEY", "change-me")):
        raise HTTPException(401, "bad admin key")


def agent_auth(x_agent_secret: str = Header("")):
    if not secrets.compare_digest(x_agent_secret, E_("AGENT_SECRET", "change-me-agent")):
        raise HTTPException(401, "bad agent secret")


app = FastAPI(title="Connected Cafe")


class Hub:
    def __init__(self):
        self.kitchen: set[WebSocket] = set()
        self.tables: dict[str, set[WebSocket]] = {}
        self.agents: dict[str, set[WebSocket]] = {}

    async def _send_many(self, sockets: set[WebSocket], msg: dict):
        for w in list(sockets):
            try:
                await w.send_json(msg)
            except Exception:
                sockets.discard(w)

    async def push(self, msg: dict):
        await self._send_many(self.kitchen, msg)

    async def push_table(self, table_token: str, msg: dict):
        if table_token in self.tables:
            await self._send_many(self.tables[table_token], msg)
        if table_token in self.agents:
            await self._send_many(self.agents[table_token], msg)


hub = Hub()


DEFAULT_IMAGES = {
    "Masala Dosa": "/images/masala-dosa.jpg",
    "Idli (3)": "/images/idli.jpg",
    "Ghee Pongal": "/images/ghee-pongal.jpg",
    "Medu Vada": "/images/medu-vada.jpg",
    "Veg Meals": "/images/veg-meals.jpg",
    "Chicken Biryani": "/images/chicken-biryani.webp",
    "Filter Coffee": "/images/filter-coffee.jpg",
    "Masala Tea": "/images/masala-tea.jpg",
    "Rose Milk": "/images/rose-milk.jpg",
}


@app.on_event("startup")
def seed():
    Base.metadata.create_all(engine)
    if DBU.startswith("sqlite"):
        with engine.begin() as conn:
            cols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(menu_items)").fetchall()]
            if cols and "image_url" not in cols:
                conn.exec_driver_sql("ALTER TABLE menu_items ADD COLUMN image_url VARCHAR(255) DEFAULT ''")
    with SessionLocal() as s:
        if s.scalar(select(Outlet)):
            changed = False
            for item in s.scalars(select(MenuItem)):
                if not item.image_url and item.name in DEFAULT_IMAGES:
                    item.image_url = DEFAULT_IMAGES[item.name]
                    changed = True
            if changed:
                s.commit()
            return
        s.add(Outlet(name="My Cafe, Tamil Nadu"))
        for i in range(1, 9):
            s.add(DiningTable(label=f"T{i}", token=secrets.token_urlsafe(12)))
        for c, n, ta, p, v in [
            ("Tiffin", "Masala Dosa", "மசாலா தோசை", 8000, 1),
            ("Tiffin", "Idli (3)", "இட்லி (3)", 5000, 1),
            ("Tiffin", "Ghee Pongal", "நெய் பொங்கல்", 7000, 1),
            ("Tiffin", "Medu Vada", "மெது வடை", 4000, 1),
            ("Meals", "Veg Meals", "சைவ சாப்பாடு", 12000, 1),
            ("Meals", "Chicken Biryani", "சிக்கன் பிரியாணி", 18000, 0),
            ("Drinks", "Filter Coffee", "ஃபில்டர் காபி", 3000, 1),
            ("Drinks", "Masala Tea", "மசாலா டீ", 2000, 1),
            ("Drinks", "Rose Milk", "ரோஸ் மில்க்", 4000, 1),
        ]:
            s.add(MenuItem(category=c, name=n, name_ta=ta, price=p, veg=bool(v), image_url=DEFAULT_IMAGES.get(n, "")))
        s.commit()


class Line(BaseModel):
    item_id: int
    qty: int
    note: str = ""


class Cart(BaseModel):
    lines: list[Line]


def price(s: Session, lines: list[Line]):
    if not lines:
        raise HTTPException(400, "cart is empty")
    out, sub = [], 0
    for l in lines:
        if not 1 <= l.qty <= 20:
            raise HTTPException(400, "quantity must be 1-20")
        m = s.get(MenuItem, l.item_id)
        if not m:
            raise HTTPException(400, f"unknown item {l.item_id}")
        if not m.available:
            raise HTTPException(409, f"{m.name} is unavailable")
        sub += m.price * l.qty
        out.append({
            "item_id": m.id,
            "name": m.name,
            "name_ta": m.name_ta,
            "qty": l.qty,
            "unit": m.price,
            "note": l.note[:100],
        })
    tax = round(sub * GST / 100)
    return {"items": out, "subtotal": sub, "tax": tax, "total": sub + tax}


def table_by_token(s: Session, t: str) -> DiningTable:
    tb = s.scalar(select(DiningTable).where(DiningTable.token == t))
    if not tb:
        raise HTTPException(404, "invalid QR")
    return tb


@app.get("/api/menu")
def menu(t: str, s: Session = Depends(db)):
    tb = table_by_token(s, t)
    items = s.scalars(select(MenuItem).where(MenuItem.outlet_id == tb.outlet_id)).all()
    return {
        "table": tb.label,
        "gst_percent": GST,
        "items": [
            {
                "id": i.id,
                "category": i.category,
                "name": i.name,
                "name_ta": i.name_ta,
                "price": i.price,
                "veg": i.veg,
                "available": i.available,
                "image_url": i.image_url,
            }
            for i in items
        ],
    }


@app.post("/api/price")
def calc(c: Cart, s: Session = Depends(db)):
    return price(s, c.lines)


class NewOrder(BaseModel):
    table_token: str
    lines: list[Line]
    payment_method: str = "COUNTER"
    idem_key: str
    source: str = "WEB"


class AgentOrder(BaseModel):
    table_token: str
    lines: list[Line]
    payment_method: str = "COUNTER"
    idem_key: str
    session_id: str = ""


class HelpReq(BaseModel):
    table_token: str
    reason: str = "Customer requested assistance"
    session_id: str = ""


class CallUpdate(BaseModel):
    language: str | None = None
    order_id: int | None = None
    outcome: str | None = None
    ended: bool = False


def ser(o: Order):
    return {
        "id": o.id,
        "status": o.status,
        "payment_status": o.payment_status,
        "payment_method": o.payment_method,
        "items": json.loads(o.items_json),
        "subtotal": o.subtotal,
        "tax": o.tax,
        "total": o.total,
        "rzp_order_id": o.rzp_order_id,
        "created": o.created.isoformat(),
        "source": o.source,
    }


async def _create_order_core(
    s: Session,
    tb: DiningTable,
    lines: list[Line],
    payment_method: str,
    idem_key: str,
    source: str,
):
    if existing := s.scalar(select(Order).where(Order.idem_key == idem_key)):
        res = ser(existing)
        if existing.payment_method == "ONLINE" and existing.rzp_order_id:
            res["razorpay_key"] = E_("RAZORPAY_KEY_ID", "")
        return existing, res
    if payment_method not in ("COUNTER", "ONLINE"):
        raise HTTPException(400, "bad payment method")
    p = price(s, lines)
    online = payment_method == "ONLINE"
    kid, ks = E_("RAZORPAY_KEY_ID", ""), E_("RAZORPAY_KEY_SECRET", "")
    if online and (not kid or not ks):
        raise HTTPException(503, "online payment not configured; use COUNTER")
    o = Order(
        table_id=tb.id,
        outlet_id=tb.outlet_id,
        payment_method=payment_method,
        subtotal=p["subtotal"],
        tax=p["tax"],
        total=p["total"],
        items_json=json.dumps(p["items"]),
        source=source[:10],
        idem_key=idem_key[:64],
        status="AWAITING_PAYMENT" if online else "NEW",
    )
    s.add(o)
    s.commit()
    if online:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(
                "https://api.razorpay.com/v1/orders",
                auth=(kid, ks),
                json={"amount": o.total, "currency": "INR", "receipt": str(o.id)},
            )
            if r.status_code >= 400:
                o.status = "CANCELLED"
                s.commit()
                raise HTTPException(502, "payment gateway error")
            o.rzp_order_id = r.json()["id"]
            s.commit()
        return o, {**ser(o), "razorpay_key": kid}

    await hub.push({"type": "order", "id": o.id, "source": o.source, "status": o.status})
    await hub.push_table(tb.token, {"type": "order_status", "order": ser(o), "table_token": tb.token})
    return o, ser(o)


@app.post("/api/orders")
async def create_order(b: NewOrder, s: Session = Depends(db)):
    tb = table_by_token(s, b.table_token)
    _, payload = await _create_order_core(s, tb, b.lines, b.payment_method, b.idem_key, "WEB")
    return payload


@app.post("/api/agent/orders", dependencies=[Depends(agent_auth)])
async def create_voice_order(b: AgentOrder, s: Session = Depends(db)):
    tb = table_by_token(s, b.table_token)
    o, payload = await _create_order_core(s, tb, b.lines, b.payment_method, b.idem_key, "VOICE")
    if b.session_id:
        if cl := s.scalar(select(CallLog).where(CallLog.session_id == b.session_id)):
            cl.order_id = o.id
            cl.outcome = "ORDERED"
            s.commit()
    return payload


@app.get("/api/orders/{oid}")
def get_order(oid: int, s: Session = Depends(db)):
    o = s.get(Order, oid)
    if not o:
        raise HTTPException(404)
    return ser(o)


@app.post("/api/help")
async def request_help(b: HelpReq, s: Session = Depends(db)):
    tb = table_by_token(s, b.table_token)
    await hub.push({
        "type": "staff_help",
        "table": tb.label,
        "table_token": tb.token,
        "source": "WEB",
        "reason": b.reason[:120],
        "created": dt.datetime.utcnow().isoformat(),
    })
    return {"ok": True, "table": tb.label}


@app.post("/api/agent/help", dependencies=[Depends(agent_auth)])
async def agent_help(b: HelpReq, s: Session = Depends(db)):
    tb = table_by_token(s, b.table_token)
    if b.session_id:
        if cl := s.scalar(select(CallLog).where(CallLog.session_id == b.session_id)):
            if cl.outcome == "ACTIVE":
                cl.outcome = "HANDOFF"
            s.commit()
    await hub.push({
        "type": "staff_help",
        "table": tb.label,
        "table_token": tb.token,
        "source": "VOICE",
        "reason": b.reason[:120],
        "created": dt.datetime.utcnow().isoformat(),
    })
    return {"ok": True, "table": tb.label}


@app.patch("/api/agent/calls/{session_id}", dependencies=[Depends(agent_auth)])
def update_call(session_id: str, b: CallUpdate, s: Session = Depends(db)):
    cl = s.scalar(select(CallLog).where(CallLog.session_id == session_id))
    if not cl:
        raise HTTPException(404, "call log not found")
    if b.language:
        cl.language = b.language[:10]
    if b.order_id is not None:
        cl.order_id = b.order_id
    if b.outcome:
        cl.outcome = b.outcome[:30]
    if b.ended:
        cl.ended_at = dt.datetime.utcnow()
    s.commit()
    return {"ok": True}


@app.post("/api/payments/razorpay-webhook")
async def rzp_webhook(r: Request, x_razorpay_signature: str = Header(""), s: Session = Depends(db)):
    wh_secret = E_("RAZORPAY_WEBHOOK_SECRET", "")
    if not wh_secret:
        raise HTTPException(503, "webhook secret not configured")
    raw = await r.body()
    good = hmac.new(wh_secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, x_razorpay_signature):
        raise HTTPException(400, "bad signature")
    ev = json.loads(raw)
    if ev.get("event") in ("payment.captured", "order.paid"):
        pl = ev["payload"]
        rid = (pl.get("payment", {}).get("entity") or pl["order"]["entity"]).get("order_id")
        o = s.scalar(select(Order).where(Order.rzp_order_id == rid))
        if o and o.payment_status != "PAID":
            o.payment_status, o.status = "PAID", "NEW"
            s.commit()
            tb = s.get(DiningTable, o.table_id)
            await hub.push({"type": "order", "id": o.id, "source": o.source, "status": o.status})
            if tb:
                await hub.push_table(tb.token, {"type": "payment_verified", "order": ser(o), "table_token": tb.token})
    return {"ok": True}


# ---------- staff / kitchen / admin ----------
@app.get("/api/admin/orders", dependencies=[Depends(admin)])
def kitchen_orders(s: Session = Depends(db)):
    os_ = s.scalars(select(Order).where(Order.status.in_(["NEW", "PREPARING", "READY"])).order_by(Order.id)).all()
    labels = {t.id: t.label for t in s.scalars(select(DiningTable))}
    return [{**ser(o), "table": labels.get(o.table_id)} for o in os_]


@app.patch("/api/admin/orders/{oid}", dependencies=[Depends(admin)])
async def set_status(oid: int, status: str, s: Session = Depends(db)):
    if status not in ("PREPARING", "READY", "SERVED", "CANCELLED"):
        raise HTTPException(400)
    o = s.get(Order, oid)
    if not o:
        raise HTTPException(404)
    o.status = status
    if status == "SERVED" and o.payment_method == "COUNTER":
        o.payment_status = "PAID"
    s.commit()
    tb = s.get(DiningTable, o.table_id)
    await hub.push({"type": "order", "id": oid, "source": o.source, "status": o.status})
    if tb:
        await hub.push_table(tb.token, {"type": "order_status", "order": ser(o), "table_token": tb.token})
    return ser(o)


@app.get("/api/admin/menu", dependencies=[Depends(admin)])
def admin_menu(s: Session = Depends(db)):
    return [
        {"id": i.id, "name": i.name, "price": i.price, "available": i.available, "image_url": i.image_url}
        for i in s.scalars(select(MenuItem))
    ]


@app.patch("/api/admin/menu/{iid}", dependencies=[Depends(admin)])
def edit_item(
    iid: int,
    available: bool | None = None,
    price: int | None = None,
    image_url: str | None = None,
    s: Session = Depends(db),
):
    m = s.get(MenuItem, iid)
    if not m:
        raise HTTPException(404)
    if available is not None:
        m.available = available
    if price is not None:
        m.price = price
    if image_url is not None:
        m.image_url = image_url.strip()[:255]
    s.commit()
    return {"ok": True}


@app.get("/api/admin/tables", dependencies=[Depends(admin)])
def tables(s: Session = Depends(db)):
    return [
        {
            "label": t.label,
            "url": f"{E_('PUBLIC_URL', 'http://localhost:8000')}/?t={t.token}",
            "qr": f"/api/admin/qr/{t.token}",
        }
        for t in s.scalars(select(DiningTable))
    ]


@app.get("/api/admin/calls", dependencies=[Depends(admin)])
def call_logs(s: Session = Depends(db)):
    rows = s.scalars(select(CallLog).order_by(CallLog.id.desc()).limit(50)).all()
    return [
        {
            "session_id": c.session_id,
            "language": c.language,
            "started_at": c.started_at.isoformat(),
            "ended_at": c.ended_at.isoformat() if c.ended_at else None,
            "order_id": c.order_id,
            "outcome": c.outcome,
        }
        for c in rows
    ]


@app.get("/api/admin/qr/{token}")
def qr(token: str, k: str = ""):
    if not secrets.compare_digest(k, E_("ADMIN_KEY", "change-me")):
        raise HTTPException(401)
    import qrcode
    buf = io.BytesIO()
    qrcode.make(f"{E_('PUBLIC_URL', 'http://localhost:8000')}/?t={token}").save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png")


@app.websocket("/ws/kitchen")
async def ws_kitchen(w: WebSocket, k: str = ""):
    if not secrets.compare_digest(k, E_("ADMIN_KEY", "change-me")):
        await w.close(4401)
        return
    await w.accept()
    hub.kitchen.add(w)
    try:
        while True:
            await w.receive_text()
    except WebSocketDisconnect:
        hub.kitchen.discard(w)


@app.websocket("/ws/table")
async def ws_table(w: WebSocket, t: str = ""):
    with SessionLocal() as s:
        tb = s.scalar(select(DiningTable).where(DiningTable.token == t))
        if not tb:
            await w.close(4404)
            return
    await w.accept()
    hub.tables.setdefault(t, set()).add(w)
    try:
        while True:
            await w.receive_text()
    except WebSocketDisconnect:
        hub.tables.get(t, set()).discard(w)


@app.websocket("/ws/agent")
async def ws_agent(w: WebSocket, k: str = "", t: str = ""):
    if not secrets.compare_digest(k, E_("AGENT_SECRET", "change-me-agent")):
        await w.close(4401)
        return
    with SessionLocal() as s:
        tb = s.scalar(select(DiningTable).where(DiningTable.token == t))
        if not tb:
            await w.close(4404)
            return
    await w.accept()
    hub.agents.setdefault(t, set()).add(w)
    try:
        while True:
            await w.receive_text()
    except WebSocketDisconnect:
        hub.agents.get(t, set()).discard(w)


# ---------- voice: mint LiveKit token, log call metadata & dispatch the agent ----------
@app.get("/api/voice/token")
def voice_token(t: str, lang: str = "ta", s: Session = Depends(db)):
    tb = table_by_token(s, t)
    if not E_("LIVEKIT_API_KEY") or not E_("LIVEKIT_API_SECRET") or not E_("LIVEKIT_URL"):
        raise HTTPException(503, "voice not configured")
    from livekit import api
    safe_lang = lang if lang in ("ta", "en", "hi") else "en"
    room = f"voice-{secrets.token_hex(6)}"
    s.add(CallLog(table_id=tb.id, outlet_id=tb.outlet_id, session_id=room, language=safe_lang, outcome="ACTIVE"))
    s.commit()
    jwt = (
        api.AccessToken(E_("LIVEKIT_API_KEY"), E_("LIVEKIT_API_SECRET"))
        .with_identity(f"guest-{secrets.token_hex(4)}")
        .with_attributes({"lang": safe_lang, "table": t, "session_id": room})
        .with_ttl(dt.timedelta(minutes=15))
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .with_room_config(api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name="cafe-agent")]))
        .to_jwt()
    )
    return {"url": E_("LIVEKIT_URL"), "token": jwt, "session_id": room}


app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "..", "web"), html=True), name="web")
