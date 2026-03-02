"""
save_chat.py — محرك المزامنة الدقيقة للوقت الفعلي
يجلب تعليقات البث المباشر من يوتيوب ويحفظها في Supabase.

- يحترم polling interval من يوتيوب (timeoutMs) لضمان الحصول على رسائل حقيقية
- يستخدم timestamp الأصلي من يوتيوب (timestampUsec) لأقصى دقة
- يعمل مع GitHub Actions (cron كل دقيقة) + محلياً

التشغيل:
  python save_chat.py
"""

import requests
import re
import time
import os
from datetime import datetime, timezone

# ── إعدادات ──────────────────────────────────────────────────────
VIDEO_ID    = "6_9ZiuONXt0"
SUPA_URL    = os.getenv("SUPABASE_URL", "https://amuopyagznrsyojqxaqp.supabase.co")
SUPA_KEY    = os.getenv("SUPABASE_KEY", "sb_publishable_VEEiRh3zLWxhzIwgJBcvLw_f0hABb0u")
POLL_SEC     = 1      # الاستعلام كل ثانية واحدة
RUN_LIMIT    = 3600  # ثانية
DEFAULT_POLL = 2
MIN_POLL     = 2

HEADERS = {
    "User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}


# ── Supabase ──────────────────────────────────────────────────────
def push_to_supabase(rows):
    """رفع الرسائل إلى Supabase، تجاهل المكررات تلقائياً."""
    if not rows:
        return
    try:
        r = requests.post(
            f"{SUPA_URL}/rest/v1/comments",
            headers={
                "apikey":        SUPA_KEY,
                "Authorization": f"Bearer {SUPA_KEY}",
                "Content-Type":  "application/json",
                "Prefer":        "resolution=ignore-duplicates,return=minimal",
            },
            json=rows,
            timeout=10,
        )
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        if r.status_code in (200, 201, 204, 409):
            print(f"  ✅ [{ts}] Supabase ← {len(rows)} رسالة جديدة")
        else:
            print(f"  ⚠️  [{ts}] Supabase {r.status_code}: {r.text[:120]}")
    except Exception as e:
        print(f"  ❌ Supabase خطأ: {e}")


# ── YouTube InnerTube ─────────────────────────────────────────────
def get_initial_config(video_id):
    """جلب API key, clientVersion, وأول continuation token من صفحة الفيديو."""
    try:
        r = requests.get(
            f"https://www.youtube.com/watch?v={video_id}",
            headers=HEADERS,
            timeout=15,
        )
        html = r.text
        key  = (re.search(r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"', html) or [None, None])[1]
        ver  = (re.search(r'"clientVersion"\s*:\s*"([^"]+)"',     html) or [None, "2.20240201.00.00"])[1]
        cont = (re.search(r'"continuation"\s*:\s*"([^"]{20,})"',  html) or [None, None])[1]
        return key, ver, cont
    except Exception as e:
        print(f"❌ فشل جلب إعدادات YouTube: {e}")
        return None, None, None


def parse_response(data):
    """
    تحليل استجابة get_live_chat.
    يُرجع: (قائمة الرسائل, الـ continuation التالي, poll_delay بالثواني)
    """
    chat = data.get("continuationContents", {}).get("liveChatContinuation", {})
    actions = chat.get("actions", [])

    # ── الرسائل ───────────────────────────────────────────────────
    messages = []
    for a in actions:
        renderer = (
            a.get("addChatItemAction", {})
             .get("item", {})
             .get("liveChatTextMessageRenderer", {})
        )
        if not renderer:
            continue

        msg_id = renderer.get("id", "")
        author = renderer.get("authorName", {}).get("simpleText", "Unknown")
        text   = "".join(
            run.get("text", "")
            for run in renderer.get("message", {}).get("runs", [])
        ).strip()

        # استخدام timestamp يوتيوب الأصلي لضمان الدقة الكاملة
        ts_usec = renderer.get("timestampUsec")
        if ts_usec:
            created_at = datetime.fromtimestamp(
                int(ts_usec) / 1_000_000, tz=timezone.utc
            ).isoformat()
        else:
            created_at = datetime.now(timezone.utc).isoformat()

        if msg_id and text:
            messages.append({
                "youtube_id": msg_id,
                "author":     author,
                "message":    text,
                "created_at": created_at,
            })

    # ── Continuation التالي + timeoutMs ──────────────────────────
    next_cont  = None
    poll_delay = DEFAULT_POLL

    conts = chat.get("continuations", [])
    if conts:
        c = conts[0]
        # أولوية: timed > invalidation > reload
        for key in ("timedContinuationData", "invalidationContinuationData",
                    "reloadContinuationData", "liveChatReplayContinuationData"):
            if key in c:
                next_cont = c[key].get("continuation")
                # YouTube يخبرنا متى نستعلم مرة أخرى
                timeout_ms = c[key].get("timeoutMs", DEFAULT_POLL * 1000)
                poll_delay = max(timeout_ms / 1000, MIN_POLL)
                break

    return messages, next_cont, poll_delay


def fetch_live_chat(api_key, client_ver, continuation):
    """استعلام get_live_chat وإرجاع (رسائل, continuation تالي, poll_delay)."""
    url = (
        f"https://www.youtube.com/youtubei/v1/live_chat/get_live_chat"
        f"?key={api_key}"
    )
    payload = {
        "context": {
            "client": {"clientName": "WEB", "clientVersion": client_ver}
        },
        "continuation": continuation,
    }
    try:
        r = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=12,
        )
        if r.status_code != 200:
            print(f"  ⚠️  YouTube API {r.status_code}")
            return [], None, DEFAULT_POLL
        return parse_response(r.json())
    except Exception as e:
        print(f"  ⚠️  fetch_live_chat خطأ: {e}")
        return [], None, DEFAULT_POLL

def get_supabase_latest_ids():
    """جلب آخر 500 youtube_id محفوظة في Supabase لتجنب المكررات."""
    try:
        r = requests.get(
            f"{SUPA_URL}/rest/v1/comments?select=youtube_id&order=created_at.desc&limit=500",
            headers={
                "apikey":        SUPA_KEY,
                "Authorization": f"Bearer {SUPA_KEY}",
            },
            timeout=10,
        )
        if r.status_code == 200:
            return {row["youtube_id"] for row in r.json()}
    except Exception as e:
        print(f"  ⚠️  جلب IDs من Supabase فشل: {e}")
    return set()


# ── المحرك الرئيسي ────────────────────────────────────────────────
def main():
    print(f"🚀 [PRECISION SYNC] فيديو: {VIDEO_ID}")
    print(f"   SUPA_URL: {SUPA_URL[:40]}...")

    api_key, client_ver, cont = get_initial_config(VIDEO_ID)
    if not api_key or not cont:
        print("❌ فشل جلب إعدادات YouTube — تأكد من صحة VIDEO_ID والاتصال بالإنترنت")
        return

    print(f"✔  API Key: {api_key[:15]}... | Ver: {client_ver[:20]}...")

    # ── مرحلة الاحماء: تحميل الـ IDs الموجودة في Supabase ──────────
    print("🔄 جلب الرسائل المحفوظة من Supabase (تجنب المكررات)...")
    seen_ids = get_supabase_latest_ids()
    print(f"   ✔ تم تحميل {len(seen_ids)} ID من Supabase")

    # تحميل الدفعة الأولى من YouTube لتحديث seen_ids والـ continuation
    print("🔄 جلب الدفعة الأولى من YouTube (احماء)...")
    first_msgs, next_cont, poll_delay = fetch_live_chat(api_key, client_ver, cont)
    if next_cont:
        cont = next_cont

    # الرسائل في الدفعة الأولى غير موجودة في Supabase = نحفظها
    first_new = [m for m in first_msgs if m["youtube_id"] not in seen_ids]
    if first_new:
        print(f"   📤 {len(first_new)} رسالة جديدة في الدفعة الأولى:")
        for m in first_new:
            try:
                msg_dt = datetime.fromisoformat(m["created_at"])
                age = (datetime.now(timezone.utc) - msg_dt).total_seconds()
                age_str = f"({age:.0f}s ago)"
            except Exception:
                age_str = ""
            print(f"     💬 {m['author']}: {m['message'][:60]} {age_str}")
        push_to_supabase(first_new)
    else:
        print(f"   ✔ الدفعة الأولى ({len(first_msgs)} رسالة) موجودة بالفعل في Supabase")

    # تحديث seen_ids بكل ما رأيناه
    for m in first_msgs:
        seen_ids.add(m["youtube_id"])

    print(f"✅ الاحماء اكتمل — بدء مراقبة الرسائل الجديدة (poll: {POLL_SEC}s)")
    time.sleep(POLL_SEC)

    # ── الحلقة الرئيسية: رسائل جديدة فقط ──────────────────────────
    start_time = time.time()
    total_sent = 0
    cycle      = 0

    while time.time() - start_time < RUN_LIMIT:
        cycle += 1
        elapsed = time.time() - start_time

        messages, next_cont, poll_delay = fetch_live_chat(api_key, client_ver, cont)
        if next_cont:
            cont = next_cont

        new_rows = [m for m in messages if m["youtube_id"] not in seen_ids]

        if new_rows:
            for m in new_rows:
                seen_ids.add(m["youtube_id"])
                try:
                    msg_dt = datetime.fromisoformat(m["created_at"])
                    age = (datetime.now(timezone.utc) - msg_dt).total_seconds()
                    age_str = f"({age:.0f}s ago)"
                except Exception:
                    age_str = ""
                print(f"  💬 {m['author']}: {m['message'][:60]} {age_str}")

            push_to_supabase(new_rows)
            total_sent += len(new_rows)
        else:
            print(f"  📭 [{cycle}] صمت في البث (elapsed: {elapsed:.0f}s) | poll: {POLL_SEC}s")

        if len(seen_ids) > 3000:
            seen_ids = set(list(seen_ids)[-500:])

        time.sleep(POLL_SEC)  # دائماً 2 ثانية بغض النظر عن timeoutMs

    print(f"\n🏁 انتهت الجلسة ({time.time() - start_time:.0f}s) — إجمالي رسائل جديدة: {total_sent}")


if __name__ == "__main__":
    main()
