import asyncio, datetime, json, os, smtplib, sqlite3
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
import httpx
from fastapi import APIRouter, HTTPException, Request

DATA_DIR = Path("/data") if Path("/data").exists() else Path(".")
DB_PATH = DATA_DIR / "ogt_store.db"

STORE_FROM_NAME = os.getenv("STORE_FROM_NAME", "Özgür Güçlüoğlu Tasarımları")
STORE_FROM_ADDR = os.getenv("STORE_FROM_ADDR", "info@ogtdesign.com.tr")
STORE_FROM_EMAIL = os.getenv("STORE_FROM_EMAIL", f"{STORE_FROM_NAME} <{STORE_FROM_ADDR}>")
STORE_TRACK_URL = os.getenv("STORE_TRACK_URL", "https://magaza.ogtdesign.com.tr/#takip")
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465") or "465")
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "").strip()

INITIAL_COUNTERS = {
    "ogttoka": 601,   # İlk yeni sipariş -> ogttoka602
    "ogtblklk": 162,  # İlk yeni sipariş -> ogtblklk163
    "ogtkp": 35,      # İlk yeni sipariş -> ogtkp36
}

STAGES = {
    1: ("Talep Alındı", "Sipariş talebiniz kaydedildi. Havale/EFT ödemeniz onaylandığında üretim sırasına alınacaktır."),
    2: ("Ödeme Onaylandı & Sıraya Alındı", "Havale/EFT ödemeniz onaylandı. Tasarımınız atölye üretim sırasına alındı."),
    3: ("Atölyede El İşçiliği", "Tasarımınız atölyemizde el emeğiyle hazırlanıyor."),
    4: ("Görsel & Manken Onayında", "Ürününüz tamamlandı; kargo öncesi ürün ve manken duruşu görselleri paylaşıldı (1 revize hakkınız mevcuttur)."),
    5: ("Aras Kargo'da", "Siparişiniz anlaşmalı Aras Kargo'ya teslim edildi."),
}


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    conn = get_conn()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS counters (prefix TEXT PRIMARY KEY, last_num INTEGER NOT NULL)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_code TEXT PRIMARY KEY,
                prefix TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                customer_email TEXT NOT NULL,
                customer_phone TEXT DEFAULT '',
                channel TEXT DEFAULT 'web',
                items_json TEXT NOT NULL,
                subtotal INTEGER NOT NULL,
                shipping_fee INTEGER NOT NULL,
                grand_total INTEGER NOT NULL,
                stage INTEGER NOT NULL DEFAULT 1,
                stage_note TEXT DEFAULT '',
                tracking_number TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        for prefix, num in INITIAL_COUNTERS.items():
            conn.execute(
                "INSERT OR IGNORE INTO counters (prefix, last_num) VALUES (?, ?)",
                (prefix, num),
            )
        conn.commit()
    finally:
        conn.close()


init_db()


def now_iso() -> str:
    return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def format_tl(val: int) -> str:
    return f"{int(val):,}".replace(",", ".") + " TL"


def mask_name(full_name: str) -> str:
    parts = [p for p in (full_name or "").strip().split() if p]
    if not parts:
        return "M***"
    return " ".join(p[0].upper() + "***" for p in parts)


def choose_prefix(items: list[dict], requested_prefix: str = "") -> str:
    req = (requested_prefix or "").strip().lower()
    if req in INITIAL_COUNTERS:
        return req
    cats = [(i.get("category") or "").lower() for i in items]
    skus = [(i.get("sku") or "").lower() for i in items]
    if any(c == "sac" for c in cats) or any(s.startswith("ogttoka") for s in skus):
        return "ogttoka"
    if any(c == "bileklik" for c in cats) or any(s.startswith("ogtblklk") for s in skus):
        return "ogtblklk"
    if any(c == "kupe" for c in cats) or any(s.startswith("ogtkp") for s in skus):
        return "ogtkp"
    return "ogttoka"


