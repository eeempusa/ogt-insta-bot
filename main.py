import asyncio, json, os, random, re, time
from contextlib import asynccontextmanager
from pathlib import Path
import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
import store_backend

GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
IG_TOKEN = os.environ["IG_ACCESS_TOKEN"]
IG_ID = os.environ["IG_ACCOUNT_ID"]
VERIFY_TOKEN = os.environ["META_VERIFY_TOKEN"]
TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])

KB_VERSION_TAG = "# KB_VERSION: 4"
DATA_DIR = Path("/data") if Path("/data").exists() else Path(".")
KB_FILE = DATA_DIR / "knowledge.txt"
if Path("knowledge.txt").exists():
    repo_kb = Path("knowledge.txt").read_text(encoding="utf-8")
    if not KB_FILE.exists() or KB_VERSION_TAG not in KB_FILE.read_text(encoding="utf-8"):
        KB_FILE.write_text(repo_kb, encoding="utf-8")

ASK_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": ["reply", "ask_owner", "handoff"]},
        "replies": {"type": "ARRAY", "items": {"type": "STRING"}},
        "reason": {"type": "STRING"},
        "owner_question": {"type": "STRING"},
    },
    "required": ["action", "replies", "reason"],
}

history: dict[str, list[dict]] = {}
handoff_until: dict[str, float] = {}
waiting_owner_until: dict[str, float] = {}
pending_msgs: dict[str, list[str]] = {}
pending_media: dict[str, list[str]] = {}
pending_ad_share: set[str] = set()
debounce_tasks: dict[str, asyncio.Task] = {}
bot_sent_mids: set[str] = set()
bot_recent_texts: dict[tuple[str, str], float] = {}

pending_questions: dict[int, dict] = {}
tg_msg_to_ticket: dict[int, int] = {}
next_ticket_id = 1

PRIVACY_HTML = """<!DOCTYPE html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Gizlilik Politikası - Özgür Güçlüoğlu Tasarımları</title>
<style>body{font-family:Arial,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;line-height:1.6;color:#222}</style></head>
<body>
<h1>Gizlilik Politikası / Privacy Policy</h1>
<p><strong>Marka / Business:</strong> Özgür Güçlüoğlu Tasarımları (@ozgur.gucluoglu.tasarimlari)</p>
<h2>Türkçe</h2>
<p>Bu uygulama, Instagram Direct (DM) üzerinden bize ulaşan müşterilerin ürün, fiyat, kargo ve sipariş süreçleriyle ilgili sorularını yanıtlamak amacıyla kullanılır.</p>
<ul>
<li><strong>Toplanan Veriler:</strong> Yalnızca Instagram üzerinden gönderdiğiniz mesaj içerikleri ve Meta tarafından sağlanan teknik kullanıcı kimliği (ID).</li>
<li><strong>Kullanım Amacı:</strong> Müşteri desteğini sağlamak ve sohbet akışını sürdürmek. Veriler üçüncü taraflara satılmaz veya reklam amacıyla paylaşılmaz.</li>
<li><strong>Saklama ve Silme:</strong> Konuşma geçmişi yalnızca geçici bellek üzerinde tutulur. Verilerinizin silinmesini istediğinizde Instagram DM üzerinden talep iletebilirsiniz.</li>
</ul>
<h2>English</h2>
<p>This service is used solely to respond to customer inquiries sent via Instagram Direct Messages for Özgür Güçlüoğlu Tasarımları regarding products, pricing, and shipping.</p>
<ul>
<li><strong>Data Collected:</strong> Only Instagram Direct Message text and the platform-scoped sender ID provided by Meta.</li>
<li><strong>Use of Data:</strong> Strictly for customer support replies. We never sell or share user data with third parties for marketing.</li>
<li><strong>Data Deletion:</strong> Message context is kept temporarily in memory. Users may request deletion anytime via Instagram DM to @ozgur.gucluoglu.tasarimlari.</li>
</ul>
</body></html>"""

DELETION_HTML = """<!DOCTYPE html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Veri Silme Talimatları - Özgür Güçlüoğlu Tasarımları</title>
<style>body{font-family:Arial,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;line-height:1.6;color:#222}</style></head>
<body>
<h1>Kullanıcı Veri Silme / User Data Deletion</h1>
<p><strong>TR:</strong> Mesaj verilerinizin silinmesi için Instagram üzerinden <strong>@ozgur.gucluoglu.tasarimlari</strong> hesabına "Veri silme talebi" mesajı göndermeniz yeterlidir. Talebiniz en geç 48 saat içinde işleme alınır.</p>
<p><strong>EN:</strong> To request deletion of your Instagram messaging data, please send a direct message saying "Data Deletion Request" to <strong>@ozgur.gucluoglu.tasarimlari</strong> on Instagram. Your request will be processed within 48 hours.</p>
</body></html>"""


