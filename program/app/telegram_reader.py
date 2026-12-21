"""Live Telegram reader — acct17 ONLY (user rule 14 Dec 2026).
Read-only: never sends, joins, leaves, or marks read. Folders احذية/شنط/دهب only.
On the phone (Termux) the same code uses its own session file; here it reuses
the existing acct17 session via tg.py get_client (session lock prevents
concurrent use, which killed a session on 13 Dec)."""
import asyncio, re, sys
from datetime import timedelta
from app.core import db, ingest, is_ad, parse_details, channel_kind, burn_group_reason, uniform_price_caption, normalize_code, same_code_ignoring_leading_zeros, newest_deficiency_warning

FOLDERS = ("احذية", "شنط", "دهب")
# Telegram-preview sections also need the separate جرد folder: most jard
# channels live there, not in احذية (only 5 of 15 shoes-jard channels do).
PREVIEW_FOLDERS = ("احذية", "شنط", "دهب", "جرد")
EXCLUDE = ("خصم","خصومات","حرق","حرق أسعار","سيل","sale","تصفيات","تصفية","عروض","جرد","مهرجان","تخفيضات","تنزيلات","مذبحة","مذبحه","سعر موحد","المتاح")
def is_main(title): return channel_kind(title)=="main"

MAX_TINY_THUMB_BYTES = 100000  # one cover only; detailed 320px samples can exceed 50KB
MAX_TINY_THUMB_DIM = 320
TARGET_THUMB_DIM = 200  # stored/displayed size chosen by the user

def _photo_sizes(msg):
    photo = getattr(msg, "photo", None)
    if photo is not None and hasattr(photo, "sizes"):
        return photo, list(getattr(photo, "sizes") or [])
    media = getattr(msg, "media", None)
    media_photo = getattr(media, "photo", None)
    if media_photo is not None and hasattr(media_photo, "sizes"):
        return media_photo, list(getattr(media_photo, "sizes") or [])
    # Photo present but no size metadata exposed (old/fake messages):
    # caller asks for 's' explicitly, which can never become the full photo.
    return photo, None

def tiny_thumb_cost(size):
    """Network bytes a selected sample should cost (inline = 0)."""
    if isinstance(size, str):
        return 20000
    data = getattr(size, "bytes", None)
    if data:
        return 0  # stripped/cached bytes already arrived with the message
    declared = getattr(size, "size", None)
    if declared:
        return int(declared)
    sizes = getattr(size, "sizes", None)
    if sizes:
        return int(max(sizes))
    return MAX_TINY_THUMB_BYTES

def tiny_thumb(msg):
    """Cheapest Telegram sample that can become a clear 200px thumb.

    Telegram offers no 200px size. Its usable samples are roughly
    's' (~100px), 'm' (~320px) and a stripped 'i' preview (~40px).
    The stripped preview is what made cards blurry, so it is never
    chosen. Prefer the cheapest sample at least 200px (normally 'm',
    capped at 320px/50KB, then shrunk locally to 200px); if none,
    take the largest sample below 200px (normally 's', kept as-is,
    never upscaled). Inline cached bytes count only when they are
    already a real >=90px sample. 'x'/'y'/full are never chosen."""
    photo, sizes = _photo_sizes(msg)
    if not photo:
        return None
    if sizes is None:
        return "m"  # standard capped sample; never full/-1
    candidates = []
    for sz in sizes:
        typ = str(getattr(sz, "type", "") or "")
        if typ in ("x", "y", "w", "a", "b", "c", "d", "i"):
            continue
        w = int(getattr(sz, "w", 0) or 0); h = int(getattr(sz, "h", 0) or 0)
        dim = max(w, h)
        data = getattr(sz, "bytes", None)
        if data:
            if typ in ("s", "m") and dim >= 90 and len(data) <= MAX_TINY_THUMB_BYTES:
                candidates.append((0, dim, sz))
            continue
        declared = getattr(sz, "size", None)
        if not declared:
            progressive = getattr(sz, "sizes", None) or []
            declared = max(progressive) if progressive else None
        if typ in ("s", "m") and declared and int(declared) <= MAX_TINY_THUMB_BYTES \
                and dim <= MAX_TINY_THUMB_DIM:
            candidates.append((int(declared), dim, sz))
    if not candidates:
        return None
    clear = [c for c in candidates if c[1] >= TARGET_THUMB_DIM]
    if clear:
        return min(clear, key=lambda c: (c[0], c[1]))[2]
    return max(candidates, key=lambda c: (c[1], -c[0]))[2]