def mail_provider_name() -> str:
    if os.getenv("RESEND_API_KEY", RESEND_API_KEY).strip():
        return "resend"
    if os.getenv("SMTP_HOST", SMTP_HOST).strip() and os.getenv("SMTP_USER", SMTP_USER).strip():
        return "smtp"
    return "none"


def build_email_html(order: dict) -> tuple[str, str]:
    stage = int(order["stage"])
    st_title, st_desc = STAGES.get(stage, STAGES[1])
    code = order["order_code"]
    items = json.loads(order["items_json"]) if isinstance(order["items_json"], str) else order["items_json"]

    items_rows = ""
    for it in items:
        sku = it.get("sku") or "-"
        title = it.get("title") or "Özel Tasarım"
        detail = it.get("detail") or ""
        price = format_tl(it.get("price", 0))
        items_rows += (
            f"<tr><td style='padding:10px 0;border-bottom:1px solid #24242a;'>"
            f"<div style='color:#c9a96e;font-size:11px;letter-spacing:1px;'>BARKOD: {sku}</div>"
            f"<div style='color:#f5f3ee;font-size:14px;font-weight:600;'>{title}</div>"
            f"<div style='color:#a8a39b;font-size:12px;'>{detail}</div></td>"
            f"<td style='padding:10px 0;border-bottom:1px solid #24242a;text-align:right;color:#e3c68c;white-space:nowrap;'>{price}</td></tr>"
        )

    note_block = ""
    if order.get("stage_note"):
        note_block = f"<p style='margin:12px 0;padding:12px;background:#16161b;border-left:3px solid #c9a96e;color:#f5f3ee;font-size:13px;'><strong>Atölye Notu:</strong> {order['stage_note']}</p>"

    track_block = ""
    if order.get("tracking_number"):
        track_block = f"<p style='margin:12px 0;padding:12px;background:#12211a;border:1px solid #5cb88a;color:#e8fff3;font-size:14px;'><strong>Aras Kargo Takip No:</strong> {order['tracking_number']}</p>"

    subject = f"[{code}] Sipariş Durumu: {st_title} — Özgür Güçlüoğlu Tasarımları"
    html = f"""<!DOCTYPE html><html lang="tr"><body style="margin:0;padding:24px;background:#09090b;font-family:Arial,sans-serif;color:#f5f3ee;">
    <div style="max-width:600px;margin:0 auto;background:#111114;border:1px solid rgba(201,169,110,0.32);padding:28px;">
      <div style="color:#c9a96e;font-size:11px;letter-spacing:3px;text-transform:uppercase;">ÖZGÜR GÜÇLÜOĞLU TASARIMLARI · ATELIER</div>
      <h1 style="margin:10px 0 6px;font-size:24px;font-weight:500;color:#f5f3ee;">{st_title}</h1>
      <p style="margin:0 0 18px;color:#a8a39b;font-size:14px;line-height:1.6;">Sayın {order['customer_name']},<br>{st_desc}</p>
      <div style="padding:14px;background:#151519;border:1px solid rgba(201,169,110,0.22);margin-bottom:18px;">
        <div style="font-size:11px;color:#a8a39b;letter-spacing:1.5px;text-transform:uppercase;">Sipariş Takip Kodunuz</div>
        <div style="font-size:24px;color:#e3c68c;font-weight:700;letter-spacing:1px;margin-top:4px;">{code}</div>
        <div style="font-size:12px;color:#a8a39b;margin-top:4px;">Aşama: {stage} / 5</div>
      </div>
      {note_block}
      {track_block}
      <table style="width:100%;border-collapse:collapse;margin:16px 0;">{items_rows}</table>
      <div style="font-size:13px;color:#a8a39b;line-height:1.8;">
        Ara Toplam: <strong style="color:#f5f3ee;">{format_tl(order['subtotal'])}</strong><br>
        Aras Kargo: <strong style="color:#f5f3ee;">{"ÜCRETSİZ" if int(order['shipping_fee']) == 0 else format_tl(order['shipping_fee'])}</strong><br>
        Genel Toplam (Havale/EFT): <strong style="color:#e3c68c;font-size:16px;">{format_tl(order['grand_total'])}</strong>
      </div>
      <div style="margin-top:24px;">
        <a href="{STORE_TRACK_URL}" style="display:inline-block;padding:12px 24px;background:#c9a96e;color:#09090b;text-decoration:none;font-weight:700;font-size:12px;letter-spacing:1.5px;text-transform:uppercase;">Siparişimi Canlı Takip Et</a>
      </div>
      <p style="margin-top:22px;font-size:11px;color:#736f68;">Bu e-posta bilgi amaçlıdır. Sorularınız için info@ogtdesign.com.tr veya @ozgur.gucluoglu.tasarimlari üzerinden bize ulaşabilirsiniz.</p>
    </div></body></html>"""
    return subject, html


