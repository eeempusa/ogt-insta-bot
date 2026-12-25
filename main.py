import asyncio, json, os, time
from contextlib import asynccontextmanager
from pathlib import Path
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
IG_TOKEN = os.environ["IG_ACCESS_TOKEN"]
IG_ID = os.environ["IG_ACCOUNT_ID"]
VERIFY_TOKEN = os.environ["META_VERIFY_TOKEN"]
TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])

DATA_DIR = Path("/data") if Path("/data").exists() else Path(".")
KB_FILE = DATA_DIR / "knowledge.txt"
if not KB_FILE.exists() and Path("knowledge.txt").exists():
    KB_FILE.write_text(Path("knowledge.txt").read_text(encoding="utf-8"), encoding="utf-8")

history: dict[str, list[dict]] = {}
handoff_until: dict[str, float] = {}
pending_msgs: dict[str, list[str]] = {}
debounce_tasks: dict[str, asyncio.Task] = {}


def read_kb() -> str:
    return KB_FILE.read_text(encoding="utf-8") if KB_FILE.exists() else ""


async def tg_send(text: str):
    async with httpx.AsyncClient(timeout=15) as c:
        await c.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text[:4000]},
        )


async def ig_send(recipient_id: str, text: str):
    url = (
        "https://graph.instagram.com/v21.0/me/messages"
        if IG_TOKEN.startswith("IG")
        else f"https://graph.facebook.com/v21.0/{IG_ID}/messages"
    )
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(
            url,
            headers={"Authorization": f"Bearer {IG_TOKEN}"},
            json={"recipient": {"id": recipient_id}, "message": {"text": text}},
        )
        if r.status_code >= 400:
            await tg_send(f"IG mesaj hatası ({r.status_code}): {r.text[:300]}")


async def gemini_call(system_text: str, contents: list[dict], json_mode: bool = False) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    payload = {"system_instruction": {"parts": [{"text": system_text}]}, "contents": contents}
    if json_mode:
        payload["generationConfig"] = {"responseMimeType": "application/json"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=payload)
        if r.status_code >= 400: raise RuntimeError(f"Gemini {r.status_code}: {r.text[:300]}")
        return r.json()["candidates"][0]["content"]["parts"][0]["text"]


async def ask_ai(user_id: str, user_text: str) -> dict:
    sys_prompt = (
        read_kb()
        + '\n\nSADECE geçerli JSON döndür: {"reply":"müşteriye kısa yanıt","needs_human":false,"reason":"kısa sebep"}'
        + "\nneeds_human=true ise müşteriye sıcak ve kısa şekilde hemen ilgilenip dönüş yapacağını söyle."
    )
    msgs = history.setdefault(user_id, [])
    msgs.append({"role": "user", "parts": [{"text": user_text}]})
    raw = await gemini_call(sys_prompt, msgs[-10:], json_mode=True)
    data = json.loads(raw)
    msgs.append({"role": "model", "parts": [{"text": data["reply"]}]})
    history[user_id] = msgs[-12:]
    return data


async def process_buffered(sender_id: str):
    await asyncio.sleep(5)
    combined = " ".join(pending_msgs.pop(sender_id, [])).strip()
    debounce_tasks.pop(sender_id, None)
    if not combined or handoff_until.get(sender_id, 0) > time.time():
        return
    try:
        res = await ask_ai(sender_id, combined)
        await ig_send(sender_id, res["reply"])
        if res.get("needs_human"):
            handoff_until[sender_id] = time.time() + 12 * 3600
            await tg_send(
                f"MÜŞTERİ SİZİ BEKLİYOR\nID: {sender_id}\nSebep: {res.get('reason')}\n"
                f"Mesaj: {combined}\n\nBot bu kişide 12 saat sustu. Tekrar açmak için:\n/devam {sender_id}"
            )
    except Exception as e:
        await tg_send(f"Bot hatası: {e}")


async def tg_poll_loop():
    offset = 0
    while True:
        try:
            async with httpx.AsyncClient(timeout=35) as c:
                r = await c.get(
                    f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                    params={"offset": offset, "timeout": 25},
                )
                for upd in r.json().get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message", {})
                    if str(msg.get("chat", {}).get("id")) != TG_CHAT_ID:
                        continue
                    text = (msg.get("text") or "").strip()
                    if not text:
                        continue
                    if text == "/start":
                        await tg_send(
                            "OGT Asistan aktif.\n"
                            "• Normal mesaj yazarak kural/fiyat eğitebilirsin.\n"
                            "• /test [soru] -> Müşteri gibi test et\n"
                            "• /not -> Güncel bilgi notunu gör\n"
                            "• /devam [ID veya hepsi] -> Susturulmuş sohbeti aç"
                        )
                    elif text == "/not":
                        await tg_send(read_kb())
                    elif text.startswith("/test "):
                        res = await ask_ai("tg_test", text[6:].strip())
                        durum = "SAHİBİNİ ÇAĞIRDI" if res.get("needs_human") else "AI devam"
                        await tg_send(f"Yanıt: {res['reply']}\n\nDurum: {durum} ({res.get('reason','')})")
                    elif text.startswith("/devam "):
                        target = text[7:].strip()
                        handoff_until.clear() if target == "hepsi" else handoff_until.pop(target, None)
                        await tg_send(f"Yapay zeka tekrar açıldı: {target}")
                    else:
                        new_kb = await gemini_call(
                            "Sen bir bilgi notu editörüsün. Mevcut notu kullanıcının talimatına göre güncelle, "
                            "diğer bilgileri bozmadan koru ve SADECE güncel tam bilgi notunu döndür.",
                            [{"role": "user", "parts": [{"text": f"MEVCUT NOT:\n{read_kb()}\n\nTALİMAT:\n{text}"}]}],
                        )
                        KB_FILE.write_text(new_kb.strip(), encoding="utf-8")
                        await tg_send("Bilgi notu güncellendi. Kontrol için /not yazabilirsin.")
        except Exception as e:
            if not isinstance(e, httpx.TimeoutException):
                try:
                    await tg_send(f"Hata: {e}")
                except Exception:
                    pass
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(tg_poll_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)


@app.get("/")
def health():
    return {"status": "ok"}


@app.get("/webhook/instagram")
def verify_webhook(request: Request):
    p = request.query_params
    if p.get("hub.mode") == "subscribe" and p.get("hub.verify_token") == VERIFY_TOKEN:
        return PlainTextResponse(p.get("hub.challenge", ""))
    return PlainTextResponse("Forbidden", status_code=403)


@app.post("/webhook/instagram")
async def receive_webhook(request: Request):
    body = await request.json()
    for entry in body.get("entry", []):
        for ev in entry.get("messaging", []):
            msg = ev.get("message")
            if not msg:
                continue
            if msg.get("is_echo"):
                recip = ev.get("recipient", {}).get("id")
                if recip:
                    handoff_until[recip] = time.time() + 12 * 3600
                continue
            sender = ev.get("sender", {}).get("id")
            if not sender or sender == IG_ID or handoff_until.get(sender, 0) > time.time():
                continue
            txt = msg.get("text")
            if not txt:
                handoff_until[sender] = time.time() + 12 * 3600
                await ig_send(sender, "Hemen inceleyip size dönüş yapıyorum.")
                await tg_send(f"Müşteri görsel/ses gönderdi (ID: {sender}). Instagram'dan kontrol edin.")
                continue
            pending_msgs.setdefault(sender, []).append(txt)
            if sender in debounce_tasks:
                debounce_tasks[sender].cancel()
            debounce_tasks[sender] = asyncio.create_task(process_buffered(sender))
    return {"status": "ok"}