def smallest_thumb(msg):
    """Backwards-compatible name: the tiny sample object/'s'/None."""
    return tiny_thumb(msg)

# Photos and their caption are one merchant post, but Telegram splits
# it many ways across channels (audited 14 Dec 2026, not just PRADA):
#  * photos/mini-albums then caption (PRADA: combined photo + several
#    2-photo mini-albums each with its OWN grouped_id + emoji + caption)
#  * caption then photos/mini-albums
#  * caption attached to one album photo, extra photo units after it
#  * album where EACH photo carries its own caption/code
#  * caption split over two texts (code/price, then colours/sizes),
#    jard per-colour size texts after the main caption
#  * emoji/ad/divider messages interleaved; ad photo with a price
#  * text-only caption (sold out / no photo) before the next model
#  * sync window starting/ending mid-model (photos in one sync,
#    caption in the next; caption at the window edge)
# The old rule "a photoless caption collects the following photos"
# made every photoless caption STEAL the next model's photos
# (z1348 showed s2243's clog). Nearest-caption-in-time ALSO steals:
# bulk posters (DoraForBags, 14 Dec 2026) drop the next album ~1s
# after the previous caption, then take ~30s to type its caption —
# so the album is nearer the WRONG caption and prices shift one
# model. Root rule now: the channel's consistent direction, read
# from the photos/caption alternation itself, decides runs between
# captions; timing only breaks ties in genuinely mixed batches.
# Anything beyond CAPTION_WINDOW or across a divider is left
# unassigned — a missing photo is safe, a wrong photo is not.
CAPTION_WINDOW = timedelta(minutes=30)
_DIVIDER_WORDS = ("كولكشن", "كوليكشن", "كوليشكن", "كوليشين", "collection", "fashion", "فاشون", "ابتداء من هنا", "ابتداءً من هنا", "من اول هنا", "من أول هنا", "جديد من هنا", "تشكيلة جديدة", "تشكيله جديده", "وصل حديثا", "وصل حديثًا", "بداية العرض", "من هنا الجديد")
_AD_HINTS = ("لينك", "للحجز", "عنوان", "الفاتورة", "الفاتوره",
             "استفسار", "وكلاء", "اجازه", "إجازة", "ارقام الحجز")

def _is_divider(text):
    low = (text or "").lower()
    d = parse_details(text or "")
    return (not d["code"] and not d["price"]
            and any(w in low for w in _DIVIDER_WORDS))

def _is_continuation(text):
    """Colours/sizes-only text: the second half of a split caption,
    never a model of its own (it used to steal the next photos)."""
    from app.core import COLORS, norm
    t = norm(text or "")
    d = parse_details(t)
    if d["code"] or d["price"]:
        return False
    low = t.lower()
    for c in COLORS:
        low = low.replace(c, " ")
    low = re.sub(r"(مقاس|مقاسات|size|متاح|الالوان|الألوان|الوان|ألوان)", " ", low)
    words = [w for w in re.findall(r"[^\W\d_]{3,}", low)]
    has_sizes = bool(re.search(r"\b(3\d|4[0-5])(?:[.,٫،]5(?!\d))?\b", t))
    has_colour = any(c in t.lower() for c in COLORS)
    return (has_sizes or has_colour) and len(words) <= 2

def _is_after_discount_note(text):
    """Standalone «السعر بعد الخصم 400» message (bags-jard pattern):
    the current price of the model whose caption came just before it,
    never a model of its own."""
    return bool(re.fullmatch(
        r"\s*(?:السعر\s*)?بعد\s*الخصم\s*[.:;#=]*\s*\d[\d,]*\s*(?:جنيه|ج)?\s*[^\w]*",
        text or ""))