def _send_smtp_sync(to_email: str, subject: str, html: str):
    host = os.getenv("SMTP_HOST", SMTP_HOST).strip()
    port = int(os.getenv("SMTP_PORT", str(SMTP_PORT)) or "465")
    user = os.getenv("SMTP_USER", SMTP_USER).strip()
    pwd = os.getenv("SMTP_PASS", SMTP_PASS).strip()
    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = formataddr((str(Header(STORE_FROM_NAME, "utf-8")), STORE_FROM_ADDR))
    msg["To"] = to_email
    msg.attach(MIMEText(html, "html", "utf-8"))
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=15) as s:
            s.login(user, pwd)
            s.sendmail(user, [to_email], msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.starttls()
            s.login(user, pwd)
            s.sendmail(user, [to_email], msg.as_string())


async def send_email(to_email: str, subject: str, html: str) -> tuple[bool, str]:
    to_email = (to_email or "").strip()
    if not to_email or "@" not in to_email:
        return False, "Geçerli e-posta yok"
    r_key = os.getenv("RESEND_API_KEY", RESEND_API_KEY).strip()
    if r_key:
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {r_key}", "Content-Type": "application/json"},
                    json={"from": STORE_FROM_EMAIL, "to": [to_email], "subject": subject, "html": html},
                )
                if r.status_code < 400:
                    return True, "Resend ile gönderildi"
                return False, f"Resend {r.status_code}: {r.text[:180]}"
        except Exception as e:
            return False, f"Resend hatası: {e}"
    if os.getenv("SMTP_HOST", SMTP_HOST).strip() and os.getenv("SMTP_USER", SMTP_USER).strip():
        try:
            await asyncio.to_thread(_send_smtp_sync, to_email, subject, html)
            return True, "SMTP ile gönderildi"
        except Exception as e:
            return False, f"SMTP hatası: {e}"
    return False, "E-posta ayarı tanımlı değil (RESEND_API_KEY veya SMTP eklenmeli)"


def db_get_counters() -> dict[str, int]:
    conn = get_conn()
    try:
        rows = conn.execute("SELECT prefix, last_num FROM counters ORDER BY prefix").fetchall()
        return {r["prefix"]: int(r["last_num"]) for r in rows}
    finally:
        conn.close()


def db_set_counter(prefix: str, last_num: int):
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO counters (prefix, last_num) VALUES (?, ?) ON CONFLICT(prefix) DO UPDATE SET last_num=excluded.last_num",
            (prefix, int(last_num)),
        )
        conn.commit()
    finally:
        conn.close()


