# Connected Café – Tamil Nadu Pilot

Web-based QR menu + call-style LiveKit voice ordering assistant (`cafe-agent`) + real-time Neomorphic Kitchen Display. Supports **Tamil, English, Hindi, and mixed Tamil-English** with server-side pricing, GST calculation, idempotent orders, counter or Razorpay webhook-verified UPI/card payment, staff-help alerts, and privacy-safe call logs (zero audio stored).

---

## Run on Windows (PowerShell)

1. **Create & activate a virtual environment (recommended):**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. **Configure environment variables:**
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` and set:
   - `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`
   - `ADMIN_KEY` (kitchen/admin unlock key)
   - `AGENT_SECRET` (shared internal secret between `backend/main.py` and `voice-agent/agent.py`)
   - Optional for online payments: `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`

3. **Start the API + Web UI (Terminal 1):**
   ```powershell
   uvicorn backend.main:app --host 127.0.0.1 --port 8000
   ```

4. **Start the Voice Agent (Terminal 2):**
   ```powershell
   python voice-agent/agent.py dev
   ```

5. **Open Kitchen & Table URLs:**
   - Kitchen / Admin board: `http://127.0.0.1:8000/kitchen.html` (unlock with `ADMIN_KEY`).
   - Go to **Table QRs** → click **Copy Table URL** (e.g. `http://127.0.0.1:8000/?t=<token>`) and open it in a browser tab.
   - **Microphone note:** `http://127.0.0.1` / `http://localhost` allows mic access locally; for phones on Wi-Fi or production, serve behind HTTPS (Caddy/nginx) and set `PUBLIC_URL`.

---

## Architecture Summary

- **`backend/main.py`**: FastAPI + SQLAlchemy (`Outlet`, `DiningTable`, `MenuItem`, `Order`, `CallLog`). Computes all prices and GST in paise; protects `source=VOICE` orders and call logs via `X-Agent-Secret`; marks online orders `PAID` **only** via HMAC-verified `/api/payments/razorpay-webhook`; pushes real-time events via `/ws/kitchen`, `/ws/table`, and `/ws/agent`.
- **`voice-agent/agent.py`**: LiveKit `cafe-agent` with live menu tools (`add_to_cart`, `remove_from_cart`, `update_item_note`, `propose_order`, `submit_order`, `report_unclear_request`, `call_staff`), real-time transcript/state broadcasting, two-way cart sync with the browser, and a reconnecting WebSocket listener for payment & kitchen-ready announcements.
- **`web/index.html` + `web/neu.css`**: Neomorphic customer menu with mic consent modal, full-screen call-style voice view (live transcript, listening/thinking/speaking orb, mute, end call, editable cart during call, Call Staff button), Razorpay checkout trigger, and live 4-stage order tracking.
- **`web/kitchen.html`**: Neomorphic kitchen display highlighting `VOICE` orders, displaying `PAID` / `PAY AT COUNTER` badges, playing Web Audio chimes for new orders and staff-help alerts, plus menu availability/price controls, printable QR sheet, and call metadata logs.

---

## Test Checklist

- [ ] **Kitchen Unlock & QR URLs**: Open `/kitchen.html`, unlock with `ADMIN_KEY`, check `Live updates` green pill, open **Table QRs** and copy a table link.
- [ ] **Menu & Cart (Web)**: Open `/?t=<token>`, switch `தமிழ் / English / हिन्दी`, search items, adjust quantities, add a kitchen note, place a **Pay at counter** order, verify it appears on Kitchen Display with `PAY AT COUNTER`.
- [ ] **Mic Consent & Call UI**: Tap **Voice Call**, verify the no-audio-stored consent prompt appears; allow mic and confirm the full-screen call view displays live state (`Listening…` / `Thinking…` / `Speaking…`), call timer, and live transcript.
- [ ] **Two-Way Cart Sync During Call**: Ask the assistant to add an item by voice, confirm it appears in the call view's **Live Cart**; tap `+` / `−` on screen and verify the assistant sees the updated quantity.
- [ ] **Readback & Explicit Confirmation**: Say you are done; verify the assistant reads back every item and total including GST and asks before calling `submit_order`.
- [ ] **Voice Order Highlight & Sound**: Confirm a voice `COUNTER` order; verify Kitchen Display plays a chime and highlights the ticket with `🎙️ VOICE`.
- [ ] **Staff Handoff & Call Staff Button**: Tap **🔔 Call Staff** (on menu or call view), or fail to be understood twice / ask for a human by voice; verify Kitchen Display plays the alert chime and shows the dismissible `Staff Help Requested` banner.
- [ ] **Online Payment Security**: Confirm `submit_order("ONLINE")` opens Razorpay on screen without ever asking for card/UPI PIN/OTP by voice; verify only `/api/payments/razorpay-webhook` with valid `X-Razorpay-Signature` flips `payment_status` to `PAID` and triggers the assistant's payment confirmation announcement.
- [ ] **Kitchen Ready Announcement**: Click **Start Cooking** → **Mark Ready** on Kitchen Display; verify the customer screen updates in real time and the voice assistant announces `"Your order is ready!"`.
- [ ] **Voice Fallback & Call Logs**: Stop `agent.py` or deny mic permission and tap **Voice Call**; verify the UI falls back cleanly to the normal menu without losing cart items. Check **Call Logs** in `/kitchen.html` to verify session ID, language, start/end times, order ID, and outcome are logged with no audio.