def _is_emoji_photo_caption(text):
    """Photo whose whole caption is emoji / a short Latin brand shout
    («🤩❤️❤️», «PRADA🚀🔥», «✨» — the BARBIE jard+discount pattern).
    It is a model photo, not an ad banner: dropping it left real
    models with zero photos (83 live photo-count diffs). Arabic ad
    text, digits, links and booking hints still count as ads."""
    t = (text or "").strip()
    if not t or len(t) > 40:
        return False
    if re.search(r"\d|https?://|t\.me/|wa\.me/", t):
        return False
    if re.search(r"[؀-ۿ]", t):  # Arabic letters: real words, judge as ad/caption
        return False
    low = t.lower()
    if any(w in low for w in _AD_HINTS):
        return False
    words = re.findall(r"[A-Za-z]{2,}", t)
    return len(words) <= 3

def _is_caption(text, section=None):
    """A real model caption, not emoji/divider/ad/continuation."""
    if not text or _is_divider(text) or _is_continuation(text):
        return False
    d = parse_details(text)
    if d["code"]:
        return True
    low = text.lower()
    if d["price"]:
        # A priced model caption stays a caption even when it carries
        # booking phones/hints (Kamba/Mido gold: rejecting it swallowed
        # its photos into the next model). Section-aware ad check.
        if any(w in low for w in _AD_HINTS) and is_ad(text, section=section):
            return False
        return True
    if not is_ad(text, section=section):
        return True
    return bool(re.search(r"\d", text) and re.search(r"[^\W\d_]{3,}", text)
                and not any(w in low for w in _AD_HINTS))

def _reply_to(m):
    rid = getattr(m, "reply_to_msg_id", None)
    if rid:
        return rid
    rt = getattr(m, "reply_to", None)
    return getattr(rt, "reply_to_msg_id", None) if rt else None

def _median(v):
    v = sorted(v); n = len(v)
    return None if not n else (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2)

def gap_direction(events):
    """Which side of its caption do a model's photos sit on? Look at the TIME GAP between each caption and the
    photo run right before / right after it. Photos-first channels: the run before is seconds away, the run
    after is a different model. Medians over many captions are robust to some bulk posting.
    Returns ("pf"|"cf"|None, how_many_captions_measured). None = not clearly one way."""
    gp, gn = [], []
    for k, (kind, payload) in enumerate(events):
        if kind != "caption" or payload.get("_when") is None: continue
        before = events[k - 1] if k > 0 and events[k - 1][0] == "photos" else None
        after = events[k + 1] if k + 1 < len(events) and events[k + 1][0] == "photos" else None
        if not (before and after): continue
        d_before = getattr(before[1][-1], "date", None); d_after = getattr(after[1][0], "date", None)
        if d_before is None or d_after is None: continue
        gp.append(abs((payload["_when"] - d_before).total_seconds()))
        gn.append(abs((d_after - payload["_when"]).total_seconds()))
    if len(gp) < 10: return None, len(gp)
    mp, mn = _median(gp), _median(gn)
    if mn >= 3 * max(mp, 1): return "pf", len(gp)
    if mp >= 3 * max(mn, 1): return "cf", len(gp)
    return None, len(gp)

NEAR_SEC, FAR_SEC, FAR_RATIO = 15, 90, 6

def _near_far(near, far):
    """True when one neighbouring caption is seconds away and the other is clearly minutes away."""
    return (near is not None and far is not None and near <= NEAR_SEC and far > FAR_SEC and near * FAR_RATIO < far)