def db_create_order(payload: dict) -> dict:
    items = payload.get("items") or []
    if not items:
        raise ValueError("Sepet boş olamaz.")
    name = (payload.get("customer_name") or "").strip()
    email = (payload.get("customer_email") or "").strip().lower()
    if not name or not email or "@" not in email:
        raise ValueError("Ad Soyad ve geçerli bir e-posta adresi zorunludur.")

    prefix = choose_prefix(items, payload.get("prefix", ""))
    subtotal = int(round(float(payload.get("subtotal") or sum(float(i.get("price", 0)) for i in items))))
    shipping_fee = int(round(float(payload.get("shipping_fee") if payload.get("shipping_fee") is not None else (0 if subtotal >= 3500 else 300))))
    grand_total = int(round(float(payload.get("grand_total") or (subtotal + shipping_fee))))
    phone = (payload.get("customer_phone") or "").strip()
    channel = (payload.get("channel") or "web").strip()[:30]
    ts = now_iso()

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT last_num FROM counters WHERE prefix = ?", (prefix,)).fetchone()
        next_num = (int(row["last_num"]) if row else INITIAL_COUNTERS.get(prefix, 1)) + 1
        conn.execute(
            "INSERT INTO counters (prefix, last_num) VALUES (?, ?) ON CONFLICT(prefix) DO UPDATE SET last_num=excluded.last_num",
            (prefix, next_num),
        )
        order_code = f"{prefix}{next_num}"
        conn.execute(
            """
            INSERT INTO orders (
                order_code, prefix, customer_name, customer_email, customer_phone, channel,
                items_json, subtotal, shipping_fee, grand_total, stage, stage_note, tracking_number, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, '', '', ?, ?)
            """,
            (
                order_code, prefix, name, email, phone, channel,
                json.dumps(items, ensure_ascii=False), subtotal, shipping_fee, grand_total, ts, ts,
            ),
        )
        conn.commit()
        created = conn.execute("SELECT * FROM orders WHERE order_code = ?", (order_code,)).fetchone()
        return dict(created)
    finally:
        conn.close()


def db_get_order(order_code: str) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM orders WHERE lower(order_code) = lower(?)", (order_code.strip(),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def db_list_orders(limit: int = 15) -> list[dict]:
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def db_update_stage(order_code: str, stage: int, note: str | None = None, tracking: str | None = None) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM orders WHERE lower(order_code) = lower(?)", (order_code.strip(),)).fetchone()
        if not row:
            return None
        new_note = row["stage_note"] if note is None else note.strip()
        new_track = row["tracking_number"] if tracking is None else tracking.strip()
        conn.execute(
            "UPDATE orders SET stage = ?, stage_note = ?, tracking_number = ?, updated_at = ? WHERE order_code = ?",
            (int(stage), new_note, new_track, now_iso(), row["order_code"]),
        )
        conn.commit()
        upd = conn.execute("SELECT * FROM orders WHERE order_code = ?", (row["order_code"],)).fetchone()
        return dict(upd)
    finally:
        conn.close()