def read_kb() -> str:
    return KB_FILE.read_text(encoding="utf-8") if KB_FILE.exists() else ""


def split_chunks(text: str, limit: int) -> list[str]:
    text = text.strip()
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > limit and cur:
            chunks.append(cur.strip())
            cur = ""
        if len(line) > limit:
            while len(line) > limit:
                chunks.append(line[:limit].strip())
                line = line[limit:]
        cur += line
    if cur.strip():
        chunks.append(cur.strip())
    return chunks


async def tg_send(text: str) -> int | None:
    last_id = None
    async with httpx.AsyncClient(timeout=15) as c:
        for chunk in split_chunks(text, 3800):
            r = await c.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT_ID, "text": chunk},
            )
            try:
                last_id = r.json().get("result", {}).get("message_id")
            except Exception:
                pass
    return last_id


async def ig_send(recipient_id: str, text: str):
    url = (
        "https://graph.instagram.com/v21.0/me/messages"
        if IG_TOKEN.startswith("IG")
        else f"https://graph.facebook.com/v21.0/{IG_ID}/messages"
    )
    async with httpx.AsyncClient(timeout=15) as c:
        for chunk in split_chunks(text, 920):
            bot_recent_texts[(recipient_id, chunk)] = time.time()
            if len(bot_recent_texts) > 250:
                now = time.time()
                for k in [k for k, t in bot_recent_texts.items() if now - t > 120]:
                    bot_recent_texts.pop(k, None)
            r = await c.post(
                url,
                headers={"Authorization": f"Bearer {IG_TOKEN}"},
                json={"recipient": {"id": recipient_id}, "message": {"text": chunk}},
            )
            if r.status_code >= 400:
                await tg_send(f"IG mesaj hatası ({r.status_code}): {r.text[:300]}")
                return
            try:
                mid = r.json().get("message_id")
                if mid:
                    bot_sent_mids.add(mid)
                    if len(bot_sent_mids) > 500:
                        bot_sent_mids.clear()
            except Exception:
                pass


async def ig_send_bubbles(recipient_id: str, bubbles: list[str]):
    clean = [b.strip() for b in bubbles if b and b.strip()]
    for i, bubble in enumerate(clean):
        if i > 0:
            delay = min(3.0, max(1.3, len(bubble) * 0.028)) + random.uniform(0.1, 0.5)
            await asyncio.sleep(delay)
        await ig_send(recipient_id, bubble)


async def gemini_call(
    system_text: str,
    contents: list[dict],
    json_mode: bool = False,
    schema: dict | None = None,
) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    use_schema = schema
    last_err = ""
    async with httpx.AsyncClient(timeout=30) as c:
        for attempt in range(3):
            payload = {"system_instruction": {"parts": [{"text": system_text}]}, "contents": contents}
            if json_mode:
                cfg = {"responseMimeType": "application/json", "temperature": 0.5}
                if use_schema:
                    cfg["responseSchema"] = use_schema
                payload["generationConfig"] = cfg

            r = await c.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=payload)
            if r.status_code == 400 and use_schema:
                use_schema = None
                continue
            if r.status_code >= 400:
                last_err = f"Gemini {r.status_code}: {r.text[:300]}"
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(last_err)

            try:
                body = r.json()
            except Exception:
                last_err = f"Gemini geçersiz HTTP yanıtı ({r.status_code}): {r.text[:200]}"
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(last_err)

            cands = body.get("candidates") or []
            if not cands:
                last_err = f"Gemini aday döndürmedi: {str(body)[:250]}"
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(last_err)

            cand = cands[0]
            parts = cand.get("content", {}).get("parts") or []
            text = "".join(
                p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
            ).strip()
            if not text:
                text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()

            if text:
                return text

            fr = cand.get("finishReason", "UNKNOWN")
            last_err = f"Gemini boş metin döndürdü (finishReason={fr})"
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(last_err)
    raise RuntimeError(last_err)


def parse_json_safe(raw: str) -> dict | None:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.IGNORECASE)
    if not cleaned:
        return None
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
        return None


