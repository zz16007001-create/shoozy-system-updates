"""AI prep + manual final review + approved-only SHOOZY upload.

Safety model
------------
* No API key or website password is ever shipped in the program package.
  The user enters them once on the phone (settings sheet); they are stored
  only in data/secrets.json with 0600 permissions, next to the local DB.
  Environment variables override the file (useful for testing).
* One AI request per picked model (caption + numbered small photos).
  The user chooses one primary and one backup provider in settings from
  Gemini / OpenRouter / Z.AI / Mistral; no provider is forced or assumed
  best. A failing provider stops for the rest of the batch; then the
  backup or manual review is used. AI judges photos only: written
  code/price/sizes come
  from deterministic caption rules, and AI never decides upload.
* Deterministic validation after the AI: allowed category/subcategory
  spellings only, colour-name normalisation, one individual photo per
  colour (combined photos excluded), sizes, user's own price, max 8
  photos. Anything doubtful is HELD, never uploaded wrong.
* Duplicate check against the live site (exact code; fingerprint for
  no-code gold) runs locally and consumes no AI quota.
* Upload goes straight to the site's own backend (Supabase REST +
  storage bucket "images") after admin sign-in with the locally entered
  credentials. Deterministic product/colour IDs make retries idempotent:
  re-sending the same model can never create a second copy. A partial
  failure rolls the product back. Every model ends with a recorded
  status: uploaded (with link) / duplicate / held (reason) / failed.
"""
import base64, hashlib, io, json, os, re, tempfile, threading, time, urllib.error, urllib.request, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from app.reliability import ensure_reliability_schema, image_fingerprint, fingerprint_distance, combined_photo_signals, caption_evidence, public_product, audit
from app.core import (db, get_setting, set_setting, normalize_code, norm, is_original_photo,
                      parse_caption_sizes, parse_details, safe_description, description_problems, dhash_image,
                      merchant_numbers, caption_colors, plan_size_gap, final_price_ambiguity, expand_size_entries,
                      item_block_reason, override_deficiency_block, catalog_product_problems, catalog_by_code,
                      catalog_gold_match, export_archive, source_fingerprint)

SITE = "https://el-ammar-store.pages.dev"
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android) ShoozyTermux/1.0"}
CONF_MIN = 0.75