def create_store_router(tg_send_fn) -> APIRouter:
    router = APIRouter(prefix="/api/store", tags=["store"])

    @router.get("/health")
    def store_health():
        c = db_get_counters()
        return {
            "status": "ok",
            "mail_provider": mail_provider_name(),
            "next_codes": {k: f"{k}{v + 1}" for k, v in c.items()},
        }

    @router.post("/orders")
    async def create_order_endpoint(request: Request):
        body = await request.json()
        try:
            order = db_create_order(body)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Kayıt hatası: {e}")

        subj, html = build_email_html(order)
        mail_ok, mail_msg = await send_email(order["customer_email"], subj, html)

        items = json.loads(order["items_json"])
        item_lines = "\n".join(
            f"• [{it.get('sku', '-')}] {it.get('title', '')} ({format_tl(it.get('price', 0))})\n  {it.get('detail', '')}"
            for it in items
        )
        await tg_send_fn(
            f"YENİ MAĞAZA SİPARİŞİ: {order['order_code']}\n"
            f"Müşteri: {order['customer_name']}\n"
            f"E-posta: {order['customer_email']} ({'Mail OK' if mail_ok else mail_msg})\n"
            f"Kanal: {order['channel']}\n"
            f"Toplam: {format_tl(order['grand_total'])} (Kargo: {format_tl(order['shipping_fee'])})\n\n"
            f"Ürünler (Barkodlarıyla):\n{item_lines}\n\n"
            f"Havale gelince tek tıkla onayla:\n/onayla_{order['order_code']}"
        )

        return {
            "ok": True,
            "order_code": order["order_code"],
            "stage": order["stage"],
            "stage_title": STAGES[1][0],
            "email_sent": mail_ok,
            "email_info": mail_msg,
        }

    @router.post("/track")
    async def track_order_endpoint(request: Request):
        body = await request.json()
        code = (body.get("order_code") or "").strip()
        email = (body.get("email") or "").strip().lower()
        if not code or not email:
            raise HTTPException(status_code=400, detail="Sipariş kodu ve e-posta adresi gereklidir.")
        order = db_get_order(code)
        if not order or order["customer_email"].strip().lower() != email:
            raise HTTPException(status_code=404, detail="Sipariş kodu veya e-posta adresi eşleşmedi.")
        st = int(order["stage"])
        st_title, st_desc = STAGES.get(st, STAGES[1])
        return {
            "ok": True,
            "order_code": order["order_code"],
            "masked_name": mask_name(order["customer_name"]),
            "stage": st,
            "stage_title": st_title,
            "stage_desc": st_desc,
            "stage_note": order["stage_note"],
            "tracking_number": order["tracking_number"],
            "items": json.loads(order["items_json"]),
            "subtotal": order["subtotal"],
            "shipping_fee": order["shipping_fee"],
            "grand_total": order["grand_total"],
            "created_at": order["created_at"],
            "updated_at": order["updated_at"],
        }

    return router