def group_messages(msgs, prior_direction=None, info=None, section=None, channel_name=None):
    """Group one channel's messages into models (caption + photos).

    See the pattern audit above. Reply links are honoured first;
    then each photo run goes to its nearer caption; edge runs use
    the direction inferred from the whole batch (photos-first is
    the proven digest default when evidence ties)."""
    msgs = sorted(msgs, key=lambda m: m.id)
    by_id = {m.id: m for m in msgs}
    # Collapse each grouped_id album into one unit, keep singles.
    # An album whose photos carry >=2 distinct codes is several
    # models in one album: split it per photo.
    units, albums = [], {}
    for m in msgs:
        gid = getattr(m, "grouped_id", None)
        if gid:
            albums.setdefault(gid, []).append(m)
        elif (getattr(m, "message", "") or "").strip() or getattr(m, "photo", None):
            units.append([m])
    for gid, ms in albums.items():
        ms = sorted(ms, key=lambda x: x.id)
        cap_idx = [i for i, m in enumerate(ms)
                   if (m.message or "").strip() and _is_caption(m.message.strip(), section)]
        if len(cap_idx) >= 2:
            # One album, several caption-bearing photos = several models
            # (Kamba gold pairs), with or without codes. Caption on the
            # last photo of each pair -> segments end at the caption;
            # caption first -> segments start at the caption.
            if cap_idx[0] > 0:
                start = 0
                for ci in cap_idx:
                    units.append(ms[start:ci + 1]); start = ci + 1
                if start < len(ms) and units:
                    units[-1] = units[-1] + ms[start:]  # album tail: last model, never dropped
            else:
                for j, ci in enumerate(cap_idx):
                    end = cap_idx[j + 1] if j + 1 < len(cap_idx) else len(ms)
                    units.append(ms[ci:end])
        else:
            units.append(ms)
    units.sort(key=lambda ms: ms[0].id)

    # Classify units into an event stream.
    # event: ("caption", model) ("photos", [msgs]) ("divider", None)
    events, models = [], []
    pending_cont = []  # continuation text waiting for its caption
    for ms in units:
        texts = [m for m in ms if (m.message or "").strip()]
        photos = [m for m in ms if getattr(m, "photo", None)]
        caption = next((m for m in texts if _is_caption(m.message.strip(), section)), None)
        conts = [m for m in texts if m is not caption
                 and _is_continuation(m.message.strip())]
        if (not photos and texts and _is_after_discount_note(texts[0].message)
                and events and events[-1][0] == "caption"):
            # «السعر بعد الخصم X» right after its caption (bags-jard):
            # merge into that model so its price becomes X. A note
            # after a photo unit instead captions that photo (live
            # 30276/30277), so it falls through as its own caption.
            prev = events[-1][1]
            when = getattr(texts[0], "date", None)
            if (when is None or prev["_when"] is None
                    or timedelta(0) <= when - prev["_when"] <= CAPTION_WINDOW):
                prev["text"] += "\n" + texts[0].message.strip()
                prev["_when"] = when or prev["_when"]
                continue
        if caption is not None:
            text = caption.message.strip()
            extra = [c.message.strip() for c in pending_cont + conts]
            if extra:
                text = text + "\n" + "\n".join(extra)
            pending_cont = []
            model = {"msg_id": caption.id, "text": text,
                     "photo_count": 0, "grouped_id": None,
                     "thumb_msg_id": None, "photo_msg_ids": [],
                     "date": getattr(caption, "date", None),
                     "caption_date": getattr(caption, "date", None),
                     "_own": list(photos), "_initial_own": len(photos), "grouping_warning": None, "photo_reasons": {p.id: "كابشن على الصورة/نفس الألبوم" for p in photos},
                     "_caption_msg": caption,
                     "_when": getattr(caption, "date", None)}
            models.append(model)
            events.append(("caption", model))
            continue
        if texts and _is_divider(texts[0].message):
            pending_cont = []
            events.append(("divider", None))
            continue
        if conts and not photos:
            # Split caption: attach to the previous model when it is
            # the nearest caption behind, else hold for the next one.
            prev = models[-1] if models else None
            when = getattr(conts[0], "date", None)
            if prev is not None and not any(e[0] == "photos" for e in
                    events[events.index(("caption", prev)) + 1:]) \
                    and (when is None or prev["_when"] is None
                         or timedelta(0) <= when - prev["_when"] <= CAPTION_WINDOW):
                prev["text"] += "\n" + "\n".join(c.message.strip() for c in conts)
                prev["_when"] = when or prev["_when"]
            else:
                pending_cont.extend(conts)
            continue
        if not photos:
            if texts and re.search(r"[^\W\d_]{3,}", texts[0].message or "") and not parse_details(texts[0].message or "")["price"]:
                events.append(("divider", None))  # ad/divider boundary: photos never cross it
            continue
        if len(photos) == 1 and texts and is_ad(texts[0].message, section=section) \
                and not _is_caption(texts[0].message, section) \
                and not _is_emoji_photo_caption(texts[0].message):
            continue  # lone ad banner photo: not a model photo (emoji-caption photos stay)
        events.append(("photos", photos))

    # Reply links beat timing: caption replies to its photo, or a
    # photo replies to its caption.
    claimed = set()
    for model in models:
        rid = _reply_to(model["_caption_msg"])
        target = by_id.get(rid) if rid else None
        if target is not None and getattr(target, "photo", None):
            mates = [m for m in msgs
                     if getattr(m, "grouped_id", None)
                     and m.grouped_id == getattr(target, "grouped_id", None)
                     and getattr(m, "photo", None)] or [target]
            for p in mates:
                if p.id not in claimed:
                    claimed.add(p.id); model["_own"].append(p); model["photo_reasons"][p.id]="رد صريح"
    caption_ids = {m["msg_id"]: m for m in models}
    for kind, payload in events:
        if kind != "photos":
            continue
        for p in payload:
            rid = _reply_to(p)
            if rid in caption_ids and p.id not in claimed:
                claimed.add(p.id); caption_ids[rid]["_own"].append(p); caption_ids[rid]["photo_reasons"][p.id]="رد صريح"

    # Infer channel direction from caption/photo-run adjacency ONLY.
    # Alternating P C P C is photos-first and C P C P is caption-first
    # however fast the merchant posts; gap sizes must NOT override
    # this (bulk posting makes the next album nearer the previous
    # caption than its own — DoraForBags price shift). A tie means a
    # genuinely mixed/truncated batch: direction stays None and
    # timing decides run by run.
    sig = [e for e in events if e[0] in ("caption", "photos")]
    pf = cf = 0
    for (k1, _), (k2, _) in zip(sig, sig[1:]):
        if k1 == "photos" and k2 == "caption":
            pf += 1
        elif k1 == "caption" and k2 == "photos":
            cf += 1
    direction = "pf" if pf > cf else "cf" if cf > pf else None
    # pf-vs-cf counting is only a +-1 edge effect for strictly alternating posts, and a small incremental batch
    # (last few posts + the new ones) often starts or ends mid-model, which flips it. So: clear time-gap
    # evidence wins; otherwise a small batch trusts what this channel showed in bigger batches.
    gap_dir, gap_n = gap_direction(events)
    if gap_dir:
        direction = gap_dir
    elif prior_direction in ("pf", "cf") and len(models) < 6:
        direction = prior_direction
    if info is not None:
        info["direction"] = direction; info["gap_direction"] = gap_dir; info["gap_n"] = gap_n

    def gap(a, b):
        if a is None or b is None:
            return None
        return abs((a - b).total_seconds())

    # Assign each photo unit (single or mini-album) to a caption.
    # Per-unit, not per-run: consecutive units can belong to two
    # models (caption-first model, then photos-first next model).
    for idx, (kind, payload) in enumerate(events):
        if kind != "photos":
            continue
        run = [p for p in payload if p.id not in claimed]
        if not run:
            continue
        prev = nxt = None
        for k in range(idx - 1, -1, -1):
            if events[k][0] == "divider":
                break
            if events[k][0] == "caption":
                prev = events[k][1]; break
        for k in range(idx + 1, len(events)):
            if events[k][0] == "divider":
                break
            if events[k][0] == "caption":
                nxt = events[k][1]; break
        run_start = getattr(run[0], "date", None)
        run_end = getattr(run[-1], "date", None)
        g_prev = gap(run_start, prev["_when"]) if prev else None
        g_next = gap(run_end, nxt["_when"]) if nxt else None
        win = CAPTION_WINDOW.total_seconds()
        target = None
        # Two captions in a row then one photo run: ownership is genuinely
        # ambiguous. Hold it instead of guessing the second caption.
        prev_idx = next((k for k in range(idx-1,-1,-1) if events[k][0]=="caption"), None)
        if prev is not None and nxt is None and prev_idx is not None and prev_idx>0 and events[prev_idx-1][0]=="caption":
            prev["grouping_warning"]="تجميع غامض: كابشنان ثم صورة — الصورة محجوبة للمراجعة"
            continue
        if prev is not None and nxt is not None and direction is None and g_prev is not None and g_next is not None and min(g_prev,g_next)>300 and abs(g_prev-g_next)<600:
            prev["grouping_warning"]="تجميع غامض: الصور بين كابشنين بلا اتجاه معروف — محجوبة"
            nxt["grouping_warning"]="تجميع غامض: الصور بين كابشنين بلا اتجاه معروف — محجوبة"
            continue
        if prev is not None and nxt is not None:
            if prev["_own"] and not prev["_initial_own"] and direction != "cf":
                # A text caption that already received its photos
                # from before it is complete; following photos are
                # the next model's, however near they start.
                target = nxt if (g_next is None or g_next <= win) else None
            elif direction == "pf":
                # Photos-first channel: this run precedes its caption,
                # even when it starts 1s after the previous caption
                # and its own caption is typed 30s later.
                # EXCEPT a mixed post: photos seconds after a caption that has none yet, while the next
                # caption is minutes away, are that caption's own (caption-first model inside a pf channel).
                if not prev["_own"] and _near_far(g_prev, g_next):
                    target = prev
                else:
                    target = nxt if (g_next is None or g_next <= win) else None
            elif direction == "cf":
                if _near_far(g_next, g_prev):      # mirror: a photos-first model inside a caption-first channel
                    target = nxt
                else:
                    target = prev if (g_prev is None or g_prev <= win) else None
            elif g_prev is not None and g_next is not None:
                if min(g_prev, g_next) <= win:
                    target = prev if g_prev <= g_next else nxt
            else:
                target = nxt  # no dates, mixed batch: proven default
        elif nxt is not None:
            # Before the first caption: photos-first channels own it;
            # caption-first means a truncated previous model — drop
            # rather than misassign.
            if direction != "cf" and (g_next is None or g_next <= win):
                target = nxt
        elif prev is not None:
            # After the last caption: only caption-first channels own
            # it; photos-first means the next caption has not arrived
            # yet — the next sync's overlap regroups it then.
            if direction == "cf" and (g_prev is None or g_prev <= win):
                target = prev
        if target is not None:
            target["_own"].extend(run)
            for p in run: target["photo_reasons"][p.id]="ألبوم/تجاور مباشر باتجاه القناة"
            claimed.update(p.id for p in run)

    for model in models:
        seen, uniq = set(), []
        for p in sorted(model.pop("_own"), key=lambda p: p.id):
            if p.id not in seen:
                seen.add(p.id); uniq.append(p)
        model.pop("_caption_msg"); model.pop("_when"); model.pop("_initial_own")
        gids = {getattr(p, "grouped_id", None) for p in uniq}
        model["photo_msg_ids"] = [p.id for p in uniq]
        model["photo_count"] = len(uniq)
        model["grouped_id"] = gids.pop() if len(gids) == 1 else None
        model["thumb_msg_id"] = uniq[0].id if uniq else None
        if uniq and getattr(uniq[0], "date", None):
            model["date"] = uniq[0].date
        burn=burn_group_reason(model["text"], model["photo_count"], section, channel_name)
        if burn:
            model["burn_alert"]=True
            model["grouping_warning"]=burn
        elif uniform_price_caption(model["text"] or ""):
            model["grouping_warning"]="مجموعة سعر موحد: تفكيك صورة صورة وكود مطبوع قبل أي عرض/رفع"
    # Duplicate code inside one batch: exactly ONE selectable item. User
    # rule: the NEWEST copy is the selectable primary and older copies are
    # blocked, even when an older copy is more complete; a deficiency in
    # the newest copy becomes a visible warning, never a substitution.
    by_code={}
    for model in models:
        _raw=parse_details(model["text"] or "")["code"] or ""
        if re.fullmatch(r'\d+(?:\.\d+)?(?:LE|EGP|ج|جنيه)',_raw,re.I):_raw=""
        code=normalize_code(_raw)
        if code:by_code.setdefault(code,[]).append(model)
    for code,group in by_code.items():
        if len(group)<2:continue
        primary=max(group,key=lambda m:int(m["msg_id"]))
        older=[m for m in group if m is not primary]
        warn=newest_deficiency_warning(parse_details(primary["text"] or "")["price"],
            primary.get("photo_count"),
            [parse_details(m["text"] or "")["price"] for m in older],
            [m.get("photo_count") for m in older])
        if warn and not primary.get("grouping_warning"):primary["grouping_warning"]=warn
        for model in older:
            model["duplicate_of"]=primary["msg_id"]
            model["grouping_warning"]=f"تكرار كود — دي نسخة أقدم محجوبة صراحة، أحدث نسخة هي القابلة للاختيار (رسالة {primary['msg_id']})"
    # Dropped leading zero inside one batch: warn on both, merge neither.
    coded=[(normalize_code(parse_details(m["text"] or "")["code"]),m) for m in models]
    for i,(code_a,model_a) in enumerate(coded):
        for code_b,model_b in coded[i+1:]:
            if same_code_ignoring_leading_zeros(code_a,code_b):
                warn=(f"تحذير صفر بادئ: كود {code_a} وكود {code_b} في نفس الدفعة "
                      "بفرق صفر بادئ بس — ممكن يكونوا نفس الموديل، اتأكد بنفسك")
                for m in (model_a,model_b):
                    if not m.get("grouping_warning"):m["grouping_warning"]=warn
    return models