CATEGORIES = {
    "shoes": ("أحذية حريمي", ["كوتشي", "شوز", "هيلز", "صابو", "سليبر", "هاف بوت"]),
    # Real site bag types only (verified 20 Dec 2026: exactly these 5).
    # «شنط كتف» is NOT a site type: an AI/caption saying it must block for
    # the user's explicit choice, never approve/export/upload as-is.
    "bags": ("شنطة", ["شنط شولدر", "شنط كروس", "شنط هاند", "شنط باك", "بوك & محفظة"]),
    "gold": ("دهب صيني", ["سلسلة", "خاتم", "حلق", "إسورة", None]),
    "watches": ("الساعات", [None]),
}
# merchant colour -> website colour (user rules 4-7 Dec 2026)
COLOR_MAP = {
    "بني غامق": "بني", "بني فاتح": "بني", "dark brown": "بني", "light brown": "بني",
    "رمادي غامق": "رمادي", "أخضر فاتح": "أخضر", "اخضر فاتح": "أخضر",
    "زيتي غامق": "زيتي", "أزرق غامق": "كحلي", "ازرق غامق": "كحلي",
    "بينك": "وردي", "pink": "وردي", "سماوي": "لبني", "نبيتي": "عنابي",
    "برجاندي": "عنابي", "burgundy": "عنابي", "رمادي فاتح": "رمادي",
    "أخضر غامق": "أخضر", "اخضر غامق": "أخضر", "اسود": "أسود", "ابيض": "أبيض",
    "احمر": "أحمر", "ازرق": "أزرق", "اصفر": "أصفر", "اخضر": "أخضر",
    "اوف وايت": "أوف وايت", "اوفوايت": "أوف وايت", "black": "أسود",
    "white": "أبيض", "beige": "بيج", "brown": "بني", "camel": "جملي",
    "navy": "كحلي", "blue": "أزرق", "red": "أحمر", "green": "أخضر",
    "olive": "زيتي", "yellow": "أصفر", "orange": "برتقالي",
    "gray": "رمادي", "grey": "رمادي", "silver": "فضي", "gold": "ذهبي",
}
KNOWN_COLORS = {"أسود", "أبيض", "بيج", "كافيه", "جملي", "بني", "بني غامق", "عسلي",
                "هافان", "كحلي", "أزرق", "لبني", "أحمر", "عنابي", "وردي", "فوشيا",
                "موف", "بنفسجي", "أخضر", "زيتي", "أصفر", "برتقالي", "رمادي",
                "فضي", "ذهبي", "دهبي", "شفاف", "كشمير", "سيمون", "أوف وايت",
                "بني رمادي", "جينز", "تركوازي", "نحاسي", "زيتي غامق"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS upload_items(
 item_id INTEGER PRIMARY KEY, status TEXT DEFAULT 'pending', stage TEXT,
 provider TEXT, review TEXT, product_id TEXT, product_url TEXT,
 error TEXT, attempts INTEGER DEFAULT 0, updated_at TEXT);
"""

def ensure_schema(conn):
    conn.executescript(SCHEMA); ensure_reliability_schema(conn); conn.commit()

# ---------------------------------------------------------------- secrets
SECRET_FIELDS = ("gemini_key", "openrouter_key", "zai_key", "mistral_key",
                 "site_admin_email", "site_admin_password")
# Provider choice is the user's, made after comparing them on his own
# product photos. Empty = not chosen yet; nothing is forced by default.
CHOICE_FIELDS = ("ai_primary", "ai_backup", "ai_text_provider", "ai_image_provider")
MODE_FIELDS = ("ai_mode",)  # single | layered
PROVIDER_INFO = {
    "gemini":     {"label": "جيميني",      "key_field": "gemini_key",
                   "model_field": "gemini_model"},
    "openrouter": {"label": "أوبن راوتر",  "key_field": "openrouter_key",
                   "model_field": "openrouter_model"},
    "zai":        {"label": "زد إيه آي",   "key_field": "zai_key",
                   "model_field": "zai_model"},
    "mistral":    {"label": "ميسترال",     "key_field": "mistral_key",
                   "model_field": "mistral_model"},
}
MODEL_DEFAULTS = {"gemini_model": "gemini-3.5-flash-lite",
                  "openrouter_model": "nvidia/nemotron-3.5-super-vl:free",
                  "zai_model": "glm-4.6v-flash",
                  "mistral_model": "mistral-small-latest"}
# Saved values equal to a previous shipped default are migrated to the
# current default; a model the user typed himself is never touched.
LEGACY_MODEL_DEFAULTS = {"gemini_model": {"gemini-2.5-flash-lite"},
                         "openrouter_model": {"google/gemini-2.5-flash-lite",
                                              "qwen/qwen2.5-vl-72b-instruct:free"},
                         "zai_model": {"glm-4.6v"}}
ENV_MAP = {"gemini_key": "GEMINI_API_KEY", "openrouter_key": "OPENROUTER_API_KEY",
           "zai_key": "ZAI_API_KEY", "mistral_key": "MISTRAL_API_KEY",
           "site_admin_email": "SHOOZY_ADMIN_EMAIL",
           "site_admin_password": "SHOOZY_ADMIN_PASSWORD"}

def secrets_path(db_path):
    return Path(db_path).parent / "secrets.json"

def _read_secrets_file(p):
    """Dict or {}: a corrupt/non-dict secrets.json must never crash every
    settings path, and a symlinked secrets file is never read through."""
    try:
        if p.is_file() and not p.is_symlink():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict): return data
    except Exception:
        pass
    return {}

def load_secrets(db_path):
    p = secrets_path(db_path)
    data = _read_secrets_file(p)
    out = dict(MODEL_DEFAULTS); out.update({k: "" for k in CHOICE_FIELDS}); out["ai_mode"] = "single"
    out.update({k: v for k, v in data.items() if v})
    for field, legacy in LEGACY_MODEL_DEFAULTS.items():
        if out.get(field) in legacy:
            out[field] = MODEL_DEFAULTS[field]
    for field, env in ENV_MAP.items():
        if os.environ.get(env): out[field] = os.environ[env]
    return out

def save_secrets(db_path, values):
    """Merge non-empty values; empty field = keep existing. 0600 file."""
    p = secrets_path(db_path); p.parent.mkdir(parents=True, exist_ok=True)
    cur = _read_secrets_file(p)
    for field, legacy in LEGACY_MODEL_DEFAULTS.items():
        if cur.get(field) in legacy:
            cur[field] = MODEL_DEFAULTS[field]
    for k, v in (values or {}).items():
        if k in CHOICE_FIELDS:
            choice = str(v or "").strip()
            if choice in PROVIDER_INFO: cur[k] = choice
            elif choice == "": cur.pop(k, None)
            continue
        if k in MODE_FIELDS:
            if str(v or "").strip() in ("single", "layered"):
                cur[k] = str(v).strip()
            continue
        if k in SECRET_FIELDS or k in MODEL_DEFAULTS:
            if v == "__DELETE__":
                cur.pop(k, None)
            elif v is not None and str(v).strip() != "":
                value = str(v).strip()
                if value in LEGACY_MODEL_DEFAULTS.get(k, ()):
                    value = MODEL_DEFAULTS[k]
                cur[k] = value
    # Fresh mkstemp (0600 from the first byte) + rename: a pre-planted
    # symlink at secrets.tmp/secrets.json is never followed, so keys can
    # never be written into another file.
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix="secrets.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(cur, ensure_ascii=False))
        os.replace(tmp, p); os.chmod(p, 0o600)
    except Exception:
        try: os.unlink(tmp)
        except Exception: pass
        raise
    return masked_secrets(db_path)

def masked_secrets(db_path):
    s = load_secrets(db_path)
    return {k: bool(s.get(k)) for k in SECRET_FIELDS} | {
        k: s.get(k) for k in MODEL_DEFAULTS} | {
        k: s.get(k) or "" for k in CHOICE_FIELDS} | {
        "ai_mode": s.get("ai_mode") or "single"}

# ---------------------------------------------------------------- http
class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status}"); self.status = status; self.body = body[:500]

def http_json(url, payload=None, headers=None, method=None, timeout=60, raw=None,
              content_type="application/json"):
    data = raw if raw is not None else (
        json.dumps(payload).encode() if payload is not None else None)
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={**UA, "Content-Type": content_type, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read().decode(errors="ignore"))

def http_text(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(errors="ignore")

# ---------------------------------------------------------------- AI review
PROMPT = """أنت مراجع منتجات متجر أحذية وشنط ودهب صيني حريمي في مصر.
هتستلم نص منشور تاجر وصور مرقمة من 1. حلل النص والصور معًا ورد بـ JSON فقط بدون أي شرح:
{"category":"shoes|bags|gold|watches","subcategory":"... أو null","name":"اسم منتج قصير بالعربي",
 "merchant_price":رقم أو null,"sizes":["37","38"],"confidence":0.0,
 "photos_match_post":true,"mismatch_reason":null,
 "photos":[{"index":1,"kind":"individual|combined|unclear","color":"لون القطعة في الصورة أو null","clarity":0.0,"printed_code":"الكود المكتوب أو المطبوع على الصورة نفسها زي ما هو، أو null"}],
 "same_item_groups":[[1,4],[2],[3]],
 "colors":[{"name":"اسم اللون","photo_index":1,"confidence":0.0}],"issues":["..."]}
قواعد صارمة:
- القسم والنوع من القوائم دي فقط: أحذية(كوتشي،شوز،هيلز،صابو،سليبر،هاف بوت) شنط(شنط شولدر،شنط كروس،شنط هاند،شنط باك،بوك & محفظة) دهب(سلسلة،خاتم،حلق،إسورة،null) ساعات(null). اسكتشر يعني كوتشي. مفيش نوع اسمه «شنط كتف» على الموقع؛ لو الشنطة كتف اكتب subcategory «شنط كتف» زي ما هي عشان المستخدم يختار النوع المعتمد بنفسه، وما تخترعش نوع بره القائمة.
- صورة فيها أكتر من قطعة بألوان مختلفة = combined. صورة قطعة واحدة = individual حتى لو باين جزء من قطعة تانية في الخلفية.
- same_item_groups: قسّم أرقام الصور لمجموعات، كل مجموعة = صور لنفس القطعة المادية بالظبط. نفس الحذاء من زاوية تانية أو بإضاءة مختلفة أو قريب/بعيد = نفس المجموعة = نفس اللون. لونين مختلفين = مجموعتين مختلفتين.
- لكل لون حقيقي (مجموعة واحدة) اختار أوضح صورة فردية واحدة فقط في colors. ممنوع تكرر نفس القطعة بلونين مختلفين الاسم لأن زاوية الصورة اختلفت (مثلاً بني وبني غامق لنفس الحذاء = لون واحد). ما تختارش صورة مجمعة أبدًا للأحذية والشنط.
- لو النص بيكتب أسماء ألوان: استخدم نفس الأسماء بالظبط، وعدد الألوان في colors = عدد ألوان النص، ولو لون من النص ملوش صورة فردية اذكره في issues.
- الدهب والساعات: colors فاضية، والصور كلها مقبولة حتى لو فيها أكتر من تصميم.
- printed_code: اقرأ أي كود موديل مكتوب/مطبوع داخل الصورة نفسها (حروف وأرقام زي A138 أو 3403). لو مفيش كود ظاهر بوضوح اكتب null وما تخمنش.
- المقاسات والكود والأسعار المكتوبة يستخرجها البرنامج بقواعد ثابتة؛ سيب sizes فاضية وmerchant_price بـ null وما تستخرجش أي رقم مكتوب.
- merchant_price دايمًا null؛ الأسعار المكتوبة مش شغل الذكاء.
- photos_match_post: false لو نوع أو لون الصور واضح إنه مش بتاع المنشور ده (مثلاً النص عن كوتشي والصور شنطة، أو ألوان النص مش موجودة في الصور خالص)، واكتب السبب في mismatch_reason.
- confidence تعبر عن يقينك الحقيقي؛ لو الصور ضعيفة أو الألوان قريبة قللها واكتب السبب.
- اسم المنتج من غير كود ومن غير أي رقم أو سعر.
"""

TEXT_PROMPT = """أنت طبقة مراجعة نص فقط في متجر أحذية وشنط ودهب صيني حريمي في مصر.
هتستلم نص منشور تاجر من غير صور. رد بـ JSON فقط:
{"category":"shoes|bags|gold|watches أو null","subcategory":"... أو null",
 "colors":["أسماء الألوان المكتوبة في النص فقط"],
 "color_sizes":{"اسم اللون":["37","38"]},"confidence":0.0,"issues":["أي غموض في النص"]}
قواعد: ما تخمنش لون أو نوع مش مكتوب. النوع من: كوتشي،شوز،هيلز،صابو،سليبر،هاف بوت،
شنط شولدر،شنط كروس،شنط هاند،شنط باك،بوك & محفظة،سلسلة،خاتم،حلق،إسورة،null.
اربط اللون بمقاساته بس لو النص رابطهم صراحة. الأسعار والكود مش شغلك.
نص المنشور:
"""

def build_prompt(caption):
    """PROMPT + facts the program already extracted from the post, so the AI cannot invent colours/sizes."""
    names = []
    for c in caption_colors(caption or ""):
        n = normalize_color(c)
        if n and n not in names: names.append(n)
    parsed = parse_details(caption or "")
    sz = parse_caption_sizes(caption or "")["sizes"]
    hints = []
    if names: hints.append(f"ألوان مكتوبة في النص ({len(names)}): " + "، ".join(names))
    if parsed.get("color_sizes"):
        hints.append("لون←مقاسات من قواعد البرنامج: " + "؛ ".join(
            f"{k}: {' '.join(v)}" for k, v in parsed["color_sizes"].items()))
    elif sz: hints.append("مقاسات مكتوبة في النص: " + " ".join(sz))
    if parsed.get("extraction_status") == "review":
        hints.append("الكابشن فيه التباس مسجل عند البرنامج؛ ما تحسموش من عندك")
    return PROMPT + ("\n\nمعلومات استخرجها البرنامج من النص (اعتمد عليها):\n" + "\n".join(hints) if hints else "") \
        + "\n\nنص المنشور:\n" + (caption or "")

def _small_jpeg(path, max_px=640):
    try:
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB"); im.thumbnail((max_px, max_px))
            buf = io.BytesIO(); im.save(buf, "JPEG", quality=70)
            return buf.getvalue()
    except Exception:
        return None  # corrupt image: never send the full original as fallback

def _extract_json(text):
    if not text: raise ValueError("empty AI reply")
    text = re.sub(r"```(?:json)?|```", "", str(text)).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m: raise ValueError("no JSON in AI reply")
    return json.loads(m.group(0))

REVIEW_SCHEMA = {
 "type":"OBJECT","properties":{
  "category":{"type":"STRING","enum":["shoes","bags","gold","watches"]},
  "subcategory":{"type":"STRING","nullable":True},"name":{"type":"STRING"},
  "merchant_price":{"type":"NUMBER","nullable":True},
  "sizes":{"type":"ARRAY","items":{"type":"STRING"}},
  "confidence":{"type":"NUMBER"},"photos_match_post":{"type":"BOOLEAN"},
  "mismatch_reason":{"type":"STRING","nullable":True},
  "photos":{"type":"ARRAY","items":{"type":"OBJECT","properties":{
    "index":{"type":"INTEGER"},"kind":{"type":"STRING","enum":["individual","combined","unclear"]},
    "color":{"type":"STRING","nullable":True},"clarity":{"type":"NUMBER"},
    "printed_code":{"type":"STRING","nullable":True}},"required":["index","kind"]}},
  "same_item_groups":{"type":"ARRAY","items":{"type":"ARRAY","items":{"type":"INTEGER"}}},
  "colors":{"type":"ARRAY","items":{"type":"OBJECT","properties":{
    "name":{"type":"STRING"},"photo_index":{"type":"INTEGER"},"confidence":{"type":"NUMBER"}},
    "required":["name","photo_index"]}},
  "issues":{"type":"ARRAY","items":{"type":"STRING"}}},
 "required":["category","name","confidence","photos","colors"]}
def ai_error_code(exc):
    """Exact HTTP status when the provider sent one, else None."""
    return exc.status if isinstance(exc, HttpError) else None

def ai_error_reason(provider_name, exc):
    """Plain Arabic cause for an AI failure, WITH the exact HTTP code and
    a short slice of the provider's own error text, so a failure can be
    diagnosed later instead of guessed at (21 Dec: a 5xx left no trace)."""
    label = PROVIDER_INFO.get(provider_name, {}).get("label", provider_name)
    if isinstance(exc, HttpError):
        body = (exc.body or "").lower()
        detail = " ".join(str(exc.body or "").split())[:160]
        suffix = f" (رمز {exc.status}" + (f": {detail}" if detail else "") + ")"
        if ("api key not valid" in body or "api_key_invalid" in body
                or "invalid api key" in body or exc.status in (401, 403)):
            return f"{label}: المفتاح غير صالح — اعمل مفتاح جديد ودخله في الإعدادات{suffix}"
        if exc.status == 429 or "quota" in body or "rate limit" in body or "resource_exhausted" in body:
            return f"{label}: الحد المجاني خلص أو محتاج انتظار — استنى أو استخدم الاحتياطي{suffix}"
        if exc.status == 402 or "insufficient" in body or "balance" in body or "credit" in body:
            return f"{label}: الرصيد أو الحد المتاح خلص — راجع حسابك عند المزود أو استخدم الاحتياطي{suffix}"
        if exc.status == 404 or "model not found" in body or "not a valid model" in body:
            return f"{label}: اسم النموذج المكتوب في الإعدادات غير متاح عند المزود — صححه أو اختر نموذج صور متاحًا{suffix}"
        if exc.status == 400:
            return f"{label}: الخدمة رفضت صيغة الطلب — دي مشكلة في البرنامج أو النموذج، مش في صورك{suffix}"
        if exc.status >= 500:
            return f"{label}: الخدمة واقعة مؤقتًا — حاول بعد شوية{suffix}"
        return f"{label}: الخدمة رفضت الطلب{suffix}"
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return f"{label}: خطأ شبكة أو مهلة — اتأكد من النت وحاول تاني ({type(exc).__name__}: {str(exc)[:120]})"
    return f"{label}: فشل غير متوقع ({type(exc).__name__}: {str(exc)[:120]})"

# One immediate retry for a TRANSIENT failure only (5xx / network /
# timeout): a free provider hiccup must not kill the batch. 429/401/400
# and corrupt replies are never retried on the same provider — that only
# wastes quota or repeats the same refusal; the fallback chain takes over.
AI_RETRY_DELAY = 1.0
_ai_sleep = time.sleep

def _is_transient(exc):
    if isinstance(exc, HttpError):
        return exc.status >= 500
    return isinstance(exc, (urllib.error.URLError, TimeoutError,
                            ConnectionError, OSError))

def _call_provider(fn):
    """Call fn(); on a transient failure wait briefly and retry ONCE.
    Returns (result, first_error_or_None). Raises the final error."""
    try:
        return fn(), None
    except Exception as first:
        if not _is_transient(first):
            raise
        _ai_sleep(AI_RETRY_DELAY)
        return fn(), first

class Provider:
    name = "?"
    label = "الذكاء"
    key_field = ""
    def __init__(self, secrets): self.s = secrets
    def available(self): return False
    def review(self, caption, photo_paths): raise NotImplementedError
    def review_text(self, caption): raise NotImplementedError
    def test_key(self):
        """Two tiny requests: TEXT and VISION (one small image, same JSON
        reply shape as real analysis). A text-only success used to print
        «المفتاح صالح ✓» while the image path was down with 5xx — the
        exact misleading result of 21 Dec. Each half is reported apart;
        «valid» now means both halves answered."""
        if not self.available():
            return {"provider": self.name, "label": self.label,
                    "status": "missing", "text_status": "missing",
                    "vision_status": "missing",
                    "message": f"{self.label}: غير مسجل"}
        parts = {}
        for kind, fn in (("text", self._test_request),
                         ("vision", self._test_vision_request)):
            try:
                fn(); parts[kind] = ("valid", None)
            except Exception as e:
                msg = ai_error_reason(self.name, e)
                status = ("invalid" if "غير صالح" in msg else
                          "quota" if "الحد المجاني" in msg else
                          "network" if "خطأ شبكة" in msg else "error")
                parts[kind] = (status, msg)
        text_status, text_msg = parts["text"]
        vision_status, vision_msg = parts["vision"]
        if text_status == "valid" and vision_status == "valid":
            status = "valid"
            message = (f"{self.label}: المفتاح صالح ✓ — النص والصور ردوا "
                       f"(طلبان صغيران للاختبار)")
        elif vision_status != "valid" and text_status == "valid":
            status = "vision_failed"
            message = (f"{self.label}: المفتاح شغال للنص، لكن تحليل الصور فشل — "
                       f"{vision_msg}. يعني المفتاح مش مضمون لشغل الصور دلوقتي")
        elif text_status != "valid" and vision_status == "valid":
            status = "text_failed"
            message = (f"{self.label}: تحليل الصور رد، لكن النص فشل — {text_msg}")
        else:
            status = vision_status
            message = f"{self.label}: النص والصور فشلوا — {vision_msg}"
        return {"provider": self.name, "label": self.label, "status": status,
                "text_status": text_status, "vision_status": vision_status,
                "message": message}
    def _test_request(self): raise NotImplementedError
    def _test_vision_request(self): raise NotImplementedError

# 8x8 red JPEG for the vision half of the key test (632 bytes).
_TEST_IMAGE_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgsKCA0LCgsODg0PEyAVExISEyccHhcgLikxMC4pLSwzOko+MzZGNywtQFdBRkxOUlNSMj5aYVpQYEpRUk//2wBDAQ4ODhMREyYVFSZPNS01T09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT0//wAARCAAIAAgDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDCooorzj7E/9k=")

class Gemini(Provider):
    name = "gemini"; label = "جيميني"; key_field = "gemini_key"
    def available(self): return bool(self.s.get("gemini_key"))
    def _test_request(self):
        model = self.s["gemini_model"]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        http_json(url, {"contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
                        "generationConfig": {"maxOutputTokens": 8}},
                  {"x-goog-api-key": self.s["gemini_key"]}, timeout=30)
    def _test_vision_request(self):
        # Same shape as review(): image part + JSON reply mode.
        model = self.s["gemini_model"]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        http_json(url, {"contents": [{"role": "user", "parts": [
                        {"text": "رد بـ JSON فقط: {\"ok\":true}"},
                        {"inlineData": {"mimeType": "image/jpeg",
                                        "data": _TEST_IMAGE_B64}}]}],
                        "generationConfig": {"maxOutputTokens": 16,
                                             "responseMimeType": "application/json"}},
                  {"x-goog-api-key": self.s["gemini_key"]}, timeout=30)
    def review_text(self, caption):
        model = self.s["gemini_model"]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        r = http_json(url, {"contents": [{"role": "user", "parts": [
            {"text": TEXT_PROMPT + (caption or "")}]}],
            "generationConfig": {"responseMimeType": "application/json"}},
            {"x-goog-api-key": self.s["gemini_key"]}, timeout=60)
        text = "".join(p.get("text", "") for p in r["candidates"][0]["content"]["parts"])
        return _extract_json(text)
    def review(self, caption, photo_paths):
        model = self.s["gemini_model"]
        parts = [{"text": build_prompt(caption)}]
        for i, p in enumerate(list(photo_paths)[:12], 1):
            data = _small_jpeg(p)
            if data:
                parts.append({"text": f"صورة رقم {i}:"})
                parts.append({"inlineData": {"mimeType": "image/jpeg",
                                              "data": base64.b64encode(data).decode()}})
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = {"contents": [{"role": "user", "parts": parts}],
                   "generationConfig": {"responseMimeType": "application/json",
                                        "responseSchema": REVIEW_SCHEMA}}
        r = http_json(url, payload, {"x-goog-api-key": self.s["gemini_key"]}, timeout=90)
        text = "".join(p.get("text", "") for p in r["candidates"][0]["content"]["parts"])
        return _extract_json(text)

class OpenAICompat(Provider):
    base = ""; key_field = ""; model_field = ""; label = "ذكاء"
    def available(self): return bool(self.s.get(self.key_field))
    def _test_request(self):
        http_json(self.base + "/chat/completions",
                  {"model": self.s[self.model_field], "max_tokens": 8,
                   "messages": [{"role": "user", "content": "Reply OK"}]},
                  {"Authorization": "Bearer " + self.s[self.key_field]}, timeout=30)
    def _test_vision_request(self):
        # Same shape as review(): image_url part + response_format JSON.
        http_json(self.base + "/chat/completions",
                  {"model": self.s[self.model_field], "max_tokens": 16,
                   "response_format": {"type": "json_object"},
                   "messages": [{"role": "user", "content": [
                       {"type": "text", "text": "رد بـ JSON فقط: {\"ok\":true}"},
                       {"type": "image_url", "image_url": {
                           "url": "data:image/jpeg;base64," + _TEST_IMAGE_B64}}]}]},
                  {"Authorization": "Bearer " + self.s[self.key_field]}, timeout=30)
    def review_text(self, caption):
        r = http_json(self.base + "/chat/completions",
                      {"model": self.s[self.model_field],
                       "response_format": {"type": "json_object"},
                       "messages": [{"role": "user",
                                     "content": TEXT_PROMPT + (caption or "")}]},
                      {"Authorization": "Bearer " + self.s[self.key_field]}, timeout=60)
        return _extract_json(r["choices"][0]["message"]["content"])
    def review(self, caption, photo_paths):
        content = [{"type": "text", "text": build_prompt(caption)}]
        for i, p in enumerate(list(photo_paths)[:12], 1):
            data = _small_jpeg(p)
            if data:
                content.append({"type": "text", "text": f"صورة رقم {i}:"})
                content.append({"type": "image_url", "image_url": {
                    "url": "data:image/jpeg;base64," + base64.b64encode(data).decode()}})
        r = http_json(self.base + "/chat/completions",
                      {"model": self.s[self.model_field],
                       "response_format": {"type": "json_object"},
                       "messages": [{"role": "user", "content": content}]},
                      {"Authorization": "Bearer " + self.s[self.key_field]}, timeout=90)
        return _extract_json(r["choices"][0]["message"]["content"])

class OpenRouter(OpenAICompat):
    name = "openrouter"; label = "أوبن راوتر"; base = "https://openrouter.ai/api/v1"
    key_field = "openrouter_key"; model_field = "openrouter_model"

class ZAI(OpenAICompat):
    name = "zai"; label = "زد إيه آي"; base = "https://api.z.ai/api/paas/v4"
    key_field = "zai_key"; model_field = "zai_model"

class Mistral(OpenAICompat):
    name = "mistral"; label = "ميسترال"; base = "https://api.mistral.ai/v1"
    key_field = "mistral_key"; model_field = "mistral_model"

PROVIDER_CLASSES = {"gemini": Gemini, "openrouter": OpenRouter,
                    "zai": ZAI, "mistral": Mistral}

def _secrets_with_overrides(db_path, overrides=None):
    secrets = load_secrets(db_path)
    for k, v in (overrides or {}).items():
        if (k in SECRET_FIELDS or k in MODEL_DEFAULTS) and v and str(v).strip():
            secrets[k] = str(v).strip()
        elif k in CHOICE_FIELDS and str(v or "").strip() in PROVIDER_INFO:
            secrets[k] = str(v).strip()
        elif k in MODE_FIELDS and str(v or "").strip() in ("single", "layered"):
            secrets[k] = str(v).strip()
    return secrets

def providers(secrets):
    """The user's chosen primary, then his one chosen backup.

    No provider is forced: until he chooses in settings this is empty
    and preparation falls back to a manual draft with a clear reason.
    A chosen provider without a key is skipped, never substituted."""
    out = []
    for name in (secrets.get("ai_primary"), secrets.get("ai_backup")):
        if name in PROVIDER_CLASSES and name not in [p.name for p in out]:
            prov = PROVIDER_CLASSES[name](secrets)
            if prov.available(): out.append(prov)
    return out

def provider_signature(secrets):
    """Chosen providers + models, so switching provider never silently
    reuses another provider's cached review."""
    if secrets.get("ai_mode") == "layered":
        # The whole image fallback chain is part of the signature: changing
        # the backup must not silently reuse another chain's cached review.
        names = [secrets.get("ai_image_provider") or secrets.get("ai_primary"),
                 secrets.get("ai_backup"),
                 secrets.get("ai_text_provider") or "gemini"]
        return "layered|" + "|".join(
            f"{n}:{secrets.get(PROVIDER_INFO[n]['model_field'])}"
            for n in names if n in PROVIDER_INFO)
    return "|".join(f"{p.name}:{secrets.get(PROVIDER_INFO[p.name]['model_field'])}"
                    for p in providers(secrets)) or "none"

def test_ai_keys(db_path, overrides=None, only=None):
    """Test each provider separately with one tiny request.
    Typed-but-unsaved values in overrides are tested without saving."""
    secrets = _secrets_with_overrides(db_path, overrides)
    names = [only] if only in PROVIDER_CLASSES else list(PROVIDER_CLASSES)
    role_parts = {}
    for field, label in (("ai_primary", "الأساسي المختار"),
                         ("ai_backup", "الاحتياطي المختار"),
                         ("ai_image_provider", "مزود الصور في الطبقات"),
                         ("ai_text_provider", "مزود النص في الطبقات")):
        if secrets.get(field):
            role_parts.setdefault(secrets[field], []).append(label)
    out = []
    for name in names:
        r = PROVIDER_CLASSES[name](secrets).test_key()
        r["role"] = " + ".join(role_parts.get(name) or ["مش مختار دلوقتي"])
        r["message"] = f"{r['message']} ({r['role']})"
        out.append(r)
    return out

def compare_providers(conn, db_path, overrides=None, limit=10):
    """Same picked models, same thumbnails, every keyed provider.

    Read-only comparison for choosing the primary by accuracy on the
    user's own photos: nothing is saved, approved or uploaded, and the
    AI cache is neither read nor written. Requests used =
    models x providers, so the caller shows that count first."""
    ensure_schema(conn)
    secrets = _secrets_with_overrides(db_path, overrides)
    provs = [cls(secrets) for cls in PROVIDER_CLASSES.values()]
    provs = [p for p in provs if p.available()]
    rows = [dict(r) for r in conn.execute(
        "SELECT i.*,p.website_price FROM items i JOIN picks p ON p.item_id=i.id "
        "WHERE COALESCE(p.target,'website')='website' ORDER BY p.created_at,i.id "
        "LIMIT ?", (int(limit),))]
    out = []
    for item in rows:
        photo_rows = [dict(x) for x in conn.execute(
            "SELECT * FROM photos WHERE item_id=? ORDER BY msg_id", (item["id"],))]
        paths = [(ph.get("thumb") if ph.get("thumb") and Path(ph["thumb"]).exists()
                  else ph.get("full_path")) for ph in photo_rows]
        entry = {"item_id": item["id"], "code": item.get("code"),
                 "caption": item.get("text") or "", "photo_count": len(paths),
                 "results": []}
        if not paths or any(not f or not Path(f).exists() for f in paths):
            entry["error"] = "مصغرات الموديل مش كاملة — حدّث/اختر بعد ما تنزل"
            out.append(entry); continue
        for prov in provs:
            try:
                review = prov.review(item.get("text") or "", paths)
                plan, warns = validate_review(
                    review, item, len(paths), paths,
                    photo_msg_ids=[ph["msg_id"] for ph in photo_rows])
                if plan is None:
                    entry["results"].append({"provider": prov.name, "label": prov.label,
                                             "ok": False, "problems": warns})
                else:
                    entry["results"].append({
                        "provider": prov.name, "label": prov.label, "ok": True,
                        "category": plan.get("category_name"),
                        "subcategory": plan.get("subcategory"),
                        "colors": [{"name": c.get("name"),
                                    "photo_index": c.get("photo_index"),
                                    "sizes": c.get("sizes") or []}
                                   for c in plan.get("colors") or []],
                        "warnings": plan.get("warnings") or []})
            except Exception as e:
                entry["results"].append({"provider": prov.name, "label": prov.label,
                                         "ok": False,
                                         "problems": [ai_error_reason(prov.name, e)]})
        out.append(entry)
    return {"providers": [p.name for p in provs], "models": out,
            "requests": len([m for m in out if not m.get("error")]) * len(provs)}

# ---------------------------------------------------------------- validation
def normalize_color(name):
    if not name: return None
    n = re.sub(r"\s+", " ", norm(str(name)).strip().lower())
    n = COLOR_MAP.get(n, n)
    # title-case Arabic is a no-op; keep merchant custom colours as written
    return n[:40] or None

def _photo_hashes(photo_paths):
    out=[]
    for path in photo_paths or []:
        try: out.append(dhash_image(path))
        except Exception: out.append(None)
    return out

def _hash_distance(a,b):
    try: return bin(int(a,16)^int(b,16)).count("1")
    except Exception: return None

def _avg_colors(photo_paths):
    out=[]
    for path in photo_paths or []:
        try:
            from PIL import Image
            with Image.open(path) as im:
                px=list(im.convert("RGB").resize((24,24)).getdata())
            out.append(tuple(sum(c[i] for c in px)/len(px) for i in range(3)))
        except Exception: out.append(None)
    return out

def _color_distance(a,b):
    if not a or not b: return None
    return sum((x-y)**2 for x,y in zip(a,b)) ** 0.5

COLOR_FAMILIES = [
    {"بني", "جملي", "كافيه", "عسلي", "هافان", "بني غامق", "بني فاتح"},
    {"أخضر", "زيتي", "زيتي غامق"}, {"وردي", "فوشيا", "سيمون"}, {"أحمر", "عنابي"},
    {"أبيض", "أوف وايت"}, {"أزرق", "كحلي", "لبني", "جينز", "تركوازي"}, {"ذهبي", "دهبي", "نحاسي"},
    {"رمادي", "فضي"},
]
def color_family(name):
    for i, f in enumerate(COLOR_FAMILIES):
        if name in f: return i
    return None

def validate_review(review, item, photo_count, photo_paths=None, photo_msg_ids=None):
    """Build the FINAL plan for manual review. Returns (plan, warnings).

    Warnings never upload by themselves: the plan waits for the user's
    صح/عدل/سيبه. Only a structurally unusable AI reply returns plan=None
    (so the next provider is tried). Merchant caption is never copied
    into the description; sizes come from deterministic caption parsing.
    """
    warnings=[]
    if not isinstance(review, dict): return None, ["رد الذكاء مش مفهوم"]
    review = dict(review)      # a malformed AI reply must never crash the batch: keep only well-formed parts
    for k in ("photos", "colors"):
        v = review.get(k); review[k] = [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []
    for k in ("issues", "sizes", "same_item_groups"):
        if not isinstance(review.get(k), list): review[k] = []
    for ph in review["photos"]:
        if ph.get("printed_code") is not None and not isinstance(ph.get("printed_code"), (str, int)): ph["printed_code"] = None
    cat = review.get("category")
    if cat not in CATEGORIES: return None, [f"قسم غير معروف: {cat}"]
    cat_name, subs = CATEGORIES[cat]
    expected = {"shoes_main":"shoes","bags":"bags","gold":"gold"}.get(item.get("section") or item.get("category"))
    if expected and cat != expected:
        warnings.append(f"تعارض قسم: قناة الموديل {expected} والذكاء قال {cat} — الاعتماد محجوب لحد ما تصلح القسم في المراجعة")
    ev = caption_evidence(item.get("text") or "")
    for amb in ev.get("ambiguities") or []:
        warnings.append("غموض كابشن محجوب: " + str(amb.get("reason") or amb.get("kind")))
    parsed = parse_details(item.get("text") or "", section=item.get("section"),
                           channel_id=item.get("channel_id"), photo_count=photo_count,
                           category=item.get("category"))
    multi_price = bool(any(r in (parsed.get("extraction_reasons") or []) for r in
                           ("bundle_price_review","multiple_prices","multiple_currency_amounts",
                            "price_disagreement","set_price_only","dozen_price_only","wholesale_price_only"))
                       or (cat == "gold" and ("multiple_product_prices" in (parsed.get("extraction_reasons") or [])
                                           or parsed.get("price_scope") in ("set_and_piece", "dozen_and_piece"))))
    if multi_price:
        warnings.append("فيه أكثر من سعر/نطاق سعر (حزمة أو طقم وقطعة أو دستة وقطعة) — الاعتماد محجوب لحد ما تأكد السعر الصح في «عدل»")
    for reason in parsed.get("extraction_reasons") or []:
        if reason in ("code_disagreement", "multiple_final_prices", "multiple_prices"):
            warnings.append("التباس كابشن للمراجعة: " + str(reason))
    if photo_count > 12:
        warnings.append(f"المنشور فيه {photo_count} صورة؛ الذكاء شاف أول 12 بس — راجع الباقي بنفسك")
    sub = review.get("subcategory")
    if sub not in subs:
        sub = {"اسكتشر": "كوتشي", "سنيكر": "كوتشي", "كلوج": "صابو",
               "محفظة": "بوك & محفظة", "بوك": "بوك & محفظة"}.get(sub, sub)
    subcategory_unapproved = None
    if sub not in subs:
        # Never silently convert to the first approved type (صندل -> كوتشي
        # was approvable). Keep it empty and block approval until the user
        # explicitly chooses an approved type in edit.
        subcategory_unapproved = sub or "غير معروف"
        warnings.append(f"نوع غير معتمد: {subcategory_unapproved} — النوع ده مش موجود على الموقع، الاعتماد والتصدير محجوبين لحد ما تختار نوعًا معتمدًا بنفسك في «عدل»")
        sub = None
    try: conf = float(review.get("confidence"))
    except Exception: conf = 0.0
    if conf < CONF_MIN: warnings.append(f"ثقة الذكاء قليلة ({conf:.2f})")
    for issue in review.get("issues") or []:
        if issue: warnings.append(str(issue)[:160])
    photos={}
    for ph in review.get("photos") or []:
        try: idx=int(ph.get("index"))
        except Exception: continue
        if 1<=idx<=photo_count: photos[idx]=ph
    icode_n=normalize_code(item.get("code"))
    def _o_zero(v): return normalize_code(v).replace("o", "0")
    def _code_bad(printed):
        p=normalize_code(str(printed) if printed is not None else "")
        if not icode_n or len(p)<3 or not re.search(r"\d",p): return False
        if _o_zero(p) == _o_zero(icode_n): return False  # O/zero reading only
        return not (icode_n in p or (len(p)>=4 and p in icode_n))
    bad_code={}; o_zero=[]
    for idx,ph in photos.items():
        printed=ph.get("printed_code")
        if printed is not None and icode_n and normalize_code(str(printed)) != icode_n and _o_zero(str(printed)) == _o_zero(icode_n):
            o_zero.append(idx)
        if _code_bad(printed):
            bad_code[idx]=str(printed)[:20]
    if o_zero:
        warnings.append("تحذير حرف O وصفر في صور " + "، ".join(map(str,o_zero)) + " — القراءة ملتبسة، والألوان ما اتحذفتش؛ قارن الكود بنفسك")
    for idx,pc in sorted(bad_code.items()):
        warnings.append(f"صورة {idx} مكتوب عليها كود {pc} غير كود المنشور {item.get('code')} — الكود المطبوع هو الفيصل، الصورة دي ماتتخدش")
    # AI says which photos show the SAME physical item (other angle of the same shoe = same colour)
    gid_of={}
    for gi,g in enumerate(review.get("same_item_groups") or []):
        for x in (g if isinstance(g,list) else []):
            try: gid_of[int(x)]=gi
            except Exception: pass
    cap_cols=[]
    for rawc in caption_colors(item.get("text") or ""):
        n=normalize_color(rawc)
        if n and n not in cap_cols: cap_cols.append(n)
    if review.get("photos_match_post") is False:
        why=str(review.get("mismatch_reason") or "السبب مش مكتوب")[:140]
        warnings.append(f"الذكاء شاكك إن الصور مش بتاعة المنشور ده: {why}")
    ai_sizes=[]
    for x in expand_size_entries(review.get("sizes") or []):
        x=norm(str(x)).strip().replace(",",".").replace("٫",".").replace("،",".")
        if re.fullmatch(r"(?:3[0-9]|4[0-5])(?:\.5)?",x) and x not in ai_sizes: ai_sizes.append(x)
    ai_sizes.sort(key=float)
    cap=parse_caption_sizes(item.get("text") or "")
    caption_sizes=cap["sizes"]
    # item.sizes may be a stored range/list when text is unavailable in tests
    if not caption_sizes and item.get("sizes") and "x" not in str(item["sizes"]):
        cap=parse_caption_sizes("مقاس "+str(item["sizes"]).replace(",", " "))
        caption_sizes=cap["sizes"]
    # Written general range (22 Dec 2026): main channels link the expanded
    # range to every colour; explicit partial colour lists (a main
    # caption contradicting itself) are never expanded by the
    # nominal range — the general field is their union and approval stays
    # gated until the owner edits/confirms in «عدل».
    size_range=parsed.get("size_range") or None
    size_range_conflict=bool(parsed.get("size_range_conflict"))
    _section=item.get("section") or item.get("category")
    is_main_section=_section in (None,"shoes_main","shoes")
    if size_range_conflict and parsed.get("sizes"):
        sizes=[x for x in str(parsed["sizes"]).split(",") if x]
    else:
        sizes=caption_sizes or ai_sizes
    if cat=="shoes":
        if caption_sizes and ai_sizes and set(ai_sizes)!=set(caption_sizes) and not size_range_conflict:
            warnings.append(f"مقاسات الذكاء ({' '.join(ai_sizes)}) مختلفة عن كلام التاجر ({' '.join(caption_sizes)}) — اتاخدت مقاسات التاجر")
        elif not caption_sizes and ai_sizes:
            warnings.append("المقاسات مش مكتوبة بوضوح عند التاجر — راجعها")
        elif not sizes:
            warnings.append("المقاسات مش واضحة — اكتبها في المراجعة")
    if size_range_conflict:
        warnings.append("تعارض مقاسات صريح: الكابشن فيه نطاق عام وقوائم ألوان بمقاسات جزئية — القوائم الجزئية ما اتوسعتش بالنطاق، والاعتماد محجوب لحد ما تراجع مقاسات كل لون في «عدل» وتحفظ")
    by_color={}
    if not size_range:
        for raw,vals in (cap.get("by_color") or {}).items():
            name=normalize_color(raw)
            if name: by_color.setdefault(name,set()).update(vals)
    for raw,vals in (parsed.get("color_sizes") or {}).items():
        name=normalize_color(raw)
        if name: by_color[name]={str(x) for x in vals}  # structured layer wins per colour
    by_color={k:sorted(v,key=float) for k,v in by_color.items()}
    general_sizes_unlinked = bool(cat=="shoes" and sizes and not by_color
                                  and (parsed.get("written_colors") or cap_cols)
                                  and not (is_main_section and size_range and not size_range_conflict))
    if general_sizes_unlinked:
        warnings.append("المقاسات عامة وغير مربوطة بلون في كلام التاجر — راجع مقاسات كل لون في «عدل» قبل الاعتماد")
    hashes=_photo_hashes(photo_paths); avg_colors=_avg_colors(photo_paths)
    colors=[];photo_selection_required=False
    if cat in ("gold","watches"):
        chosen=list(range(1,min(photo_count,8)+1))
        if photo_count>8:
            photo_selection_required=True
            warnings.append(f"دهب فيه {photo_count} صورة والحد 8 — الاعتماد محجوب لحد ما تختار الصور بنفسك في «عدل» وتأكد الاختيار، الباقي مش هيترفع صامتًا")
        colors=[{"name":None,"photo_index":None,"photo_indexes":chosen,"sizes":[]}]
        if not chosen: return None,["مفيش صور"]
    else:
        used_photos=set(); used_colors={}
        for c in review.get("colors") or []:
            raw_name=c.get("name"); name=normalize_color(raw_name)
            try: idx=int(c.get("photo_index"))
            except Exception: continue
            if not (1<=idx<=photo_count): continue
            if not name:
                warnings.append("لون من غير اسم اتشال من الخطة"); continue
            if name == "لون غير مؤكد":
                warnings.append("الذكاء ما أكدش لون الصورة دي — الاعتماد محجوب لحد ما تأكد اللون في «عدل» أو تعيد التحليل")
            if cap_cols and name not in cap_cols:
                fam_cands=[x for x in cap_cols if color_family(x) is not None and color_family(x)==color_family(name)]
                if len(fam_cands)==1:
                    warnings.append(f"اللون {name} اتوحّد مع {fam_cands[0]} (المكتوب عند التاجر)")
                    name=fam_cands[0]
                else:
                    warnings.append(f"اللون {name} مش مكتوب في كلام التاجر")
            if idx in bad_code:
                warnings.append(f"صورة اللون {name} عليها كود تاني — اتشالت"); continue
            if idx in used_photos:
                warnings.append("نفس الصورة كانت مستخدمة للونين — اتاخدت مرة واحدة"); continue
            if name in used_colors:
                warnings.append(f"لون مكرر أو قريب ({raw_name} / {name}) — اتاخدت صورة واحدة بس، راجعها")
                continue
            ph=photos.get(idx,{})
            if ph.get("kind")!="individual":
                warnings.append(f"صورة اللون {name} مش فردية مؤكدة — راجعها أو شيلها")
            seen=normalize_color(ph.get("color"))
            if seen and seen!=name:
                warnings.append(f"تعارض لون الصورة {idx}: الذكاء قال {seen} و{name}")
            try: cconf=float(c.get("confidence",conf))
            except Exception: cconf=0.0
            if cconf<CONF_MIN: warnings.append(f"ثقة لون {name} قليلة ({cconf:.2f})")
            # same physical item as an already chosen colour (other angle) -> never a second colour
            g_here=gid_of.get(idx)
            if g_here is not None and any(prev["photo_index"] and gid_of.get(prev["photo_index"])==g_here for prev in colors):
                warnings.append(f"صورة {name} هي نفس القطعة بزاوية تانية — اتشالت (لون واحد = صورة واحدة)")
                continue
            # image similarity against already chosen colours
            duplicate=False
            if idx-1<len(hashes) and hashes[idx-1]:
                for prev in colors:
                    pidx=prev["photo_index"]
                    if pidx and pidx-1<len(hashes) and hashes[pidx-1]:
                        dist=_hash_distance(hashes[idx-1],hashes[pidx-1])
                        cdist=_color_distance(avg_colors[idx-1],avg_colors[pidx-1]) if idx-1<len(avg_colors) and pidx-1<len(avg_colors) else None
                        # Shape hash alone false-positives on plain backgrounds;
                        # require the actual colour to be close too.
                        if dist is not None and dist<=10 and cdist is not None and cdist<45:
                            warnings.append(f"صورة {name} شبه صورة {prev['name']} جدًا — غالبًا نفس اللون، اتشالت الزيادة")
                            duplicate=True; break
                        if dist is not None and dist<=10 and cdist is not None and cdist<85:
                            warnings.append(f"صورة {name} قريبة من صورة {prev['name']} — اتأكد إنهما لونين مختلفين")
            if duplicate: continue
            used_photos.add(idx); used_colors[name]=idx
            colors.append({"name":name,"photo_index":idx,"photo_indexes":[idx],
                           # Conflict: a colour with no explicit list gets
                           # NO sizes — never silently expanded by the range.
                           "sizes":by_color.get(name) or ([] if size_range_conflict else sizes if cat=="shoes" else [])})
        if not colors:
            # Keep a reviewable placeholder from the first photo; approval
            # is blocked until the user fixes/removes it in edit mode.
            if photo_count<1: return None,["مفيش صور"]
            warnings.append("مفيش لون بصورة فردية مؤكدة — راجع الصورة واللون")
            colors=[{"name":"لون غير مؤكد","photo_index":1,"photo_indexes":[1],
                     "sizes":sizes if cat=="shoes" else []}]
        if len(colors)>8:
            warnings.append("ألوان الخطة أكثر من 8: " + "، ".join(c["name"] for c in colors[8:]) + " — الاعتماد محجوب لحد ما تشيل الزيادة بنفسك في «عدل»")
        got=[c["name"] for c in colors]
        if cap_cols:
            missing=[x for x in cap_cols if x not in got]
            if missing: warnings.append("ألوان مكتوبة عند التاجر ومالهاش صورة في الخطة: "+"، ".join(missing))
            if len(got)>len(cap_cols): warnings.append(f"عدد ألوان الخطة ({len(got)}) أكبر من ألوان التاجر ({len(cap_cols)}) — راجع إن مفيش لون مكرر")
        else:
            fams=[color_family(x) for x in got if color_family(x) is not None]
            if len(fams)!=len(set(fams)): warnings.append("في لونين من نفس العيلة (زي بني وجملي) والتاجر مكتبش ألوان — اتأكد إنهم مش نفس اللون")
    if cat=="shoes":
        # sizes_by_color mirrors the final plan colours (written or from
        # the AI/review), each with its expanded sizes.
        for c in colors:
            if c.get("name") and c.get("sizes"):
                by_color[c["name"]]=list(c["sizes"])
    name=re.sub(r"\s+"," ",str(review.get("name") or "")).strip()[:80]
    # Strip any price-looking tail the AI may have put in the name.
    name=re.sub(r"\b(price|السعر|سعر)\b.*$","",name,flags=re.I).strip()
    if not name: name=(sub or cat_name)+(f" {item['code']}" if item.get("code") else "")
    if item.get("code") and normalize_code(item["code"]) not in normalize_code(name):
        name=f"{name} {item['code']}"[:90]
    dims=item.get("sizes") if item.get("sizes") and "x" in str(item["sizes"]) else None
    merchant_prices=[item.get("price"),item.get("price_shop"),parsed.get("price"),parsed.get("price_shop")]
    mtext=item.get("text") or ""; icode=item.get("code")
    # Public name / colour names get the SAME price gate as the description (a price once leaked through a name).
    if description_problems(name,merchant_prices,mtext,icode) or re.search(r"\d{3,}",re.sub(re.escape(str(icode or "~~")),"",norm(name))):
        name=(sub or cat_name)+(f" {icode}" if icode else "")
        warnings.append("اسم المنتج كان فيه سعر/رقم غريب — اتبدّل باسم آمن")
    for c in colors:
        if c.get("name") and (description_problems(c["name"],merchant_prices,mtext,icode) or re.search(r"\d",norm(c["name"]))):
            warnings.append(f"اسم لون فيه رقم/سعر ({c['name']}) — اتشال، اكتب اللون صح في المراجعة")
            c["name"]="لون غير مؤكد"
    desc=safe_description(cat_name,sub,[c.get("name") for c in colors],
                          sizes if cat=="shoes" else [],dims)
    gate=description_problems(desc,merchant_prices,mtext,icode)
    if gate:  # generated text should never trip this; fail safe to minimal
        desc=safe_description(cat_name,sub,[],[],None)
        warnings.extend(gate)
    # every photo of the post is ACCOUNTED for (the review screen shows it): used / combined / other code / same piece / unused
    used_map={}
    for c in colors:
        for i in (c.get("photo_indexes") or ([c["photo_index"]] if c.get("photo_index") else [])):
            used_map[int(i)]=c.get("name")
    report=[]
    for i in range(1,photo_count+1):
        ph=photos.get(i,{})
        if i in used_map: st="مختارة"+(f" للون {used_map[i]}" if used_map[i] else "")
        elif i in bad_code: st=f"مستبعدة: عليها كود {bad_code[i]}"
        elif ph.get("kind")=="combined": st="مستبعدة: صورة مجمعة"
        elif gid_of.get(i) is not None and any(gid_of.get(u)==gid_of.get(i) for u in used_map): st="مستبعدة: نفس القطعة بزاوية تانية"
        elif cat in ("gold","watches"): st="زيادة عن 8 صور" if i>8 else "مختارة"
        else: st="مش مستخدمة"
        report.append({"index":i,"status":st,"printed_code":ph.get("printed_code")})
    if cat=="shoes":
        gap=plan_size_gap(item.get("text") or "",list(sizes)+[x for v in by_color.values() for x in v])
        if gap: warnings.append("مقاسات مكتوبة عند التاجر ومش في الخطة: "+" ".join(map(str,gap)))
    amb=final_price_ambiguity(item.get("text") or "")
    if amb: warnings.append(amb)
    combined_photos=sorted(i for i,ph in photos.items() if ph.get("kind")=="combined")
    chosen_combined=[]; visual_combined=[]
    for c in colors:
        for idx in (c.get("photo_indexes") or []):
            ph=photos.get(int(idx),{})
            if cat not in ("gold","watches") and ph.get("kind")=="combined":
                chosen_combined.append(f"{idx} ({c.get('name')})")
            if photo_paths and int(idx)-1 < len(photo_paths):
                sig=combined_photo_signals(photo_paths[int(idx)-1])
                if sig.get("likely_combined") and ph.get("kind")=="individual":
                    visual_combined.append(str(idx))
    if chosen_combined:
        warnings.append("صور مجمعة معلنة ومختارة: " + "، ".join(chosen_combined) + " — صح محجوبة لحد ما تشيلها")
    if visual_combined:
        warnings.append("إشارات بصرية مجمعة في صور " + "، ".join(visual_combined) + " رغم قول الذكاء فردية — راجعها")
    unused=[x["index"] for x in report if x["status"]=="مش مستخدمة"]
    if unused: warnings.append("صور غير مستخدمة بلا سبب مؤكد: " + "، ".join(map(str,unused)))
    # de-duplicate warnings, keep order
    warnings=list(dict.fromkeys(warnings))
    return {"category":cat,"category_name":cat_name,"subcategory":sub,
            "name":name,"sizes":sizes if cat=="shoes" else [],
            "sizes_by_color":by_color,"colors":colors,"confidence":conf,
            "description":desc,"warnings":warnings,
            "general_sizes_unlinked":general_sizes_unlinked,"size_range":size_range,"size_range_conflict":size_range_conflict,"merchant_price":parsed.get("price"),"price_scope":parsed.get("price_scope"),"multi_price_review":multi_price,"extraction_status":parsed.get("extraction_status"),"extraction_reasons":parsed.get("extraction_reasons") or [],
            "photo_msg_ids":list(photo_msg_ids) if photo_msg_ids else None,
            "photo_mismatch":review.get("photos_match_post") is False,
            "subcategory_unapproved":subcategory_unapproved,
            "photo_selection_required":photo_selection_required,
            "photo_count_total":photo_count,"combined_photos":combined_photos,
            "photo_report":report}, warnings

def fingerprint(item, plan, price):
    """Stable across name/price edits; same identity as archive ZIP."""
    return source_fingerprint(item)

def deterministic_id(fp, suffix=""):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "shoozy:" + fp + suffix))