async def ask_ai(user_id: str, user_text: str) -> dict:
    sys_prompt = (
        read_kb()
        + '\n\nSADECE geçerli JSON döndür: '
        + '{"action":"reply|ask_owner|handoff","replies":["kısa balon 1","kısa balon 2"],"reason":"kısa sebep","owner_question":"sadece action=ask_owner ise işletme sahibine sorulacak net soru"}'
        + "\nKRİTİK HATIRLATMA: Bilgi sorularında, reklam açılışlarında, resim/örnek istemede ve 'tmm/teşekkürler' mesajlarında KESİNLİKLE action='reply' seç."
        + "\nBALON VE DOĞALLIK KURALLARI: 1) replies dizisinde 1, 2 veya en fazla 3 kısa mesaj balonu döndür; tek uzun duvar metin yazma. 2) Kemik yapılar dışındaki kısa sorularda 1 kısa cümlelik veya birkaç kelimelik (1-2 balonluk) doğrudan insan gibi cevap ver. 3) Müşteri açıkça fiyat sormadıkça ilk açılışta ASLA TL rakamı yazma. 4) action='reply' olan yanıtların son balonunu sohbeti doğal sürdüren TEK bir anlamlı soruyla bitir. 5) Rakam/link/marka adını bozmadan doğal günlük yazım gevşekliği (bazen sonda nokta koymama, 2. balona küçük harfle başlama, sade günlük dil) kullan."
        + "\nBilgi notunda cevabı olmayan soruda, anlık stok/tarih kontrolünde veya renk kataloğu görseli istendiğinde action='ask_owner' seç ve tek balon ver: [\"Hemen kontrol edip birkaç dakika içinde size dönüş yapıyoruz\"]."
        + "\nYALNIZCA kesin sipariş/IBAN, toptan (10.000 TL+), eski sipariş takibi/revize veya şikayette action='handoff' seç ve açıkça işletme sahibine yönlendirdiğini söyle."
    )
    msgs = history.setdefault(user_id, [])
    req_msgs = (msgs + [{"role": "user", "parts": [{"text": user_text}]}])[-10:]

    data = None
    last_raw = ""
    for attempt in range(2):
        last_raw = await gemini_call(
            sys_prompt,
            req_msgs,
            json_mode=True,
            schema=ASK_RESPONSE_SCHEMA if attempt == 0 else None,
        )
        data = parse_json_safe(last_raw)
        if data is not None:
            break
        await asyncio.sleep(1)

    if data is None:
        fallback_txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", last_raw.strip(), flags=re.IGNORECASE).strip()
        if fallback_txt and not fallback_txt.startswith("{"):
            data = {
                "action": "reply",
                "replies": [line.strip() for line in fallback_txt.split("\n\n") if line.strip()][:3],
                "reason": "Model düz metin döndürdü, otomatik kurtarıldı",
            }
        else:
            raise RuntimeError(f"Model geçerli JSON döndürmedi: {last_raw[:200]}")

    action = data.get("action", "reply")
    if action not in ("reply", "ask_owner", "handoff"):
        action = "reply"

    raw_replies = data.get("replies")
    if isinstance(raw_replies, list):
        replies = [str(x).strip() for x in raw_replies if str(x).strip()]
    elif isinstance(raw_replies, str) and raw_replies.strip():
        replies = [raw_replies.strip()]
    else:
        single = (data.get("reply") or "").strip()
        replies = [single] if single else []

    if not replies:
        replies = ["Hemen kontrol edip birkaç dakika içinde size dönüş yapıyoruz"]
        action = "ask_owner"
    replies = replies[:3]

    data["action"] = action
    data["replies"] = replies
    data["reply"] = "\n".join(replies)

    model_hist = json.dumps({"action": action, "replies": replies}, ensure_ascii=False)
    msgs.append({"role": "user", "parts": [{"text": user_text}]})
    msgs.append({"role": "model", "parts": [{"text": model_hist}]})
    history[user_id] = msgs[-12:]
    return data