async def folder_channels(client, wanted=FOLDERS):
    from telethon.tl.functions.messages import GetDialogFiltersRequest
    res = await client(GetDialogFiltersRequest())
    filters = getattr(res, "filters", res)
    out = {}
    for f in filters:
        title = getattr(getattr(f, "title", None), "text", None) or getattr(f, "title", "")
        if title in wanted:
            ids = []
            for peer in (getattr(f, "include_peers", []) or []):
                cid = getattr(peer, "channel_id", None) or getattr(peer, "chat_id", None)
                if cid: ids.append(cid)
            out[title] = ids
    return out

async def dialog_channel_names(client, wanted_ids=()):
    """One dialogs pass: names for wanted ids + every جرد-named channel
    in ANY folder or none (folder lists alone miss e.g. HAVANA جرد).
    Returns ({id:name} wanted, {id:name} jard)."""
    wanted=set(wanted_ids); names={}; jard={}
    async for d in client.iter_dialogs():
        name=d.name or getattr(d.entity,"title","") or ""
        eid=getattr(d.entity,"id",None)
        if eid in wanted: names[eid]=name
        if "جرد" in name and getattr(d,"is_channel",False): jard[eid]=name
    return names,jard

async def resolve_entities(client, ids):
    """Fresh session has empty entity cache: bare channel_id -> ValueError.
    Populate cache from dialogs first, return {id: entity}."""
    wanted=set(ids); out={}
    async for d in client.iter_dialogs():
        eid=getattr(d.entity,"id",None)
        if eid in wanted: out[eid]=d.entity
        if len(out)==len(wanted): break
    return out