# ---------------------------------------------------------------- existing-product gates
def _catalog_problems(p):
    """Completeness problems of an EXISTING site product, for upload gates.

    An empty description is a normal state on the real site (143 of 336
    products, 31 of them coded — 20 Dec 2026 snapshot), never a defect:
    it must not turn a healthy existing product into «إصلاح مطلوب».
    catalog_product_problems() itself lives in core.py; filter here."""
    return [x for x in catalog_product_problems(p) if x != "بلا وصف"]

def _repair_message(probs, gold=False):
    """Safe repair wording: followed literally it can never delete/hide a
    healthy selling product. No «اخفيه/امسحه» instruction, ever."""
    what = "دهب موجود على الموقع بنفس الصورة لكن ناقص" if gold else "موجود على الموقع لكن ناقص"
    return (f"إصلاح مطلوب: {what} (" + "، ".join(probs) + ") — مش هيترفع ولا هيتصدّر نسخة تانية. "
            "افتح رابط المنتج واتأكد إنه نفس الموديل: لو هو، كمّل الناقص من إدارة الموقع "
            "وبعدين أعد المحاولة فهيتعلّم مكرر سليم؛ لو مش متأكد سيبه زي ما هو — "
            "ما تحذفش وما تخفيش منتج ممكن يكون سليم وبيتباع")

def _code_stripped(code):
    return normalize_code(code).lstrip("0")

def _zero_variant(code, products):
    """Existing product whose code differs from `code` ONLY by leading
    zeros (merchant dropped the zero: 14154 vs site 014154). Exact match
    is handled by the caller first; this is the near-duplicate that used
    to slip through and upload a second copy. Short codes are exempt so
    01 vs 1 never false-positives."""
    n = normalize_code(code); s = n.lstrip("0")
    if not n or len(s) < 3: return None
    for p in products or []:
        if not isinstance(p, dict) or not p.get("code"): continue
        pn = normalize_code(p["code"])
        if pn != n and pn.lstrip("0") == s: return p
    return None

def _zero_variant_flag(code, prod):
    return {"item_code": code, "existing_code": prod.get("code"),
            "product_id": prod.get("id")}

def _zero_variant_warning(code, prod):
    return (f"كود الموديل ({code}) بيختلف عن منتج موجود على الموقع ({prod.get('code')}) "
            "بصفر بادئ بس — غالبًا التاجر سقّط الصفر وده نفس الموديل. الاعتماد والرفع "
            "والتصدير محجوبين لحد ما تقارن الصور بنفسك وتعلّم التأكيد في «عدل» لو مختلف فعلًا، أو سيبه")

def _own_product_id(item):
    """Deterministic site product id this item's upload creates/completes."""
    return deterministic_id(fingerprint(item, None, None))