async def create_owner_ticket(sender_id: str, customer_msg: str, reason: str, owner_q: str):
    global next_ticket_id
    tid = next_ticket_id
    next_ticket_id += 1
    waiting_owner_until[sender_id] = time.time() + 1800
    tg_text = (
        f"KARARSIZ KALDIM (#{tid})\n"
        f"Müşteri ID: {sender_id}\n"
        f"Müşteri mesajı: {customer_msg}\n"
        f"Konu: {owner_q or reason}\n\n"
        f"Bu mesaja YANITLA (Reply) yapıp ne dememi istediğini yaz:\n"
        f"• Direkt cevap yaz -> Müşteriye gönderirim + kalıcı öğrenirim.\n"
        f"• /tek [cevap] -> Sadece bu müşteriye atarım, kurala eklemem.\n"
        f"• /devral -> Sohbeti sen al (bot 12 saat sussun).\n"
        f"(Reply yapmadan da /cevap {tid} [mesajın] yazabilirsin.)"
    )
    tg_mid = await tg_send(tg_text)
    pending_questions[tid] = {
        "sender_id": sender_id,
        "customer_msg": customer_msg,
        "reason": reason,
        "tg_msg_id": tg_mid,
        "created_at": time.time(),
    }
    if tg_mid:
        tg_msg_to_ticket[tg_mid] = tid


def clear_tickets_for_sender(sender_id: str):
    for tid in [k for k, v in pending_questions.items() if v["sender_id"] == sender_id]:
        t = pending_questions.pop(tid, None)
        if t and t.get("tg_msg_id"):
            tg_msg_to_ticket.pop(t["tg_msg_id"], None)
    waiting_owner_until.pop(sender_id, None)


async def update_kb_with_instruction(instruction: str):
    new_kb = await gemini_call(
        "Sen bir bilgi notu editörüsün. Mevcut notu kullanıcının talimatına göre güncelle; "
        f"en üstteki '{KB_VERSION_TAG}' satırını ve diğer mevcut bilgileri/kuralları bozmadan koru, "
        "yeni öğrenilen bilgileri 'OGRENILEN EK KURALLAR:' altına düzenli madde olarak ekle ve SADECE güncel tam bilgi notunu döndür.",
        [{"role": "user", "parts": [{"text": f"MEVCUT NOT:\n{read_kb()}\n\nTALİMAT:\n{instruction}"}]}],
    )
    cleaned = new_kb.strip()
    if KB_VERSION_TAG not in cleaned:
        cleaned = f"{KB_VERSION_TAG}\n{cleaned}"
    KB_FILE.write_text(cleaned, encoding="utf-8")


async def handle_ticket_reply(tid: int, owner_text: str):
    ticket = pending_questions.get(tid)
    if not ticket:
        await tg_send(f"#{tid} numaralı bekleyen soru bulunamadı (zaten yanıtlanmış olabilir).")
        return
    sender_id = ticket["sender_id"]
    customer_msg = ticket["customer_msg"]
    cmd = owner_text.strip()

    if cmd.lower() == "/devral":
        clear_tickets_for_sender(sender_id)
        handoff_until[sender_id] = time.time() + 12 * 3600
        await tg_send(f"Sohbeti devraldınız ({sender_id}). Bot 12 saat sustu. Açmak için: /devam_{sender_id}")
        return

    save_to_kb = True
    if cmd.lower().startswith("/tek "):
        save_to_kb = False
        cmd = cmd[5:].strip()

    if not cmd:
        await tg_send("Boş cevap gönderilemedi.")
        return

    polished = await gemini_call(
        "Sen Özgür Güçlüoğlu Tasarımları ekibindesin. İşletme sahibinin verdiği cevabı bozmadan, "
        "tüm rakam/link/bilgileri birebir koruyarak doğal, sade, günlük konuşma dilinde 'biz' diliyle (müşteriye 'siz' diye) "
        "kısa bir Instagram DM mesajına dönüştür. Süslü yapay ifadeler kullanma, noktalama kasma, en fazla 0-1 emoji kullan. "
        "SADECE müşteriye gönderilecek mesaj metnini döndür.",
        [{"role": "user", "parts": [{"text": f"Müşteri sorusu: {customer_msg}\nİşletme sahibinin yanıtı: {cmd}"}]}],
    )
    final_reply = polished.strip()
    await ig_send(sender_id, final_reply)
    msgs = history.setdefault(sender_id, [])
    msgs.append({"role": "model", "parts": [{"text": json.dumps({"action": "reply", "replies": [final_reply]}, ensure_ascii=False)}]})
    history[sender_id] = msgs[-12:]
    clear_tickets_for_sender(sender_id)

    if save_to_kb:
        await update_kb_with_instruction(
            f"Müşteri şuna benzer bir soru sorarsa: '{customer_msg}' -> Şu bilgiye göre cevap ver: '{cmd}'"
        )
        await tg_send(
            f"Müşteriye gönderildi (#{tid}):\n{final_reply}\n\n"
            f"Kalıcı bilgi notuna da eklendi; benzer sorularda artık doğrudan kendim yanıtlayacağım."
        )
    else:
        await tg_send(f"Sadece bu müşteriye gönderildi (#{tid}, bilgi notuna eklenmedi):\n{final_reply}")