async def handle_tg_command(text: str, tg_send_fn) -> bool:
    t = text.strip()
    if t == "/sayac":
        c = db_get_counters()
        lines = [f"• {k}: son={v} -> sıradaki yeni sipariş: {k}{v + 1}" for k, v in c.items()]
        await tg_send_fn(
            f"Sipariş Sayaçları (Mail motoru: {mail_provider_name()}):\n"
            + "\n".join(lines)
            + "\n\nExcel ile eşitlemek için:\n/sayac_ayarla ogttoka 605"
        )
        return True

    if t.startswith("/sayac_ayarla "):
        parts = t.split()
        if len(parts) != 3 or parts[1].lower() not in INITIAL_COUNTERS or not parts[2].isdigit():
            await tg_send_fn("Kullanım: /sayac_ayarla ogttoka 605  (ön ekler: ogttoka, ogtblklk, ogtkp)")
            return True
        pref, num = parts[1].lower(), int(parts[2])
        db_set_counter(pref, num)
        await tg_send_fn(f"Sayaç güncellendi: {pref} son={num} -> ilk yeni sipariş: {pref}{num + 1}")
        return True

    if t == "/siparisler":
        rows = db_list_orders(15)
        if not rows:
            await tg_send_fn("Henüz kayıtlı mağaza siparişi yok.")
            return True
        lines = []
        for r in rows:
            items = json.loads(r["items_json"])
            skus = ", ".join(i.get("sku", "-") for i in items)
            st_title = STAGES.get(int(r["stage"]), STAGES[1])[0]
            lines.append(f"• {r['order_code']} | Aşama {r['stage']} ({st_title}) | {format_tl(r['grand_total'])} | {r['customer_name']} | Barkod: {skus}")
        await tg_send_fn("Son Mağaza Siparişleri:\n" + "\n".join(lines))
        return True

    if t.startswith("/siparis "):
        code = t.split(maxsplit=1)[1].strip()
        r = db_get_order(code)
        if not r:
            await tg_send_fn(f"Sipariş bulunamadı: {code}")
            return True
        items = json.loads(r["items_json"])
        item_lines = "\n".join(
            f"• [{i.get('sku', '-')}] {i.get('title', '')} — {format_tl(i.get('price', 0))}\n  {i.get('detail', '')}"
            for i in items
        )
        st_title = STAGES.get(int(r["stage"]), STAGES[1])[0]
        await tg_send_fn(
            f"SİPARİŞ DETAYI: {r['order_code']}\n"
            f"Müşteri: {r['customer_name']} ({r['customer_email']})\n"
            f"Aşama: {r['stage']}/5 — {st_title}\n"
            f"Not: {r['stage_note'] or '-'}\n"
            f"Kargo Takip: {r['tracking_number'] or '-'}\n"
            f"Toplam: {format_tl(r['grand_total'])}\n\n"
            f"Ürünler:\n{item_lines}"
        )
        return True

    if t.startswith("/onayla"):
        code = t[7:].lstrip(" _").strip()
        if not code:
            await tg_send_fn("Kullanım: /onayla ogttoka602")
            return True
        upd = db_update_stage(code, 2)
        if not upd:
            await tg_send_fn(f"Sipariş bulunamadı: {code}")
            return True
        subj, html = build_email_html(upd)
        ok, info = await send_email(upd["customer_email"], subj, html)
        await tg_send_fn(f"{upd['order_code']} Aşama 2 (Ödeme Onaylandı & Sıraya Alındı) yapıldı.\nE-posta: {'Gönderildi' if ok else info}")
        return True

    if t.startswith("/asama "):
        parts = t.split(maxsplit=3)
        if len(parts) < 3 or not parts[2].isdigit() or int(parts[2]) not in STAGES:
            await tg_send_fn("Kullanım: /asama ogttoka602 3 [opsiyonel not]  (Aşamalar 1-5)")
            return True
        code, st = parts[1].strip(), int(parts[2])
        note = parts[3] if len(parts) > 3 else None
        upd = db_update_stage(code, st, note=note)
        if not upd:
            await tg_send_fn(f"Sipariş bulunamadı: {code}")
            return True
        subj, html = build_email_html(upd)
        ok, info = await send_email(upd["customer_email"], subj, html)
        await tg_send_fn(f"{upd['order_code']} -> Aşama {st} ({STAGES[st][0]}) güncellendi.\nE-posta: {'Gönderildi' if ok else info}")
        return True

    if t.startswith("/kargo "):
        parts = t.split(maxsplit=2)
        if len(parts) < 3:
            await tg_send_fn("Kullanım: /kargo ogttoka602 ARAS_TAKIP_NO")
            return True
        code, trk = parts[1].strip(), parts[2].strip()
        upd = db_update_stage(code, 5, tracking=trk)
        if not upd:
            await tg_send_fn(f"Sipariş bulunamadı: {code}")
            return True
        subj, html = build_email_html(upd)
        ok, info = await send_email(upd["customer_email"], subj, html)
        await tg_send_fn(f"{upd['order_code']} kargolandı (Aras Takip: {trk}).\nE-posta: {'Gönderildi' if ok else info}")
        return True

    if t.startswith("/mailtest"):
        parts = t.split(maxsplit=1)
        target = parts[1].strip() if len(parts) > 1 else "info@ogtdesign.com.tr"
        sample = {
            "order_code": "ogttoka602",
            "customer_name": "Özgür Test",
            "customer_email": target,
            "items_json": json.dumps([{"sku": "ogttoka505", "title": "30'lu İmza Klasik Siyah Toka", "detail": "50-60 cm · Test", "price": 2700}], ensure_ascii=False),
            "subtotal": 2700,
            "shipping_fee": 300,
            "grand_total": 3000,
            "stage": 2,
            "stage_note": "Bu bir e-posta sistemi test mesajıdır.",
            "tracking_number": "",
        }
        subj, html = build_email_html(sample)
        ok, info = await send_email(target, subj, html)
        await tg_send_fn(f"Mail testi ({target}) -> {'BAŞARILI' if ok else 'BAŞARISIZ'}: {info}")
        return True

    return False