# ---------------------------------------------------------------- site client
class Site:
    """Direct backend client. Discovers public config from the site JS
    (same method as site_check.py); writes need admin sign-in."""
    def __init__(self, secrets, transport=None):
        self.s = secrets; self.base = None; self.anon = None; self.token = None
        self._t = transport  # tests inject a fake transport

    def _json(self, url, payload=None, headers=None, method=None, raw=None,
              content_type="application/json"):
        if self._t: return self._t(url, payload, headers, method, raw, content_type)
        return http_json(url, payload, headers, method, raw=raw, content_type=content_type)

    def discover(self):
        if self.base: return
        if self._t:
            self.base, self.anon = "https://fake.supabase.co", "anon"; return
        html = http_text(SITE + "/")
        self.base = re.search(r"https://[a-z0-9]+\.supabase\.co", html).group(0)
        js_path = re.search(r'src="(/assets/[^"]+\.js)"', html).group(1)
        js = http_text(SITE + js_path)
        self.anon = re.search(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", js).group(0)

    def headers(self, auth=False):
        self.discover()
        h = {"apikey": self.anon,
             "Authorization": "Bearer " + (self.token if auth and self.token else self.anon)}
        return h

    def _all_rows(self, path):
        rows, start = [], 0
        while True:
            sep = "&" if "?" in path else "?"
            batch = self._json(f"{self.base}/rest/v1/{path}{sep}limit=1000&offset={start}",
                               headers=self.headers())
            if not isinstance(batch, list):
                raise RuntimeError("كتالوج الموقع مش مفهوم")
            rows += batch
            if len(batch) < 1000: return rows
            start += 1000
    def catalog(self):
        """Full catalog for duplicate/repair/gold-photo checks: product
        completeness fields plus colours, images and size rows. Any
        failure raises, so callers hold instead of guessing."""
        self.discover()
        rows = self._all_rows("products?select=id,name,code,price,visible,description,category_id,subcategory_id&order=created_at.desc")
        cats = {c.get("id"): c.get("name") for c in self.categories() if isinstance(c, dict)}
        colors = self._all_rows("product_colors?select=id,product_id,name,images,sort&order=sort")
        sizes = self._all_rows("product_sizes?select=id,color_id,size,status")
        sizes_by_color = {}
        for sz in sizes:
            sizes_by_color.setdefault(sz.get("color_id"), []).append(sz)
        colors_by_product = {}
        for col in colors:
            col = dict(col); col["sizes"] = sizes_by_color.get(col.get("id"), [])
            colors_by_product.setdefault(col.get("product_id"), []).append(col)
        for prod in rows:
            prod["category_name"] = cats.get(prod.get("category_id"))
            prod["subcategory_name"] = cats.get(prod.get("subcategory_id"))
            prod["colors"] = colors_by_product.get(prod.get("id"), [])
        return rows

    def categories(self):
        return self._json(f"{self.base}/rest/v1/categories?select=id,name,parent_id,sort",
                          headers=self.headers())

    def sign_in(self):
        if self.token: return
        email, pw = self.s.get("site_admin_email"), self.s.get("site_admin_password")
        if not email or not pw:
            raise RuntimeError("بيانات دخول إدارة الموقع مش متسجلة في الإعدادات")
        self.discover()
        r = self._json(f"{self.base}/auth/v1/token?grant_type=password",
                       {"email": email, "password": pw}, self.headers())
        self.token = r.get("access_token")
        if not self.token: raise RuntimeError("دخول إدارة الموقع فشل")
        try:
            ok = self._json(f"{self.base}/rest/v1/rpc/is_current_user_admin", {},
                            self.headers(auth=True))
            if ok is False: raise RuntimeError("الحساب ده مش مدير الموقع")
        except HttpError:
            pass  # older backend without the RPC: RLS still guards writes

    def _upload_image(self, path, dest):
        data = Path(path).read_bytes()
        if not data: raise RuntimeError("صورة فاضية")
        ext = "webp" if data[:4] == b"RIFF" else "jpg"
        dest = dest + "." + ext
        self._json(f"{self.base}/storage/v1/object/images/{dest}", raw=data,
                   headers={**self.headers(auth=True), "x-upsert": "true"},
                   method="POST", content_type="image/webp" if ext == "webp" else "image/jpeg")
        return f"{self.base}/storage/v1/object/public/images/{dest}"

    def _thumb_bytes(self, path):
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB"); im.thumbnail((400, 400))
            buf = io.BytesIO(); im.save(buf, "JPEG", quality=72); return buf.getvalue()

    def _verify_upload(self, pid, price, color_rows, size_rows, expected=None,
                       expect_visible=True):
        """Read the product back (admin) and compare EVERYTHING we meant to
        send: name, code, description, category, subcategory, price,
        visibility, every colour with its exact ordered image links, and
        every size. Any mismatch raises; the caller keeps the product
        hidden for a correcting retry instead of showing a wrong product."""
        h = self.headers(auth=True)
        prod = self._json(f"{self.base}/rest/v1/products?id=eq.{pid}&select=id,price,name,code,description,visible,category_id,subcategory_id", headers=h)
        if not isinstance(prod, list) or not prod: raise RuntimeError("التحقق: المنتج مش موجود على الموقع")
        got_p = prod[0]
        if abs(float(got_p.get("price") or 0) - float(price)) > 0.01:
            raise RuntimeError("التحقق: السعر على الموقع مختلف عن اللي اتحدد")
        if bool(got_p.get("visible")) is not bool(expect_visible):
            raise RuntimeError("التحقق: حالة ظهور المنتج على الموقع مختلفة عن المطلوب")
        if expected:
            for field, label in (("name", "اسم المنتج"), ("description", "وصف المنتج"),
                                 ("category_id", "قسم المنتج"),
                                 ("subcategory_id", "نوع المنتج")):
                if (got_p.get(field) or None) != (expected.get(field) or None):
                    raise RuntimeError(f"التحقق: {label} على الموقع مختلف عن الخطة المعتمدة")
            if normalize_code(got_p.get("code")) != normalize_code(expected.get("code")):
                raise RuntimeError("التحقق: كود المنتج على الموقع مختلف عن كود الموديل")
        cols = self._json(f"{self.base}/rest/v1/product_colors?product_id=eq.{pid}&select=id,name,images", headers=h)
        if not isinstance(cols, list): raise RuntimeError("التحقق: مقدرتش أقرا الألوان من الموقع")
        got = {c["id"]: c for c in cols}
        for want in color_rows:
            g = got.get(want["id"])
            if not g: raise RuntimeError(f"التحقق: اللون {want['name']} مش موجود على الموقع")
            if (g.get("name") or None) != (want.get("name") or None):
                raise RuntimeError(f"التحقق: اسم اللون على الموقع مختلف ({g.get('name')})")
            # Exact ordered links: a swapped/other colour's photos must fail,
            # not just a wrong count.
            if (g.get("images") or []) != (want.get("images") or []):
                raise RuntimeError(f"التحقق: صور اللون {want['name']} على الموقع مش هي صور اللون ده")
        if len(got) != len(color_rows): raise RuntimeError("التحقق: عدد الألوان على الموقع غلط")
        ids = ",".join(c["id"] for c in color_rows)
        szs = self._json(f"{self.base}/rest/v1/product_sizes?color_id=in.({ids})&select=color_id,size,status", headers=h)
        if not isinstance(szs, list): raise RuntimeError("التحقق: مقدرتش أقرا المقاسات من الموقع")
        have = {(r["color_id"], r.get("size")) for r in szs}
        if any(r.get("status") != "available" for r in szs):
            raise RuntimeError("التحقق: مقاس على الموقع مش متاح")
        want_s = {(r["color_id"], r.get("size")) for r in size_rows}
        if have != want_s:
            raise RuntimeError(f"التحقق: المقاسات على الموقع مش زي المطلوب (ناقص {len(want_s - have)} وزيادة {len(have - want_s)})")

    def _hide_own(self, pid):
        """Best-effort hide of a product this upload created/completed."""
        try:
            self._json(f"{self.base}/rest/v1/products?id=eq.{pid}",
                       {"visible": False}, self.headers(auth=True), method="PATCH")
            return True
        except Exception:
            return False

    def upload_product(self, item, plan, price, photo_paths, fp):
        """photo_paths: original channel photos in review order.

        Last-line safeguard: refuse a 200px/display thumbnail here too,
        before sign-in or any network upload. The website "full" image
        is uploaded byte-for-byte from this original file; only the
        separate website thumbnail is derived from it.
        """
        if not photo_paths or any(not is_original_photo(f) for f in photo_paths):
            raise RuntimeError("صورة أصلية ناقصة — المصغرة ممنوعة على الموقع")
        # Generated description, regenerated from approved fields so sizes
        # are always the expanded list (never a stored compact range).
        _dims=item.get("sizes") if item.get("sizes") and "x" in str(item["sizes"]) else None
        desc=safe_description(
            plan.get("category_name"),plan.get("subcategory"),
            [c.get("name") for c in plan.get("colors",[])],
            expand_size_entries(plan.get("sizes") or []),_dims)
        mp=[item.get("price"),item.get("price_shop"),plan.get("merchant_price")]
        gate=description_problems(desc,mp,item.get("text"),item.get("code"))
        gate+=description_problems(plan.get("name") or "",mp,item.get("text"),item.get("code"))
        for c in plan.get("colors",[]):
            if c.get("name"): gate+=description_problems(c["name"],mp,item.get("text"),item.get("code"))
        if gate: raise RuntimeError("اتوقف قبل الرفع: "+"؛ ".join(dict.fromkeys(gate)))
        self.sign_in()
        cats = self.categories()
        parent = next((c for c in cats if c["name"] == plan["category_name"]
                       and not c.get("parent_id")), None)
        if not parent: raise RuntimeError(f"قسم {plan['category_name']} مش موجود على الموقع")
        sub_id = None
        if plan["subcategory"]:
            sub = next((c for c in cats if c["name"] == plan["subcategory"]
                        and c.get("parent_id") == parent["id"]), None)
            if not sub: raise RuntimeError(f"نوع {plan['subcategory']} مش موجود على الموقع")
            sub_id = sub["id"]
        pid = deterministic_id(fp)
        # Already there? (retry after an unknown outcome.) Admin headers from
        # the FIRST check: an anon read cannot see a hidden product, and
        # treating it as new made the insert conflict and the old rollback
        # DELETE the pre-existing product.
        existing = self._json(f"{self.base}/rest/v1/products?id=eq.{pid}&select=id,code,price,name,description,visible,category_id,subcategory_id",
                              headers=self.headers(auth=True))
        now = datetime.now(timezone.utc).isoformat()
        # upload images first; orphan files are harmless, a product
        # without images is not
        def _push(task):
            ci, ii, src = task
            full = self._upload_image(src, f"products/{fp[:16]}-{ci}-{ii}-full")
            thumb_path = Path(src).with_suffix(".thumb.jpg")
            try:
                thumb_path.write_bytes(self._thumb_bytes(src))
                thumb = self._upload_image(thumb_path, f"products/{fp[:16]}-{ci}-{ii}-thumb")
            except Exception:
                thumb = full
            finally:
                try: thumb_path.unlink(missing_ok=True)
                except Exception: pass
            return {"full": full, "thumb": thumb, "focus_x": 50, "focus_y": 65}
        tasks = [(ci, ii, photo_paths[idx - 1])
                 for ci, color in enumerate(plan["colors"], 1)
                 for ii, idx in enumerate(color["photo_indexes"], 1)]
        # photos upload 4 at a time (was one by one: the slowest part of a model); order is kept
        with ThreadPoolExecutor(max_workers=4) as ex:
            pushed = list(ex.map(_push, tasks))
        by_task = {(t[0], t[1]): img for t, img in zip(tasks, pushed)}
        color_rows = []
        for ci, color in enumerate(plan["colors"], 1):
            images = [by_task[(ci, ii)] for ii, _ in enumerate(color["photo_indexes"], 1)]
            color_rows.append({"id": deterministic_id(fp, f":c{ci}"), "product_id": pid,
                               "name": color["name"], "hex": None,
                               "images": images, "sort": ci})
        size_rows_expected = []
        for ci2, color in enumerate(color_rows):
            sizes = (expand_size_entries(plan["colors"][ci2].get("sizes") or [])
                     or expand_size_entries(plan.get("sizes") or []) or [None])
            for si, sz in enumerate(sizes):
                size_rows_expected.append({"id": deterministic_id(fp, f":s{color['sort']}-{si}"),
                                  "color_id": color["id"], "size": sz,
                                  "status": "available", "sold_at": None})
        expected = {"name": plan["name"], "code": item.get("code"),
                    "description": desc, "category_id": parent["id"],
                    "subcategory_id": sub_id}
        if existing:
            # Same deterministic id = this item's own earlier attempt (e.g.
            # killed mid-upload) or a pre-existing product. Rules that keep
            # both safe: never DELETE here; extra rows the plan does not
            # know -> touch nothing; a VISIBLE product whose fields differ
            # from the approved plan -> touch nothing (it may be selling);
            # a hidden/incomplete own attempt is completed in place while
            # hidden and shown only after full verification.
            ex = existing[0]
            h = self.headers(auth=True)
            got_cols = self._json(f"{self.base}/rest/v1/product_colors?product_id=eq.{pid}&select=id,name,images", headers=h)
            got_cols = got_cols if isinstance(got_cols, list) else []
            want_col_ids = {c["id"] for c in color_rows}
            got_col_ids = {c.get("id") for c in got_cols}
            ids = ",".join(c["id"] for c in color_rows)
            got_szs = self._json(f"{self.base}/rest/v1/product_sizes?color_id=in.({ids})&select=color_id,size,status", headers=h)
            got_szs = got_szs if isinstance(got_szs, list) else []
            have_szs = {(r.get("color_id"), r.get("size")) for r in got_szs}
            want_szs = {(r["color_id"], r.get("size")) for r in size_rows_expected}
            # Sizes of foreign colours are extra too.
            foreign = [c["id"] for c in got_cols if c.get("id") not in want_col_ids]
            extra = bool(foreign) or bool(have_szs - want_szs)
            if extra:
                raise RuntimeError("إصلاح مطلوب: المنتج الموجود فيه ألوان/مقاسات زيادة عن الخطة "
                                   "المعتمدة — ما اتلمسش وما اتحذفش؛ راجعه من إدارة الموقع "
                                   "وما تحذفش حاجة من غير ما تتأكد")
            got_by_id = {c.get("id"): c for c in got_cols}
            structure_ok = (
                want_col_ids <= got_col_ids and want_szs <= have_szs
                and all((got_by_id[w["id"]].get("images") or []) == w["images"]
                        and (got_by_id[w["id"]].get("name") or None) == (w.get("name") or None)
                        for w in color_rows if w["id"] in got_by_id)
                and all(r.get("status") == "available" for r in got_szs))
            fields_ok = (
                (ex.get("name") or None) == expected["name"]
                and (ex.get("description") or None) == expected["description"]
                and (ex.get("category_id") or None) == expected["category_id"]
                and (ex.get("subcategory_id") or None) == expected["subcategory_id"]
                and abs(float(ex.get("price") or 0) - float(price)) <= 0.01)
            code_ok = normalize_code(ex.get("code")) == normalize_code(expected["code"])
            if not code_ok and not (not ex.get("visible") and structure_ok and fields_ok):
                # A hidden own attempt whose every other field/photo matches
                # the plan exactly may have its code corrected in place;
                # anything else with a foreign code is never touched.
                raise RuntimeError("إصلاح مطلوب: المنتج الموجود بنفس المعرف الداخلي كوده "
                                   f"({ex.get('code')}) مختلف عن كود الموديل — ما اتلمسش؛ "
                                   "راجعه من إدارة الموقع وما تحذفش حاجة من غير ما تتأكد")
            fields_ok = fields_ok and code_ok
            if ex.get("visible") and structure_ok and fields_ok:
                self._verify_upload(pid, price, color_rows, size_rows_expected,
                                    expected=expected, expect_visible=True)
                return pid, f"{SITE}/#/p/{pid}", True
            if ex.get("visible") and not fields_ok:
                raise RuntimeError("إصلاح مطلوب: المنتج الموجود ظاهر لكن بياناته مختلفة عن "
                                   "الخطة المعتمدة — ما اتلمسش وما اتحذفش؛ راجعه من إدارة "
                                   "الموقع وما تحذفش حاجة من غير ما تتأكد")
            # Hidden own attempt, or visible-but-incomplete with matching
            # fields: complete while HIDDEN, verify, then show last.
            try:
                self._json(f"{self.base}/rest/v1/products?id=eq.{pid}",
                           {**expected, "price": price, "visible": False},
                           h, method="PATCH")
                upsert = {**h, "Prefer": "resolution=merge-duplicates,return=minimal"}
                self._json(f"{self.base}/rest/v1/product_colors", color_rows, upsert)
                self._json(f"{self.base}/rest/v1/product_sizes", size_rows_expected, upsert)
                self._verify_upload(pid, price, color_rows, size_rows_expected,
                                    expected=expected, expect_visible=False)
                self._json(f"{self.base}/rest/v1/products?id=eq.{pid}",
                           {"visible": True}, h, method="PATCH")
                self._verify_upload(pid, price, color_rows, size_rows_expected,
                                    expected=expected, expect_visible=True)
            except Exception as e:
                hidden = self._hide_own(pid)
                raise RuntimeError(f"إصلاح مطلوب: حاولت أكمل المنتج الناقص في مكانه ولسه ما كملش ({e}) — "
                                   + ("المنتج مخفي عن العملاء وما اتحذفش، وأعد المحاولة هتكمل من نفس النقطة"
                                      if hidden else
                                      "وفشل إخفاؤه كمان — راجع الموقع فورًا")
                                   + "؛ راجع رابط المنتج وما تحذفش حاجة من غير ما تتأكد")
            return pid, f"{SITE}/#/p/{pid}", True
        # New product: created HIDDEN, colours/sizes written and fully
        # verified, shown as the very last write. A kill anywhere before
        # that leaves nothing visible-incomplete; a retry completes the
        # same deterministic id in place. Nothing here ever DELETEs: a
        # failed/lost insert response may mean a pre-existing or just-
        # created product, and deleting by id destroyed exactly that.
        product = {"id": pid, "name": plan["name"], "code": item.get("code"),
                   "category_id": parent["id"], "subcategory_id": sub_id,
                   "description": desc, "price": price, "old_price": None,
                   "visible": False, "featured": False, "is_permanent": False,
                   "listed_at": now, "created_at": now}
        try:
            self._json(f"{self.base}/rest/v1/products", product,
                       {**self.headers(auth=True), "Prefer": "return=minimal"})
        except Exception as e:
            raise RuntimeError(f"إصلاح مطلوب: إنشاء المنتج ما تأكدش ({e}) — ما اتحذفش حاجة؛ "
                               "أعد المحاولة وهتلاقي الموجود وتكمله في مكانه من غير نسخة تانية")
        try:
            self._json(f"{self.base}/rest/v1/product_colors", color_rows,
                       {**self.headers(auth=True), "Prefer": "return=minimal"})
            self._json(f"{self.base}/rest/v1/product_sizes", size_rows_expected,
                       {**self.headers(auth=True), "Prefer": "return=minimal"})
            self._verify_upload(pid, price, color_rows, size_rows_expected,
                                expected=expected, expect_visible=False)
            self._json(f"{self.base}/rest/v1/products?id=eq.{pid}",
                       {"visible": True}, self.headers(auth=True), method="PATCH")
            self._verify_upload(pid, price, color_rows, size_rows_expected,
                                expected=expected, expect_visible=True)
        except Exception as e:
            hidden = self._hide_own(pid)
            raise RuntimeError(f"إصلاح مطلوب: المنتج اتسجل لكن ما كملش ({e}) — "
                               + ("هو مخفي عن العملاء وما اتحذفش، وأعد المحاولة هتكمله في مكانه"
                                  if hidden else "وفشل إخفاؤه — راجع الموقع فورًا")
                               + " من غير نسخة تانية")
        # verify a visitor really sees it
        got = self._json(f"{self.base}/rest/v1/products?id=eq.{pid}&select=id,price",
                         headers=self.headers())
        if not got: raise RuntimeError("المنتج اترفع بس مش ظاهر للزائر في التحقق — أعد المحاولة")
        return pid, f"{SITE}/#/p/{pid}", False

    def import_archive(self, zip_path, entries=None):
        """Import the one archive prepared by the program.

        There is no proven single-request archive endpoint on the site;
        this is still one user action and one ZIP. Internally it writes
        through the same verified backend path, product by product, with
        deterministic IDs and read-back, so retrying the same ZIP cannot
        create a second copy.
        """
        return import_archive(self, zip_path, entries)

def import_archive(site, zip_path, entries=None):
    """Import archive.json + images from one ZIP through site.upload_product."""
    by_id = {e.get("product_id"): e for e in (entries or []) if isinstance(e, dict)}
    successes, failures = [], []
    with zipfile.ZipFile(zip_path) as z:
        archive = json.loads(z.read("archive.json").decode("utf-8"))
        products = archive.get("products") or []
        with tempfile.TemporaryDirectory(prefix="shoozy-import-") as td:
            for prod in products:
                pid = prod.get("id"); entry = by_id.get(pid) or {}
                try:
                    photo_paths, colors = [], []
                    for color in prod.get("colors") or []:
                        idxs = []
                        for image in color.get("images") or []:
                            rel = image.get("path") if isinstance(image, dict) else None
                            if not rel or rel not in z.namelist():
                                raise RuntimeError("صورة ناقصة داخل ملف الرفع")
                            dest = Path(td) / f"{len(photo_paths)+1}.jpg"
                            dest.write_bytes(z.read(rel))
                            if not is_original_photo(dest):
                                raise RuntimeError("صورة داخل ملف الرفع مش أصلية")
                            photo_paths.append(str(dest)); idxs.append(len(photo_paths))
                        sizes = [x.get("size") for x in (color.get("sizes") or []) if isinstance(x, dict)]
                        colors.append({"name": color.get("name"), "photo_index": idxs[0] if idxs else None,
                                       "photo_indexes": idxs, "sizes": sizes})
                    if not photo_paths or not colors:
                        raise RuntimeError("منتج بلا صور/ألوان داخل ملف الرفع")
                    plan = dict(entry.get("plan") or {})
                    plan.update({"category_name": prod.get("category_name"),
                                 "subcategory": prod.get("subcategory_name"),
                                 "name": prod.get("name"), "description": prod.get("description"),
                                 "colors": colors,
                                 "sizes": [x for c in colors for x in (c.get("sizes") or []) if x]})
                    if not plan.get("category"):
                        plan["category"] = {"أحذية حريمي":"shoes","شنطة":"bags","دهب صيني":"gold","الساعات":"watches"}.get(prod.get("category_name"))
                    item = dict(entry.get("item") or {"code": prod.get("code"), "text": "", "price": None, "price_shop": None})
                    fp = entry.get("fingerprint")
                    if not fp:
                        raise RuntimeError("بصمة المنتج ناقصة داخل ملف الرفع")
                    got_pid, url, existed = site.upload_product(item, plan, prod.get("price"), photo_paths, fp)
                    successes.append({"item_id": entry.get("item_id"), "product_id": got_pid,
                                      "url": url, "existed": bool(existed), "fingerprint": fp})
                except Exception as e:
                    failures.append({"item_id": entry.get("item_id"), "product_id": pid,
                                     "error": f"{type(e).__name__}: {e}"[:300],
                                     "fingerprint": entry.get("fingerprint")})
    return {"successes": successes, "failures": failures, "archive_id": archive.get("archive_id")}

def enrich_catalog_gold_fingerprints(conn, catalog, fetch=None):
    """Fingerprint existing no-code gold product images (thumbs, cached by
    URL in the local DB) so a new source photo can be compared with what
    is already on the site. Failures leave the product unverified, which
    blocks approval until the user confirms after comparing manually."""
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS catalog_image_cache(url_hash TEXT PRIMARY KEY,fingerprint TEXT,created_at TEXT)")
        conn.commit()
    except Exception:
        pass
    for prod in catalog or []:
        if not isinstance(prod, dict): continue
        cat_name = str(prod.get("category_name") or prod.get("category") or "")
        if cat_name and cat_name not in ("دهب صيني", "gold", "الساعات", "watches"): continue
        if not cat_name and prod.get("code"): continue
        if prod.get("image_fingerprints"): continue
        entries = []
        if isinstance(prod.get("images"), list): entries += prod["images"]
        for col in prod.get("colors") or []:
            if isinstance(col, dict) and isinstance(col.get("images"), list): entries += col["images"]
        fps = []
        for entry in entries[:8]:
            url = None
            if isinstance(entry, str): url = entry
            elif isinstance(entry, dict):
                if isinstance(entry.get("fingerprint"), dict):
                    fps.append(entry["fingerprint"]); continue
                url = entry.get("thumb") or entry.get("full") or entry.get("url") or entry.get("src") or entry.get("path")
            if not url: continue
            url = str(url)
            if Path(url).exists():
                fp = image_fingerprint(url)
                if fp: fps.append(fp)
                continue
            if not url.startswith(("http://", "https://")): continue
            key = hashlib.sha256(url.encode()).hexdigest()
            cached = None
            try:
                row = conn.execute("SELECT fingerprint FROM catalog_image_cache WHERE url_hash=?", (key,)).fetchone()
                cached = json.loads(row[0]) if row else None
            except Exception:
                cached = None
            if cached:
                fps.append(cached); continue
            try:
                if fetch is not None:
                    data = fetch(url)
                else:
                    req = urllib.request.Request(url, headers=UA)
                    with urllib.request.urlopen(req, timeout=15) as r:
                        data = r.read(2_000_000)
                if not data: continue
                import tempfile
                with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
                    tf.write(data); tmp = tf.name
                try: fp = image_fingerprint(tmp)
                finally: Path(tmp).unlink(missing_ok=True)
                if fp:
                    fps.append(fp)
                    try:
                        conn.execute("INSERT OR REPLACE INTO catalog_image_cache VALUES(?,?,?)",
                                     (key, json.dumps(fp), datetime.now(timezone.utc).isoformat())); conn.commit()
                    except Exception: pass
            except Exception:
                continue
        if fps: prod["image_fingerprints"] = fps
    return catalog

# ---------------------------------------------------------------- pipeline
def _set_status(conn, item_id, status, stage="", provider=None, review=None,
                product_id=None, url=None, error=""):
    ensure_schema(conn)
    conn.execute(
        "INSERT INTO upload_items(item_id,status,stage,provider,review,product_id,"
        "product_url,error,attempts,updated_at) VALUES(?,?,?,?,?,?,?,?,1,?) "
        "ON CONFLICT(item_id) DO UPDATE SET status=excluded.status,stage=excluded.stage,"
        "provider=COALESCE(excluded.provider,upload_items.provider),"
        "review=COALESCE(excluded.review,upload_items.review),"
        "product_id=COALESCE(excluded.product_id,upload_items.product_id),"
        "product_url=COALESCE(excluded.product_url,upload_items.product_url),"
        "error=excluded.error,attempts=upload_items.attempts+1,"
        "updated_at=excluded.updated_at",
        (item_id, status, stage, provider,
         json.dumps(review, ensure_ascii=False) if review is not None else None,
         product_id, url, error, datetime.now(timezone.utc).isoformat()))
    conn.commit()

def upload_status(conn, limit=50):
    ensure_schema(conn)
    return [dict(r) for r in conn.execute(
        "SELECT u.*,i.code,i.category,i.text,i.channel_id,i.msg_id,i.thumb FROM upload_items u JOIN items i ON i.id=u.item_id "
        "ORDER BY u.updated_at DESC LIMIT ?", (limit,))]

REVIEW_STATUSES=("awaiting_review","skipped","approved")

def _plan_of(row):
    try: return json.loads(row["review"]) if row and row["review"] else None
    except Exception: return None

def review_queue(conn):
    """Pending manual-review models: fresh ones first, skipped ones after
    (سيبه keeps the model pending for a later pass, never uploads it)."""
    ensure_schema(conn)
    rows=[dict(r) for r in conn.execute(
        "SELECT u.*,i.code,i.category,i.text,i.price,i.price_shop,i.sizes item_sizes,i.block_reason,i.grouping_warning,i.section,i.channel_id,i.msg_id,i.thumb,"
        "p.website_price FROM upload_items u JOIN items i ON i.id=u.item_id "
        "JOIN picks p ON p.item_id=i.id WHERE u.status IN ('awaiting_review','skipped') "
        "ORDER BY CASE u.status WHEN 'awaiting_review' THEN 0 ELSE 1 END,u.updated_at,u.item_id")]
    for r in rows:
        r["plan"]=_plan_of(r)
        r["photos"]=[dict(x) for x in conn.execute(
            "SELECT msg_id,thumb,full_path FROM photos WHERE item_id=? ORDER BY msg_id",(r["item_id"],))]
    return rows

def review_counts(conn):
    ensure_schema(conn)
    out={}
    for status,n in conn.execute("SELECT status,count(*) FROM upload_items GROUP BY status"):
        out[status]=n
    return out

def unconfirmed_colors(plan):
    """Colour rows that still block approval (shoes/bags only)."""
    if not plan or plan.get("category") in ("gold","watches"):
        return []
    return [c for c in plan.get("colors") or []
            if not normalize_color(c.get("name"))
            or normalize_color(c.get("name")) == "لون غير مؤكد"]

def _chosen_photo_indexes(plan):
    out=set()
    for c in (plan or {}).get("colors") or []:
        for x in (c.get("photo_indexes") or ([c["photo_index"]] if c.get("photo_index") else [])):
            try: out.add(int(x))
            except Exception: pass
    return out

def combined_photo_indexes(plan):
    """Explicit combined-photo state. Legacy plans (no field) are inferred
    from the photo report / stored warning; None = unknown but warned."""
    plan = plan or {}
    if isinstance(plan.get("combined_photos"), list):
        out=set()
        for x in plan["combined_photos"]:
            try: out.add(int(x))
            except Exception: pass
        return out
    out={int(r["index"]) for r in plan.get("photo_report") or []
         if r.get("index") and "مجمعة" in str(r.get("status") or "")}
    warned=False
    for w in plan.get("warnings") or []:
        if "مجمعة معلنة" in str(w):
            warned=True
            out.update(int(x) for x in re.findall(r"\d+", str(w).split("—")[0]))
    if out: return out
    return None if warned else set()

def review_warnings(plan, error="", status=""):
    """Warnings shown in review, derived live from the plan itself.

    A stored warning can be lost (old plan, edit-save stripping the
    failure line); an unconfirmed colour or an unconfirmed manual
    draft must still show its Arabic reason and that approval is
    blocked, never appear silently."""
    plan = plan or {}
    # Stored warnings are a cache, never the truth: drop any the live
    # state contradicts (confirmed colours / manual draft / combined /
    # unused), so a resolved block never keeps showing «الاعتماد محجوب».
    _combined = combined_photo_indexes(plan)
    _chosen_combined = sorted(_combined & _chosen_photo_indexes(plan)) if _combined else []
    _unused = [r.get("index") for r in plan.get("photo_report") or []
               if r.get("status") == "مش مستخدمة"]
    def _stale(w):
        w = str(w)
        if not unconfirmed_colors(plan) and ("الألوان لسه غير مؤكدة" in w
                or "ما أكدش لون الصورة" in w): return True
        if plan.get("manual_confirmed") and "مسودة يدوية" in w: return True
        if _combined is not None and not _chosen_combined and "مجمعة معلنة" in w: return True
        if not _unused and "صور غير مستخدمة" in w: return True
        return False
    out = [str(w) for w in plan.get("warnings") or [] if str(w).strip() and not _stale(w)]
    if _chosen_combined and not any("مجمعة معلنة" in w for w in out):
        out.insert(0, "صور مجمعة معلنة ومختارة: " + "، ".join(map(str, _chosen_combined))
                   + " — صح محجوبة لحد ما تشيلها في «عدل»")
    if _unused and not any("صور غير مستخدمة" in w for w in out):
        out.append("صور غير مستخدمة بلا سبب مؤكد: " + "، ".join(map(str, _unused)))
    if not out and error and status != "skipped":
        out = [str(error)]
    reason = str(plan.get("ai_failure_reason") or "").strip()
    if unconfirmed_colors(plan):
        msg = ("الألوان لسه غير مؤكدة — تحليل الصور ما أكدهاش"
               + (f" ({reason})" if reason else "")
               + "؛ الاعتماد محجوب لحد ما تأكد كل لون وصورته في «عدل» وتحفظ، "
                 "أو دوس «أعد التحليل» بعد حفظ المفاتيح والإعدادات")
        if not any("الاعتماد محجوب" in w for w in out):
            out.insert(0, msg)
    if plan.get("manual_fallback") and not plan.get("manual_confirmed"):
        msg = ("دي مسودة يدوية لأن تحليل الصور ما كملش"
               + (f" ({reason})" if reason else "")
               + " — الاعتماد محجوب لحد ما تراجع القسم والنوع وكل لون وصورته في «عدل» وتحفظ، "
                 "أو تعيد التحليل بالمفاتيح والإعدادات الحالية")
        if not any("مسودة يدوية" in w for w in out):
            out.insert(0, msg)
    return list(dict.fromkeys(out))

def photos_changed(conn,item_id,plan):
    """The plan's photo numbers (1,2,3...) mean 'the Nth photo of this item'. If a later sync regrouped the
    post and its photos changed, those numbers would silently point at other pictures."""
    snap=(plan or {}).get("photo_msg_ids")
    if not snap: return False
    cur=[r[0] for r in conn.execute("SELECT msg_id FROM photos WHERE item_id=? ORDER BY msg_id",(item_id,))]
    return [int(x) for x in snap]!=cur

def plan_gaps(text,plan):
    """(size_gap, colour_gap): what the merchant wrote that the plan does not carry. Computed LIVE from the post text."""
    cat=(plan or {}).get("category"); sg=[]; cg=[]
    if cat=="shoes":
        have=list((plan or {}).get("sizes") or [])
        for c in (plan or {}).get("colors") or []: have+=list(c.get("sizes") or [])
        sg=[g for g in plan_size_gap(text,have) if g not in ((plan or {}).get("ack_sizes") or [])]
    if cat in ("shoes","bags"):
        names={normalize_color(c.get("name")) for c in (plan or {}).get("colors") or []}
        seen=[]
        for raw in caption_colors(text or ""):
            n=normalize_color(raw)
            if n and n not in seen: seen.append(n)
        cg=[n for n in seen if n not in names and n not in ((plan or {}).get("ack_colors") or [])]
    return sg,cg

def _final_plan_problems(conn,item_id,plan,price):
    problems=[]
    if not plan: return ["مفيش خطة مراجعة"]
    if not price or float(price)<=0: problems.append("سعر الموقع لازم يكون أكبر من صفر")
    cat=plan.get("category")
    if cat not in CATEGORIES: problems.append("القسم غير معروف")
    elif plan.get("subcategory") not in CATEGORIES[cat][1]:
        problems.append(f"النوع «{plan.get('subcategory') or 'فاضي'}» مش معتمد ومش موجود على الموقع — اختار نوعًا معتمدًا بنفسك في «عدل» واحفظ")
    _zv=plan.get("code_zero_variant")
    if _zv and plan.get("ack_code_zero_variant") != _zv.get("product_id"):
        problems.append(f"كود الموديل بيختلف عن موجود على الموقع ({_zv.get('existing_code')}) بصفر بادئ بس — قارن الصور بنفسك وعلّم التأكيد في «عدل» لو مختلف فعلًا، أو سيبه")
    photo_count=conn.execute("SELECT count(*) FROM photos WHERE item_id=?",(item_id,)).fetchone()[0]
    _row=conn.execute("SELECT text,price,code,photo_count,section,status,block_reason,duplicate_of_msg_id,grouping_warning FROM items WHERE id=?",(item_id,)).fetchone()
    if _row and _row["section"] not in (None,"shoes_main","bags","gold"):
        problems.append("البند ده من قسم قديم مش شغال في البرنامج دلوقتي — الاعتماد والرفع محجوبين، وبياناته محفوظة زي ما هي")
    if _row:
        _block=override_deficiency_block(_row["block_reason"] or item_block_reason(_row["text"],_row["photo_count"],_row["section"],_row["price"],_row["code"],_row["duplicate_of_msg_id"]),_row["grouping_warning"])
        if _row["status"] in ("alert","ignored") or _block:
            problems.append(_block or "البند محجوب عن الاعتماد")
    if plan.get("subcategory_unapproved"):
        problems.append(f"نوع غير معتمد ({plan['subcategory_unapproved']}) — اختار نوعًا معتمدًا بنفسك في «عدل» واحفظ، الاعتماد محجوب")
    if plan.get("photo_selection_required") and not plan.get("photo_selection_confirmed"):
        problems.append(f"الدهب فيه {plan.get('photo_count_total') or photo_count} صورة والحد 8 — اختار الصور بنفسك في «عدل» وعلّم تأكيد الاختيار واحفظ")
    if plan.get("manual_fallback") and not plan.get("manual_confirmed"):
        problems.append("دي مسودة يدوية بعد فشل الذكاء — راجع القسم والنوع والصور في «عدل» واحفظ قبل الاعتماد")
    if plan.get("layer_review_required") and not plan.get("ack_layer_disagreement"):
        problems.append("اختلاف أو عدم تأكد بين طبقة النص وطبقة الصور — راجع العلامات في «عدل» وعلّم التأكيد بنفسك قبل الاعتماد، مفيش اعتماد ساكت")
    if plan.get("multi_price_review") and not plan.get("ack_multi_price"):
        problems.append("أسعار متعددة/حزمة/نطاق سعر — أكد السعر الصح في «عدل» واحفظ قبل الاعتماد")
    if plan.get("size_range_conflict") and not plan.get("ack_size_range_conflict"):
        problems.append("تعارض مقاسات صريح: نطاق عام وقوائم ألوان جزئية — راجع مقاسات كل لون في «عدل» واحفظ قبل الاعتماد، القوائم الجزئية مش هتتوسع بالنطاق صامتًا")
    if plan.get("gold_catalog_match") and not plan.get("ack_gold_match"):
        problems.append("دهب بلا كود: صوره شبه/غير مؤكدة قصاد منتج موجود على الموقع — قارن الصور بنفسك وعلّم التأكيد في «عدل» واحفظ، أو سيبه")
    if plan.get("grouping_warning") and not plan.get("ack_grouping"):
        problems.append(str(plan["grouping_warning"]) + " — علّم تأكيد التجميع في «عدل» بعد ما تتأكد من الصور، أو سيبه")
    if plan.get("photo_mismatch"): problems.append("الذكاء شك إن الصور مش بتاعة المنشور — اتأكد من الصور واضغط عدّل ثم احفظ")
    if photos_changed(conn,item_id,plan): problems.append("الصور اتغيرت بعد التجهيز — لازم يتجهز تاني")
    _it=conn.execute("SELECT text FROM items WHERE id=?",(item_id,)).fetchone()
    sg,cg=plan_gaps(_it["text"] if _it else "",plan)
    if sg: problems.append("مقاسات مكتوبة عند التاجر مش في الخطة: "+" ".join(map(str,sg))+" — عدّل المقاسات واحفظ")
    if cg: problems.append("ألوان مكتوبة عند التاجر مالهاش صورة في الخطة: "+"، ".join(cg)+" — عدّل واحفظ (أو شيلها بقرارك)")
    colors=plan.get("colors") or []
    if not colors: problems.append("مفيش ألوان/صور في الخطة")
    seen_idx=set(); seen_names=set()
    for c in colors:
        idxs=c.get("photo_indexes") or ([c["photo_index"]] if c.get("photo_index") else [])
        if not idxs: problems.append("لون من غير صورة")
        for idx in idxs:
            if not (1<=int(idx)<=photo_count): problems.append("رقم صورة غير موجود")
            if cat not in ("gold","watches") and int(idx) in seen_idx:
                problems.append("نفس الصورة مستخدمة للونين")
            seen_idx.add(int(idx))
        if cat not in ("gold","watches"):
            name=normalize_color(c.get("name"))
            if not name or name=="لون غير مؤكد": problems.append("في لون لسه مش مؤكد — عدّله أو شيله")
            elif name in seen_names: problems.append(f"اللون {name} مكرر")
            seen_names.add(name)
            if cat=="shoes" and not (c.get("sizes") or plan.get("sizes")):
                problems.append(f"مقاسات {name} فاضية")
    if cat=="shoes" and not plan.get("sizes"): problems.append("المقاسات فاضية")
    item=conn.execute("SELECT price,price_shop,text,code FROM items WHERE id=?",(item_id,)).fetchone()
    mp=[item["price"] if item else None,item["price_shop"] if item else None,plan.get("merchant_price")]
    mt=item["text"] if item else None; mc=item["code"] if item else None
    problems.extend(description_problems(plan.get("description") or "",mp,mt,mc))
    pub_name=re.sub(re.escape(str(mc or "~~")),"",norm(plan.get("name") or ""),flags=re.I)
    if description_problems(plan.get("name") or "",mp,mt,mc) or re.search(r"\d{3,}",pub_name):
        problems.append("اسم المنتج فيه سعر أو رقم غريب")
    for c in colors:
        if c.get("name") and (description_problems(c["name"],mp,mt,mc) or re.search(r"\d",norm(c["name"]))):
            problems.append(f"اسم اللون «{c['name']}» فيه رقم/سعر")
    if not (plan.get("description") or "").strip(): problems.append("الوصف فاضي")
    total_imgs=sum(len(c.get("photo_indexes") or ([c["photo_index"]] if c.get("photo_index") else [])) for c in colors)
    if total_imgs>8: problems.append("صور الخطة أكثر من 8")
    if cat in ("shoes","bags"):
        for c in colors:
            idxs=c.get("photo_indexes") or ([c["photo_index"]] if c.get("photo_index") else [])
            if len(idxs)>1: problems.append("لون واحد له أكثر من صورة — صورة واحدة لكل لون")
    if cat in ("gold","watches") and any(c.get("name") for c in colors):
        problems.append("الدهب/الساعات بلا ألوان مسماة")
    for rep in plan.get("photo_report") or []:
        if rep.get("status")=="مش مستخدمة":
            problems.append(f"صورة {rep.get('index')} غير مستخدمة بلا سبب — راجعها أو استبعدها بقرار صريح")
    if cat not in ("gold","watches"):
        _combined = combined_photo_indexes(plan)
        if _combined is None:
            problems.append("صور مجمعة معلنة ومختارة — صح محجوبة لحد ما تشيلها في «عدل» أو تعيد التحليل")
        elif _combined & _chosen_photo_indexes(plan):
            problems.append("صور مجمعة معلنة ومختارة: "
                + "، ".join(map(str, sorted(_combined & _chosen_photo_indexes(plan))))
                + " — صح محجوبة لحد ما تشيلها في «عدل»")
    for w in plan.get("warnings") or []:
        if any(k in str(w) for k in ("تعارض قسم","غموض كابشن")):
            problems.append(str(w))
    if plan.get("approved_price") is not None and abs(float(plan["approved_price"])-float(price))>0.01:
        problems.append("السعر اتغير بعد الاعتماد — لازم مراجعة واعتماد من جديد")
    expected_desc=safe_description(plan.get("category_name"),plan.get("subcategory"),
        [c.get("name") for c in colors],plan.get("sizes") or [],
        _it["text"] if False else None)
    # Description is generated, never free text: stale colour/size text blocks.
    for c in colors:
        if c.get("name") and c["name"] not in (plan.get("description") or "") and cat not in ("gold","watches"):
            problems.append("الوصف قديم ولا يطابق ألوان الخطة — عدّل واحفظ لتجديده")
    return list(dict.fromkeys(problems))

def save_review_edit(conn,item_id,plan,price):
    """Save the user's edited final form; stays awaiting_review."""
    ensure_schema(conn)
    row=conn.execute("SELECT status,review FROM upload_items WHERE item_id=?",(item_id,)).fetchone()
    if not row or row["status"] not in REVIEW_STATUSES+("failed","repair_needed"):
        raise ValueError("الموديل مش في المراجعة")
    if price is not None and float(price)>0:
        conn.execute("UPDATE picks SET website_price=? WHERE item_id=?",(float(price),item_id))
    plan=dict(plan or {})
    plan["category_name"]=CATEGORIES.get(plan.get("category"),(plan.get("category_name"),))[0]
    # Combined state is structural: persist it explicitly (inferring it
    # once for legacy plans) instead of deleting its warning text.
    _combined = combined_photo_indexes(plan)
    if _combined is not None: plan["combined_photos"] = sorted(_combined)
    _chosen = _chosen_photo_indexes(plan)
    for rep in plan.get("photo_report") or []:
        try: _idx = int(rep.get("index"))
        except Exception: continue
        if _idx in _chosen:
            _nm = next((c.get("name") for c in plan.get("colors") or []
                        if _idx in {int(x) for x in (c.get("photo_indexes") or [])}), None)
            rep["status"] = "مختارة" + (f" للون {_nm}" if _nm else "")
        elif _combined and _idx in _combined:
            rep["status"] = "مستبعدة: صورة مجمعة"
        elif rep.get("status") == "مش مستخدمة" and plan.get("ack_unused_photos"):
            rep["status"] = "مستبعدة بقرارك في «عدل»"
        elif str(rep.get("status") or "").startswith("مختارة"):
            rep["status"] = "مستبعدة بقرارك في «عدل»"
    if plan.get("ack_multi_price"):
        plan["warnings"]=[w for w in plan["warnings"] if "أكثر من سعر" not in str(w)]
    if plan.get("ack_layer_disagreement"):
        plan["warnings"]=[w for w in plan["warnings"]
                          if not str(w).startswith(("اختلاف طبقات", "طبقة النص"))]
    # Explicit user decisions in the edit form resolve their gates; an
    # untouched save does not invent a type or a photo selection.
    _subs=CATEGORIES.get(plan.get("category"),(None,[]))[1]
    if plan.get("subcategory") in _subs and plan.get("subcategory") is not None:
        plan.pop("subcategory_unapproved",None)
        plan["warnings"]=[w for w in plan["warnings"] if "نوع غير معتمد" not in str(w)]
    # Leading-zero ack counts only for the exact existing product the user
    # compared against; a stale/different ack never waves a duplicate through.
    _zv=plan.get("code_zero_variant")
    if not _zv or plan.get("ack_code_zero_variant") != _zv.get("product_id"):
        plan.pop("ack_code_zero_variant",None)
    elif _zv:
        plan["warnings"]=[w for w in plan["warnings"] if "بصفر بادئ" not in str(w)]
    _total=sum(len(c.get("photo_indexes") or ([c["photo_index"]] if c.get("photo_index") else [])) for c in plan.get("colors") or [])
    if plan.get("photo_selection_confirmed") and _total<=8:
        plan.pop("photo_selection_required",None)
        plan["warnings"]=[w for w in plan["warnings"] if "والحد 8" not in str(w)]
    if _total<=8 and len(plan.get("colors") or [])<=8:
        plan["warnings"]=[w for w in plan["warnings"] if "أكثر من 8" not in str(w)]
    plan["manual_confirmed"]=True  # saving the edit form = owner reviewed it
    if not unconfirmed_colors(plan):
        plan["warnings"]=[w for w in plan["warnings"] if not str(w).startswith("الذكاء فشل")]
        plan.pop("ai_failure_reason",None)
    # Warnings are re-derived live from the saved state: still-blocked
    # reasons stay, resolved ones (confirmed colours, removed combined,
    # acknowledged unused) disappear instead of lingering as false alarms.
    plan["warnings"]=review_warnings(plan)
    plan.pop("approved_price",None)
    # Any range the owner typed/stored («37-41») is saved expanded, in the
    # general field and per colour alike.
    plan["sizes"]=expand_size_entries(plan.get("sizes") or [])
    for _c in plan.get("colors") or []:
        _c["sizes"]=expand_size_entries(_c.get("sizes") or [])
    if isinstance(plan.get("sizes_by_color"),dict):
        plan["sizes_by_color"]={_k:expand_size_entries(_v or []) for _k,_v in plan["sizes_by_color"].items()}
    if plan.get("category")=="shoes":
        plan["sizes_by_color"]={c["name"]:list(c["sizes"]) for c in plan.get("colors") or [] if c.get("name") and c.get("sizes")}
    _dims=None
    _row=conn.execute("SELECT sizes FROM items WHERE id=?",(item_id,)).fetchone()
    if _row and _row["sizes"] and "x" in str(_row["sizes"]): _dims=_row["sizes"]
    plan["description"]=safe_description(plan.get("category_name"),plan.get("subcategory"),
        [c.get("name") for c in plan.get("colors") or []],plan.get("sizes") or [],_dims)
    plan["photo_mismatch"]=False   # the owner looked at the photos and saved: the AI's doubt is answered
    _it=conn.execute("SELECT text FROM items WHERE id=?",(item_id,)).fetchone()
    before=_plan_of(row) or {}
    def _csz(p): return sorted({x for c in (p.get("colors") or []) for x in (c.get("sizes") or [])}|set(p.get("sizes") or []))
    def _cn(p): return sorted(str(normalize_color(c.get("name"))) for c in (p.get("colors") or []))
    keep_s=before.get("ack_sizes") or []; keep_c=before.get("ack_colors") or []
    plan.pop("ack_sizes",None); plan.pop("ack_colors",None)
    sg,cg=plan_gaps(_it["text"] if _it else "",plan)
    # a gap is accepted only if the owner actually TOUCHED sizes/colours in this save (an untouched save must not wave it through)
    plan["ack_sizes"]=sg if _csz(before)!=_csz(plan) else [g for g in sg if g in keep_s]
    plan["ack_colors"]=cg if _cn(before)!=_cn(plan) else [g for g in cg if g in keep_c]
    # Size-range conflict: acknowledged only by actually touching sizes or
    # colours in this save (or a prior such acknowledgement); an untouched
    # save keeps the approval gate.
    def _csmap(p): return {str(normalize_color(c.get("name"))):tuple(expand_size_entries(c.get("sizes") or [])) for c in (p.get("colors") or [])}
    if plan.get("size_range_conflict"):
        if _csz(before)!=_csz(plan) or _csmap(before)!=_csmap(plan) or before.get("ack_size_range_conflict"):
            plan["ack_size_range_conflict"]=True
            plan["warnings"]=[w for w in plan.get("warnings") or [] if "تعارض مقاسات صريح" not in str(w)]
        else:
            plan.pop("ack_size_range_conflict",None)
    _set_status(conn,item_id,"awaiting_review","manual-review",review=plan,error="")
    conn.commit(); return plan

def approve_item(conn,item_id):
    ensure_schema(conn)
    row=conn.execute("SELECT u.*,p.website_price FROM upload_items u JOIN picks p ON p.item_id=u.item_id WHERE u.item_id=?",(item_id,)).fetchone()
    if not row or row["status"] not in ("awaiting_review","skipped"):
        raise ValueError("الموديل مش مستني مراجعة")
    plan=_plan_of(row)
    if photos_changed(conn,item_id,plan):
        from app.core import queue_job
        _set_status(conn,item_id,"held","photos",error="الصور اتغيرت بعد التجهيز — هيتجهز تاني")
        queue_job(conn,"ai_upload",{"item_ids":[item_id]})
        raise ValueError("صور الموديل اتغيرت بعد التجهيز (القناة اتحدثت) — اتبعت للتجهيز من جديد، راجعه تاني بعد دقيقة")
    problems=_final_plan_problems(conn,item_id,plan,row["website_price"])
    if problems: raise ValueError("؛ ".join(problems))
    plan=dict(plan); plan["approved_price"]=float(row["website_price"])
    _set_status(conn,item_id,"approved","manual-review",review=plan,error="")
    return plan

def skip_item(conn,item_id):
    ensure_schema(conn)
    row=conn.execute("SELECT * FROM upload_items WHERE item_id=?",(item_id,)).fetchone()
    if not row or row["status"] not in ("awaiting_review","skipped"):
        raise ValueError("الموديل مش مستني مراجعة")
    _set_status(conn,item_id,"skipped","manual-review",review=_plan_of(row),
                error="اتساب للمراجعة بعدين — مش هيترفع")
    return True

def _ai_cascade(item, full, msg_ids, provs, dead, lock, failures=None):
    """Primary, then one backup, then manual review.

    Any transport/service/auth/rate failure stops that provider for the
    rest of the batch. Two unusable replies also stop it. A doubtful but
    usable plan is kept for manual review instead of spending more quota.
    """
    failures = failures if failures is not None else {}
    problems, used, best = ["لسه ما اخترتش مزود ذكاء أساسي واحتياطي من الإعدادات، أو المختار بلا مفتاح — دي مسودة يدوية"], None, None
    attempts = []
    for prov in list(provs)[:2]:
        with lock:
            if prov.name in dead:
                attempts.append({"provider": prov.name, "code": None,
                                 "reason": f"{getattr(prov, 'label', prov.name)}: واقف لباقي الدفعة بعد فشل سابق"})
                continue
        try:
            review, _first = _call_provider(
                lambda: prov.review(item.get("text") or "", full))
        except Exception as e:
            with lock: dead.add(prov.name)
            reason = ai_error_reason(prov.name, e) + " — وقف لباقي الدفعة"
            attempts.append({"provider": prov.name, "code": ai_error_code(e),
                             "reason": reason})
            problems = [a["reason"] for a in attempts]; continue
        try: cand, warns = validate_review(review, item, len(full), full, photo_msg_ids=msg_ids)
        except Exception as e:
            cand, warns = None, [f"{prov.name}: رد مش مفهوم ({type(e).__name__})"]
        if cand is None:
            with lock:
                failures[prov.name] = failures.get(prov.name, 0) + 1
                if failures[prov.name] >= 2: dead.add(prov.name)
            problems = warns; continue
        score = len(warns)  # fallback note below must not distort the pick
        if attempts:
            cand = dict(cand)
            cand.setdefault("warnings", []).append(
                "مزود قبله فشل (" + "؛ ".join(a["reason"] for a in attempts)
                + f") — التحليل ده من {getattr(prov, 'label', prov.name)}، راجع الألوان بنفسك")
            warns = cand["warnings"]
        if best is None or score < best[0]:
            best = (score, cand, prov.name, review)
        if not attempts and not warns:
            return {"plan": cand, "problems": [], "used": prov.name,
                    "review": review, "attempts": attempts}
        problems = warns
        # Doubtful primary may use the single backup; never a third provider.
    if best is not None:
        _n, plan, used, review = best
        return {"plan": plan, "problems": plan.get("warnings") or [],
                "used": used, "review": review, "attempts": attempts}
    return {"plan": None, "problems": problems, "used": used,
            "review": None, "attempts": attempts}

def _layered_review(item, full, msg_ids, secrets, dead, lock):
    """Layered mode: deterministic caption rules first (no AI), an image
    provider CHAIN for colours/type/combined/colour-size — the chosen
    image provider, then the configured backup, then the text provider
    as a vision fallback — and the text provider ONLY when the caption
    is ambiguous. A transient failure (5xx/network/timeout) is retried
    once on the same provider; any final failure stops that provider
    for the rest of the batch and the NEXT chain provider analyses this
    model instead of a manual draft (21 Dec root: one 5xx used to make
    the whole batch manual while the configured backup sat unused).
    Every attempt's code + Arabic reason is kept on the plan. Requests:
    1 image request per model normally, +1 retry/fallback only on
    failure, +1 text request only for ambiguous captions."""
    caption = item.get("text") or ""
    image_name = secrets.get("ai_image_provider") or secrets.get("ai_primary")
    text_name = secrets.get("ai_text_provider") or "gemini"
    if image_name not in PROVIDER_CLASSES:
        return {"plan": None, "used": None, "review": None, "attempts": [],
                "problems": ["وضع الطبقات شغال بس لسه ما اخترتش مزود الصور من الإعدادات — دي مسودة يدوية"]}
    chain = []
    for name in (image_name, secrets.get("ai_backup"), text_name):
        if name in PROVIDER_CLASSES and name not in chain:
            chain.append(name)
    attempts = []
    plan = review = used_name = None
    for name in chain:
        prov = PROVIDER_CLASSES[name](secrets)
        if not prov.available():
            attempts.append({"provider": name, "code": None,
                             "reason": f"{prov.label}: بلا مفتاح مسجل — اتخطى"})
            continue
        with lock:
            is_dead = name in dead
        if is_dead:
            attempts.append({"provider": name, "code": None,
                             "reason": f"{getattr(prov, 'label', prov.name)}: واقف لباقي الدفعة بعد فشل سابق"})
            continue
        try:
            review, first_err = _call_provider(
                lambda prov=prov: prov.review(caption, full))
        except Exception as e:
            with lock: dead.add(name)
            attempts.append({"provider": name, "code": ai_error_code(e),
                             "reason": ai_error_reason(name, e)
                                       + " — وقف لباقي الدفعة"})
            continue
        if not isinstance(review, dict):
            with lock: dead.add(name)
            attempts.append({"provider": name, "code": None,
                             "reason": f"{prov.label}: رد فاسد مش قاموس "
                                       f"({type(review).__name__}) — وقف لباقي الدفعة"})
            continue
        try:
            cand, warns = validate_review(review, item, len(full), full,
                                          photo_msg_ids=msg_ids)
        except Exception as e:
            cand, warns = None, [f"{prov.label}: رد مش مفهوم ({type(e).__name__}: {str(e)[:120]})"]
        if cand is None:
            with lock: dead.add(name)
            attempts.append({"provider": name, "code": None,
                             "reason": "؛ ".join(map(str, warns))
                                       + " — وقف لباقي الدفعة"})
            continue
        if first_err is not None:
            attempts.append({"provider": name, "code": ai_error_code(first_err),
                             "reason": ai_error_reason(name, first_err)
                                       + " — نجح في إعادة المحاولة"})
        plan, used_name = cand, name
        break
    if plan is None:
        return {"plan": None, "used": None, "review": None,
                "attempts": attempts,
                "problems": [a["reason"] for a in attempts] or
                            ["مفيش مزود صور متاح في سلسلة الطبقات — دي مسودة يدوية"]}
    image_name = used_name
    plan = dict(plan); warnings = list(plan.get("warnings") or [])
    if attempts:
        used_label = PROVIDER_INFO.get(used_name, {}).get("label", used_name)
        warnings.append(
            "تحليل الصور ما جاش من أول مزود: "
            + "؛ ".join(a["reason"] for a in attempts)
            + f" — التحليل ده من {used_label}، راجع الألوان بنفسك")
        plan["warnings"] = warnings
    ev = caption_evidence(caption)
    parsed = parse_details(caption, section=item.get("section"),
                           channel_id=item.get("channel_id"),
                           photo_count=len(full), category=item.get("category"))
    ambiguous = bool(ev.get("ambiguities")
                     or parsed.get("extraction_status") == "review")
    plan["layered"] = {"image_provider": image_name, "text_provider": text_name,
                       "image_chain": chain, "image_attempts": attempts,
                       "caption_ambiguous": ambiguous, "text_used": False}
    if not ambiguous:
        return {"plan": plan, "problems": warnings, "used": f"layered:{image_name}",
                "review": review, "attempts": attempts}
    # Ambiguous caption: text layer runs, independent of the image layer.
    def _flag(msg):
        plan["layer_review_required"] = True
        if msg not in warnings: warnings.append(msg)
        plan["warnings"] = warnings
        return {"plan": plan, "problems": warnings,
                "used": f"layered:{image_name}+{text_name}", "review": review,
                "attempts": attempts}
    if text_name == image_name:
        return _flag("طبقة النص: مزود النص هو نفسه مزود الصور، فمفيش مراجعة مستقلة للنص الغامض — راجع بنفسك")
    text_prov = PROVIDER_CLASSES[text_name](secrets) if text_name in PROVIDER_CLASSES else None
    if not text_prov or not text_prov.available():
        label = PROVIDER_INFO.get(text_name, {}).get("label", text_name)
        return _flag(f"طبقة النص: النص غامض ومزود النص ({label}) بلا مفتاح — راجع بنفسك")
    with lock:
        text_dead = text_name in dead
    if text_dead:
        return _flag(f"طبقة النص: مزود النص ({text_prov.label}) واقف لباقي الدفعة بعد فشل — راجع النص الغامض بنفسك")
    try:
        text_review, _first = _call_provider(
            lambda: text_prov.review_text(caption))
    except Exception as e:
        with lock: dead.add(text_name)
        return _flag("طبقة النص فشلت: " + ai_error_reason(text_name, e) + " — راجع النص الغامض بنفسك")
    if not isinstance(text_review, dict):
        # A corrupt text reply must flag THIS model, never crash the batch
        # and lose every prepared model with it (audit X3).
        with lock: dead.add(text_name)
        return _flag(f"طبقة النص: رد فاسد مش قاموس ({type(text_review).__name__}) — راجع النص الغامض بنفسك")
    plan["layered"]["text_used"] = True
    disagreements = []
    if text_review.get("category") and text_review["category"] != plan.get("category"):
        disagreements.append(
            f"اختلاف طبقات: النص قال القسم {text_review['category']} والصور قالت {plan.get('category')}")
    if text_review.get("subcategory") and plan.get("subcategory") \
            and text_review["subcategory"] != plan["subcategory"]:
        disagreements.append(
            f"اختلاف طبقات: النص قال النوع «{text_review['subcategory']}» والصور قالت «{plan['subcategory']}»")
    text_colors = {normalize_color(c) for c in text_review.get("colors") or []}
    text_colors.discard(None)
    plan_colors = {normalize_color(c.get("name")) for c in plan.get("colors") or []}
    plan_colors.discard(None)
    if text_colors and plan_colors and text_colors != plan_colors:
        disagreements.append(
            "اختلاف طبقات: ألوان النص ("
            + "، ".join(sorted(text_colors)) + ") غير ألوان الصور ("
            + "، ".join(sorted(plan_colors)) + ")")
    for color, sizes in (text_review.get("color_sizes") or {}).items():
        nc = normalize_color(color)
        match = [c for c in plan.get("colors") or []
                 if normalize_color(c.get("name")) == nc]
        if match and sizes and sorted(map(str, sizes)) != sorted(map(str, match[0].get("sizes") or [])):
            disagreements.append(
                f"اختلاف طبقات: مقاسات لون {nc} في النص ({' '.join(map(str, sizes))}) "
                f"غير اللي في خطة الصور ({' '.join(map(str, match[0].get('sizes') or [])) or 'فاضية'})")
    try:
        if float(text_review.get("confidence") or 1) < 0.75:
            disagreements.append("طبقة النص مش متأكدة من قراءة النص الغامض — راجع بنفسك")
    except Exception:
        pass
    for issue in text_review.get("issues") or []:
        if str(issue).strip():
            disagreements.append("طبقة النص: " + str(issue).strip()[:160])
    if disagreements:
        plan["layer_disagreements"] = disagreements
        for d in disagreements:
            if d not in warnings: warnings.append(d)
        plan["layer_review_required"] = True
        plan["warnings"] = warnings
    return {"plan": plan, "problems": warnings,
            "used": f"layered:{image_name}+{text_name}", "review": review,
            "attempts": attempts}

def _explicit_subcategory(cat, text):
    """Type only when the merchant caption says it plainly; else None so
    approval stays blocked until the user chooses. Never the first type."""
    t = norm(text or "")
    words = {
        "shoes": [("صابو", ("صابو", "صابوه", "سابو", "sabot")),
                  ("هاف بوت", ("هاف بوت", "هافبوت", "بوت")),
                  ("هيلز", ("هيلز", "كعب")),
                  ("سليبر", ("سليبر", "شبشب")),
                  ("كوتشي", ("كوتشي", "سكتشر", "اسكتشر", "skechers", "sneaker")),
                  ("شوز", ("شوز",))],
        "bags": [("شنط كروس", ("كروس",)), ("شنط باك", ("باك", "ظهر")),
                 ("شنط هاند", ("هاند",)), ("شنط شولدر", ("شولدر", "كتف")),
                 ("بوك & محفظة", ("بوك", "محفظة", "محفظه"))],
        "gold": [("سلسلة", ("سلسلة", "سلسله", "كوليه")),
                 ("خاتم", ("خاتم",)), ("حلق", ("حلق",)),
                 ("إسورة", ("إسورة", "اسورة", "غويشة", "غويشه", "انسيال"))],
    }.get(cat, [])
    for sub, keys in words:
        if any(norm(k) in t for k in keys):
            return sub
    return None

def manual_fallback_plan(item, photo_count, reason):
    """AI failure still enters manual review with a deterministic draft.
    Colours are explicitly unconfirmed, so approval stays blocked."""
    section=item.get("section") or item.get("category")
    cat={"shoes_main":"shoes","bags":"bags","gold":"gold"}.get(section,"shoes")
    cat_name,subs=CATEGORIES[cat]
    cap=parse_caption_sizes(item.get("text") or "")
    parsed=parse_details(item.get("text") or "",section=section,
                         channel_id=item.get("channel_id"),photo_count=photo_count,
                         category=item.get("category"))
    size_range_conflict=bool(parsed.get("size_range_conflict"))
    if size_range_conflict and parsed.get("sizes"):
        sizes=[x for x in str(parsed["sizes"]).split(",") if x]
    else:
        sizes=cap.get("sizes") or []
    colors=[]
    if cat in ("gold","watches"):
        colors=[{"name":None,"photo_index":None,"photo_indexes":list(range(1,min(photo_count,8)+1)),"sizes":[]}]
    else:
        for i in range(1,min(photo_count,8)+1):
            colors.append({"name":"لون غير مؤكد","photo_index":i,"photo_indexes":[i],
                           "sizes":[] if size_range_conflict else sizes if cat=="shoes" else []})
    sub=_explicit_subcategory(cat, item.get("text") or "")
    name=(sub or cat_name)+(f" {item['code']}" if item.get("code") else "")
    _warnings=[f"الذكاء فشل ({reason}) — دي مسودة يدوية، أكد القسم والنوع وكل لون وصورته قبل صح"]
    if size_range_conflict:
        _warnings.append("تعارض مقاسات صريح: الكابشن فيه نطاق عام وقوائم ألوان بمقاسات جزئية — القوائم الجزئية ما اتوسعتش بالنطاق، والاعتماد محجوب لحد ما تراجع مقاسات كل لون في «عدل» وتحفظ")
    return {"category":cat,"category_name":cat_name,"subcategory":sub,"name":name,
            "sizes":sizes if cat=="shoes" else [],
            "sizes_by_color":{normalize_color(k):list(v) for k,v in (parsed.get("color_sizes") or {}).items() if normalize_color(k)},
            "size_range":parsed.get("size_range"),"size_range_conflict":size_range_conflict,
            "colors":colors,"confidence":0.0,"manual_fallback":True,
            "photo_selection_required":bool(cat in ("gold","watches") and photo_count>8),
            "photo_count_total":photo_count,
            "description":safe_description(cat_name,sub,[],sizes if cat=="shoes" else []),
            "ai_failure_reason":str(reason),
            "warnings":_warnings,
            "merchant_price":item.get("price"),"photo_mismatch":False,
            "photo_report":[{"index":i,"status":"محتاجة تأكيد يدوي"} for i in range(1,photo_count+1)]}

def process_picks(conn, db_path, item_ids=None, site=None, provider_list=None,
                  catalog=None, reanalyze_ids=None):
    """Prepare picked models for MANUAL review. Never uploads.

    After خلصت: duplicate check, original-photo check, AI prep and
    deterministic fixes produce a final plan stored as awaiting_review.
    Only upload_approved() may put anything on the website.
    """
    ensure_schema(conn)
    secrets = load_secrets(db_path)
    provs = list(provider_list)[:2] if provider_list is not None else providers(secrets)
    site = site or Site(secrets)
    q = ("SELECT i.*,p.website_price FROM items i JOIN picks p ON p.item_id=i.id "
         "WHERE COALESCE(p.target,'website')='website'")
    rows = [dict(r) for r in conn.execute(q + " ORDER BY p.created_at,i.id")]
    if item_ids is not None:
        wanted = {int(x) for x in item_ids}; rows = [r for r in rows if r["id"] in wanted]
    # Never overwrite a plan the user is reviewing/approved/skipped, and
    # never redo finished models. Held models are retried (photos/AI).
    # Explicit re-analysis (button in review, after keys/settings change)
    # may redo awaiting_review/skipped models only — never approved or
    # uploaded ones — without re-picking them from the channels.
    reanalyze = {int(x) for x in (reanalyze_ids or [])}
    if reanalyze:
        reanalyze = {r[0] for r in conn.execute(
            "SELECT item_id FROM upload_items WHERE status IN "
            "('awaiting_review','skipped')") if r[0] in reanalyze}
    busy = {r["item_id"] for r in conn.execute(
        "SELECT item_id FROM upload_items WHERE status IN "
        "('uploaded','duplicate','awaiting_review','skipped','approved','failed')")}
    rows = [r for r in rows if r["id"] not in busy or r["id"] in reanalyze]
    results = {"awaiting_review": [], "duplicate": [], "held": [], "failed": [], "repair_needed": [],
               "ai_failed": [], "ai_fallback": []}
    if not rows: return results
    try:
        cat = catalog if catalog is not None else enrich_catalog_gold_fingerprints(conn, site.catalog())
    except Exception as e:
        for r in rows:
            _set_status(conn, r["id"], "held", "duplicate-check",
                        error=f"تعذر فحص تكرار الموقع: {type(e).__name__}")
            results["held"].append((r["id"], "فحص التكرار فشل"))
        return results
    by_code = catalog_by_code(cat)
    dead = set(); lock = threading.Lock(); provider_failures = {}
    prepared = []; batch_codes={}; batch_stripped={}; batch_gold=[]
    for r in conn.execute("SELECT i.id,i.code FROM items i JOIN upload_items u ON u.item_id=i.id WHERE u.status IN ('approved','uploaded','awaiting_review','failed')"):
        if r["id"] in reanalyze: continue  # itself, being re-analysed
        if r["code"]:
            batch_codes.setdefault(normalize_code(r["code"]),r["id"])
            if len(_code_stripped(r["code"]))>=3:
                batch_stripped.setdefault(_code_stripped(r["code"]),(r["id"],r["code"]))
    for item in rows:
        iid = item["id"]
        if item.get("section") not in (None,"shoes_main","bags","gold"):
            _set_status(conn, iid, "held", "blocked",
                        error="البند ده من قسم قديم مش شغال في البرنامج دلوقتي — محجوب عن التجهيز والرفع، وبياناته محفوظة زي ما هي")
            results["held"].append((iid, "قسم قديم")); continue
        block = override_deficiency_block(item.get("block_reason") or item_block_reason(item.get("text"), item.get("photo_count"), item.get("section"), item.get("price"), item.get("code"), item.get("duplicate_of_msg_id")), item.get("grouping_warning"))
        if item.get("status") in ("alert", "ignored") or block:
            _set_status(conn, iid, "held", "blocked", error=block or "البند محجوب عن التجهيز والرفع")
            results["held"].append((iid, block)); continue
        own_incomplete = None; zero_variant = None
        if item.get("code") and normalize_code(item["code"]) in by_code:
            p = by_code[normalize_code(item["code"])]
            probs = _catalog_problems(p)
            if probs and p.get("id") == _own_product_id(item):
                # Our own killed upload left this incomplete product. With
                # an approved plan on file, retrying the upload completes
                # it in place; without one, prep normally and the approved
                # upload will complete it. Never «إصلاح مطلوب» dead-end.
                prev = conn.execute("SELECT review FROM upload_items WHERE item_id=?", (iid,)).fetchone()
                prev_plan = _plan_of(prev) if prev else None
                if prev_plan:
                    _set_status(conn, iid, "failed", "upload", review=prev_plan,
                                product_id=p["id"], url=f"{SITE}/#/p/{p['id']}",
                                error="رفع سابق لنفس الموديل اتقطع وسيب منتج ناقص على الموقع — أعد المحاولة من حالة الرفع وهيكمله في مكانه من غير نسخة تانية")
                    results["failed"].append((iid, "own-incomplete")); continue
                own_incomplete = probs
            elif probs:
                _set_status(conn, iid, "repair_needed", "duplicate-check",
                            product_id=p["id"], url=f"{SITE}/#/p/{p['id']}",
                            error=_repair_message(probs))
                results["repair_needed"].append((iid, p["id"])); continue
            else:
                _set_status(conn, iid, "duplicate", "duplicate-check",
                            product_id=p["id"], url=f"{SITE}/#/p/{p['id']}",
                            error="موجود على الموقع قبل كده")
                results["duplicate"].append((iid, p["id"])); continue
        if item.get("code") and not own_incomplete:
            # Merchant dropped the leading zero (14154 vs site 014154):
            # prep for review, but approval/upload/export stay blocked
            # until the user compares and explicitly confirms difference.
            zero_variant = _zero_variant(item["code"], cat)
        if item.get("code") and normalize_code(item["code"]) in batch_codes and batch_codes[normalize_code(item["code"])] != iid:
            _set_status(conn, iid, "duplicate", "duplicate-check",
                        error="نفس الكود موجود في نفس الدفعة/المراجعة — بطاقة واحدة بس")
            results["duplicate"].append((iid,"batch")); continue
        if item.get("code") and len(_code_stripped(item["code"]))>=3:
            _bs = batch_stripped.get(_code_stripped(item["code"]))
            if _bs and _bs[0] != iid and normalize_code(_bs[1]) != normalize_code(item["code"]):
                _set_status(conn, iid, "duplicate", "duplicate-check",
                            error=f"كود الموديل ({item['code']}) بيختلف عن موديل في نفس الدفعة/المراجعة ({_bs[1]}) بصفر بادئ بس — بطاقة واحدة بس منعًا للتكرار؛ لو مختلف فعلًا اختاره تاني بعد ما الأول يخلص")
                results["duplicate"].append((iid,"batch-zero-variant")); continue
        if item.get("code"):
            batch_codes[normalize_code(item["code"])] = iid
            if len(_code_stripped(item["code"]))>=3:
                batch_stripped.setdefault(_code_stripped(item["code"]),(iid,item["code"]))
        photo_rows = [dict(x) for x in conn.execute(
            "SELECT * FROM photos WHERE item_id=? ORDER BY msg_id", (iid,))]
        # Review/AI use small thumbnails only. Originals download after
        # the user approves and orders upload (saves data; exact same
        # message ids are fetched then). A legacy already-downloaded
        # original is an acceptable review source, never required.
        full = [(ph.get("thumb") if ph.get("thumb") and Path(ph["thumb"]).exists()
                 else ph.get("full_path")) for ph in photo_rows]
        if not photo_rows or any(not f or not Path(f).exists() for f in full):
            _set_status(conn, iid, "held", "photos",
                        error="مصغرات صور الموديل لسه ما نزلتش كلها — أعد المحاولة من حالة الرفع")
            results["held"].append((iid, "مصغرات ناقصة")); continue
        if not item.get("code") and (item.get("section")=="gold" or item.get("category")=="gold"):
            fps=[image_fingerprint(f) for f in full]
            dup=None
            for other_id,other_fps in batch_gold:
                if any(fingerprint_distance(a,b)["shape"]<=6 and fingerprint_distance(a,b)["color_lab"]<=8 for a in fps for b in other_fps):
                    dup=other_id; break
            if dup:
                _set_status(conn, iid, "duplicate", "duplicate-check",
                            error="دهب بلا كود بصمة صوره مطابقة لموديل في نفس الدفعة")
                results["duplicate"].append((iid,"gold-fingerprint")); continue
            batch_gold.append((iid,fps))
        gold_warn=None
        if not item.get("code") and (item.get("section")=="gold" or item.get("category")=="gold"):
            match=catalog_gold_match(full, cat)
            if match and match["level"]=="strong":
                prod=match["product"]; probs=[x for x in match["problems"] if x!="بلا وصف"]
                if probs:
                    _set_status(conn, iid, "repair_needed", "duplicate-check", product_id=prod.get("id"),
                                url=f"{SITE}/#/p/{prod.get('id')}",
                                error=_repair_message(probs, gold=True))
                    results["repair_needed"].append((iid, prod.get("id"))); continue
                _set_status(conn, iid, "duplicate", "duplicate-check", product_id=prod.get("id"),
                            url=f"{SITE}/#/p/{prod.get('id')}",
                            error="دهب بلا كود صورته مطابقة لمنتج موجود على الموقع — محجوب منعًا للتكرار")
                results["duplicate"].append((iid,"gold-catalog")); continue
            if match:
                gold_warn=match
        cache_key = hashlib.sha256(
            ("v6.3|thumbs-review|schema2|" + provider_signature(secrets) + "|"
             + (item.get("text") or "") + "|" + "|".join(
                hashlib.sha256(Path(f).read_bytes()).hexdigest()[:12] for f in full)
             ).encode()).hexdigest()
        prepared.append({"item": item, "full": full, "ids": [ph["msg_id"] for ph in photo_rows],
                         "key": cache_key, "gold_warn": gold_warn,
                         "zero_variant": zero_variant, "own_incomplete": own_incomplete})
    # Phase 2 - AI. Cached reviews cost nothing. The first uncached model runs ALONE (it finds out which
    # provider is rate-limited/dead), the rest run 3 at a time: ~3x faster than one-by-one, and a dead
    # provider is still skipped by everyone after it.
    outcomes = {}
    for pr in prepared:
        # Re-analysis after a keys/settings change must really re-run.
        cached = None if pr["item"]["id"] in reanalyze else conn.execute(
            "SELECT result FROM ai_cache WHERE hash=?", (pr["key"],)).fetchone()
        if cached:
            try:
                review = json.loads(cached[0])
                plan, problems = validate_review(review, pr["item"], len(pr["full"]), pr["full"],
                                                 photo_msg_ids=pr["ids"])
                outcomes[pr["item"]["id"]] = {"plan": plan, "problems": problems, "used": "cache",
                                              "review": None}
            except Exception:
                conn.execute("DELETE FROM ai_cache WHERE hash=?",(pr["key"],)); conn.commit()
                # fall through to a live provider instead of poisoning forever
    need = [pr for pr in prepared if pr["item"]["id"] not in outcomes]
    def _run(pr):
        if provider_list is None and secrets.get("ai_mode") == "layered":
            return _layered_review(pr["item"], pr["full"], pr["ids"], secrets, dead, lock)
        return _ai_cascade(pr["item"], pr["full"], pr["ids"], provs, dead, lock, provider_failures)
    if need:
        outcomes[need[0]["item"]["id"]] = _run(need[0])
        rest = need[1:]
        if rest:
            with ThreadPoolExecutor(max_workers=3) as ex:
                for pr, res in zip(rest, ex.map(_run, rest)):
                    outcomes[pr["item"]["id"]] = res
    # Phase 3 - save results (database work stays on this thread)
    for pr in prepared:
        iid = pr["item"]["id"]; o = outcomes[iid]; plan = o["plan"]; used = o["used"]
        if o.get("review") is not None and plan is not None:
            conn.execute("INSERT OR REPLACE INTO ai_cache VALUES(?,?)",
                         (pr["key"], json.dumps(o["review"], ensure_ascii=False)))
            conn.commit()
        if plan is None:
            # Keep EVERY provider's code+reason (was truncated at 240 chars,
            # which cut the diagnosis off mid-sentence).
            plan=manual_fallback_plan(pr["item"],len(pr["full"]),"; ".join(map(str,o["problems"]))[:900])
            plan["photo_msg_ids"]=pr["ids"]
            plan["ai_attempts"]=o.get("attempts") or []
        if pr.get("gold_warn"):
            gw=pr["gold_warn"]; prod=gw.get("product") or {}
            plan["gold_catalog_match"]={"level":gw["level"],"product_id":prod.get("id"),"unverified":gw.get("unverified") or 0}
            plan.setdefault("warnings",[]).append(
                "دهب بلا كود: صوره شبه منتج موجود على الموقع — قارن بنفسك قبل الاعتماد" if gw["level"]=="medium"
                else f"دهب بلا كود: في {gw.get('unverified')} منتج دهب موجود على الموقع صوره ما اتأكدتش بصمتها — قارن بنفسك قبل الاعتماد")
        if pr["item"].get("grouping_warning"):
            plan["grouping_warning"]=pr["item"]["grouping_warning"]
            plan.setdefault("warnings",[]).append(str(pr["item"]["grouping_warning"]))
        if pr.get("zero_variant"):
            zv=pr["zero_variant"]
            plan["code_zero_variant"]=_zero_variant_flag(pr["item"].get("code"), zv)
            plan.pop("ack_code_zero_variant",None)
            plan.setdefault("warnings",[]).append(_zero_variant_warning(pr["item"].get("code"), zv))
        if pr.get("own_incomplete"):
            plan.setdefault("warnings",[]).append(
                "في منتج ناقص على الموقع من رفع سابق اتقطع لنفس الموديل — بعد ما تعتمد، "
                "الرفع هيكمله في مكانه من غير نسخة تانية")
        if o["plan"] is None:
            _set_status(conn, iid, "awaiting_review", "manual-review-ai-failed", provider=used,
                        review=plan, error="؛ ".join(plan["warnings"]))
            results["awaiting_review"].append((iid, plan["warnings"]))
            # Counted apart so the job can never report a silent «done»
            # while colours are unconfirmed manual drafts.
            results["ai_failed"].append((iid, plan.get("ai_failure_reason") or ""))
            continue
        _set_status(conn, iid, "awaiting_review", "manual-review", provider=used,
                    review=plan, error="؛ ".join(plan.get("warnings") or []))
        results["awaiting_review"].append((iid, plan.get("warnings") or []))
        if o.get("attempts"):
            results["ai_fallback"].append((iid, used))
    set_setting(conn, "last_upload_run", json.dumps(
        {k: len(v) for k, v in results.items()}, ensure_ascii=False))
    return results

def reanalyze_review_items(conn, db_path, item_ids=None, site=None,
                           provider_list=None, catalog=None):
    """Re-run image analysis for models already in review (all of them,
    or the given ones) with the current keys/settings. Picks, prices
    and thumbnails stay; approved/uploaded models are never touched."""
    ensure_schema(conn)
    ids = [r[0] for r in conn.execute(
        "SELECT item_id FROM upload_items WHERE status IN "
        "('awaiting_review','skipped') ORDER BY updated_at,item_id")]
    if item_ids is not None:
        wanted = {int(x) for x in item_ids}
        ids = [i for i in ids if i in wanted]
    if not ids:
        return {"awaiting_review": [], "duplicate": [], "held": [],
                "failed": [], "repair_needed": [], "ai_failed": [],
                "ai_fallback": []}
    return process_picks(conn, db_path, item_ids=ids, site=site,
                         provider_list=provider_list, catalog=catalog,
                         reanalyze_ids=ids)

prepare_picks = process_picks

def release_exported_item(conn, item_id):
    """Explicit user recovery for an exported item whose import was
    rejected (or whose file will never be imported): clear the exported
    block and return the item to manual review, so the user re-reviews,
    re-approves and only then uploads/exports again. Never automatic —
    releasing an actually-imported item and re-uploading would duplicate,
    which is why the catalog gates still run before any upload."""
    ensure_schema(conn)
    row = conn.execute("SELECT status FROM export_state WHERE item_id=?", (item_id,)).fetchone()
    if not row or row["status"] != "exported":
        raise ValueError("الموديل مش في حالة مصدّر")
    conn.execute("UPDATE export_state SET status='released' WHERE item_id=?", (item_id,))
    audit(conn, "export_released", item_id, "user declared import rejected / file will not be imported")
    conn.commit()
    u = conn.execute("SELECT review FROM upload_items WHERE item_id=?", (item_id,)).fetchone()
    plan = _plan_of(u) if u else None
    if plan:
        _set_status(conn, item_id, "awaiting_review", "manual-review", review=plan,
                    error="اتحرر من حالة «مصدّر» بقرارك إن الاستيراد اترفض أو الملف مش هيتستورد — راجعه واعتمده من جديد قبل الرفع، وما تستوردش الملف القديم بعد كده")
    else:
        _set_status(conn, item_id, "held", "exported",
                    error="اتحرر من حالة «مصدّر» بقرارك — هيتجهز من جديد للمراجعة قبل أي رفع")
    return True

def hold_export_blocked(conn, catalog):
    """Pre-export gate (ui calls this before core.export_zip).

    An item that must not enter the import file — unapproved subcategory
    (e.g. legacy «شنط كتف»), exact-code existing, leading-zero variant,
    strong gold match — is held HERE with a visible reason and a recovery
    path, so it is never marked «مصدّر», the file is never rejected as a
    whole because of it, and the remaining models export normally.
    Returns [(item_id, reason), ...]."""
    ensure_schema(conn)
    catalog = catalog if isinstance(catalog, list) else []
    by_code = catalog_by_code(catalog)
    exported = {r[0] for r in conn.execute(
        "SELECT item_id FROM export_state WHERE status='exported'")}
    rows = [dict(r) for r in conn.execute(
        "SELECT i.*,p.website_price,u.review,u.status FROM items i "
        "JOIN picks p ON p.item_id=i.id JOIN upload_items u ON u.item_id=i.id "
        "WHERE COALESCE(p.target,'website')='website' "
        "AND u.status IN ('approved','failed') ORDER BY p.created_at,i.id")]
    held = []; seen_stripped = {}
    for item in rows:
        iid = item["id"]; plan = _plan_of(item)
        if iid in exported or not isinstance(plan, dict):
            continue
        cat = plan.get("category"); subs = CATEGORIES.get(cat, (None, []))[1]
        if cat not in CATEGORIES or plan.get("subcategory") not in subs or plan.get("subcategory_unapproved"):
            bad = plan.get("subcategory_unapproved") or plan.get("subcategory")
            plan = dict(plan)
            if plan.get("subcategory") not in subs:
                plan["subcategory_unapproved"] = bad or "غير معروف"
                plan["subcategory"] = None
            warn = (f"نوع غير معتمد: {bad or 'فاضي'} — النوع ده مش موجود على الموقع، "
                    "اتشال من ملف الاستيراد ومش هيتعلم مصدّر؛ اختار نوعًا معتمدًا بنفسك في «عدل» واحفظ واعتمد من جديد")
            plan["warnings"] = list(dict.fromkeys((plan.get("warnings") or []) + [warn]))
            _set_status(conn, iid, "awaiting_review", "manual-review", review=plan, error=warn)
            held.append((iid, warn)); continue
        if item.get("code") and normalize_code(item["code"]) in by_code:
            p = by_code[normalize_code(item["code"])]
            if p.get("id") == _own_product_id(item):
                if _catalog_problems(p):
                    continue  # own incomplete: one-ZIP import completes it in place
                _set_status(conn, iid, "duplicate", "duplicate-check", review=plan,
                            product_id=p["id"], url=f"{SITE}/#/p/{p['id']}",
                            error="موجود على الموقع قبل كده — اتشال من ملف الرفع منعًا للتكرار")
                held.append((iid, "موجود على الموقع")); continue
            probs = _catalog_problems(p)
            if probs:
                _set_status(conn, iid, "repair_needed", "duplicate-check", review=plan,
                            product_id=p["id"], url=f"{SITE}/#/p/{p['id']}",
                            error=_repair_message(probs))
                held.append((iid, "موجود ناقص")); continue
            _set_status(conn, iid, "duplicate", "duplicate-check", review=plan,
                        product_id=p["id"], url=f"{SITE}/#/p/{p['id']}",
                        error="موجود على الموقع قبل كده بالكود — اتشال من ملف الاستيراد منعًا للتكرار")
            held.append((iid, "موجود على الموقع")); continue
        if item.get("code"):
            zv = _zero_variant(item["code"], catalog)
            if zv and plan.get("ack_code_zero_variant") != zv.get("id"):
                plan = dict(plan)
                plan["code_zero_variant"] = _zero_variant_flag(item["code"], zv)
                plan.pop("ack_code_zero_variant", None)
                warn = _zero_variant_warning(item["code"], zv) + " — اتشال من ملف الاستيراد ومش هيتعلم مصدّر"
                plan["warnings"] = list(dict.fromkeys((plan.get("warnings") or []) + [warn]))
                _set_status(conn, iid, "awaiting_review", "manual-review", review=plan, error=warn)
                held.append((iid, warn)); continue
            if len(_code_stripped(item["code"])) >= 3:
                prev = seen_stripped.get(_code_stripped(item["code"]))
                if prev and prev[0] != iid and normalize_code(prev[1]) != normalize_code(item["code"]) \
                        and plan.get("ack_code_zero_variant") != f"batch:{prev[0]}":
                    plan = dict(plan)
                    plan["code_zero_variant"] = {"item_code": item["code"],
                                                 "existing_code": prev[1],
                                                 "product_id": f"batch:{prev[0]}"}
                    warn = (f"كود الموديل ({item['code']}) بيختلف عن موديل تاني في نفس ملف الاستيراد "
                            f"({prev[1]}) بصفر بادئ بس — اتشال من الملف ومش هيتعلم مصدّر؛ "
                            "قارن وعلّم التأكيد في «عدل» لو مختلف فعلًا")
                    plan["warnings"] = list(dict.fromkeys((plan.get("warnings") or []) + [warn]))
                    _set_status(conn, iid, "awaiting_review", "manual-review", review=plan, error=warn)
                    held.append((iid, warn)); continue
                seen_stripped.setdefault(_code_stripped(item["code"]), (iid, item["code"]))
        if not item.get("code") and cat in ("gold", "watches"):
            photo_rows = [dict(x) for x in conn.execute(
                "SELECT * FROM photos WHERE item_id=? ORDER BY msg_id", (iid,))]
            full = [ph.get("full_path") for ph in photo_rows]
            match = catalog_gold_match(full, catalog) if full else None
            if match and (match.get("product") or {}).get("id") == _own_product_id(item):
                _set_status(conn, iid, "duplicate", "duplicate-check", review=plan,
                            error="موجود على الموقع قبل كده من رفع مباشر — اتشال من ملف الاستيراد منعًا للتكرار")
                held.append((iid, "موجود على الموقع")); continue
            if match and match["level"] == "strong":
                prod = match["product"]; probs = [x for x in match["problems"] if x != "بلا وصف"]
                if probs:
                    _set_status(conn, iid, "repair_needed", "duplicate-check", review=plan,
                                product_id=prod.get("id"), url=f"{SITE}/#/p/{prod.get('id')}",
                                error=_repair_message(probs, gold=True))
                    held.append((iid, "موجود ناقص")); continue
                _set_status(conn, iid, "duplicate", "duplicate-check", review=plan,
                            product_id=prod.get("id"), url=f"{SITE}/#/p/{prod.get('id')}",
                            error="دهب بلا كود صورته مطابقة لمنتج موجود على الموقع — اتشال من ملف الاستيراد منعًا للتكرار")
                held.append((iid, "موجود على الموقع")); continue
            if match and not plan.get("ack_gold_match"):
                plan = dict(plan); prod = match.get("product") or {}
                plan["gold_catalog_match"] = {"level": match["level"], "product_id": prod.get("id"),
                                              "unverified": match.get("unverified") or 0}
                _set_status(conn, iid, "awaiting_review", "manual-review", review=plan,
                            error="دهب بلا كود: تشابه/صور موجود على الموقع ما اتأكدتش — اتشال من ملف الاستيراد ومش هيتعلم مصدّر؛ قارن وعلّم التأكيد في المراجعة قبل التصدير")
                held.append((iid, "دهب غير مؤكد")); continue
    return held

def upload_approved(conn, db_path, site=None, catalog=None):
    """Upload ONLY models the user approved in manual review.
    Skipped/awaiting models are untouched. Failed approved models retry."""
    ensure_schema(conn)
    secrets=load_secrets(db_path); site=site or Site(secrets)
    rows=[dict(r) for r in conn.execute(
        "SELECT i.*,p.website_price,u.review,u.status FROM items i "
        "JOIN picks p ON p.item_id=i.id JOIN upload_items u ON u.item_id=i.id "
        # repair_needed WITH an approved plan retries too: if the site
        # product was completed it becomes duplicate, if it is our own
        # killed-upload leftover it is completed in place. Without a plan
        # it belongs to prep, not upload.
        "WHERE u.status IN ('approved','failed') "
        "OR (u.status='repair_needed' AND u.review IS NOT NULL) "
        "ORDER BY p.created_at,i.id")]
    results={"uploaded":[],"duplicate":[],"failed":[],"repair_needed":[]}
    if not rows: return results
    try:
        cat=catalog if catalog is not None else enrich_catalog_gold_fingerprints(conn, site.catalog())
    except Exception as e:
        for item in rows:
            _set_status(conn,item["id"],"failed","duplicate-check",
                        review=_plan_of(item),error=f"تعذر فحص تكرار الموقع: {type(e).__name__}")
            results["failed"].append((item["id"],"فحص التكرار فشل"))
        return results
    by_code=catalog_by_code(cat); eligible=[]; eligible_codes={}
    for item in rows:
        iid,price=item["id"],item["website_price"]; plan=_plan_of(item)
        if photos_changed(conn,iid,plan):
            _set_status(conn,iid,"held","photos",error="الصور اتغيرت بعد التجهيز — هيتجهز تاني")
            from app.core import queue_job
            queue_job(conn,"ai_upload",{"item_ids":[iid]})
            results["failed"].append((iid,"الصور اتغيرت")); continue
        problems=_final_plan_problems(conn,iid,plan,price)
        if problems:
            _set_status(conn,iid,"awaiting_review","manual-review",review=plan,
                        error="؛ ".join(problems))
            results["failed"].append((iid,problems)); continue
        own_leftover=False
        if item.get("code") and normalize_code(item["code"]) in by_code:
            p=by_code[normalize_code(item["code"])]
            if p.get("id") == _own_product_id(item):
                # Our own earlier attempt (killed mid-upload, or finished
                # but the reply was lost): upload_product completes it in
                # place or confirms it complete. Never repair_needed.
                own_leftover=True
            else:
                probs=_catalog_problems(p)
                if probs:
                    _set_status(conn,iid,"repair_needed","duplicate-check",review=plan,
                                product_id=p["id"],url=f"{SITE}/#/p/{p['id']}",
                                error=_repair_message(probs))
                    results["repair_needed"].append((iid,p["id"])); continue
                _set_status(conn,iid,"duplicate","duplicate-check",review=plan,
                            product_id=p["id"],url=f"{SITE}/#/p/{p['id']}",
                            error="موجود على الموقع قبل كده")
                results["duplicate"].append((iid,p["id"])); continue
        if item.get("code") and not own_leftover:
            zv=_zero_variant(item["code"], list(cat)+list(by_code.values()))
            if zv and (plan or {}).get("ack_code_zero_variant") != zv.get("id"):
                plan=dict(plan or {})
                plan["code_zero_variant"]=_zero_variant_flag(item["code"], zv)
                plan.pop("ack_code_zero_variant",None)
                warn=_zero_variant_warning(item["code"], zv)
                plan["warnings"]=list(dict.fromkeys((plan.get("warnings") or [])+[warn]))
                _set_status(conn,iid,"awaiting_review","manual-review",review=plan,error=warn)
                results["failed"].append((iid,"zero-variant")); continue
        photo_rows=[dict(x) for x in conn.execute(
            "SELECT * FROM photos WHERE item_id=? ORDER BY msg_id",(iid,))]
        full=[ph.get("full_path") for ph in photo_rows]
        # Originals are fetched only now: after approval + upload order,
        # for the exact approved photo indexes/message ids, in order.
        _sel_idx=[]
        for _c in (plan or {}).get("colors") or []:
            _sel_idx += [int(x) for x in (_c.get("photo_indexes") or
                          ([_c["photo_index"]] if _c.get("photo_index") else []))]
        _sel_rows=[photo_rows[i-1] for i in _sel_idx if 1 <= i <= len(photo_rows)]
        if not photo_rows or not _sel_rows or any(
                not is_original_photo(ph.get("full_path"),ph.get("thumb"))
                for ph in _sel_rows):
            from app.core import queue_job
            queue_job(conn,"download_full",
                      {"item_ids":[iid],
                       "photo_msg_ids":[ph["msg_id"] for ph in _sel_rows],
                       "then_upload":True})
            _set_status(conn,iid,"approved","waiting-originals",review=plan,
                        error="معتمد — الصور الأصلية لنفس الصور اللي راجعتها بتنزل دلوقتي، وبعدها الرفع يكمل لوحده")
            results["failed"].append((iid,"waiting-originals")); continue
        if not item.get("code") and (item.get("section")=="gold" or item.get("category")=="gold" or (plan or {}).get("category") in ("gold","watches")):
            match=catalog_gold_match([ph.get("full_path") for ph in _sel_rows], cat)
            if match and (match.get("product") or {}).get("id") == _own_product_id(item):
                match=None  # our own killed-upload leftover: complete it, don't block on itself
                own_leftover=True
            if match and match["level"]=="strong":
                prod=match["product"]; probs=[x for x in match["problems"] if x!="بلا وصف"]
                if probs:
                    _set_status(conn,iid,"repair_needed","duplicate-check",review=plan,product_id=prod.get("id"),
                                url=f"{SITE}/#/p/{prod.get('id')}",error=_repair_message(probs, gold=True))
                    results["repair_needed"].append((iid,prod.get("id"))); continue
                _set_status(conn,iid,"duplicate","duplicate-check",review=plan,product_id=prod.get("id"),
                            url=f"{SITE}/#/p/{prod.get('id')}",error="دهب بلا كود صورته مطابقة لمنتج موجود على الموقع — محجوب منعًا للتكرار")
                results["duplicate"].append((iid,"gold-catalog")); continue
            if match and not (plan or {}).get("ack_gold_match"):
                plan=dict(plan or {}); prod=match.get("product") or {}
                plan["gold_catalog_match"]={"level":match["level"],"product_id":prod.get("id"),"unverified":match.get("unverified") or 0}
                _set_status(conn,iid,"awaiting_review","manual-review",review=plan,
                            error="دهب بلا كود: تشابه/صور موجود على الموقع ما اتأكدتش — قارن وعلّم التأكيد في المراجعة قبل الرفع")
                results["failed"].append((iid,"gold-catalog-unconfirmed")); continue
        _exp=conn.execute("SELECT product_id FROM export_state WHERE item_id=? AND status='exported'",(iid,)).fetchone()
        if _exp and not own_leftover:
            # Exported = a file was generated; whether it was imported is
            # the user's knowledge, not ours. If the exported product is
            # already in the catalog it plainly was imported. Otherwise
            # block with an explicit recovery path (release button on the
            # upload-status page) instead of stranding the item forever.
            if _exp["product_id"] and any(isinstance(x,dict) and x.get("id")==_exp["product_id"] for x in cat):
                _set_status(conn,iid,"duplicate","exported",review=plan,
                            product_id=_exp["product_id"],url=f"{SITE}/#/p/{_exp['product_id']}",
                            error="اتصدّر واتستورد قبل كده وموجود على الموقع — مش هيترفع نسخة تانية")
            else:
                _set_status(conn,iid,"duplicate","exported",review=plan,
                            error="اتصدّر قبل كده في ملف استيراد ومش ظاهر في كتالوج الموقع — الرفع المباشر محجوب منعًا للتكرار. لو الاستيراد اترفض فعلًا ومش هتستورد الملف ده، دوس «الاستيراد اترفض — رجّعه للمراجعة» في صفحة حالة الرفع، وبعدها راجعه واعتمده وارفعه؛ لو لسه هتستورد الملف سيبه زي ما هو")
            results["duplicate"].append((iid,"exported")); continue
        # Batch leading-zero duplicate gate before the one ZIP is built.
        if item.get("code") and len(_code_stripped(item["code"]))>=3:
            prev=eligible_codes.get(_code_stripped(item["code"]))
            if prev and prev[0]!=iid and normalize_code(prev[1])!=normalize_code(item["code"]) and (plan or {}).get("ack_code_zero_variant") != f"batch:{prev[0]}":
                plan=dict(plan or {});plan["code_zero_variant"]={"item_code":item["code"],"existing_code":prev[1],"product_id":f"batch:{prev[0]}"}
                warn=_zero_variant_warning(item["code"],{"code":prev[1]})
                plan["warnings"]=list(dict.fromkeys((plan.get("warnings") or [])+[warn]))
                _set_status(conn,iid,"awaiting_review","manual-review",review=plan,error=warn)
                results["failed"].append((iid,"batch-zero-variant"));continue
            eligible_codes.setdefault(_code_stripped(item["code"]),(iid,item["code"]))
        eligible.append(item)
    if not eligible:
        return results
    # ONE archive for the whole approved batch. It is not marked exported
    # until import succeeds, so failure/retry uses the same deterministic
    # product IDs and cannot duplicate.
    zip_path=Path(db_path).parent/"approved-upload.zip";zip_path.parent.mkdir(parents=True,exist_ok=True)
    try:
        archive=export_archive(conn,zip_path,catalog=cat,item_ids=[x["id"] for x in eligible],mark_exported=False)
    except Exception as e:
        for item in eligible:
            _set_status(conn,item["id"],"failed","archive",review=_plan_of(item),error=f"تعذر تجهيز ملف الرفع الواحد: {type(e).__name__}: {e}"[:300])
            results["failed"].append((item["id"],"archive"))
        return results
    entries=archive.get("entries") or []; entry_by_item={e["item_id"]:e for e in entries}
    for item in eligible:
        if item["id"] not in entry_by_item:
            row=conn.execute("SELECT status FROM upload_items WHERE item_id=?",(item["id"],)).fetchone()
            if row and row[0] in ("approved","failed","repair_needed"):
                _set_status(conn,item["id"],"failed","archive-gate",review=_plan_of(item),error="اتشال من ملف الرفع الواحد بسبب بوابة أمان — راجع السبب في المراجعة/حالة الرفع")
            results["failed"].append((item["id"],"archive-gate"))
    if not entries:
        return results
    now=datetime.now(timezone.utc).isoformat(); import_entries=[]
    for entry in entries:
        iid=entry["item_id"];fp=entry["fingerprint"]
        res=conn.execute("SELECT item_id FROM upload_reservations WHERE reservation_key=?",(fp,)).fetchone()
        if res and int(res[0] or -1)!=iid:
            _set_status(conn,iid,"duplicate","reservation",review=entry.get("plan"),error="محجوز/مرفوع قبل كده بنفس بصمة المصدر")
            results["duplicate"].append((iid,"reservation"));continue
        if not res:
            conn.execute("INSERT INTO upload_reservations(reservation_key,item_id,status,created_at,updated_at) VALUES(?,?,'reserved',?,?)",(fp,iid,now,now))
        _set_status(conn,iid,"approved","بيترفع دلوقتي بملف واحد",review=entry.get("plan"),error="")
        import_entries.append(entry)
    conn.commit()
    if not import_entries:
        return results
    try:
        imported=site.import_archive(zip_path,import_entries) if hasattr(site,"import_archive") else import_archive(site,zip_path,import_entries)
    except Exception as e:
        imported={"successes":[],"failures":[{"item_id":x["item_id"],"error":f"{type(e).__name__}: {e}"[:300]} for x in import_entries]}
    entry_by_item={e["item_id"]:e for e in import_entries}
    for ok in imported.get("successes") or []:
        iid=ok.get("item_id");entry=entry_by_item.get(iid) or {};plan=entry.get("plan");item=entry.get("item") or {}
        conn.execute("UPDATE upload_reservations SET status='uploaded',product_id=?,updated_at=?,evidence=? WHERE reservation_key=?",
                     (ok.get("product_id"),datetime.now(timezone.utc).isoformat(),ok.get("url"),entry.get("fingerprint")))
        conn.execute("INSERT OR REPLACE INTO export_state(item_id,product_id,fingerprint,exported_at,archive_id,status) VALUES(?,?,?,?,?,'exported')",
                     (iid,ok.get("product_id"),entry.get("fingerprint"),datetime.now(timezone.utc).isoformat(),archive.get("archive_id")))
        conn.commit()
        _set_status(conn,iid,"duplicate" if ok.get("existed") else "uploaded","done",review=plan,
                    product_id=ok.get("product_id"),url=ok.get("url"),error="كان مرفوع قبل كده" if ok.get("existed") else "")
        results["duplicate" if ok.get("existed") else "uploaded"].append((iid,ok.get("url")))
    for bad in imported.get("failures") or []:
        iid=bad.get("item_id");entry=entry_by_item.get(iid) or {}
        _set_status(conn,iid,"failed","upload",review=entry.get("plan"),error=str(bad.get("error") or "فشل استيراد ملف الرفع")[:300])
        results["failed"].append((iid,bad.get("error")))
    return results

if __name__ == "__main__":
    import sys
    from app.core import DB_PATH
    conn = db(DB_PATH)
    print(json.dumps(process_picks(conn, DB_PATH), ensure_ascii=False, default=str))