async def read_channel(client, conn, channel_id, folder, limit=20, min_id=0):
    ent = await client.get_entity(channel_id)
    name = getattr(ent, "title", str(channel_id))
    conn.execute("INSERT OR IGNORE INTO channels(id,name,folder) VALUES(?,?,?)", (channel_id, name, folder)); conn.commit()
    msgs = [m async for m in client.iter_messages(ent, limit=limit, min_id=min_id)]
    new = 0
    from app.core import channel_section
    for model in group_messages(list(reversed(msgs)), section=channel_section(folder, name), channel_name=name):
        if model["text"] and ingest(conn, channel_id, model["msg_id"], model["text"], folder,
                                     model["photo_count"], model["grouped_id"],
                                     section=channel_section(folder, name),
                                     grouping_warning=model.get("grouping_warning"),
                                     photo_reasons=model.get("photo_reasons"),
                                     duplicate_of=model.get("duplicate_of"), channel_name=name):
            new += 1
    return {"channel": name, "folder": folder, "read": len(msgs), "new_models": new}

async def live_test(db_path=":memory:", per_folder_channels=1, limit=10):
    from app.tg_client import get_client
    client = get_client()
    await client.connect()
    try:
        assert await client.is_user_authorized(), "acct17 session not authorized"
        folders = await folder_channels(client)
        conn = db(db_path); results = []
        for folder in FOLDERS:
            for cid in folders.get(folder, [])[:per_folder_channels]:
                results.append(await read_channel(client, conn, cid, folder, limit=limit))
        counts = {r[0]: r[1] for r in conn.execute("SELECT category,count(*) FROM items GROUP BY category")}
        return {"folders": {k: len(v) for k, v in folders.items()}, "channels": results, "items_by_category": counts}
    finally:
        await client.disconnect()