async def process_buffered(sender_id: str):
    await asyncio.sleep(5)
    texts = pending_msgs.pop(sender_id, [])
    media = pending_media.pop(sender_id, [])
    had_ad_share = sender_id in pending_ad_share
    pending_ad_share.discard(sender_id)
    debounce_tasks.pop(sender_id, None)

    now = time.time()
    if handoff_until.get(sender_id, 0) > now or waiting_owner_until.get(sender_id, 0) > now:
        return

    combined = " ".join(texts).strip()
    if not combined and media:
        await ig_send(sender_id, "Gönderdiğiniz görseli/sesi hemen inceleyip birkaç dakika içinde size dönüş yapıyoruz")
        await create_owner_ticket(
            sender_id,
            f"[Müşteri medya gönderdi: {', '.join(media)}]",
            "Müşteri fotoğraf/ses kaydı gönderdi",
            "Müşteri sadece fotoğraf veya ses kaydı gönderdi. Instagram'dan bakıp ne yazmamı istediğini yanıtla.",
        )
        return

    if not combined and had_ad_share:
        combined = "Paylaştığım gönderi / reklam hakkında bilgi alabilir miyim?"

    if not combined:
        return

    ai_input = combined
    if media:
        ai_input += f" [Not: Müşteri bu mesajla birlikte {', '.join(media)} gönderdi]"

    try:
        res = await ask_ai(sender_id, ai_input)
        action = res["action"]
        await ig_send_bubbles(sender_id, res["replies"])
        if action == "handoff":
            handoff_until[sender_id] = time.time() + 12 * 3600
            await tg_send(
                f"MÜŞTERİ SİZİ BEKLİYOR (DEVİR)\nID: {sender_id}\nSebep: {res.get('reason')}\n"
                f"Mesaj: {combined}\n\nBot 12 saat sustu. Tek tıkla tekrar aç:\n/devam_{sender_id}"
            )
        elif action == "ask_owner":
            await create_owner_ticket(sender_id, combined, res.get("reason", ""), res.get("owner_question", ""))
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

                    reply_to_id = msg.get("reply_to_message", {}).get("message_id")
                    if reply_to_id and reply_to_id in tg_msg_to_ticket:
                        await handle_ticket_reply(tg_msg_to_ticket[reply_to_id], text)
                        continue

                    if await store_backend.handle_tg_command(text, tg_send):
                        continue

                    if text == "/start":
                        await tg_send(
                            "OGT Asistan (v4.3 — IG Bot + 2 Aşamalı Mağaza Yönetimi) aktif.\n\n"
                            "INSTAGRAM BOT:\n"
                            "• Normal mesaj yaz -> Bilgi notunu eğit\n"
                            "• /test [soru] · /test_sifirla · /not · /bekleyen · /devam_hepsi\n\n"
                            "MAĞAZA SİPARİŞ & TAKİP:\n"
                            "• /talepler -> Ödeme bekleyen havale talepleri\n"
                            "• /siparisler -> Onaylı siparişler\n"
                            "• /siparis [kod] -> Kayıt & barkod detayı\n"
                            "• /onayla [kod] -> Ödeme onayı + resmi kod üretimi + mail\n"
                            "• /asama [kod] [1-5] [not] -> Aşama güncelle + mail\n"
                            "• /kargo [kod] [takip_no] -> Kargo bilgisi + mail\n"
                            "• /sil [kod] -> Test/iptal kaydını sil\n"
                            "• /sayac · /sayac_ayarla [onek] [no] · /mailtest [email]"
                        )
                    elif text == "/not":
                        await tg_send(read_kb())
                    elif text == "/sifirla":
                        if Path("knowledge.txt").exists():
                            KB_FILE.write_text(Path("knowledge.txt").read_text(encoding="utf-8"), encoding="utf-8")
                            await tg_send("Bilgi notu v4 varsayılan sürüme sıfırlandı.")
                    elif text == "/test_sifirla":
                        history.pop("tg_test", None)
                        await tg_send("Test sohbet geçmişi temizlendi.")
                    elif text == "/bekleyen":
                        if not pending_questions:
                            await tg_send("Şu an cevap bekleyen kararsız soru yok.")
                        else:
                            lines = [f"#{k} ({v['sender_id']}): {v['customer_msg']}" for k, v in pending_questions.items()]
                            await tg_send("Bekleyen sorular:\n" + "\n".join(lines))
                    elif text.startswith("/cevap "):
                        parts = text.split(maxsplit=2)
                        if len(parts) < 3 or not parts[1].lstrip("#").isdigit():
                            await tg_send("Kullanım: /cevap 1 cevabınız")
                        else:
                            await handle_ticket_reply(int(parts[1].lstrip("#")), parts[2])
                    elif text.startswith("/test "):
                        res = await ask_ai("tg_test", text[6:].strip())
                        formatted = "\n\n".join(
                            f"[Balon {i + 1}]\n{b}" for i, b in enumerate(res["replies"])
                        )
                        extra = f"\nSana soracağı: {res.get('owner_question')}" if res["action"] == "ask_owner" else ""
                        await tg_send(
                            f"{formatted}\n\n"
                            f"Karar: {res['action'].upper()} ({res.get('reason','')}){extra}"
                        )
                    elif text.startswith("/devam"):
                        target = text[6:].lstrip(" _").strip()
                        if not target or target == "hepsi":
                            handoff_until.clear()
                            waiting_owner_until.clear()
                            await tg_send("Yapay zeka tüm sohbetlerde tekrar açıldı.")
                        else:
                            handoff_until.pop(target, None)
                            waiting_owner_until.pop(target, None)
                            await tg_send(f"Yapay zeka tekrar açıldı: {target}")
                    elif text.startswith("/"):
                        await tg_send("Bilinmeyen komut — bilgi notuna eklenmedi. Komut listesi için /start yazabilirsin.")
                    else:
                        await update_kb_with_instruction(text)
                        await tg_send("Bilgi notu güncellendi. Kontrol için /not yazabilirsin.")
        except (httpx.TimeoutException, httpx.ReadError, httpx.ConnectError, httpx.RemoteProtocolError):
            await asyncio.sleep(3)
        except Exception as e:
            if str(e).strip():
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