async def dialog_scan(client, wanted_ids=(), tops=None):
    """ONE dialogs pass: names + every جرد channel + entities.
    (Was two full passes over ~500 dialogs every sync — slow.)"""
    wanted=set(wanted_ids); names={}; jard={}; entities={}
    async for d in client.iter_dialogs():
        name=d.name or getattr(d.entity,"title","") or ""
        eid=getattr(d.entity,"id",None)
        if eid in wanted: names[eid]=name
        # Keep every channel entity: the global missing-thumb repair
        # must reach channels outside this sync's chosen set too,
        # without a second dialogs pass or manual per-channel updates.
        if eid is not None and getattr(d,"is_channel",False):
            entities.setdefault(eid,d.entity)
            if tops is not None:
                tops[eid]=int(getattr(getattr(d,"message",None),"id",0) or 0)
        if "جرد" in name and getattr(d,"is_channel",False):
            jard[eid]=name
    return names,jard,entities


def tiny_thumb_options(msg):
    """Preferred clear sample first, then the other capped sample.

    A detailed 'm' can fail validation after download; falling back to
    's' for that same photo is far better than a blank card.  Never
    returns x/y/full or the blurry stripped preview.
    """
    photo, sizes = _photo_sizes(msg)
    if not photo:
        return []
    if sizes is None:
        return ["m", "s"]
    usable = []
    for sz in sizes:
        typ = str(getattr(sz, "type", "") or "")
        if typ not in ("s", "m"):
            continue
        dim = max(int(getattr(sz, "w", 0) or 0), int(getattr(sz, "h", 0) or 0))
        data = getattr(sz, "bytes", None)
        if data:
            if dim >= 90 and len(data) <= MAX_TINY_THUMB_BYTES:
                usable.append((0, dim, sz))
            continue
        declared = getattr(sz, "size", None)
        if not declared:
            progressive = getattr(sz, "sizes", None) or []
            declared = max(progressive) if progressive else None
        if declared and int(declared) <= MAX_TINY_THUMB_BYTES and dim <= MAX_TINY_THUMB_DIM:
            usable.append((int(declared), dim, sz))
    clear = sorted([c for c in usable if c[1] >= TARGET_THUMB_DIM], key=lambda c: (c[0], c[1]))
    small = sorted([c for c in usable if c[1] < TARGET_THUMB_DIM], key=lambda c: (-c[1], c[0]))
    return [c[2] for c in clear + small]


if __name__ == "__main__":
    if len(sys.argv)>1 and sys.argv[1]=="login":
        from app.tg_client import login; asyncio.run(login())
    else:
        import json
        print(json.dumps(asyncio.run(live_test()), ensure_ascii=False, indent=2))