cors_origins = [
    o.strip()
    for o in os.getenv(
        "STORE_CORS_ORIGINS",
        "https://magaza.ogtdesign.com.tr,https://ogtdesign.online,http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)
app.include_router(store_backend.create_store_router(tg_send))


@app.get("/")
def health():
    return {"status": "ok"}


@app.get("/privacy", response_class=HTMLResponse)
def privacy_policy():
    return PRIVACY_HTML


@app.get("/data-deletion", response_class=HTMLResponse)
def data_deletion():
    return DELETION_HTML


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
            now = time.time()
            postback = ev.get("postback")
            if postback and not ev.get("message"):
                sender = ev.get("sender", {}).get("id")
                pb_txt = (postback.get("title") or postback.get("payload") or "").strip()
                if sender and sender != IG_ID and handoff_until.get(sender, 0) <= now and pb_txt:
                    pending_msgs.setdefault(sender, []).append(pb_txt)
                    if sender in debounce_tasks:
                        debounce_tasks[sender].cancel()
                    debounce_tasks[sender] = asyncio.create_task(process_buffered(sender))
                continue

            msg = ev.get("message")
            if not msg or msg.get("is_deleted"):
                continue

            if msg.get("is_echo"):
                recip = ev.get("recipient", {}).get("id")
                mid = msg.get("mid")
                echo_txt = (msg.get("text") or "").strip()
                is_bot_echo = (mid and mid in bot_sent_mids) or (
                    recip and (now - bot_recent_texts.get((recip, echo_txt), 0)) < 60
                )
                if not is_bot_echo and recip:
                    handoff_until[recip] = now + 12 * 3600
                    clear_tickets_for_sender(recip)
                continue

            sender = ev.get("sender", {}).get("id")
            if not sender or sender == IG_ID or handoff_until.get(sender, 0) > now:
                continue

            txt = (msg.get("text") or "").strip()
            atts = msg.get("attachments") or []
            if txt:
                pending_msgs.setdefault(sender, []).append(txt)
            for a in atts:
                atype = (a.get("type") or "").lower()
                if atype in ("image", "audio", "video", "file"):
                    pending_media.setdefault(sender, []).append(atype)
                elif atype:
                    pending_ad_share.add(sender)

            if not txt and not atts:
                continue

            if sender in debounce_tasks:
                debounce_tasks[sender].cancel()
            debounce_tasks[sender] = asyncio.create_task(process_buffered(sender))
    return {"status": "ok"}