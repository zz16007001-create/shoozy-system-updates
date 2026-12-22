import sqlite3, re, json, zipfile, hashlib, uuid
from app.reliability import ensure_reliability_schema, queue_job as _reliable_queue_job, public_product, image_fingerprint, fingerprint_distance
from app.caption_rules import extract_with_profile as _strong_extract, load_profiles as _load_caption_profiles, jeans_colour_written as _jeans_colour_written, double_size_ranges as _double_size_ranges
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE=Path(__file__).resolve().parent.parent
# Absolute: same DB whatever the working directory (same name as before: existing phone data keeps working).
DB_PATH=str(BASE/"data"/"fullpull.db")
SCHEMA="""
CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,name TEXT,folder TEXT,last_msg_id INTEGER DEFAULT 0,kind TEXT,section TEXT,backfill_done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY,channel_id INTEGER,msg_id INTEGER,grouped_id INTEGER,text TEXT,category TEXT,code TEXT,price REAL,photo_count INTEGER DEFAULT 0,status TEXT DEFAULT 'new',price_shop REAL,sizes TEXT,thumb TEXT,posted_at TEXT,section TEXT,UNIQUE(channel_id,msg_id));
CREATE TABLE IF NOT EXISTS picks(item_id INTEGER PRIMARY KEY,website_price REAL,target TEXT DEFAULT 'website',created_at TEXT);
CREATE TABLE IF NOT EXISTS ai_cache(hash TEXT PRIMARY KEY,result TEXT);
CREATE TABLE IF NOT EXISTS photos(item_id INTEGER,msg_id INTEGER,thumb TEXT,full_path TEXT,photo_hash TEXT,PRIMARY KEY(item_id,msg_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,kind TEXT,payload TEXT,status TEXT DEFAULT 'pending',created_at TEXT,error TEXT);
CREATE TABLE IF NOT EXISTS digest_seen(key TEXT PRIMARY KEY,category TEXT,first_seen_at TEXT);
"""
def db(path=":memory:"):
 if path!=":memory:": Path(path).parent.mkdir(parents=True,exist_ok=True)
 c=sqlite3.connect(path,check_same_thread=False,timeout=15);c.row_factory=sqlite3.Row
 if path!=":memory:":
  # UI reads while the background sync writes progress: WAL + wait, never lock the page
  try:c.execute("PRAGMA journal_mode=WAL");c.execute("PRAGMA busy_timeout=15000")
  except Exception:pass
 c.executescript(SCHEMA)
 cols=[r[1] for r in c.execute("PRAGMA table_info(items)")]
 for col,typ in [("price_shop","REAL"),("sizes","TEXT"),("thumb","TEXT"),("posted_at","TEXT"),("section","TEXT"),("photo_hash","TEXT"),("thumb_attempts","INTEGER DEFAULT 0"),("thumb_tried_at","TEXT"),("grouping_warning","TEXT"),("photo_reasons","TEXT"),("block_reason","TEXT"),("duplicate_of_msg_id","INTEGER"),("extraction_status","TEXT"),("extraction_reasons","TEXT"),("color_sizes_json","TEXT"),("written_colors_json","TEXT"),("price_scope","TEXT"),("profile_layer","TEXT")]:
  if col not in cols:c.execute(f"ALTER TABLE items ADD COLUMN {col} {typ}")
 ccols=[r[1] for r in c.execute("PRAGMA table_info(channels)")]
 for col in ("kind","section"):
  if col not in ccols:c.execute(f"ALTER TABLE channels ADD COLUMN {col} TEXT")
 if "backfill_done" not in ccols:c.execute("ALTER TABLE channels ADD COLUMN backfill_done INTEGER DEFAULT 0")
 pcols=[r[1] for r in c.execute("PRAGMA table_info(picks)")]
 for col,typ in [("target","TEXT DEFAULT 'website'"),("created_at","TEXT")]:  # legacy extra columns, if present, are left untouched
  if col not in pcols:c.execute(f"ALTER TABLE picks ADD COLUMN {col} {typ}")
 ensure_reliability_schema(c)
 c.execute("CREATE INDEX IF NOT EXISTS idx_items_code ON items(code)");c.execute("CREATE INDEX IF NOT EXISTS idx_items_section_date ON items(section,posted_at)");c.execute("CREATE INDEX IF NOT EXISTS idx_photos_hash ON photos(photo_hash)")
 c.commit()
 try:repair_orphan_duplicates(c)
 except Exception:pass
 return c

def connect(path):
 """Light per-request connection (no schema work). The web UI opens one per request:
 a single shared sqlite connection across server threads can corrupt transactions."""
 c=sqlite3.connect(path,check_same_thread=False,timeout=15);c.row_factory=sqlite3.Row
 try:c.execute("PRAGMA busy_timeout=15000")
 except Exception:pass
 return c

def classify(text,folder=""):
 t=text.lower()
 if folder in ("احذية","شنط","دهب"): return {"احذية":"shoes","شنط":"bags","دهب":"gold"}[folder]
 if any(k in t for k in ["شنطة","شنطه","bag","price online"]): return "bags"
 if any(k in t for k in ["سلسلة","خاتم","حلق","اسورة","إسورة","دهب","استانلس"]): return "gold"
 if any(k in t for k in ["مقاس","sizes","art","code"]): return "shoes"
 return "review"

AR=str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹","01234567890123456789")
def norm(t): return (t or "").translate(AR)
def parse(text):
 d=parse_details(text);return d["code"],d["price"]

_CODE_BAD_SUFFIX=("LE","EGP","CM","MM","ML","KG","PCS","PC","EU","FR","US","UK","K","L","G","X")
def _bad_code_candidate(cand,following="",labelled=False):
 """A number with a currency/unit/grade/quantity meaning is not a code,
 even when labelled: كود 100LE, 40CM, 18K, 316L, 12PCS, Art 37-41,
 a labelled phone. Real digit-first codes (3923A, 30SH) stay.
 Exception (22 Dec 2026, measured idx98): an explicitly labelled
 letter-first code «Code : LE9» is a code — the merchant labelled it,
 and the amount form is digit-first («375 LE» / «115LE», still rejected,
 labelled or not). An unlabelled LE100 stays rejected as an amount."""
 c=re.sub(r'\s+','',cand or '').upper(); f=(following or '').lstrip()
 if (following or '')[:1].isdigit():return True
 if re.fullmatch(r'01[0125]\d{8}',c):return True
 if re.match(r'(?:LE|EGP)\d',c) and not (labelled and re.fullmatch(r'(?:LE|EGP)\d{1,7}',c)):return True
 m=re.fullmatch(r'\d+(?:\.\d+)?([A-Z]{1,3})',c)
 if m and m.group(1) in _CODE_BAD_SUFFIX:return True
 if re.match(r'(?:LE|EGP|CM|MM|ML|KG|PCS|PC|EU|FR|US|UK)(?![A-Za-z])',f,re.I):return True
 if re.match(r'-\s*(?:3\d|4[0-5])(?!\d)',f) and re.fullmatch(r'(?:3\d|4[0-5])',c):return True
 return False
def _parse_details_core(text):
 t=norm(text or ""); low=t.lower().replace('ـ','')
 # Codes: confirmed keyword spellings, punctuation, hash, bare leading-zero.
 # Live forms that used to fall through (50 units, 20 Dec replay):
 # "code..Al502", "code ; B550", "رقم الموديل: FC-14", "Code 2083"
 # (year-shaped but explicitly labelled), "BG-7"/"soo-1" (hyphen +
 # single digit) and multi-segment "bags-tak-198". The code is kept
 # exactly as written — hyphens and a leading zero included;
 # normalize_code() is what matching compares. An explicit label
 # makes a year-shaped number a code; a bare year never is one, and
 # the labelled span is removed below so it can never become a price.
 _CODE_TOKEN=(r'[A-Za-z]+(?:-[A-Za-z0-9]+)+'      # FC-14, BG-7, bags-tak-198
              r'|[A-Za-z]{1,6}\d{1,9}'            # Al502, D78, K5
              r'|[A-Za-z]{1,3}\s\d{2,7}'          # Z 100 (short prefix only)
              r'|\d{1,9}[A-Za-z]{1,4}'            # 30SH, 3923A (digit-first)
              r'|\d{1,7}-[A-Za-z0-9]{1,4}'          # 5661-39, 111-6, 1-901, 8-SG
              r'|\d{2,12}')                       # 2083, 014154 (full, never truncated)
 code=None; code_m=None
 patterns=[
  r'(?<![A-Za-z])(?:art|coda|code|كود\s*الموديل|رقم\s*الموديل|الكود|كود)\b\s*[.:;#\-–—]*\s*\(?\s*('+_CODE_TOKEN+r')\)?(?![A-Za-z0-9])',
  r'#\s*([A-Za-z]+(?:-[A-Za-z0-9]+)+|[A-Za-z]+\d{2,7}|\d{4,7})\b',
 ]
 for pat_i,pat in enumerate(patterns):
  code_m=re.search(pat,t,re.I)
  if code_m:
   cand=code_m.group(1).replace(" ","")
   if not re.search(r'\d',cand): code_m=None; continue
   # An amount/unit/grade/quantity is never a code (115LE, 40CM);
   # a labelled letter-first LE9 is a code (see _bad_code_candidate).
   if _bad_code_candidate(cand,t[code_m.end():code_m.end()+12],labelled=(pat_i==0)): code_m=None; continue
   if re.fullmatch(r'(?:3\d|4[0-5])-(?:3\d|4[0-5])',cand): code_m=None; continue  # size range
   if pat_i and cand.isdigit(): code_m=None; continue  # #3750 hashtag number
   # Hash-only year stays a year; a labelled code may look like one.
   if pat_i and re.fullmatch(r'(?:19|20)\d{2}',cand): code_m=None; continue
   code=cand; break
 if not code:
  # Bare code only as its own line, never a year/size/price.
  for line in t.splitlines():
   m=re.fullmatch(r'\s*([A-Za-z]+(?:-[A-Za-z0-9]+)+|[A-Za-z]{1,5}\d{2,9}|\d{1,9}[A-Za-z]{1,4}|0\d{3,7})\s*[^A-Za-z0-9\u0600-\u06FF]*\s*',line)
   if m and re.search(r'\d',m.group(1)) and not re.fullmatch(r'(?:19|20)\d{2}',m.group(1)) and not _bad_code_candidate(m.group(1)) \
      and not re.fullmatch(r'01[0125]\d{8}',m.group(1)):  # a phone on its own line is not a code
    code=m.group(1); code_m=m; break
 sizes=None
 dim=re.search(r'(?:size|مقاس|مقاسات)?\s*[:]?\s*(\d{2}\s*[*x×/]\s*\d{2})',low)
 cap=parse_caption_sizes(t)
 if dim and any(k in low for k in ("شنط","bag","price online","price shop","price onlin")):
  sizes=dim.group(1).replace(" ","").replace("/", "x")
 elif cap["sizes"]:
  # General sizes field is always the EXPANDED list the merchant wrote
  # («مقاس من 37 لـ41» -> 37,38,39,40,41), never a compact range and
  # never a fixed range the program invents (22 Dec 2026).
  sizes=",".join(cap["sizes"])
 elif dim:
  sizes=dim.group(1).replace(" ","").replace("/", "x")
 clean=t
 clean=re.sub(r'(?:خصم\s*)?(?:الشحن|شحن|عربون(?:\s*الحجز)?|التوصيل|توصيل|مقدم|جدية\s*حجز|رسوم(?:\s*توصيل)?|مصاريف(?:\s*(?:الشحن|توصيل))?|تكلفة\s*الشحن|زيادة\s*(?:على\s*)?(?:الشحن)?|زياده|بدل\s*شحن)[^0-9\n]{0,20}?\d[\d,]*(?:\.\d+)?\s*(?:جنيه|ج\.?م|ج\b)?',' ',clean)
 clean=re.sub(r'\d[\d,]*(?:\.\d+)?\s*(?:جنيه|ج\b)\s*(?:شحن|توصيل|عربون)',' ',clean)
 bundle_price=None
 _QTY=r'(?<!\d)(?:[2-9]|1[0-2]|اتنين|الاتنين|اثنين|الاثنين|تلاتة|ثلاثة|التلاتة|اربعة|أربعة|خمسة|ستة|سبعة|تمانية|ثمانية|تسعة|عشرة|قطعتين|القطعتين|حبتين)(?!\d)'
 _bm=re.search(r'(?:العرض\s*:?\s*)?'+_QTY+r'\s*(?:[^\W\d_]{2,}\s*){0,3}?(?:مع بعض|معًا|معا)?\s*بـ?\s*[.:;#=]*\s*(\d[\d,]*(?:\.\d+)?)\s*(?:جنيه|ج\b)?',clean)
 if _bm:
  bundle_price=float(_bm.group(1).replace(',',''))
  clean=clean[:_bm.start()]+' '+clean[_bm.end():]
 if code_m:
  try: clean=clean[:code_m.start()]+" "+clean[code_m.end():]
  except Exception: pass
 clean=re.sub(r'https?://\S+|t\.me/\S+|wa\.me/\S+',' ',clean)
 clean=re.sub(r'(?:\+?20)?0?1[0125]\d[\s\-]?\d{3}[\s\-]?\d{4}',' ',clean)
 clean=re.sub(r'#\S+',' ',clean)
 clean=clean.replace('ـ','')
 clean=re.sub(r'(?:size|مقاس|مقاسات)\s*[:]?\\s*(?:\d{2}\s*[*x×/]\s*\d{2}|(?:(?:3\d|4[0-5])(?:[.,٫،]5(?!\d))?(?!\d)(?:[\s:\-–~〰️/لـ.]|الى|إلى|و)*)+)',' ',clean,flags=re.I)
 def _year_or_price(m):
  # A year-shaped amount with a price label is a price, not a year:
  # "Online Price: 1900" lost its 1900 here and the shop amount
  # silently became the online price.
  ctx=clean[max(0,m.start()-25):m.start()].lower()
  after=clean[m.end():m.end()+8]
  if re.search(r'price|online|shop|سعر|اونلاين|أونلاين|محل|جمله|جملة',ctx):return m.group(0)
  if re.match(r'\s*(?:جنيه|ج\b|egp)',after,re.I):return m.group(0)
  return ' '
 clean=re.sub(r'\b(?:19|20)\d{2}\b',_year_or_price,clean)
 clean=re.sub(r'\b\d{1,2}\s*سم\b',' ',clean)
 def num(x): return float(str(x).replace(',',''))
 NUM=r'(\d[\d,]*(?:\.\d+)?)'
 # «بدلا من X» is the OLD price, never the shop/online price. Remove that
 # segment before any price parsing so meshakkal/online/shop extraction can
 # never pick it up as a second (shop) amount. The new price stays.
 old_prices=set()
 for _m in re.finditer(r'(?:بدلا|بدلاً|بدل)\s*(?:من)?\s*(?:سعر\s*)?(?:المحل|محل|الاونلاين|أونلاين|اونلاين|online|shop)?\s*[:=]?\s*(\d[\d,]*(?:\.\d+)?)',clean,re.I):
  try: old_prices.add(num(_m.group(1)))
  except Exception: pass
 clean=re.sub(r'(?:بدلا|بدلاً|بدل)\s*(?:من)?\s*(?:سعر\s*)?(?:المحل|محل|الاونلاين|أونلاين|اونلاين|online|shop)?\s*[:=]?\s*\d[\d,]*(?:\.\d+)?',' ',clean,flags=re.I)
 price=price_shop=None
 # Online/shop first, including the confirmed one-letter typo and
 # BOTH English orders: "Price online:170" and "Online Price: 1900 /
 # Shop price: 1850" (16 live units: shop price was lost and the
 # shop amount sometimes landed in price). Dot separators count too
 # ("Price..165"), never as a decimal point of the amount itself.
 _SEP=r'\s*[.:;#=\-–—/]*\s*'
 mo=(re.search(r'price\s*onlin(?:e)?'+_SEP+NUM,clean,re.I)
     or re.search(r'onlin(?:e)?\s*price'+_SEP+NUM,clean,re.I))
 ms=(re.search(r'price\s*shop'+_SEP+NUM,clean,re.I)
     or re.search(r'shop\s*price'+_SEP+NUM,clean,re.I))
 if mo: price=num(mo.group(1))
 if ms: price_shop=num(ms.group(1))
 _ON=r'(?:اونلاين|أونلاين|اون\s*لاين|online|onlin)';_SH=r'(?:المحلات|محلات|المحل|محل|shop)'
 if price is None:
  m=re.search(r'(?:سعر\s*)?(?:ال|لل)?'+_ON+r'\s*[:=\-–]?\s*'+NUM,clean,re.I)
  if m and 20<=num(m.group(1))<=5000: price=num(m.group(1))
 if price_shop is None:
  m=re.search(r'(?:سعر\s*)?(?:ال|لل)?'+_SH+r'\s*[:=\-–]?\s*'+NUM,clean,re.I)
  if m and 20<=num(m.group(1))<=5000: price_shop=num(m.group(1))
 # سعر مشكل / جملة مشكل: two following labelled/bare amounts, or one amount.
 if price is None and re.search(r'(?:سعر|جملة|جمله)\s*مشكل',clean):
  tail=clean[re.search(r'(?:سعر|جملة|جمله)\s*مشكل',clean).end():]
  tail=re.sub(r'(?:مقاس|مقاسات|size)\s*[:]?\s*(?:\d{2}\s*[*x×/]\s*\d{2}|(?:(?:3\d|4[0-5])(?:[.,٫،]5(?!\d))?(?:[\s:\-–~〰️/لـ.]|الى|إلى|و)*)+)',' ',tail,flags=re.I)
  vals=[];_size_vals={float(x) for x in cap["sizes"]}
  for m in re.finditer(r'(اونلاين|أونلاين|محل|المحل|online|shop)?\s*[:=\-]?\s*(?<!\d)(\d[\d,]*(?:\.\d+)?)(?!\d)',tail,re.I):
   v=num(m.group(2))
   # «جمله مشكل 125 مقاس اسود 37 38»: a bare size after a colour word is
   # not a second (shop) amount. Only an explicit محل/اونلاين label counts.
   if not m.group(1) and (v in _size_vals or re.fullmatch(r'(?:3\d|4[0-5])[,٫،]5',m.group(2))): continue
   if 20<=v<=5000 and v not in vals: vals.append(v)
   if len(vals)>=2: break
  if vals: price=vals[0]
  if len(vals)>1 and price_shop is None: price_shop=vals[1]
 if price is not None and price_shop is None:
  rest=re.sub(r'(?:price\s*onlin(?:e)?|onlin(?:e)?\s*price|(?:سعر\s*(?:ال)?|ال|لل)?'+_ON+r')\s*[.:;#=\-–—]*\s*\d[\d,]*(?:\.\d+)?',' ',clean,flags=re.I)
  m=re.search(r'(?:\bprice|السعر|سعر)\s*[.:;#=]*\s*'+NUM,rest,re.I)
  if m and 20<=num(m.group(1))<=5000 and num(m.group(1))!=price: price_shop=num(m.group(1))
 if price is None:
  pats=[
   r'(?:السعر|سعر)\s*(?:داخل\s*العرض|في\s*العرض)\s*[:=]?\s*'+NUM,
   r'بعد\s*خصم\s*\d+(?:\.\d+)?\s*[%٪]\s*=\s*'+NUM,
   r'خصم\s*\d+(?:\.\d+)?\s*[%٪][^\n]{0,30}?(?:بسعر|السعر|سعر)\s*[:=]?\s*'+NUM,
   r'(?:بعد\s*الخصم)\s*[.:;#=]*\s*'+NUM+r'(?!\s*[%٪])',
   r'(?:بسعر|ب)\s*[:=]?\s*'+NUM+r'(?:\s*(?:جنيه|ج\b))?',
   r'(?:اي|أي|اى)\s*(?:قطعة|قطعه)\s*ب\s*[.:;#=]*\s*'+NUM,
   r'(?:قطعة|قطعه)\s+(?:ف|في)\s+البوست(?:\s+(?:ده|دا|دي))?\s*[.:;#=]*\s*'+NUM,
   r'(?:سعر\s*)?(?:موحد|جديد)\s*[.:;#=]*\s*'+NUM,
   r'(?:price|الســعر|السعر|سعر(?:\s+(?:القطعه|القطعة|اول قطعه|أول قطعة|صافي|الجمله|الجملة|جمله|جملة))?)\s*[.:;#=]*\s*'+NUM,
   r'(?:جملة|جمله)\s*(?:مشكل\s*)?[:=]?\s*'+NUM,
   NUM+r'\s*(?:جنيه|ج\.م|ج\b|l\.?e\.?|egp)',
   r'(?:دلوقتي|دلوقت|بقى|بقي)\s*[:=]?\s*'+NUM,
  ]
  for pat in pats:
   m=re.search(pat,clean,re.I)
   if m and 20<=num(m.group(1))<=5000: price=num(m.group(1)); break
 if price is None:
  m=re.search(r'(?:حلق|خاتم|سلسلة|اسورة|إسورة|شنطة|شنطه|كوتشي|شوز|صابو|سليبر|هيلز)\s+[:=]?\s*(\d{2,4}(?:\.\d+)?)(?!\d)',clean)
  if m and 30<=num(m.group(1))<=3000: price=num(m.group(1))
 if price is None:
  for line in clean.splitlines():
   m=re.fullmatch(r'\s*(\d{2,4}(?:\.\d+)?)\s*[^A-Za-z0-9\u0600-\u06FF\s]*\s*',line) or re.search(r'(?:^|\s)(\d{3,4}(?:\.\d+)?)\s*[^A-Za-z0-9\u0600-\u06FF\s]*\s*$',line)
   if m and 30<=num(m.group(1))<=3000: price=num(m.group(1)); break
 # «السعر بعد الخصم X» is the CURRENT price even when online/shop
 # amounts are written too (a separate final-price note merged into
 # the caption by the grouper, or the same line in the post).
 # It replaces the online amount; the shop amount stays recorded.
 # A percent after it is a rate, never an amount.
 for _m in re.finditer(r'(?:السعر\s*)?بعد\s*الخصم\s*[.:;#=]*\s*'+NUM+r'(?!\s*[%٪])',clean):
  if 20<=num(_m.group(1))<=5000: price=num(_m.group(1))  # last note wins
 # Belt: an old «بدلا من» amount is never the shop price, even if some
 # other pattern grabbed it. An explicit محل/shop label with that same
 # amount elsewhere in the caption is the only exception.
 if price_shop is not None and price_shop in old_prices:
  explicit_shop=False
  for _m in re.finditer(r'(?:price\s*shop|سعر\s*(?:ال)?محل|المحل|محل|shop)\s*[:=\-–]?\s*(\d[\d,]*(?:\.\d+)?)',t,re.I):
   if num(_m.group(1))==price_shop and 'بدل' not in t[max(0,_m.start()-12):_m.start()]: explicit_shop=True
  if not explicit_shop: price_shop=None
 return {"code":code,"price":price,"price_shop":price_shop,"sizes":sizes,"bundle_price":bundle_price}

_CAPTION_PROFILES=None
def _caption_profiles():
 global _CAPTION_PROFILES
 if _CAPTION_PROFILES is None:
  try:_CAPTION_PROFILES=_load_caption_profiles()
  except Exception:_CAPTION_PROFILES={}
 return _CAPTION_PROFILES
def _strong_section_type(section=None,category=None,text=""):
 sec=section or category or ""
 mapping={"shoes_main":("shoes","main"),"bags":("bags","main"),"gold":("gold","main"),
  "shoes":("shoes","main"),"bags_main":("bags","main"),"gold_main":("gold","main")}
 if sec in mapping:return mapping[sec]
 low=norm(text or "").lower()
 if any(k in low for k in ("سلسلة","خاتم","حلق","اسورة","إسورة","دهب","استانلس","انسيال")):return "gold","main"
 if any(k in low for k in ("شنطة","شنطه","bag","price online","price shop")):return "bags","main"
 return "shoes","main"
_GOLD_COLOUR_RE=re.compile(
 r'(?:لون|اللون)\s+(?:ال)?(?:دهب|ذهب|دهبي|ذهبي)(?![\u0600-\u06FF])'
 r'|(?:باللون|بلون)\s+(?:ال)?(?:دهب|ذهب|دهبي|ذهبي)(?![\u0600-\u06FF])'
 r'|(?:تصميم|شكل|مينا|إطار|اطار|حزام|سوار|خاتم|سلسلة|سلسله|حلق|إسورة|اسورة|اسوره|انسيال|إنسيال|غويشة|غويشه|دبلة|دبله|كوليه|خلخال)\s+(?:ال)?(?:دهبي|ذهبي|دهبية|ذهبية)(?![\u0600-\u06FF])')
def _gold_colour_written(text):
 """Explicit gold COLOUR evidence only: «لون الدهب», «تصميم ذهبي … مينا
 أسود» (measured idx156/185/194). Material wording («دهب صيني»,
 «#دهب_صينى», category names) is never a colour by itself."""
 return bool(_GOLD_COLOUR_RE.search(norm(text or "")))
def _general_size_range(text):
 """The merchant's written GENERAL size range, expanded, or None.
 Labelled («مقاس من 37 لـ41», «Size 37-41», «مقاسات من 37 / 41»),
 «من 37 ل41», a bare range line, or a range written before the colours
 («37-41 اسود بيج»). A range attached to one colour («اسود 37-41») is
 that colour's, not general. Reversed ranges return None (the reversed
 gate handles them); two different general ranges return None (the
 multiple-ranges gate handles them). Only what the merchant wrote —
 no fixed range is ever imposed."""
 t=norm(text or ""); found=[]
 # Double range «مقاس من 38-39 : 42-43» (FARIDA idx53): the two end
 # pairs of one span, expanded in full 38..43 — same contexts as a
 # single general range. A reversed double in a general context, or a
 # double beside a different general range, returns None (gated).
 _doubles=_double_size_ranges(t); _double_spans=[(d['start'],d['end']) for d in _doubles]
 _COL=r'(?:اسود|أسود|ابيض|أبيض|بيج|بني|كافيه|هافان|جملي|كحلي|ازرق|أزرق|احمر|أحمر|بينك|رمادي|فضي|دهبي|ذهبي|اخضر|أخضر|زيتي|black|white|beige|brown)'
 for _dr in _doubles:
  _pre=t[max(0,_dr['start']-40):_dr['start']]; _post=t[_dr['end']:_dr['end']+24]
  _general=bool(re.search(r'(?:المقاسات|المقاس|مقاسات|مقاس|sizes?)\b[^0-9\n]{0,18}?(?:من\s*)?$',_pre,re.I)
   or re.search(r'(?<![\w\u0600-\u06FF])من\s*$',_pre)
   or not _pre.rsplit('\n',1)[-1].strip()
   or (re.match(r'\s+'+_COL+r'\b',_post,re.I) and not re.search(_COL+r'\s*$',_pre,re.I)))
  if not _general:continue  # a colour's own double range, not general
  if _dr['kind']=='reversed':return None
  if (_dr['lo'],_dr['hi']) not in found:found.append((_dr['lo'],_dr['hi']))
 _SEP=r'\s*(?:[-–—~〰️:/]|لـ?|الى|إلى|الي|to)\ufe0f?\s*'
 for _pi,pat in enumerate((r'(?:المقاسات|المقاس|مقاسات|مقاس|sizes?)\b[^0-9\n]{0,18}?(?:من\s*)?(3\d|4[0-5])'+_SEP+r'(3\d|4[0-5])(?!\d)',
             r'(?<![\w\u0600-\u06FF])من\s*(3\d|4[0-5])\s*(?:لـ?|الى|إلى|الي)\s*(3\d|4[0-5])(?!\d)',
             r'(?m)^\s*(3\d|4[0-5])\s*(?:[-–—~〰️:/])\ufe0f?\s*(3\d|4[0-5])(?!\d)',
             r'(?<![\d\w\u0600-\u06FF])(3\d|4[0-5])\s*(?:[-–—~〰️:/])\ufe0f?\s*(3\d|4[0-5])(?!\d)\s+(?:اسود|أسود|ابيض|أبيض|بيج|بني|كافيه|هافان|جملي|كحلي|ازرق|أزرق|احمر|أحمر|بينك|رمادي|فضي|دهبي|ذهبي|اخضر|أخضر|زيتي|black|white|beige|brown)\b')):
  for m in re.finditer(pat,t,re.I):
   # a sub-pair of a double range («38-39» / «42-43») is never a
   # general range by itself, in any context
   if any(a<=m.start(1)<b for a,b in _double_spans):continue
   # an explicit size list («المقاسات 37-38-39-40-41», audit S09) is a
   # list, never its first/last pair read as a general range
   if re.match(r'\s*[-–—~:/]\ufe0f?\s*(?:3\d|4[0-5])(?!\d)',t[m.end(2):]):continue
   if re.search(r'(?:3\d|4[0-5])\s*[-–—~:/]\ufe0f?\s*$',t[:m.start(1)]):continue
   # «اسود 37-41 بيج 38-40»: in the range-before-colours form, a range
   # right after a colour belongs to that colour, not to all colours.
   if _pi==3 and re.search(r'(?:اسود|أسود|ابيض|أبيض|بيج|بني|كافيه|هافان|جملي|كحلي|ازرق|أزرق|احمر|أحمر|بينك|رمادي|فضي|دهبي|ذهبي|اخضر|أخضر|زيتي|black|white|beige|brown)\s*$',t[:m.start()],re.I):
    continue
   lo,hi=int(m.group(1)),int(m.group(2))
   if lo<hi and hi-lo<=15 and (lo,hi) not in found:found.append((lo,hi))
 if len(found)!=1:return None
 lo,hi=found[0]
 return [str(x) for x in range(lo,hi+1)]
def parse_details(text,section=None,channel_id=None,photo_count=0,category=None,channel_name=None):
 """Original deterministic parser + strong caption package.

 Layer order is channel profile -> family -> general. The strong layer
 supplies structured colour->sizes, bag online/shop, final price,
 single-colour size, labelled year-like code and gated short gold price.
 Disagreement/ambiguity is recorded for review; nothing is guessed.
 """
 d=dict(_parse_details_core(text)); sec,ctype=_strong_section_type(section,category,text)
 # Main channels only: the channel NAME never reclassifies a post.
 try:
  strong=_strong_extract(text or "",sec,int(photo_count or 0),ctype,channel_id=channel_id,profiles=_caption_profiles())
 except Exception:
  strong={"status":"review","reasons":["caption_rules_failed"],"prices":{},"color_sizes":{},"written_colors":[],"profile":{"layer":"general"}}
 reasons=list(dict.fromkeys(strong.get("reasons") or [])); prices=strong.get("prices") or {}
 if d.get("bundle_price") is not None and "bundle_price_review" not in reasons:reasons.append("bundle_price_review")
 if prices.get("bundle_price") is not None and "bundle_price_review" not in reasons:reasons.append("bundle_price_review")
 # Layer disagreement on price is review, never silent core-wins.
 _strong_price=prices.get("final_price",prices.get("online",prices.get("price",prices.get("piece",prices.get("retail")))))
 if d.get("price") is not None and _strong_price is not None and float(d["price"])!=float(_strong_price) and float(d["price"]) not in [float(v) for v in prices.values() if isinstance(v,(int,float))] and not prices.get("bundle_price"):
  if "price_disagreement" not in reasons:reasons.append("price_disagreement")
 if d.get("code") and re.fullmatch(r'(?i)S?925',str(d["code"])):
  if "code_ambiguous_stamp" not in reasons:reasons.append("code_ambiguous_stamp")
 # Code: strong fills a miss; a real disagreement stays visible.
 if strong.get("code") and not d.get("code"):d["code"]=strong["code"]
 elif strong.get("code") and d.get("code") and normalize_code(strong["code"])!=normalize_code(d["code"]):
  reasons.append("code_disagreement")
 # Prices: the final amount is current; bags keep online/shop apart.
 if prices.get("final_price") is not None and not (d.get("price") is not None and d.get("price_shop") is not None and float(prices["final_price"])==float(d["price_shop"]) and float(prices["final_price"])!=float(d["price"]) and "بعد الخصم" not in (text or "")):d["price"]=float(prices["final_price"])
 elif d.get("price") is None and prices.get("online") is not None:d["price"]=float(prices["online"])
 elif d.get("price") is None and prices.get("price") is not None:d["price"]=float(prices["price"])
 elif prices.get("retail") is not None:
  d["price"]=float(prices["retail"])
  if prices.get("wholesale") is not None:d["price_shop"]=float(prices["wholesale"])
 elif d.get("price") is None and prices.get("set_price") is not None:
  d["price"]=float(prices["set_price"]);reasons.append("set_price_only")
 elif d.get("price") is None and prices.get("dozen_price") is not None:
  d["price"]=float(prices["dozen_price"]);reasons.append("dozen_price_only")
 elif prices.get("wholesale") is not None and prices.get("retail") is None and prices.get("online") is None:
  if "wholesale_price_only" not in reasons:reasons.append("wholesale_price_only")
 if d.get("price_shop") is None and prices.get("shop") is not None:d["price_shop"]=float(prices["shop"])
 # Labelled tiers win over a core pick from a lower tier: سعر الأون لاين /
 # لتجار الأون لاين is the price, لاصحاب المحلات is shop; سعر القطعة beats
 # جملة محلات/جملة مشكل. Never silently keep the shop amount as price.
 _lower={float(prices[k]) for k in ('shop','shop_wholesale','mixed_wholesale','wholesale') if isinstance(prices.get(k),(int,float))}
 for _tier in ('online','piece','retail'):
  if isinstance(prices.get(_tier),(int,float)) and (d.get("price") is None or float(d["price"]) in _lower) and float(d["price"] or -1)!=float(prices[_tier]):
   d["price"]=float(prices[_tier]); break
 if d.get("price_shop") is None and isinstance(prices.get('shop_wholesale'),(int,float)):d["price_shop"]=float(prices['shop_wholesale'])
 if isinstance(prices.get('online'),(int,float)) and isinstance(prices.get('shop'),(int,float)) and d.get("price") is not None and float(d["price"])==float(prices['shop']) and float(prices['online'])!=float(prices['shop']):
  if "price_tier_review" not in reasons:reasons.append("price_tier_review")
 if "set_price" in prices and not any(k in prices for k in ("price","piece","retail","online")) and "set_price_only" not in reasons:reasons.append("set_price_only")
 if "dozen_price" in prices and not any(k in prices for k in ("price","piece","retail","online")) and "dozen_price_only" not in reasons:reasons.append("dozen_price_only")
 if sec=="gold" and (("set_price" in prices and "price" in prices) or ("dozen_price" in prices and "price" in prices)):
  if "multiple_product_prices" not in reasons:reasons.append("multiple_product_prices")
 # Structured colour -> sizes: union of proven core scan and strong layer.
 merged={}
 def _ck(k):
  k=str(k).strip()
  if k.startswith("و") and len(k)>3:k=k[1:]
  k=k[2:] if k.startswith("ال") and len(k)>4 else k
  return "جينز" if k=="چينز" else k
 try:
  for k,v in color_sizes(text or "").items():merged.setdefault(_ck(k),set()).update(v)
 except Exception:pass
 for k,v in (strong.get("color_sizes") or {}).items():
  try:merged.setdefault(_ck(k),set()).update(float(x) for x in v)
  except Exception:pass
 fmt=lambda x:str(int(x)) if float(x).is_integer() else str(float(x))
 color_map={k:[fmt(x) for x in sorted(v)] for k,v in merged.items() if v and k not in ('قبل','بعد','الخصم','خصم','بدلا','بدل','السعر','سعر','مقاس','مقاسات','متاح','المتاح','كود','art','code','price','size')}
 if not sec.startswith("shoes"):color_map={}  # colour->shoe sizes: shoes only
 if sec=="gold":
  _gm=re.search(r'(?:المقاسات|مقاسات|مقاس)(?:[^0-9\n]{0,14}?)?[:]?\s*([0-9]+(?:\.[0-9]+)?(?:[^\S\n]*[-/،,][^\S\n]*[0-9]+(?:\.[0-9]+)?|[^\S\n]+[0-9]+(?:\.[0-9]+)?)*)',norm(text or ""))
  d["sizes"]=re.sub(r'[\s/]+',',',_gm.group(1)).strip(',') if _gm else None
 elif sec=="bags":
  _dm=re.search(r'(\d{2}(?:\.\d+)?\s*[*x×]\s*\d{2}(?:\.\d+)?(?:\s*[*x×]\s*\d{1,2}(?:\.\d+)?)?)',norm(text or ""))
  d["sizes"]=_dm.group(1).replace(' ','').replace('×','*') if _dm else None
 for _k in [k for k in color_map if 'x' not in k]:
  if any('x' in ck and _k in ck.split('x') and color_map[_k]==color_map[ck] for ck in color_map): del color_map[_k]
 if color_map and sec.startswith("shoes"):
  vals=sorted({float(x) for v in color_map.values() for x in v})
  # A general range already in d["sizes"] may be wider; keep it unless
  # it was missing. Colour-specific availability stays in color_map.
  if not d.get("sizes"):d["sizes"]=",".join(fmt(x) for x in vals)
 if not d.get("sizes") and strong.get("size_or_dimensions"):d["sizes"]=str(strong["size_or_dimensions"])
 elif strong.get("size_or_dimensions") and "x" in str(strong["size_or_dimensions"]):d["sizes"]=str(strong["size_or_dimensions"])
 if d.get("sizes") or color_map:
  reasons=[r for r in reasons if r not in ("no_size","missing_code_and_size")]
 written=[]
 _syn={"چينز":"جينز","كافي":"كافيه","كافية":"كافيه","بنك":"بينك","سلفر":"سيلفر","سليفر":"سيلفر","فضى":"فضي","بيچ":"بيج","رمادى":"رمادي","نبيتى":"نبيتي","لبنى":"لبني","هفان":"هافان","أسود":"اسود","أبيض":"ابيض","أحمر":"احمر","أزرق":"ازرق","أخضر":"اخضر","أصفر":"اصفر","ذهبي":"دهبي","رصاصي":"رمادي","منت":"مينت","برجاندي":"برجندي","اوفوايت":"اوف وايت","بني غامق":"بني","بني فاتح":"بني","رمادي غامق":"رمادي","رمادي فاتح":"رمادي","اخضر غامق":"اخضر","أخضر غامق":"اخضر","زيتي غامق":"زيتي","بلو":"ازرق","اورنج":"اورانج","فويشا":"فوشيا","نبي":"نبيتي","gold":"جولد","green":"اخضر","silver":"سيلفر","black":"اسود","white":"ابيض","beige":"بيج","brown":"بني","camel":"جملي","navy":"كحلي","blue":"ازرق","red":"احمر","pink":"بينك","olive":"زيتي","yellow":"اصفر","orange":"برتقالي","gray":"رمادي","grey":"رمادي","burgundy":"برجندي"}
 def _add_written(cname):
  cname=str(cname).strip()
  if cname.startswith("ال") and len(cname)>4:cname=cname[2:]
  cname=_syn.get(cname,cname)
  if cname and cname not in written:written.append(cname)
 for cname in list(strong.get("written_colors") or []):_add_written(cname)
 try:
  for cname in caption_colors(text or ""):_add_written(cname)
 except Exception:pass
 # a colour with written sizes is a written colour even if the colour
 # scan missed it (تايجر 37); compound keys contribute components only
 for _k in color_map:
  for _q in str(_k).split('x'):_add_written(_q)
 # multiword colour suppresses its parts (روز جولد is one colour)
 for _mw,_parts in (("روز جولد",("روز","جولد")),("بيبي بلو",("ازرق","بلو")),("جينز فاتح",("جينز",)),("جينز غامق",("جينز",))):
  if _mw in written:
   written=[c for c in written if c not in _parts]
 if sec=="gold":
  # «لون الدهب» / «تصميم ذهبي» is a written colour; «دهب صيني» material
  # wording alone never is (measured idx156/185/194, 22 Dec 2026).
  if _gold_colour_written(text) and "دهبي" not in written:written.append("دهبي")
  written=[c for c in written if c!="دهبي" or _gold_colour_written(text) or re.search(r'(?:الدهبي|دهبي\s*(?:[-–—]|$))',norm(text or ""),re.M)]
 # «چينز/جينز» is a material/style word («كوتشي فاشون چينز», «خامه
 # چينز»), a written colour only in colour position («اسود چينز»,
 # «لون جينز») — measured BRAVO idx16 vs SHOEZK idx32, 22 Dec 2026.
 if not _jeans_colour_written(text or ""):
  written=[c for c in written if c not in ("جينز","چينز","جينز فاتح","جينز غامق")]
  for _k in [k for k in color_map if k in ("جينز","چينز","جينز فاتح","جينز غامق")]:del color_map[_k]
 # --- accuracy gates: uncertain never passes silently ---
 _nt=norm(text or "")
 _sold=r'(?:خلص|نفد|نفدت|انتهى|انتهت|خلصان|غير\s*متاح|مش\s*متاح|sold\s*out|مش\s*موجود)'
 _removed=[]
 for _c in list(color_map)+[c for c in written if c not in color_map]:
  _base=str(_c).split('x')[0]
  if re.search(re.escape(_base)+r'\s*[:\-]?\s*'+_sold,_nt) or re.search(r'(?:مفيش|بدون|لا\s*يوجد|مش\s*متاح)\s*(?:ال)?'+re.escape(_base),_nt):
   _removed.append(_c)
 for _c in _removed:
  color_map.pop(_c,None)
  if _c in written:written.remove(_c)
 if _removed and "sold_out_colour_removed" not in reasons:reasons.append("sold_out_colour_removed")
 if re.search(r'(?:مقاس\s*)?(?:3\d|4[0-5])\s*'+_sold,_nt):
  if "sold_out_size_review" not in reasons:reasons.append("sold_out_size_review")
 if 'فقط' in _nt and len(written)>1 and re.search(r'(?:لون|اللون|متاح|متوفر)[^\n]{0,30}فقط|فقط[^\n]{0,20}(?:لون|اللون)',_nt):
  if "only_colour_review" not in reasons:reasons.append("only_colour_review")
 if sec.startswith("shoes") and d.get("sizes") and 'x' in str(d["sizes"]):
  _cap=parse_caption_sizes(text or "")
  d["sizes"]=",".join(_cap["sizes"]) if _cap["sizes"] else None
 # --- written general range (22 Dec 2026, Zizo's rule) ---
 # Main channels: the written range («مقاس من 37 لـ41») IS every colour's
 # sizes, expanded in the general field and per written colour. Explicit
 # partial colour lists under a nominal range are NEVER expanded by the
 # nominal range; the general field becomes their union and the conflict
 # stays a review gate. No range is imposed when none is written.
 size_range=None; size_range_conflict=False
 if sec.startswith("shoes"):
  _expanded=_general_size_range(text or "")
  if _expanded:
   size_range=_expanded
   _explicit={}
   try:
    _scan_explicit,_scan_ranges=scan_sizes(text or "")
   except Exception:
    _scan_explicit,_scan_ranges={},{}
   for _k,_vals in _scan_explicit.items():
    _explicit.setdefault(_ck(_k),set()).update(fmt(x) for x in _vals)
   for _k,_pairs in _scan_ranges.items():
    for _lo,_hi in _pairs:
     _vals=[str(x) for x in range(_lo,_hi+1)]
     if _vals!=_expanded:_explicit.setdefault(_ck(_k),set()).update(_vals)
   for _k,_vals in (strong.get("color_sizes") or {}).items():
    try:_vals={fmt(x) for x in _vals}
    except Exception:continue
    if _vals and _vals!=set(_expanded):_explicit.setdefault(_ck(_k),set()).update(_vals)
   for _c in _removed:_explicit.pop(_c,None)
   _partial={_k:_v for _k,_v in _explicit.items() if _v and _v!=set(_expanded)}
   if _partial:
    size_range_conflict=True
    color_map={_k:sorted(_v,key=float) for _k,_v in _explicit.items() if _v}
    _union=sorted({float(x) for _v in color_map.values() for x in _v})
    if _union:d["sizes"]=",".join(fmt(x) for x in _union)
    if "size_range_colour_conflict_review" not in reasons:
     reasons.append("size_range_colour_conflict_review")
   else:
    d["sizes"]=",".join(_expanded)
    _compound_parts={_q for _k in color_map if 'x' in str(_k) for _q in str(_k).split('x')}
    for _cname in written:
     if _cname not in _compound_parts:color_map[_cname]=list(_expanded)
 if sec.startswith("shoes") and d.get("sizes") and re.fullmatch(r'[0-9.,\-]+',str(d["sizes"])) and max(float(x) for x in re.findall(r'\d+(?:\.\d+)?',str(d["sizes"])))>=44:
  if "men_sizes_in_women_review" not in reasons:reasons.append("men_sizes_in_women_review")
 if sec.startswith("shoes") and any(float(x)>=43 for vs in color_map.values() for x in vs):
  if "men_sizes_in_women_review" not in reasons:reasons.append("men_sizes_in_women_review")
 # reversed written range (مقاس 41:37 / من37ل31): typo or partial list,
 # never silently expand to a full range
 _rev=False
 for _m in re.finditer(r'(?:مقاس|مقاسات|المقاس|من)\s*(?:من\s*)?(3\d|4[0-5])\s*(?:[:\-/]|ل)\s*(3\d|4[0-5])',_nt):
  if int(_m.group(1))>int(_m.group(2)):_rev=True
 if sec.startswith("shoes") and any(_dr['kind']=='reversed' for _dr in _double_size_ranges(_nt)):_rev=True
 if _rev:
  if "reversed_size_range_review" not in reasons:reasons.append("reversed_size_range_review")
  if color_map:
   _union=sorted({float(x) for vs in color_map.values() for x in vs})
   if _union:d["sizes"]=",".join(fmt(x) for x in _union)
 if re.search(r'(?:للجملة|جملة|جمله)\s*فقط',_nt) and "wholesale_price_only" not in reasons:
  reasons.append("wholesale_price_only")
 if int(photo_count or 0)>10 and re.search(r'تشكيل[ةه]',_nt) and "large_assortment_review" not in reasons:
  reasons.append("large_assortment_review")
 status=strong.get("status") or "review"
 if reasons and status=="accepted":status="review"
 if "multiple_product_prices" in reasons or "code_disagreement" in reasons:status="review"
 d.update({"extraction_status":status,"extraction_reasons":list(dict.fromkeys(reasons)),
  "color_sizes":color_map,"written_colors":written,"price_scope":strong.get("price_scope"),
  "profile_layer":(strong.get("profile") or {}).get("layer"),"profile_family":(strong.get("profile") or {}).get("family"),
  "strong_prices":prices,"size_range":size_range,"size_range_conflict":size_range_conflict,
  "max_color_size_count":max((len(v) for v in color_map.values()),default=0)})
 return d

AD_WORDS=("اسعار الشحن","سعر الشحن","الشحن زاد","زيادة الشحن","لينك القناه","لينك القناة","لينك المصنع","ارقام الحجز","أرقام الحجز","رقم الحجز","للحجز والاستفسار","جملة مشكل","جمله مشكل","جملة الجملة","العنوان :","العنوان:","من اول هنا","من أول هنا","الاجازه الاسبوعيه","الإجازة","خصم","على الفاتورة","علي الفاتوره","مطلوب وكلاء","تصبحوا على خير","تصبحوا علي خير","حد صاحي","مساء السكر","كولكشن نونو","هسيبكم تتفرجوا","طريقة الحجز","طريقه الحجز")
WRONG=("مفروشات","كفرات الأثاث","للملابس","كاجوال حريمي وهوم","مستلزمات الحجاب","الطرح","اسكرفات","ملابس رجالي","للمفروشات")
def is_ad(text,folder="",section=None,channel_name=None):
 # A sale/announcement post inside a main channel stays excluded as an
 # ad/divider unless it is a priced model (price + code, or a priced
 # bags/gold model): sale wording alone never makes it selectable.
 t=norm(text);low=t.lower();d=parse_details(t)
 _desc=[w for w in re.findall(r'[^\W\d_]{3,}',low) if w not in ("للحجز","والاستفسار","الحجز","الاستفسار","خصم","الفاتورة","فاتورة","جنيه","السعر","سعر","للتواصل","تواصل","واتس","لينك","القناة","قناة")]
 if any(w in low for w in AD_WORDS) and not (d["price"] and (d["code"] or section in ("gold","bags") or len(_desc)>=2)):return True
 if re.search(r'(https?://|t\.me/|wa\.me/|instagram\.com)',low) and not d["price"]:return True
 if any(w in low for w in WRONG) and folder in ("احذية","شنط"):return True
 if len(re.sub(r'[^\w]','',t))<8 and not d["price"]:return True
 # notice/divider: no price, no code
 if not d["price"] and not d["code"]:
  notice=["كولكشن","كوليكشن","collection","اجازه","إجازة","حجز","لينك","عنوان","عروض","خصومات"]
  if any(w in low for w in notice):return True
 return False

THUMB_FALLBACK="(SELECT ph.thumb FROM photos ph WHERE ph.item_id=i.id AND ph.thumb IS NOT NULL ORDER BY ph.msg_id LIMIT 1) AS thumb_fallback"
# Main channels only (22 Dec 2026): the program deals solely with the
# three follow folders احذية/شنط/دهب on account 17. The folder alone
# decides the section; a channel name never reclassifies it, and any
# other folder is outside the program (None).
SECTIONS={"shoes_main":"أحذية","bags":"شنط","gold":"دهب"}
MAIN_SECTIONS=tuple(SECTIONS)
FOLDER_SECTION={"احذية":"shoes_main","شنط":"bags","دهب":"gold"}
def channel_section(folder,name=""):
 return FOLDER_SECTION.get(folder)
def _main_section_sql(alias="i"):
 # SQL fragment: row belongs to a main section (legacy rows stored
 # under a removed section are kept in the database untouched, but
 # never shown, picked, repaired or cleaned up by this program).
 return (f"COALESCE({alias}.section,CASE {alias}.category WHEN 'shoes' "
         f"THEN 'shoes_main' ELSE {alias}.category END) IN ('shoes_main','bags','gold')")
MENKIDS_WORDS=("اطفالي","أطفالي","اطفال","أطفال","رجالي","رجالى","رجال","رجالة","للرجال","الرجال","شبابي","صبيان","محير")
def men_kids(text):
 t=norm(text or "").lower()
 if any(w in t for w in MENKIDS_WORDS):return True
 if re.search(r'\b(?:men|mens|man|kids|kid|children|child|boys|boy)\b',t):return True
 # Only a size-labelled range can imply kids/men; a price range 300-350 cannot.
 for m in re.finditer(r'(?:مقاس|مقاسات|size)\s*[:]?\s*(\d{2})\s*[:\-–]\s*(\d{2})',t):
  lo,hi=int(m.group(1)),int(m.group(2))
  if hi<=36 or lo>=42:return True
 return False

def is_men_kids_channel(name="",channel_id=None):
 # A women's channel is never men/kids, even if an old profile row says
 # otherwise (Trend One | Women Bags was mis-profiled men_kids).
 if re.search(r'\b(women|woman)\b|حريمي|نسائي|بناتي',norm(name or "").lower()):return False
 n=re.sub(r'[^a-z0-9\u0600-\u06FF]+','',norm(name or "").lower())
 if any(k in n for k in ("menkids","kidsmen","mens","رجالي","اطفالي","أطفالي")):return True
 try:
  for ch in (_caption_profiles().get("channels",{}).get("channels",[]) or []):
   if channel_id is not None and str(ch.get("channel_id"))==str(channel_id):
    return ch.get("channel_type")=="men_kids"
 except Exception:pass
 return False
def exclusion_reason(text,folder="",section=None,channel_name=None,photo_count=0,channel_id=None):
 if men_kids(text) or is_men_kids_channel(channel_name or "",channel_id):return "مستبعد: رجالي/أطفالي — محفوظ للمراجعة ومش هيدخل اختيار ولا رفع"
 if is_ad(text,folder,section,channel_name):return "مستبعد: إعلان/فاصل — محفوظ للمراجعة ومش هيدخل اختيار ولا رفع"
 return None
def short_gold_caption(text):
 t=norm(text);t=re.sub(r'https?://\S+|t\.me/\S+',' ',t)
 lines=[]
 for line in t.splitlines():
  line=re.sub(r'[^\w\s\u0600-\u06FF]',' ',line);line=re.sub(r'\s+',' ',line).strip()
  line=re.sub(r'(السعر|سعر)\s*\d+.*$','',line).strip()
  if len(line)<3 or re.fullmatch(r'\d+',line):continue
  lines.append(line)
 out=" ".join(lines[:3]);out=re.sub(r'\b\d+\s*ج\b','',out).strip()
 return out[:70] or "موديل دهب"
COLORS=("اسود","أسود","ابيض","أبيض","بيج","كافيه","جملي","بني غامق","بني فاتح","بني","عسلي","هافان","كحلي","ازرق","أزرق","لبني","سماوي","احمر","أحمر","عنابي","برجاندي","نبيتي","بينك","وردي","فوشيا","موف","بنفسجي","اخضر غامق","أخضر غامق","اخضر","أخضر","زيتي غامق","زيتي","اصفر","أصفر","برتقالي","رمادي غامق","رمادي فاتح","رمادي","فضي","ذهبي","دهبي","شفاف","كشمير","سيمون","اوف وايت","اوفوايت","تايجر","مينت","منت","بيبي بلو","فيروزي","تركوازي","رصاصي","خشبي","فسفوري","مستردة","شامبين","نحاسي","كريمي","سكري","طوبي","خردلي","لافندر","خوخي","كاكي","مارون","ليموني","فانيلا","لاتيه","قهوي","ليلكي","برجندي","اورانج","جولد","روز","سيلفر","بيچ","black","white","beige","brown","camel","navy","blue","red","burgundy","pink","green","olive","yellow","orange","gray","grey","silver","gold")
_SZ=r'(?:3[0-9]|4[0-5])(?:[.,٫،]5(?!\d))?'
SIZE_RE=re.compile(r'(?<!\d)('+_SZ+r')(?!\d)(?![.٫]\d)(?!,\d(?!\d))(?!\s*(?:%|٪|سم|cm\b|mm\b|ملم|جرام|جم\b|جنيه|ج\b))')
def _size_value(x): return float(str(x).replace(',','.').replace('٫','.').replace('،','.'))
_SEPCH=r'\s\-–—:~〰️/\\,_،.·|+➖➡→←⬅➔➜⟶»«…'
_RANGEW=r'(?:حتي|حتى|لحد|لغايه|لغاية|الي|الى|إلى|to|till|until|thru|و)?'
SEP_RE=re.compile(r'^['+_SEPCH+r']*(?:و|ل|حتي|حتى|لحد|لغايه|لغاية|الي|الى|إلى|to|till|until|thru)?['+_SEPCH+r']*$')
RANGE_SEP_RE=re.compile(r'[\-–—~〰️:/_➖➡→←⬅➔➜⟶…]|\.{2,}|ل|حتي|حتى|لحد|لغايه|لغاية|الى|إلى|الي|\bto\b|\btill\b|\buntil\b|\bthru\b')
def _fold(t):
 t=norm(t).lower().replace('ـ','');t=re.sub(r'[إأآ]','ا',t);t=t.replace('ة','ه').replace('ى','ي')
 # Half size written «39/5» (٣٩/٥ live): one size 39.5, never 39
 # plus a stray 5. Only a lone 5 after the slash — size lists
 # (37/38/39) and dimensions are untouched.
 t=re.sub(r'(?:يوم|تاريخ)\s*\d{1,2}\s*/\s*\d{1,2}',' ',t)
 t=re.sub(r'(?<!\d)\d{1,3}\s*(?:قطعة|قطعه|قطع)(?!\w)',' ',t)
 return re.sub(r'(?<!\d)(3\d|4[0-5])\s*/\s*5(?!\d)',r'\1.5',t)
_COLORS_FOLDED=sorted({_fold(c) for c in COLORS},key=len,reverse=True)
COLOR_RE=re.compile(r'(?<![\w\u0600-\u06FF])و?('+'|'.join(map(re.escape,_COLORS_FOLDED))+r')(?![A-Za-z\u0600-\u06FF])')  # و? = 'وبيج' (and beige) is the colour بيج
def _pair_range(seg,g):
 s1=seg[g[0][1]:g[1][0]].strip();s2=seg[g[1][1]:g[2][0]].strip();s3=seg[g[2][1]:g[3][0]].strip()
 return bool(s1 and s1==s3 and s2 and s2!=s1 and RANGE_SEP_RE.search(s1))
def size_groups(seg):
 """Explicit sizes vs general ranges in one text piece.
 3+ numbers in a row (37-38-39-40, 37:38:39:40, 37/38/39, '37 38 39') = explicit sizes.
 Exactly two numbers joined by a range mark and more than 1 apart (37-41) = a RANGE: shown, never counted as stock.
 Two adjacent numbers (38-39) or two spaced numbers (38 39) are explicit sizes."""
 toks=[(m.start(),m.end(),_size_value(m.group(1))) for m in SIZE_RE.finditer(seg)];groups=[];cur=[]
 for tk in toks:
  if cur and SEP_RE.match(seg[cur[-1][1]:tk[0]]):cur.append(tk)
  else:
   if cur:groups.append(cur)
   cur=[tk]
 if cur:groups.append(cur)
 explicit=set();ranges=[]
 for g in groups:
  nums=[x[2] for x in g]
  _sep=seg[g[0][1]:g[1][0]] if len(g)>=2 else ''
  if len(g)==2 and RANGE_SEP_RE.search(_sep) and abs(nums[1]-nums[0])>1 and all(float(x).is_integer() for x in nums) and not (nums[1]<nums[0] and re.fullmatch(r'\s*/\s*',_sep)):ranges.append((int(min(nums)),int(max(nums))))  # descending slash pair (41/37) is a list
  elif len(g)==4 and nums[1]-nums[0]==1 and nums[3]-nums[2]==1 and nums[2]-nums[1]>1 and _pair_range(seg,g):ranges.append((int(nums[0]),int(nums[3])))  # "37-38 : 41-42" = 37..42
  elif len(g)>2 and any(not float(x).is_integer() for x in nums):
   # "37-41 و 40,5": a real range plus a half size. The half size must
   # not turn the range into only its two ends. A wide integer pair
   # (diff>=3) joined by a range mark is the range; the rest explicit.
   used=set();found=False
   for i in range(len(g)-1):
    a,b=nums[i],nums[i+1]
    if float(a).is_integer() and float(b).is_integer() and abs(b-a)>=3 and RANGE_SEP_RE.search(seg[g[i][1]:g[i+1][0]]):
     ranges.append((int(min(a,b)),int(max(a,b))));used.update((i,i+1));found=True;break
   explicit.update(nums[i] for i in range(len(nums)) if i not in used)
  else:explicit.update(nums)
 return explicit,ranges

_PRICE_LABEL=r'(?:السعر|سعر|price|جمله|جملة|محل|المحل|اونلاين|أونلاين|الاونلاين|online|shop|wholesale|retail|قطاعي|تجزئه|تجزئة|الجمله|الجملة)'
def strip_prices(t):
 """Remove ONLY the price phrases (label + amount [+ currency]); the rest of the line (sizes, colours) stays.
 Old behaviour erased everything after the word 'السعر' on that line, so 'السعر 300 مقاس 37-41' lost its sizes."""
 t=re.sub(r'(?:'+_PRICE_LABEL+r'\s*(?:[^\W\d_]{1,12}\s*){0,3})?[:=\-]?\s*\d[\d,\.]*\s*(?:جنيه|ج\b|l\.?e\.?\b|egp\b)',' ',t,flags=re.I) # "300 جنيه", "سعر الجملة 300 ج"
 t=re.sub(r'\b'+_PRICE_LABEL+r'\b(?:\s+[^\W\d_]{1,12}){0,2}\s*[:=\-]?\s*\d[\d,\.]*',' ',t,flags=re.I) # "price shop 250", "السعر 300", "جملة 290"
 return t
def merchant_numbers(text):
 """Every number in a merchant post that could be a price (any label: wholesale/shop/online/retail/plain).
 Used by the privacy gate: none of these may appear in anything public on the website."""
 t=norm(text or '');out=set()
 t=re.sub(r'https?://\S+|t\.me/\S+|wa\.me/\S+',' ',t)
 t=re.sub(r'(?:\+?20)?0?1[0125]\d[\s\-]?\d{3}[\s\-]?\d{4}',' ',t)
 t=re.sub(r'\d{1,3}\s*[*x×/]\s*\d{1,3}',' ',t)  # dimensions are not prices
 for m in re.finditer(r'(?<![\d.])(\d[\d,]*)(?![\d])',t):
  try:v=int(m.group(1).replace(',',''))
  except Exception:continue
  if 20<=v<=99999 and not (30<=v<=45):out.add(str(v))
 return out
def scan_sizes(text):
 """-> ({colour: sorted explicit sizes}, {colour: [(lo,hi) ranges]}).
 Line based: 'اسود 37 38 39' / 'اسود 37-38-39-40' / '37 38 39 40 اسود'. A line with sizes and no colour
 continues the last colour; a blank line ends it. Price lines and codes are removed first so their digits never
 leak in. Evidence must be sizes written for that colour itself - a general range (37-41) never counts."""
 t=_fold(text or "")
 t=strip_prices(t)
 t=re.sub(r'\b(art|coda|code|الكود|كود|رقم الموديل)\b\s*[.:;#\-]*\s*[a-z0-9]+(?:-[a-z0-9]+)*',' ',t)
 t=re.sub(r'(?m)^\s*(?:[a-z]{1,5}\d{2,9}|\d{1,9}[a-z]{1,4}|[a-z]+(?:-[a-z0-9]+)+)\s*$',' ',t)  # bare code line
 cols={};rngs={};cur=None
 def add(color,sizes,ranges):
  if sizes:cols.setdefault(color,set()).update(sizes)
  if ranges:rngs.setdefault(color,[]).extend(ranges)
 for line in t.split("\n"):
  if not line.strip():cur=None;continue
  if re.match(r'^\s*(?:المقاسات|مقاسات|مقاس|size|sizes)\b',line):
   cur=None;continue  # general sizes, never the last colour's
  hits=list(COLOR_RE.finditer(line))
  # compound colourway ابيض ف اسود / اسود x ابيض is ONE key, not two colours
  _comp=[]
  _i=0
  while _i<len(hits):
   if _i+1<len(hits) and re.fullmatch(r'\s*(?:x|\*|فى|في|ف)\s*',line[hits[_i].end():hits[_i+1].start()],re.I):
    class _H: pass
    _h=_H(); _h._s=hits[_i].start(); _h._e=hits[_i+1].end()
    _h._g=hits[_i].group(1)+'x'+hits[_i+1].group(1)
    _h.start=lambda _h=_h:_h._s; _h.end=lambda _h=_h:_h._e
    _h.group=lambda n=0,_h=_h:_h._g
    _comp.append(_h); _i+=2
   else:
    _comp.append(hits[_i]); _i+=1
  hits=_comp
  if not hits:
   # Open colour reading: "تركوازي 37 38" keeps sizes even if colour is new.
   m=re.match(r'^\s*([^\W\d_]{3,20})\s+(.+)$',line)
   if m and m.group(1) not in ('مقاس','مقاسات','المقاسات','متاح','المتاح','السعر','سعر','كود','size','sizes','price','كوتشي','لون','اللون','شنطه','شنطة','صابو','سابو','هيلز','شوز','سليبر','حذاء','موديل','قطعه','قطعة'):
    sz,rg=size_groups(m.group(2))
    if sz or rg:add(m.group(1),sz,rg);cur=m.group(1);continue
   if cur:add(cur,*size_groups(line))
   continue
  got=False
  for i,h in enumerate(hits):
   seg=line[h.end():hits[i+1].start() if i+1<len(hits) else len(line)]
   if re.search(r'نفد|خلص|انتهي|انتهت|غير متاح',line[max(0,h.start()-14):h.start()]) or re.search(r'خلص|نفد|انتهي|انتهت',seg): continue
   sz,rg=size_groups(seg)
   if sz or rg:add(h.group(1),sz,rg);got=True
  if got:cur=hits[-1].group(1)
  else:
   # Sizes written BEFORE the colour name are that colour's, unless a
   # مقاس/size label makes them the general sizes («مقاس من 37 لـ41 اسود
   # بيج» is not اسود's alone).
   if re.search(r'مقاس|size',line[:hits[0].start()],re.I):
    cur=hits[-1].group(1)
   else:
    sz,rg=size_groups(line[:hits[0].start()])
    if sz or rg:add(hits[0].group(1),sz,rg);cur=None
    else:cur=hits[-1].group(1)
 return {k:sorted(v) for k,v in cols.items()},rngs
def caption_colors(text):
 """Colours the merchant actually wrote, in order, folded spelling (normalise with ai_upload.normalize_color)."""
 t=_fold(strip_prices(norm(text or "")));hits=[]
 for m in COLOR_RE.finditer(t):
  if m.group(1) not in [h[1] for h in hits]:hits.append((m.start(),m.group(1)))
 # جينز is in no colour list here on purpose: material wording must not
 # become a colour, but a colour-position jeans («اسود چينز») is written.
 if _jeans_colour_written(text or ""):
  _jm=re.search(r'(?<![\u0600-\u06FF])(?:وال|و|ال)?(?:جينز|چينز)(?![\u0600-\u06FF])',t)
  if _jm:hits.append((_jm.start(),"جينز"))
 return [h[1] for h in sorted(hits)]
def color_sizes(text):
 return scan_sizes(text)[0]
def color_ranges(text):
 return scan_sizes(text)[1]
def item_color_sizes(row):
 try:
  v=json.loads((row or {}).get("color_sizes_json") or "{}")
  if isinstance(v,dict) and v:return v
 except Exception:pass
 return parse_details((row or {}).get("text") or "",section=(row or {}).get("section"),channel_id=(row or {}).get("channel_id"),photo_count=(row or {}).get("photo_count") or 0).get("color_sizes") or {}
def item_extraction_reasons(row):
 try:
  v=json.loads((row or {}).get("extraction_reasons") or "[]")
  return v if isinstance(v,list) else []
 except Exception:return []
def parse_caption_sizes(text):
 """Deterministic shoe sizes from a merchant caption.

 Handles ranges (37-41 / 37:41 / 37 ل41), explicit lists
 (37-38-39-40, 37/39/41, 37:38:39:40, 37 38 40) and per-colour
 lines (اسود 37 38 / بيج 39-41). Price/code/phone/dimension digits
 are removed first so they can never become sizes.
 Returns {"sizes":[str], "by_color":{folded colour:[str]}}.
 """
 t=_fold(text or "")
 t=re.sub(r'https?://\S+|t\.me/\S+|wa\.me/\S+',' ',t)
 t=re.sub(r'(?:\+?20)?0?1[0125]\d[\s\-]?\d{3}[\s\-]?\d{4}',' ',t)
 t=re.sub(r'\b\d{1,2}\s*[*x×]\s*\d{1,2}\b',' ',t)  # bag dimensions
 cols,rngs=scan_sizes(t)
 by={}
 for color,vals in cols.items():by.setdefault(color,set()).update(vals)
 for color,pairs in rngs.items():
  for lo,hi in pairs:by.setdefault(color,set()).update(range(lo,hi+1))
 clean=strip_prices(t)
 clean=re.sub(r'\b(art|coda|code|الكود|كود|رقم الموديل)\b\s*[.:;#\-]*\s*[a-z0-9]+(?:-[a-z0-9]+)*',' ',clean)
 clean=re.sub(r'(?m)^\s*(?:[a-z]{1,5}\d{2,9}|\d{1,9}[a-z]{1,4}|[a-z]+(?:-[a-z0-9]+)+)\s*$',' ',clean)  # bare code line
 explicit,ranges=size_groups(clean)
 allsizes=set(explicit)
 for lo,hi in ranges:allsizes.update(range(lo,hi+1))
 for vals in by.values():allsizes.update(vals)
 fmt=lambda x: str(int(x)) if float(x).is_integer() else str(float(x))
 return {"sizes":[fmt(x) for x in sorted(allsizes)],
         "by_color":{k:[fmt(x) for x in sorted(v)] for k,v in sorted(by.items())}}
def description_problems(desc,merchant_prices=(),merchant_text=None,code=None):
 """Final gate: anything public (description, product name, colour names) must never carry merchant prices,
 price words, phones or links. merchant_text = the whole Telegram post: EVERY price-like number in it
 (wholesale / shop / online / plain) is blocked, not only the two the parser managed to label.
 Returns list of problems (empty=safe)."""
 d=norm(desc or "");low=d.lower();out=[]
 if re.search(r'https?://|www\.|t\.me/|wa\.me/|instagram\.com|#\S+',low):out.append("الوصف فيه رابط أو هاشتاج")
 if re.search(r'(?:\+?20)?0?1[0125]\d[\s\-]?\d{3}[\s\-]?\d{4}',d):out.append("الوصف فيه رقم تليفون")
 if re.search(r'price\s*(online|shop)?|السعر|سعر\s*(المحل|الاونلاين|الأونلاين|الجملة|الجمله)|جنيه|\begp\b|l\.?e\.?\b|جملة|جمله|قطاعي|اونلاين|أونلاين|wholesale',low):out.append("الوصف فيه كلام عن السعر")
 d=re.sub(r'\d{1,3}\s*[*x×]\s*\d{1,3}(?:\s*[*x×]\s*\d{1,3})?',' ',d)  # bag dimensions
 d=re.sub(r'المقاسات:\s*[0-9,\-\.\s]+','المقاسات: ',d)  # approved sizes are not prices
 nums={str(int(float(x))) for x in merchant_prices if x not in (None,"") and float(x)>0}
 if merchant_text: nums|=merchant_numbers(merchant_text)
 code_digits=set(re.findall(r'\d+',norm(code or "")))
 for n in nums-code_digits:
  if re.search(r'(?<!\d)'+n+r'(?!\d)',d):out.append("الوصف فيه سعر التاجر");break
 return out
def expand_size_entries(sizes):
 """Expand any range entry («37-41» / «37:41» / «من 37 ل41») in a size
 list to every size in it; plain entries pass through, order kept.
 Old stored plans may still carry a compact range string."""
 out=[]
 for x in sizes or []:
  s=norm(str(x)).strip()
  _dr=[d for d in _double_size_ranges(s) if d['kind']=='valid']
  if _dr and not re.sub(r'^(?:من\s*)?','',s[:_dr[0]['start']]).strip() and not s[_dr[0]['end']:].strip():
   vals=[str(v) for v in range(_dr[0]['lo'],_dr[0]['hi']+1)]
   for v in vals:
    if v not in out:out.append(v)
   continue
  m=re.fullmatch(r'(?:من\s*)?(3\d|4[0-5])\s*(?:[-–—~〰️:/]|لـ?|الى|إلى|الي)\ufe0f?\s*(3\d|4[0-5])',s)
  if m and int(m.group(1))<int(m.group(2)):
   vals=[str(v) for v in range(int(m.group(1)),int(m.group(2))+1)]
  elif s:
   vals=[s]
  else:
   vals=[]
  for v in vals:
   if v not in out:out.append(v)
 return out
def safe_description(category_name,subcategory=None,colors=(),sizes=(),dimensions=None):
 """Generated from approved fields only; merchant caption is never copied.
 Sizes are listed expanded («37، 38، 39، 40، 41»), never as a range."""
 parts=[]
 label=subcategory or category_name or "موديل"
 parts.append(f"{label} حريمي" if category_name=="أحذية حريمي" else str(label))
 names=[c for c in colors if c]
 if names:parts.append("الألوان: "+"، ".join(names))
 sizes=expand_size_entries(sizes)
 if sizes:parts.append("المقاسات: "+"، ".join(sizes))
 if dimensions:parts.append(f"المقاس: {dimensions}")
 return " — ".join(parts)[:300]
UNIFORM_PRICE_RE=re.compile(
 r'سعر\s*موحد'
 r'|(?:اي|أي|اى)\s*(?:قطعة|قطعه|حاجة|حاجه)\b'
 # «قطعه ف البوست ده 100 جنيه» without «أي» (two live Shoezk SALE
 # posts entered as ordinary selectable models).
 r'|(?:قطعة|قطعه)\s+(?:ف|في)\s+البوست\b'
 r'|موحد\s*[.:;#=]*\s*\d')
def uniform_price_caption(text):
 return bool(UNIFORM_PRICE_RE.search(norm(text or "")))
DIVIDER_WORDS=("كولكشن","كوليكشن","كوليشكن","كوليشين","collection","fashion","فاشون","ابتداء من هنا","ابتداءً من هنا","من اول هنا","من أول هنا","تشكيلة جديدة","تشكيله جديده","جديد من هنا","بداية العرض","من هنا الجديد","وصل حديثا","وصل حديثًا")
def item_block_reason(text,photo_count,section,price=None,code=None,duplicate_of=None,channel_name=None):
 """Explicit reason an item may not be selected/approved, or None.
 Blocked items stay visible with this reason; approval never passes silently."""
 if duplicate_of:
  return f"تكرار كود — دي نسخة أقدم محجوبة صراحة، أحدث نسخة هي القابلة للاختيار (رسالة {duplicate_of})"
 low=norm(text or "").lower()
 if price is None and any(w in low for w in DIVIDER_WORDS):
  return "فاصل/إعلان كولكشن بلا سعر — محجوب عن الاختيار والاعتماد"
 if int(photo_count or 0)<=0:
  return "صفر صور — الصور ما اتربطتش بالبوست، محجوب عن الاختيار والاعتماد لحد ما تتربط صوره"
 if price is None:
  return "بلا سعر مقروء من التاجر — محجوب عن الاختيار والاعتماد لحد ما يظهر سعره في بوست واضح"
 return None
DEFICIENCY_PREFIX="أحدث نسخة ناقصة"
def newest_deficiency_warning(price,photo_count,older_prices,older_photo_counts):
 """User rule: the NEWEST copy of a repeated code is the selectable one
 and older copies are blocked, even when an older copy is more complete.
 A deficiency in the newest copy is never silently patched from the
 older one; it surfaces as this warning on the card and in review, and
 approval stays blocked until he acknowledges it in «عدل»."""
 lacks=[]
 if price is None and any(x is not None for x in older_prices):lacks.append("سعر التاجر مش مكتوب فيها")
 if int(photo_count or 0)<max([int(x or 0) for x in older_photo_counts]+[0]):lacks.append("صورها أقل من نسخة أقدم")
 if not lacks:return None
 return (f"{DEFICIENCY_PREFIX}: دي أحدث نسخة وهي القابلة للاختيار والأقدم محجوبة، "
         f"بس {' و'.join(lacks)} — اتأكد بنفسك في المراجعة قبل الاعتماد")
def override_deficiency_block(block,grouping_warning):
 """The newest duplicate primary stays selectable despite a missing
 merchant price/photos; the deficiency warning above gates approval."""
 if block and str(grouping_warning or "").startswith(DEFICIENCY_PREFIX) and (
    str(block).startswith("بلا سعر") or str(block).startswith("صفر صور")):
  return None
 return block

def repair_orphan_duplicates(c):
 """Duplicate-code rule (user, 21 Dec 2026): the NEWEST copy stays
 present and selectable, older copies are blocked. Retention cleanup
 deleting the older primary must never leave a blocked copy with nothing
 to pick, and legacy data where the older copy was primary is swapped.
 If the newest copy lacks a price/photos an older copy has, it is still
 the selectable one; the deficiency is a visible warning, never a
 silent substitution. Runs on database open (existing phone data heals
 after an update with no re-sync), after retention cleanup, and at the
 start of every display/pick path (preview, digest, search).
 Already-picked models are never touched, and legacy rows stored
 under a removed section are left exactly as they are."""
 total=0
 for _pass in range(64):
  rows=[dict(r) for r in c.execute("SELECT i.*,ch.name channel_name FROM items i LEFT JOIN channels ch ON ch.id=i.channel_id WHERE i.duplicate_of_msg_id IS NOT NULL AND "+_main_section_sql())]
  if not rows:break
  groups={}
  for r in rows:groups.setdefault((r.get("channel_id"),r["duplicate_of_msg_id"]),[]).append(r)
  changed=0
  for (ch_id,primary_msg),dups in groups.items():
   prim=c.execute("SELECT i.*,ch.name channel_name FROM items i LEFT JOIN channels ch ON ch.id=i.channel_id WHERE i.channel_id=? AND i.msg_id=?",(ch_id,primary_msg)).fetchone()
   prim=dict(prim) if prim else None
   if prim and prim.get("duplicate_of_msg_id"):continue  # chain: its own group decides first
   copies=dups+([prim] if prim else [])
   _codes={normalize_code(d.get("code")) for d in copies if d.get("code")}
   if any(d.get("status")=="picked" for d in copies):continue
   if _codes and any(normalize_code(r[0]) in _codes for r in c.execute("SELECT i.code FROM picks p JOIN items i ON i.id=p.item_id WHERE i.channel_id=?",(ch_id,))):continue
   newest=max(copies,key=lambda d:int(d["msg_id"]))
   if newest.get("status") in ("alert","ignored"):continue  # exclusion wins over duplicate rule
   older=[d for d in copies if d["id"]!=newest["id"]]
   warn=newest_deficiency_warning(newest.get("price"),newest.get("photo_count"),
        [d.get("price") for d in older],[d.get("photo_count") for d in older])
   if prim and newest["id"]==prim["id"]:
    # Newest already primary: only surface/clear its deficiency state.
    block=item_block_reason(newest.get("text"),newest.get("photo_count"),newest.get("section"),newest.get("price"),newest.get("code"),None,newest.get("channel_name"))
    block=override_deficiency_block(block,warn)
    cur_warn=newest.get("grouping_warning")
    new_warn=warn if warn else (None if str(cur_warn or "").startswith(DEFICIENCY_PREFIX) else cur_warn)
    if block!=(newest.get("block_reason") or None) or new_warn!=cur_warn:
     c.execute("UPDATE items SET block_reason=?,grouping_warning=? WHERE id=?",(block,new_warn,newest["id"]));changed+=1
    continue
   block=item_block_reason(newest.get("text"),newest.get("photo_count"),newest.get("section"),newest.get("price"),newest.get("code"),None,newest.get("channel_name"))
   block=override_deficiency_block(block,warn)
   if not warn and not prim:
    warn="تكرار كود: النسخة الأصلية مش موجودة، فأحدث نسخة بقت هي القابلة للاختيار"
   c.execute("UPDATE items SET duplicate_of_msg_id=NULL,block_reason=?,grouping_warning=? WHERE id=?",(block,warn,newest["id"]))
   for other in older:
    oblock=item_block_reason(other.get("text"),other.get("photo_count"),other.get("section"),other.get("price"),other.get("code"),newest["msg_id"],other.get("channel_name"))
    c.execute("UPDATE items SET duplicate_of_msg_id=?,block_reason=?,grouping_warning=? WHERE id=?",(newest["msg_id"],oblock,f"تكرار كود — دي نسخة أقدم محجوبة صراحة، أحدث نسخة هي القابلة للاختيار (رسالة {newest['msg_id']})",other["id"]))
   changed+=1
  total+=changed
  if not changed:break
 # Cross-batch duplicates (audit2 I19): copies ingested in separate batches
 # each arrive as primary; group by (channel, code) so exactly the newest
 # stays selectable and older copies are explicitly blocked. Picked and
 # alert/ignored groups are left alone, as in the orphan pass above.
 _all=[dict(r) for r in c.execute("SELECT i.*,ch.name channel_name FROM items i LEFT JOIN channels ch ON ch.id=i.channel_id WHERE i.code IS NOT NULL AND i.code!='' AND "+_main_section_sql())]
 _by={}
 for _r in _all:
  _k=(_r.get("channel_id"),normalize_code(_r.get("code")))
  if _k[1]:_by.setdefault(_k,[]).append(_r)
 for (_ch,_code),_copies in _by.items():
  if len(_copies)<2:continue
  if any(_r.get("status") in ("picked","alert","ignored") for _r in _copies):continue
  if any(c.execute("SELECT 1 FROM picks WHERE item_id=?",(_r["id"],)).fetchone() for _r in _copies):continue
  _new=max(_copies,key=lambda d:int(d["msg_id"]))
  _older=[_r for _r in _copies if _r["id"]!=_new["id"]]
  _warn=newest_deficiency_warning(_new.get("price"),_new.get("photo_count"),
        [_r.get("price") for _r in _older],[_r.get("photo_count") for _r in _older])
  _block=item_block_reason(_new.get("text"),_new.get("photo_count"),_new.get("section"),_new.get("price"),_new.get("code"),None,_new.get("channel_name"))
  _block=override_deficiency_block(_block,_warn)
  _cur_warn=_new.get("grouping_warning")
  _new_warn=_warn if _warn else (None if str(_cur_warn or "").startswith(DEFICIENCY_PREFIX) else _cur_warn)
  if _new.get("duplicate_of_msg_id") is not None or _block!=(_new.get("block_reason") or None) or _new_warn!=_cur_warn:
   c.execute("UPDATE items SET duplicate_of_msg_id=NULL,block_reason=?,grouping_warning=? WHERE id=?",(_block,_new_warn,_new["id"]));total+=1
  for _o in _older:
   _ob=item_block_reason(_o.get("text"),_o.get("photo_count"),_o.get("section"),_o.get("price"),_o.get("code"),_new["msg_id"],_o.get("channel_name"))
   _ow=f"تكرار كود — دي نسخة أقدم محجوبة صراحة، أحدث نسخة هي القابلة للاختيار (رسالة {_new['msg_id']})"
   if _o.get("duplicate_of_msg_id")!=_new["msg_id"] or _o.get("block_reason")!=_ob:
    c.execute("UPDATE items SET duplicate_of_msg_id=?,block_reason=?,grouping_warning=? WHERE id=?",(_new["msg_id"],_ob,_ow,_o["id"]));total+=1
 if total:c.commit()
 return total

def ingest(c,channel_id,msg_id,text,folder="",photo_count=0,grouped_id=None,thumb=None,posted_at=None,section=None,grouping_warning=None,photo_reasons=None,duplicate_of=None,channel_name=None):
 if section not in SECTIONS:section=channel_section(folder)
 if section not in SECTIONS:
  raise ValueError("قناة خارج فولدرات المتابعة (احذية/شنط/دهب) — البرنامج لا يتعامل معها")
 # Exclusion is never silent: men/kids and ads/dividers are stored as
 # ignored with a visible reason, reviewable in code search, and never
 # selectable/uploadable.
 excluded=exclusion_reason(text,folder,section,channel_name,photo_count,channel_id=channel_id)
 cat=classify(text,folder);d=parse_details(text,section=section,channel_id=channel_id,photo_count=photo_count,category=cat,channel_name=channel_name)
 if not excluded and d.get("extraction_status")=="excluded":
  excluded="مستبعد: رجالي/أطفالي أو إعلان — محفوظ للمراجعة ومش هيدخل اختيار ولا رفع"
 if excluded:
  d=dict(d);d["extraction_status"]="excluded"
  d["extraction_reasons"]=list(dict.fromkeys(list(d.get("extraction_reasons") or [])+["excluded_men_kids" if (men_kids(text) or is_men_kids_channel(channel_name or "",channel_id)) else "excluded_ad_or_divider"]))
 posted_at=posted_at or datetime.now(timezone.utc).isoformat()
 existed=c.execute("SELECT id,status FROM items WHERE channel_id=? AND msg_id=?",(channel_id,msg_id)).fetchone()
 block=excluded or override_deficiency_block(item_block_reason(text,photo_count,section,d["price"],d["code"],duplicate_of,channel_name),grouping_warning)
 picked=bool(existed and c.execute("SELECT 1 FROM picks WHERE item_id=?",(existed[0],)).fetchone())
 if excluded and not picked: status="ignored"
 elif existed and existed[1]=="picked": status="picked"
 elif existed and existed[1] in ("alert","ignored"): status="new"
 else: status=existed[1] if existed else "new"
 reasons_json=json.dumps(photo_reasons,ensure_ascii=False) if isinstance(photo_reasons,dict) else photo_reasons
 cur=c.execute("INSERT INTO items(channel_id,msg_id,grouped_id,text,category,code,price,photo_count,price_shop,sizes,thumb,posted_at,section,status,grouping_warning,photo_reasons,block_reason,duplicate_of_msg_id,extraction_status,extraction_reasons,color_sizes_json,written_colors_json,price_scope,profile_layer) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(channel_id,msg_id) DO UPDATE SET grouped_id=excluded.grouped_id,text=excluded.text,category=excluded.category,photo_count=excluded.photo_count,thumb=COALESCE(excluded.thumb,items.thumb),price=excluded.price,price_shop=excluded.price_shop,code=excluded.code,sizes=excluded.sizes,posted_at=COALESCE(excluded.posted_at,items.posted_at),section=excluded.section,status=excluded.status,grouping_warning=excluded.grouping_warning,photo_reasons=COALESCE(excluded.photo_reasons,items.photo_reasons),block_reason=excluded.block_reason,duplicate_of_msg_id=excluded.duplicate_of_msg_id,extraction_status=excluded.extraction_status,extraction_reasons=excluded.extraction_reasons,color_sizes_json=excluded.color_sizes_json,written_colors_json=excluded.written_colors_json,price_scope=excluded.price_scope,profile_layer=excluded.profile_layer",(channel_id,msg_id,grouped_id,text,cat,d["code"],d["price"],photo_count,d["price_shop"],d["sizes"],thumb,posted_at,section,status,grouping_warning,reasons_json,block,duplicate_of,d.get("extraction_status"),json.dumps(d.get("extraction_reasons") or [],ensure_ascii=False),json.dumps(d.get("color_sizes") or {},ensure_ascii=False),json.dumps(d.get("written_colors") or [],ensure_ascii=False),d.get("price_scope"),d.get("profile_layer")))
 c.execute("UPDATE channels SET last_msg_id=max(last_msg_id,?) WHERE id=?",(msg_id,channel_id));c.commit()
 return not existed

def normalize_code(v): return re.sub(r'[^a-z0-9]','',norm(v or '').lower())
def same_code_ignoring_leading_zeros(a,b):
 """Warning match only: numeric codes differing solely by leading
 zeros (site 014154 vs merchant 14154 — the dropped zero leaked a
 duplicate in the simulation). Never an exact match and never a
 silent merge; callers must surface it for a human decision."""
 x,y=normalize_code(a),normalize_code(b)
 return bool(x and y and x!=y and x.isdigit() and y.isdigit()
             and x.lstrip('0')==y.lstrip('0') and len(x.lstrip('0'))>=4)
def search_code(c,query,limit=200):
 """Every appearance of a code in the main sections. Partial; spaces, dashes, case and Arabic digits ignored.
 Matches the parsed code AND codes that only appear inside the post text. Exact matches first."""
 q=normalize_code(query)
 if not q:return []
 try:repair_orphan_duplicates(c)
 except Exception:pass
 text_ok=not (q.isdigit() and len(q)<4)   # short numbers would match prices: code column only
 out=[]
 for r in c.execute("SELECT i.*,"+THUMB_FALLBACK+",ch.name channel_name,ch.section channel_section FROM items i LEFT JOIN channels ch ON ch.id=i.channel_id WHERE i.status!='alert' AND "+_main_section_sql()+" ORDER BY i.posted_at DESC,i.id DESC"):
  d=dict(r);code=normalize_code(d.get('code'))
  hit=bool(code) and q in code
  near=bool(code) and same_code_ignoring_leading_zeros(code,q)
  if not hit and text_ok and q in normalize_code(d.get('text')):hit=True
  if hit or near:
   d['exact']=(code==q);d['near_leading_zero']=bool(near and code!=q);out.append(d)
 out.sort(key=lambda r:not r['exact'])
 groups={}
 for r in dedupe_rows(out)[:limit]:groups.setdefault((r.get('channel_id'),r.get('channel_name'),r.get('section')),[]).append(r)
 return [{'channel_id':k[0],'channel_name':k[1],'section':k[2],'items':v} for k,v in groups.items()]
def dedupe_rows(rows,cross_channel=False):
 """One row per code: the newest selectable copy (user rule), with a
 repeat count. A blocked newest copy never hides a selectable older one
 from another channel in the digest; within a channel the repair pass
 has already made the newest copy the selectable one."""
 seen={};out=[]
 def _key(r):
  scope=(r.get('category'),) if cross_channel else (r.get('channel_id'),)
  return scope+(normalize_code(r.get('code')),) if r.get('code') else scope+('hash:'+str(r.get('photo_hash')),) if r.get('photo_hash') else scope+('id:'+str(r.get('id')),)
 def _newness(r):return (str(r.get('posted_at') or ''),int(r.get('msg_id') or 0),int(r.get('id') or 0))
 for r in rows:
  key=_key(r)
  if key in seen:
   old=seen[key];old['repeat_count']=old.get('repeat_count',1)+1
   old_block=override_deficiency_block(old.get('block_reason'),old.get('grouping_warning'))
   r_block=override_deficiency_block(r.get('block_reason'),r.get('grouping_warning'))
   swap=False
   if old_block and not r_block:swap=True
   elif bool(old_block)==bool(r_block) and _newness(r)>_newness(old):swap=True
   if swap:
    keep=old['repeat_count'];old.update(dict(r));old['repeat_count']=keep
  else:r=dict(r);r['repeat_count']=1;seen[key]=r;out.append(r)
 return out

THUMB_TARGET_PX=200
THUMB_MIN_CLEAR_PX=90
def thumb_dimensions(path):
 try:
  from PIL import Image
  with Image.open(path) as im:return im.size
 except Exception:return None
def normalize_thumb(path,target=THUMB_TARGET_PX):
 """Store/display at most 200px. Telegram has no 200 size: the sync
 downloads its capped 320 sample, then this shrinks it locally.
 Never upscale a smaller sample (that adds bytes, not detail)."""
 try:
  from PIL import Image
  path=Path(path)
  if not path.exists() or path.stat().st_size<=0:return False
  with Image.open(path) as src:src.verify()
  with Image.open(path) as src:
   im=src.convert('RGB')
   if max(im.size)>target:
    im.thumbnail((target,target),Image.LANCZOS);im.save(path,quality=62,optimize=True)
   elif path.stat().st_size>16000:
    im.save(path,quality=62,optimize=True)
  dims=thumb_dimensions(path)
  return bool(dims and max(dims)<=target and path.stat().st_size<=20000)
 except Exception:return False
def is_original_photo(path,thumb=None):
 """Website-bound photos must be Telegram originals, never 200px thumbs.

 Provenance + dimensions are both checked: a file in a thumbs folder,
 the recorded thumb itself, or any image no larger than the 200px
 display thumb is rejected even if full_path was populated wrongly.
 """
 try:
  path=Path(path)
  if not path.exists() or path.stat().st_size<=0:return False
  parts=[x.lower() for x in path.resolve().parts]
  if 'thumbs' in parts or '.thumb.' in path.name.lower():return False
  if thumb and path.resolve()==Path(thumb).resolve():return False
  dims=thumb_dimensions(path)
  return bool(dims and max(dims)>THUMB_TARGET_PX)
 except Exception:return False
HASH_SIZE=16
def _dhash(im):
 from PIL import Image,ImageOps
 try:im=ImageOps.exif_transpose(im)
 except Exception:pass
 g=im.convert('L').resize((HASH_SIZE+1,HASH_SIZE),getattr(getattr(Image,'Resampling',Image),'LANCZOS'));px=g.tobytes();bits=0
 for y in range(HASH_SIZE):
  row=px[y*(HASH_SIZE+1):(y+1)*(HASH_SIZE+1)]
  for x in range(HASH_SIZE):bits=(bits<<1)|(1 if row[x]>row[x+1] else 0)
 return f'{bits:0{HASH_SIZE*HASH_SIZE//4}x}'
def dhash_image(path):
 try:
  from PIL import Image
  with Image.open(path) as im:return _dhash(im)
 except Exception:return None
def dhash_bytes(data):
 import io
 try:
  from PIL import Image
  with Image.open(io.BytesIO(data)) as im:return _dhash(im)
 except Exception:return None
def hash_distance(a,b):return bin(int(a,16)^int(b,16)).count('1')
def match_label(dist):
 r=dist/(HASH_SIZE*HASH_SIZE)
 return "تطابق قوي" if r<=0.08 else ("تطابق محتمل" if r<=0.18 else "تشابه ضعيف")
def rehash_all(c,force=False):
 """One-time local migration to the 256-bit hash (no network): old 64-bit hashes cannot be compared with new ones."""
 if not force and get_setting(c,"dhash_v2"):return 0
 n=0
 for tbl,key in (("items","id"),("photos","item_id,msg_id")):
  for r in list(c.execute(f"SELECT {key},thumb FROM {tbl} WHERE thumb IS NOT NULL")):
   h=dhash_image(r[-1]) if r[-1] else None
   if tbl=="items":c.execute("UPDATE items SET photo_hash=? WHERE id=?",(h,r[0]))
   else:c.execute("UPDATE photos SET photo_hash=? WHERE item_id=? AND msg_id=?",(h,r[0],r[1]))
   n+=1
 set_setting(c,"dhash_v2","1");return n
def image_search(c,photo_hash,limit=5):
 if not photo_hash:return []
 best={}
 for r in c.execute("SELECT i.*,"+THUMB_FALLBACK+",ch.name channel_name,p.photo_hash ph,p.msg_id photo_msg_id FROM photos p JOIN items i ON i.id=p.item_id LEFT JOIN channels ch ON ch.id=i.channel_id WHERE p.photo_hash IS NOT NULL AND "+_main_section_sql()):
  d=dict(r)
  if len(d['ph'] or '')!=len(photo_hash):continue
  dist=hash_distance(photo_hash,d['ph']);d['distance']=dist;d['match']=match_label(dist)
  if d['id'] not in best or dist<best[d['id']]['distance']:best[d['id']]=d
 return sorted(best.values(),key=lambda x:x['distance'])[:limit]
DEFAULT_DAYS=10
def retention_days(c=None):
 """User-chosen update window in days; no fixed window is baked in."""
 try:
  v=int(float(get_setting(c,"retention_days",DEFAULT_DAYS))) if c is not None else DEFAULT_DAYS
 except Exception:v=DEFAULT_DAYS
 return min(365,max(1,v))
def preview_cutoff(days=None,now=None,c=None):
 days=retention_days(c) if days is None else min(365,max(1,int(days)))
 return ((now or datetime.now(timezone.utc))-timedelta(days=days)).isoformat()
def _rm(path):
 try:
  if path:Path(path).unlink(missing_ok=True)
 except Exception:pass
def cleanup(c,days=None,protected_channel_ids=None):
 cutoff=preview_cutoff(days)
 protected={int(x) for x in (protected_channel_ids or set())}
 old=[]
 # Legacy rows under a removed section are never deleted here: they
 # stay in the database untouched until the user decides about them.
 for r in c.execute("SELECT i.id,i.channel_id FROM items i WHERE i.posted_at IS NOT NULL AND i.posted_at<? AND i.id NOT IN (SELECT item_id FROM picks) AND "+_main_section_sql(),(cutoff,)):
  if r[1] in protected:continue
  try:
   if c.execute("SELECT 1 FROM upload_items WHERE item_id=? AND status NOT IN ('uploaded','duplicate')",(r[0],)).fetchone():continue
  except Exception:pass
  old.append(r[0])
 if old:
  _marks=",".join("?"*len(old))
  _remember_digest_seen(c,list(c.execute(f"SELECT category,code,photo_hash,channel_id,text FROM items WHERE id IN ({_marks}) AND COALESCE(section,CASE category WHEN 'shoes' THEN 'shoes_main' ELSE category END) IN ('shoes_main','bags','gold')",old)))
 # Files shared with surviving items are never deleted.
 surviving=set()
 if old:
  marks=",".join("?"*len(old))
  for (f,) in c.execute(f"SELECT thumb FROM items WHERE id NOT IN ({marks}) AND thumb IS NOT NULL UNION SELECT thumb FROM photos WHERE item_id NOT IN ({marks}) AND thumb IS NOT NULL UNION SELECT full_path FROM photos WHERE item_id NOT IN ({marks}) AND full_path IS NOT NULL",(*old,*old,*old)):
   if f:surviving.add(str(f))
 for i in old:
  for (f,) in c.execute("SELECT thumb FROM items WHERE id=? UNION SELECT thumb FROM photos WHERE item_id=? UNION SELECT full_path FROM photos WHERE item_id=? AND full_path IS NOT NULL",(i,i,i)):
   if f and str(f) not in surviving:_rm(f)
  c.execute("DELETE FROM photos WHERE item_id=?",(i,));c.execute("DELETE FROM items WHERE id=?",(i,))
 # Bounded housekeeping: finished jobs/cache/audit do not grow forever.
 try:
  c.execute("DELETE FROM jobs WHERE status IN ('done','dead') AND created_at<?",((datetime.now(timezone.utc)-timedelta(days=90)).isoformat(),))
  c.execute("DELETE FROM audit_events WHERE created_at<?",((datetime.now(timezone.utc)-timedelta(days=180)).isoformat(),))
 except Exception:pass
 c.commit()
 try:repair_orphan_duplicates(c)
 except Exception:pass
 return len(old)

def cleanup_full(c,keep_days=7):
 """Full-size downloads are only needed until the model is uploaded.
 Delete them keep_days after the pick so storage never grows forever. Not-yet-uploaded website picks are kept, and legacy non-website picks are left untouched."""
 cut=(datetime.now(timezone.utc)-timedelta(days=keep_days)).isoformat()
 try:done={r[0] for r in c.execute("SELECT item_id FROM upload_items WHERE status IN ('uploaded','duplicate')")}
 except Exception:done=set()
 n=0
 for r in list(c.execute("SELECT item_id,target FROM picks WHERE created_at IS NOT NULL AND created_at<?",(cut,))):
  if r[1]!='website':continue  # legacy pick: never touched
  if r[0] not in done:continue
  for (f,) in list(c.execute("SELECT full_path FROM photos WHERE item_id=? AND full_path IS NOT NULL",(r[0],))):_rm(f);n+=1
  c.execute("UPDATE photos SET full_path=NULL WHERE item_id=?",(r[0],))
 c.commit();return n
def get_setting(c,k,default=None):
 r=c.execute("SELECT value FROM settings WHERE key=?",(k,)).fetchone();return r[0] if r else default
def set_setting(c,k,v):c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",(k,str(v)));c.commit()
def sync_cancel_path(db_path):
 return Path(db_path).parent/"sync.cancel"
def request_sync_cancel(db_path):
 """Ask the running sync to stop at its next safe checkpoint."""
 path=sync_cancel_path(db_path);path.parent.mkdir(parents=True,exist_ok=True);path.write_text("stop");return path
def clear_sync_cancel(db_path):
 try:sync_cancel_path(db_path).unlink(missing_ok=True)
 except Exception:pass
def sync_cancel_requested(db_path):
 return sync_cancel_path(db_path).exists()
def set_sync_progress(c,status="running",phase="",done=0,total=0,current="",new=0,messages=0,error="",started_at=None,failed_channels=0,**extra):
 """One JSON blob the UI polls: is an update running, how far, what's left."""
 now=datetime.now(timezone.utc).isoformat()
 prev={}
 try:prev=json.loads(get_setting(c,"sync_progress","{}") or "{}")
 except Exception:prev={}
 d={"status":status,"phase":phase,"done":int(done),"total":int(total),"current":str(current or ""),
    "new":int(new),"messages":int(messages),"error":str(error or ""),
    "started_at":started_at or prev.get("started_at") or now,"updated_at":now,
    "finished_at":now if status in ("done","failed","stopped") else None,"failed_channels":int(failed_channels or 0)}
 for k,v in extra.items():
  if v is not None:d[k]=v
 set_setting(c,"sync_progress",json.dumps(d,ensure_ascii=False));return d
def sync_status(c,now=None):
 """Derived status for the header: percent, rough ETA, stale (killed) detection."""
 now=now or datetime.now(timezone.utc)
 try:d=json.loads(get_setting(c,"sync_progress","{}") or "{}")
 except Exception:d={}
 last=get_setting(c,"last_sync")
 d.setdefault("status","idle");d.setdefault("done",0);d.setdefault("total",0);d.setdefault("new",0)
 d["last_sync"]=last
 def _t(v):
  try:return datetime.fromisoformat(str(v).replace("Z","+00:00"))
  except Exception:return None
 upd,sta=_t(d.get("updated_at")),_t(d.get("started_at"))
 d["percent"]=round(100*d["done"]/d["total"]) if d.get("total") else (100 if d["status"]=="done" else 0)
 d["eta_seconds"]=None;d["stale"]=False
 if d["status"] in ("running","stopping"):
  if upd and (now-upd).total_seconds()>600:d["stale"]=True
  elif sta and d["done"]>=3 and d["total"]>d["done"]:
   per=(now-sta).total_seconds()/d["done"];d["eta_seconds"]=max(0,int(per*(d["total"]-d["done"])))
 d["label"]=sync_label(d,now)
 return d
def _ago(t,now):
 if not t:return ""
 s=max(0,int((now-t).total_seconds()))
 if s<90:return "من لحظات"
 if s<3600:return f"من {s//60} دقيقة"
 if s<86400:return f"من {s//3600} ساعة"
 return f"من {s//86400} يوم"
def sync_label(d,now=None):
 now=now or datetime.now(timezone.utc)
 def _t(v):
  try:return datetime.fromisoformat(str(v).replace("Z","+00:00"))
  except Exception:return None
 if d.get("status")=="stopping":return "بيوقف التحديث…"
 if d.get("status")=="stopped":return "التحديث اتوقف — اللي وصل اتحفظ"
 if d.get("status")=="running":
  if d.get("stale"):return "التحديث وقف؟ آخر إشارة "+_ago(_t(d.get("updated_at")),now)+" — دوس تحديث"
  base=f"التحديث شغال: {d.get('done',0)} من {d.get('total',0)} قناة" if d.get("total") else "التحديث شغال: "+(d.get("phase") or "بيجهز")
  if d.get("current"):base+=f" — {d['current']}"
  if d.get("new"):base+=f" — جديد {d['new']}"
  if d.get("messages"):base+=f" — رسائل {d['messages']}"
  if d.get("thumb_count"):base+=f" — مصغرات {d['thumb_count']}"
  if d.get("thumb_bytes"):base+=f" (~{max(1,round(d['thumb_bytes']/1024))} كيلوبايت)"
  if d.get("failed_channels"):base+=f" — فشلت {d['failed_channels']} قناة والقديم محفوظ"
  eta=d.get("eta_seconds")
  if eta is not None:base+=" — فاضل تقريبًا "+(f"{eta} ثانية" if eta<90 else f"{round(eta/60)} دقيقة")
  return base
 if d.get("status")=="failed":return "آخر تحديث فشل — دوس تحديث وحاول تاني"
 last=_t(d.get("last_sync") or d.get("finished_at"))
 if d.get("failed_channels"):return f"آخر تحديث جزئي — فشلت {d['failed_channels']} قناة، والقديم محفوظ"
 if last:
  out="آخر تحديث "+_ago(last,now)+(f" — جديد {d['new']}" if d.get("new") else "")
  if d.get("messages"):out+=f" — رسائل {d['messages']}"
  if d.get("thumb_count"):out+=f" — مصغرات {d['thumb_count']}"
  if d.get("thumb_bytes"):out+=f" (~{max(1,round(d['thumb_bytes']/1024))} كيلوبايت)"
  return out
 return "لسه ما حصلش تحديث"
def queue_job(c,kind,payload=None):
 return _reliable_queue_job(c,kind,payload)

def _digest_seen_keys(category,code,photo_hash,channel_id,text):
 keys=[]
 if code:keys.append(f"code:{category}:{normalize_code(code)}")
 if photo_hash:keys.append(f"hash:{photo_hash}")
 if not code:
  _t=re.sub(r'\s+',' ',norm(text or '').strip().lower())
  if len(_t)>=60:keys.append("text:%s:%s"%(channel_id,hashlib.sha256(_t.encode()).hexdigest()))
 return keys
def _remember_digest_seen(c,rows):
 """Persistent seen registry: retention cleanup of items must not make
 an old repost look new again in a later digest."""
 try:
  c.execute("CREATE TABLE IF NOT EXISTS digest_seen(key TEXT PRIMARY KEY,category TEXT,first_seen_at TEXT)")
  now=datetime.now(timezone.utc).isoformat()
  for cat,code,ph,chid,txt in rows:
   for k in _digest_seen_keys(cat,code,ph,chid,txt):
    c.execute("INSERT OR IGNORE INTO digest_seen(key,category,first_seen_at) VALUES(?,?,?)",(k,cat,now))
  c.commit()
 except Exception:pass

def digest_window(now=None):
 """Current 10:00/16:00 Cairo batch window: since the previous slot.
 At 12:00 this is yesterday 16:00->today 10:00 batch (still open for
 picking); at 18:00 it is today 10:00->16:00. Returns UTC ISO bounds."""
 try:
  from zoneinfo import ZoneInfo;tz=ZoneInfo("Africa/Cairo")
 except Exception:tz=timezone(timedelta(hours=2))
 now=now or datetime.now(timezone.utc)
 if now.tzinfo is None:now=now.replace(tzinfo=timezone.utc)
 local=now.astimezone(tz); slots=[]
 for day_off in (-1,0,1):
  day=(local+timedelta(days=day_off)).date()
  for h in (10,16):slots.append(datetime(day.year,day.month,day.day,h,tzinfo=tz))
 slots=sorted(slots); past=[x for x in slots if x<=local]; latest=past[-1]
 start=slots[slots.index(latest)-1]
 return start.astimezone(timezone.utc).isoformat(),latest.astimezone(timezone.utc).isoformat()
def digest(c,category=None,now=None):
 """Main channels only, closed batch window [previous slot, slot).
 A model that already appeared in an earlier batch (same category+code,
 or same photo hash for no-code gold) or was already uploaded/duplicate
 on the website is hidden from the digest ONLY: it stays in the database
 and in manual preview/search. Men/kids channels never enter; Danila is
 a main gold channel in the account-17 folder/profile and stays."""
 try:repair_orphan_duplicates(c)
 except Exception:pass
 start,end=digest_window(now)
 q="SELECT i.*,"+THUMB_FALLBACK+",ch.name channel_name FROM items i LEFT JOIN channels ch ON ch.id=i.channel_id WHERE i.status='new' AND i.posted_at>=? AND i.posted_at<? AND COALESCE(i.section,CASE i.category WHEN 'shoes' THEN 'shoes_main' ELSE i.category END) IN ('shoes_main','bags','gold')";a=[start,end]
 if category:q+=" AND i.category=?";a.append(category)
 rows=[dict(r) for r in c.execute(q+" ORDER BY i.posted_at DESC,i.id DESC",a)]
 rows=[r for r in rows if not is_men_kids_channel(r.get("channel_name") or "",r.get("channel_id"))]
 # Earlier appearances in main sections, before this batch.
 prior_codes=set();prior_hashes=set();prior_texts=set()
 _prior_rows=list(c.execute("SELECT category,code,photo_hash,channel_id,text FROM items WHERE posted_at<? AND COALESCE(section,CASE category WHEN 'shoes' THEN 'shoes_main' ELSE category END) IN ('shoes_main','bags','gold')",(start,)))
 _remember_digest_seen(c,_prior_rows)
 seen_keys=set()
 try:seen_keys={r[0] for r in c.execute("SELECT key FROM digest_seen")}
 except Exception:pass
 for cat,code,ph,chid,txt in _prior_rows:
  if code:prior_codes.add((cat,normalize_code(code)))
  if ph:prior_hashes.add(ph)
  _t=re.sub(r'\s+',' ',norm(txt or '').strip().lower())
  if len(_t)>=60:prior_texts.add((chid,_t))
 uploaded_ids=set();uploaded_codes=set()
 try:
  if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_items'").fetchone():
   for iid,cat,code in c.execute("SELECT u.item_id,i.category,i.code FROM upload_items u LEFT JOIN items i ON i.id=u.item_id WHERE u.status IN ('uploaded','duplicate')"):
    uploaded_ids.add(iid)
    if code:uploaded_codes.add((cat,normalize_code(code)))
 except Exception:pass
 kept=[]
 for r in rows:
  code_n=normalize_code(r.get("code"))
  if r.get("id") in uploaded_ids:continue
  if any(k in seen_keys for k in _digest_seen_keys(r.get("category"),r.get("code"),r.get("photo_hash"),r.get("channel_id"),r.get("text"))):continue
  if code_n and ((r.get("category"),code_n) in prior_codes or (r.get("category"),code_n) in uploaded_codes):continue
  if not code_n and r.get("photo_hash") and r.get("photo_hash") in prior_hashes:continue
  _t=re.sub(r'\s+',' ',norm(r.get("text") or '').strip().lower())
  if not code_n and len(_t)>=60 and (r.get("channel_id"),_t) in prior_texts:continue
  kept.append(r)
 # Exact long-text repeats inside the batch (SSMAGR card x11) are one
 # repost, not eleven models; short generic captions never collapse.
 _seen_text=set();_uniq=[]
 for r in kept:
  _t=re.sub(r'\s+',' ',norm(r.get("text") or '').strip().lower())
  if not r.get("code") and len(_t)>=60:
   _k=(r.get("channel_id"),_t)
   if _k in _seen_text:continue
   _seen_text.add(_k)
  _uniq.append(r)
 return dedupe_rows(_uniq,cross_channel=True)
def _day_bound(v,end=False):
 """Date-only (YYYY-MM-DD) -> Cairo day bound in UTC ISO; datetimes pass through."""
 if not v:return v
 v=str(v).strip()
 if len(v)!=10:return v
 from datetime import datetime,time,timezone
 try:
  from zoneinfo import ZoneInfo;tz=ZoneInfo("Africa/Cairo")
 except Exception:
  from datetime import timedelta;tz=timezone(timedelta(hours=2))
 d=datetime.fromisoformat(v).date()
 bound=datetime.combine(d,time(23,59,59,999999) if end else time(0,0),tzinfo=tz)
 return bound.astimezone(timezone.utc).isoformat()
def preview_items(c,section=None,channel_id=None,date_from=None,date_to=None,price_from=None,price_to=None,q=None,color=None,include_excluded=False):
 try:repair_orphan_duplicates(c)
 except Exception:pass
 query="SELECT i.*,"+THUMB_FALLBACK+",ch.name channel_name FROM items i LEFT JOIN channels ch ON ch.id=i.channel_id WHERE i.status!='alert'"+("" if include_excluded else " AND i.status!='ignored'")+" AND "+_main_section_sql()+" AND i.posted_at>=?";a=[preview_cutoff(c=c)]
 if section:
  sections=tuple(s for s in (section if isinstance(section,(list,tuple,set)) else (section,)) if s in SECTIONS)
  if not sections:return []
  query+=" AND COALESCE(i.section,CASE i.category WHEN 'shoes' THEN 'shoes_main' ELSE i.category END) IN (%s)"%",".join("?"*len(sections));a.extend(sections)
 if channel_id:query+=" AND i.channel_id=?";a.append(int(channel_id))
 if date_from:query+=" AND i.posted_at>=?";a.append(_day_bound(date_from))
 if date_to:query+=" AND i.posted_at<=?";a.append(_day_bound(date_to,end=True))
 if price_from not in (None,""):query+=" AND i.price>=?";a.append(float(price_from))
 if price_to not in (None,""):query+=" AND i.price<=?";a.append(float(price_to))
 rows=[dict(r) for r in c.execute(query+" ORDER BY i.posted_at DESC,i.id DESC",a)]
 if q:
  needle=_fold(str(q)).strip();rows=[r for r in rows if needle in _fold((r.get("text") or "")+" "+(r.get("code") or ""))]
 if color:
  wanted=_fold(str(color)).strip()
  def _has_color(r):
   names=[]
   try:names+=json.loads(r.get("written_colors_json") or "[]")
   except Exception:pass
   names+=list(item_color_sizes(r).keys())
   return wanted in _fold(" ".join(map(str,names))+" "+(r.get("text") or ""))
  rows=[r for r in rows if _has_color(r)]
 return dedupe_rows(rows)

def pick(c,item_id,price):
 """Pick a main-section model for the website at the user's price."""
 if price is None or float(price)<=0:raise ValueError("price")
 try:repair_orphan_duplicates(c)
 except Exception:pass
 row=c.execute("SELECT * FROM items WHERE id=?",(item_id,)).fetchone()
 if not row:raise ValueError("الموديل مش موجود")
 rd=dict(row)
 if rd.get("section") not in SECTIONS and not (rd.get("section") is None and rd.get("category") in ("shoes","bags","gold")):
  raise ValueError("البند ده من قسم قديم مش شغال في البرنامج دلوقتي — محجوب عن الاختيار والرفع، وبياناته محفوظة زي ما هي")
 # Recompute live: a legacy row may predate block_reason, and photos/price
 # may have been repaired since ingest.
 _ch=c.execute("SELECT name FROM channels WHERE id=?",(rd.get("channel_id"),)).fetchone()
 block=override_deficiency_block(rd.get("block_reason") or item_block_reason(rd.get("text"),rd.get("photo_count"),rd.get("section"),rd.get("price"),rd.get("code"),rd.get("duplicate_of_msg_id"),_ch[0] if _ch else None),rd.get("grouping_warning"))
 if rd.get("status") in ("alert","ignored") or block:
  raise ValueError(block or "البند ده محجوب عن الاختيار")
 if rd.get("code"):
  try: others=list(c.execute("SELECT i.id,i.code,u.status FROM picks p JOIN items i ON i.id=p.item_id LEFT JOIN upload_items u ON u.item_id=i.id WHERE i.id!=?",(item_id,)))
  except Exception: others=[(r[0],r[1],None) for r in c.execute("SELECT i.id,i.code FROM picks p JOIN items i ON i.id=p.item_id WHERE i.id!=?",(item_id,))]
  for other in others:
   if other[2] in ("uploaded","duplicate","repair_needed"):continue
   if normalize_code(other[1])==normalize_code(rd["code"]):
    raise ValueError(f"نفس الكود {rd['code']} مختار قبل كده في بند تاني — بند واحد بس قابل للاختيار، والثاني محجوب")
   if same_code_ignoring_leading_zeros(other[1],rd["code"]):
    raise ValueError(f"تحذير صفر بادئ: الكود {rd['code']} شبه كود مختار {other[1]} بفرق صفر بادئ بس — ممكن يكون نفس الموديل؛ اتأكد بنفسك قبل الاختيار")
 c.execute("INSERT OR REPLACE INTO picks(item_id,website_price,target,created_at) VALUES(?,?,?,?)",(item_id,float(price),'website',datetime.now(timezone.utc).isoformat()))
 c.execute("UPDATE items SET status='picked' WHERE id=?",(item_id,));c.commit()


def _subcat(r):
 t=(r.get('text') or '').lower();cat=r.get('category')
 if cat=='bags':
  if 'بوك' in t or 'محفظ' in t:return 'بوك & محفظة'
  if 'كروس' in t:return 'شنط كروس'
  if 'باك' in t or 'ظهر' in t:return 'شنط باك'
  # «شنط كتف» is NOT a site type (real bag types: exactly 5). Never return
  # it and never silently convert it to another type: unknown (None) so
  # the user picks an approved type himself in review.
  if 'كتف' in t:return None
  if 'هاند' in t:return 'شنط هاند'
  return 'شنط شولدر'
 if cat=='gold':
  if 'خاتم' in t:return 'خاتم'
  if 'حلق' in t:return 'حلق'
  if any(x in t for x in ('اسورة','إسورة','انسيال','أساور','اساور')):return 'إسورة'
  if any(x in t for x in ('سلسلة','سلسله','كوليه')):return 'سلسلة'
  return None
 if any(x in t for x in ('هاف بوت','بوت','boot')):return 'هاف بوت'
 if any(x in t for x in ('صابو','كلوج','سابوه','clog','mule')):return 'صابو'
 if any(x in t for x in ('سليبر','slipper')):return 'سليبر'
 if any(x in t for x in ('هيلز','كعب','heels')):return 'هيلز'
 if any(x in t for x in ('كوتشي','اسنيكر','سنيكر','sneaker','skecher','اسكتشر','كونفرس')):return 'كوتشي'
 return 'شوز'
def _name(r):
 sub=_subcat(r);code=r.get('code')
 if r.get('category')=='gold':return short_gold_caption(r.get('text') or '') or 'دهب صيني'
 base={'شنط شولدر':'شنطة شولدر','شنط كروس':'شنطة كروس','شنط هاند':'شنطة هاند','شنط باك':'شنطة باك','بوك & محفظة':'بوك'}.get(sub,sub or ('شنطة' if r.get('category')=='bags' else 'موديل'))
 return f"{base} {code}" if code else base
def _sizes_list(r):
 if r.get('category')!='shoes':return [None]
 return parse_caption_sizes(r.get('text') or '')["sizes"] or [None]
_COLOR_NORM={'بني غامق':'بني','بني فاتح':'بني','رمادي غامق':'رمادي','رمادي فاتح':'رمادي','اخضر غامق':'أخضر','أخضر غامق':'أخضر','زيتي غامق':'زيتي','بينك':'وردي','pink':'وردي','سماوي':'لبني','نبيتي':'عنابي','برجاندي':'عنابي','اسود':'أسود','ابيض':'أبيض','احمر':'أحمر','ازرق':'أزرق','اصفر':'أصفر','اخضر':'أخضر','black':'أسود','white':'أبيض','beige':'بيج','brown':'بني','camel':'جملي','navy':'كحلي','blue':'أزرق','red':'أحمر','green':'أخضر','olive':'زيتي','yellow':'أصفر','orange':'برتقالي','gray':'رمادي','grey':'رمادي','silver':'فضي','gold':'ذهبي'}
def _color_names(r):
 t=norm(r.get('text') or '').lower();out=[]
 for cname in COLORS:
  pos=t.find(cname.lower())
  if pos>=0:out.append((pos,_COLOR_NORM.get(cname.lower(),cname)))
 seen=set();res=[]
 for _,n in sorted(out):
  if n not in seen:seen.add(n);res.append(n)
 return res
def catalog_product_problems(p):
 """Missing parts of an EXISTING site product, or [] if complete/unknown.
 A legacy catalog entry with only id/code/name/price carries no completeness
 evidence and is treated as an ordinary duplicate; a catalog entry that
 DOES carry visible/colours/images/sizes fields is judged on them, so a
 hidden product with no colours/sizes is «موجود ناقص», never a clean duplicate.
 An empty description is a normal state on the real site (143 of 336
 products, 31 of them coded — 20 Dec 2026 snapshot) and is NEVER a
 deficiency here."""
 if not isinstance(p,dict):return ["بيانات المنتج الموجود مش مفهومة"]
 if not any(k in p for k in ("visible","colors","images","sizes","category_id","category_name","description")):return []
 out=[]
 if p.get("visible") is False:out.append("مخفي")
 if "name" in p and not str(p.get("name") or "").strip():out.append("بلا اسم")
 if "price" in p:
  try:
   if float(p.get("price") or 0)<=0:out.append("بلا سعر")
  except Exception:out.append("سعره مش مفهوم")
 if ("category_id" in p or "category_name" in p) and not p.get("category_id") and not p.get("category_name"):out.append("بلا قسم")
 # empty description: normal on the site, not a problem (see docstring)
 colors=p.get("colors");images=p.get("images")
 if colors is not None:
  if not colors and not images:out.append("بلا ألوان ولا صور")
  elif colors and all(not (col.get("images") if isinstance(col,dict) else None) for col in colors):out.append("ألوانه بلا صور")
 elif images is not None and not images:out.append("بلا صور")
 size_rows=[]
 if isinstance(p.get("sizes"),list):size_rows+=p["sizes"]
 if isinstance(colors,list):
  for col in colors:
   if isinstance(col,dict) and isinstance(col.get("sizes"),list):size_rows+=col["sizes"]
 if ("sizes" in p or colors is not None) and not size_rows:out.append("بلا مقاسات")
 return out
def catalog_by_code(catalog):
 out={}
 for prod in catalog or []:
  if isinstance(prod,dict) and prod.get("code"):out.setdefault(normalize_code(prod["code"]),prod)
 return out
def _catalog_image_entries(p):
 entries=[]
 if isinstance(p.get("images"),list):entries+=p["images"]
 if isinstance(p.get("colors"),list):
  for col in p["colors"]:
   if isinstance(col,dict) and isinstance(col.get("images"),list):entries+=col["images"]
 if isinstance(p.get("image_fingerprints"),list):entries+=[{"fingerprint":x} for x in p["image_fingerprints"]]
 if isinstance(p.get("image_hashes"),list):entries+=[{"hash":x} for x in p["image_hashes"]]
 return entries
def _entry_fingerprint(entry):
 if isinstance(entry,dict):
  fp=entry.get("fingerprint") or entry.get("image_fingerprint")
  if isinstance(fp,dict) and fp.get("shape"):return fp
  for k in ("path","local_path","file"):
   if entry.get(k) and Path(str(entry[k])).exists():return image_fingerprint(str(entry[k]))
 return None
def catalog_gold_match(photo_paths,catalog):
 """Compare no-code gold photos against EXISTING catalog product photos.
 Returns None, or {level: strong|medium|unverified, product, problems,
 unverified}. Strong = block as duplicate/repair; medium/unverified =
 explicit warning that blocks approval until the user confirms in edit."""
 local=[image_fingerprint(f) for f in (photo_paths or []) if f]
 local=[x for x in local if x]
 if not local:return None
 best=None;unverified=0
 for prod in catalog or []:
  if not isinstance(prod,dict):continue
  cat_name=str(prod.get("category_name") or prod.get("category") or "")
  if cat_name and cat_name not in ("دهب صيني","gold","الساعات","watches"):continue
  if not cat_name and prod.get("code"):continue  # unknown category + code: not a gold candidate
  entries=_catalog_image_entries(prod)
  if not entries:continue
  fps=[_entry_fingerprint(e) for e in entries]
  if not any(fps):
   unverified+=1;continue
  for fp in fps:
   if not fp:continue
   for mine in local:
    d=fingerprint_distance(mine,fp)
    if not d:continue
    if d["shape"]<=6 and d["color_lab"]<=8:level="strong"
    elif d["shape"]<=14 and d["color_lab"]<=18:level="medium"
    else:continue
    cand={"level":level,"product":prod,"problems":catalog_product_problems(prod),"shape":d["shape"],"color_lab":d["color_lab"]}
    if best is None or (level=="strong" and best["level"]!="strong") or d["shape"]<best["shape"]:best=cand
 if best:
  best["unverified"]=unverified;return best
 if unverified:return {"level":"unverified","product":None,"problems":[],"unverified":unverified}
 return None
def _mark_upload(c,item_id,status,error,product_id=None):
 try:
  c.execute("CREATE TABLE IF NOT EXISTS upload_items(item_id INTEGER PRIMARY KEY,status TEXT DEFAULT 'pending',stage TEXT,provider TEXT,review TEXT,product_id TEXT,product_url TEXT,error TEXT,attempts INTEGER DEFAULT 0,updated_at TEXT)")
  c.execute("INSERT INTO upload_items(item_id,status,stage,error,product_id,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET status=excluded.status,stage=excluded.stage,error=excluded.error,product_id=COALESCE(excluded.product_id,upload_items.product_id),updated_at=excluded.updated_at",
            (item_id,status,"catalog-check",error,product_id,datetime.now(timezone.utc).isoformat()))
 except Exception:pass
# Approved site subcategories per category (real site types, verified
# 20 Dec 2026; bags exactly 5 — no «شنط كتف»). Mirrors ai_upload.CATEGORIES;
# kept in core so export_zip enforces it even when called directly,
# without the UI/ai_upload pre-export gate.
APPROVED_SUBCATEGORIES={
 "shoes":("كوتشي","شوز","هيلز","صابو","سليبر","هاف بوت"),
 "bags":("شنط شولدر","شنط كروس","شنط هاند","شنط باك","بوك & محفظة"),
 "gold":("سلسلة","خاتم","حلق","إسورة",None),
 "watches":(None,),
}
def _safe_repair_message(probs,gold=False):
 """Safe repair wording: followed literally it can never delete/hide a
 healthy selling product. No «اخفيه/امسحه» instruction, ever."""
 what="دهب موجود على الموقع بنفس الصورة لكن ناقص" if gold else "موجود على الموقع لكن ناقص"
 return (f"إصلاح مطلوب: {what} ("+"، ".join(probs)+") — مش هيترفع ولا هيتصدّر نسخة تانية. "
  "افتح رابط المنتج واتأكد إنه نفس الموديل: لو هو، كمّل الناقص من إدارة الموقع "
  "وبعدين أعد المحاولة فهيتعلّم مكرر سليم؛ لو مش متأكد سيبه زي ما هو — "
  "ما تحذفش وما تخفيش منتج ممكن يكون سليم وبيتباع")
def source_fingerprint(r):
 return hashlib.sha256("|".join([normalize_code(r.get("code")) or "",str(r.get("channel_id")),str(r.get("msg_id")),str(r.get("id"))]).encode()).hexdigest()
def export_archive(c,out,catalog=None,item_ids=None,mark_exported=False):
 """Build ONE approved-only website archive after catalog gates.

 The daily route does not mark anything exported merely because the
 file was built: upload_approved imports this same file first and only
 then records success, so a failed import can be retried as-is.
 export_zip() below keeps the old marked behaviour for direct tests.
 """
 if catalog is None:
  raise ValueError("لازم فحص كتالوج الموقع بالكود قبل تصدير ملف الاستيراد — التصدير محجوب لحد ما يتوفر الكتالوج")
 if not isinstance(catalog,list):
  raise ValueError("كتالوج الموقع مش مفهوم — التصدير محجوب")
 ensure_reliability_schema(c)
 rows=[dict(r) for r in c.execute("SELECT i.*,p.website_price,p.target FROM items i JOIN picks p ON p.item_id=i.id WHERE COALESCE(p.target,'website')='website' AND "+_main_section_sql()+" ORDER BY p.created_at,i.id")]
 plans={}; statuses={}
 try:
  for iid,status,review in c.execute("SELECT item_id,status,review FROM upload_items"):
   statuses[iid]=status
   if status in ('approved','failed','repair_needed') and review:
    try:plans[iid]=json.loads(review)
    except Exception:pass
 except Exception:pass
 exported={r[0] for r in c.execute("SELECT item_id FROM export_state WHERE status='exported'")}
 if item_ids is not None:
  wanted={int(x) for x in item_ids};rows=[r for r in rows if r['id'] in wanted]
 rows=[r for r in rows if isinstance(plans.get(r['id']),dict) and (r['id'] not in exported or (not mark_exported and item_ids is not None))]
 by_code=catalog_by_code(catalog);seen_codes=set()
 now=datetime.now(timezone.utc).isoformat();products=[];files=[];done=[];excluded=[]
 for r in rows:
  # Unapproved subcategory gate, enforced here too: a direct export_zip
  # call (no UI/ai_upload pre-gate) must never export e.g. legacy
  # «شنط كتف» nor mark it exported — it returns to review for the
  # user's explicit approved-type choice, other models export normally.
  _plan=plans[r['id']];_cat=_plan.get('category')
  if _cat not in APPROVED_SUBCATEGORIES or _plan.get('subcategory') not in APPROVED_SUBCATEGORIES[_cat] or _plan.get('subcategory_unapproved'):
   _bad=_plan.get('subcategory_unapproved') or _plan.get('subcategory')
   _mark_upload(c,r["id"],"awaiting_review",f"نوع غير معتمد: {_bad or 'فاضي'} — النوع ده مش موجود على الموقع، اتشال من ملف الاستيراد ومش هيتعلم مصدّر؛ اختار نوعًا معتمدًا بنفسك في «عدل» واحفظ واعتمد من جديد");continue
  block=r.get("block_reason") or item_block_reason(r.get("text"),r.get("photo_count"),r.get("section"),r.get("price"),r.get("code"),r.get("duplicate_of_msg_id"))
  if r.get("status") in ("alert","ignored") or block:
   _mark_upload(c,r["id"],"held",block or "البند محجوب عن التصدير");continue
  fp=source_fingerprint(r);pid=str(uuid.uuid5(uuid.NAMESPACE_URL,"shoozy:"+fp))
  code_n=normalize_code(r.get("code"))
  if code_n and code_n in seen_codes:
   _mark_upload(c,r["id"],"duplicate","نفس الكود موجود في نفس ملف الاستيراد — نسخة واحدة بس");continue
  if code_n:seen_codes.add(code_n)
  if code_n and code_n in by_code:
   existing=by_code[code_n];probs=catalog_product_problems(existing)
   if existing.get("id")==pid and (probs or len(existing.get("colors") or [])>len((plans[r['id']].get("colors") or []))):
    pass  # own incomplete/extra-row product: import read-back completes or refuses untouched
   elif probs:
    _mark_upload(c,r["id"],"repair_needed",_safe_repair_message(probs),existing.get("id"));excluded.append((r["id"],"repair_needed"));continue
   else:
    _mark_upload(c,r["id"],"duplicate","موجود على الموقع قبل كده بالكود — اتشال من ملف الاستيراد منعًا للتكرار",existing.get("id"));excluded.append((r["id"],"duplicate"));continue
  plan=plans[r['id']]
  photos=[dict(x) for x in c.execute("SELECT * FROM photos WHERE item_id=? ORDER BY msg_id",(r['id'],))]
  if plan.get("photo_msg_ids") and [int(x) for x in plan["photo_msg_ids"]]!=[int(ph["msg_id"]) for ph in photos]:
   _mark_upload(c,r["id"],"held","الصور اتغيرت بعد المراجعة — لازم تجهيز ومراجعة من جديد قبل الرفع");excluded.append((r["id"],"photos_changed"));continue
  # Originals are required only for the exact approved/selected photos.
  # Combined/removed photos were reviewed as thumbnails and are never
  # downloaded or exported.
  _sel=[]
  for _c in plan.get('colors') or []:
   _sel += [int(x) for x in (_c.get('photo_indexes') or ([_c['photo_index']] if _c.get('photo_index') else []))]
  if not photos or not _sel or any(not (1<=i<=len(photos)) or not is_original_photo(photos[i-1].get('full_path'),photos[i-1].get('thumb')) for i in _sel):
   excluded.append((r["id"],"originals_missing"));continue
  paths=[ph['full_path'] for ph in photos]
  cat=plan.get('category')
  if not r.get("code") and cat in ("gold","watches"):
   match=catalog_gold_match([paths[i-1] for i in _sel],catalog)
   if match and (match.get("product") or {}).get("id")==pid:
    match=None  # own incomplete/complete leftover handled by import read-back
   if match and match["level"]=="strong":
    prod=match["product"];probs=match["problems"]
    if probs:_mark_upload(c,r["id"],"repair_needed",_safe_repair_message(probs,gold=True),prod.get("id"))
    else:_mark_upload(c,r["id"],"duplicate","دهب بلا كود صورته مطابقة لمنتج موجود على الموقع — اتشال من ملف الاستيراد منعًا للتكرار",prod.get("id"))
    continue
   if match and match["level"] in ("medium","unverified") and not plan.get("ack_gold_match"):
    _mark_upload(c,r["id"],"held","دهب بلا كود: في تشابه/صور موجود على الموقع ما اتأكدتش — راجع وقارن الصور واعتمد التأكيد في المراجعة قبل التصدير")
    continue
  catname=plan.get('category_name') or {'shoes':'أحذية حريمي','bags':'شنطة','gold':'دهب صيني','watches':'الساعات'}.get(cat)
  if not catname:continue
  # Stable identity already computed above from the source item.
  sizes=expand_size_entries(plan.get('sizes') or []) or _sizes_list(r)
  colors=[];valid=True
  if cat in ('gold','watches'):
   idxs=(plan.get('colors') or [{}])[0].get('photo_indexes') or list(range(1,len(paths)+1))
   if len(idxs)>8:continue
   imgs=[]
   for j,idx in enumerate(idxs,1):
    if not (1<=int(idx)<=len(paths)):valid=False;break
    rel=f"images/{pid}/1-{j}.jpg";files.append((rel,paths[int(idx)-1]));imgs.append({'path':rel,'focus_x':0.5,'focus_y':0.5})
   if not valid or not imgs:continue
   colors=[{'id':str(uuid.uuid5(uuid.NAMESPACE_URL,f"shoozy:{fp}:c1")),'name':None,'hex':None,'sort':1,'images':imgs,'sizes':[{'id':str(uuid.uuid5(uuid.NAMESPACE_URL,f"shoozy:{fp}:s1-0")),'size':None,'status':'available','sold_at':None}]}]
  else:
   plan_colors=plan.get('colors') or []
   if not plan_colors or len(plan_colors)>8:continue
   seen=set()
   for j,cplan in enumerate(plan_colors,1):
    idx=cplan.get('photo_index') or ((cplan.get('photo_indexes') or [None])[0])
    if not idx or not (1<=int(idx)<=len(paths)) or int(idx) in seen:valid=False;break
    seen.add(int(idx));rel=f"images/{pid}/{j}-1.jpg";files.append((rel,paths[int(idx)-1]))
    csizes=expand_size_entries(cplan.get('sizes') or []) or sizes
    colors.append({'id':str(uuid.uuid5(uuid.NAMESPACE_URL,f"shoozy:{fp}:c{j}")),'name':cplan.get('name'),'hex':None,'sort':j,
      'images':[{'path':rel,'focus_x':0.5,'focus_y':0.5}],
      'sizes':[{'id':str(uuid.uuid5(uuid.NAMESPACE_URL,f"shoozy:{fp}:s{j}-{si}")),'size':sz,'status':'available','sold_at':None} for si,sz in enumerate(csizes)]})
   if not valid:continue
  # Description is generated from approved fields (never free text):
  # regenerate so sizes are always the expanded list, even for a plan
  # stored before this fix with a compact range in its description.
  desc=safe_description(catname,plan.get('subcategory'),[c.get('name') for c in colors],sizes if sizes!=[None] else [],r.get('sizes') if r.get('sizes') and 'x' in str(r.get('sizes')) else None)
  name=plan.get('name') or _name(r)
  mp=(r.get('price'),r.get('price_shop'),plan.get('merchant_price'))
  problems=[]
  problems+=description_problems(desc,mp,r.get('text'),r.get('code'))
  problems+=description_problems(name,mp,r.get('text'),r.get('code'))
  for _col in colors:
   if _col.get('name'):problems+=description_problems(_col['name'],mp,r.get('text'),r.get('code'))
  if problems:
   files=[f for f in files if not f[0].startswith(f"images/{pid}/")]
   _mark_upload(c,r["id"],"held","اتوقف قبل الرفع: "+"؛ ".join(dict.fromkeys(problems)));excluded.append((r["id"],"merchant_price_gate"));continue
  product=public_product({'id':pid,'name':name,'code':r.get('code'),'description':desc,
   'price':int(r['website_price']) if float(r['website_price']).is_integer() else r['website_price'],
   'old_price':None,'visible':True,'featured':False,'is_permanent':False,'listed_at':now,'created_at':now,
   'category_id':None,'category_name':catname,'subcategory_id':None,'subcategory_name':plan.get('subcategory'),'colors':colors})
  products.append(product);done.append({'item_id':r['id'],'product_id':pid,'fingerprint':fp,'code':r.get('code'),'price':r['website_price'],'plan':plan,'item':dict(r)})
 archive_id="arch-"+hashlib.sha256("|".join(sorted(x['product_id'] for x in done)).encode()).hexdigest()[:20] if done else f"arch-{int(datetime.now(timezone.utc).timestamp())}"
 archive={'archive_id':archive_id,'created_at':now,'part':1,'total_parts':1,'products':products}
 with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
  z.writestr('archive.json',json.dumps(archive,ensure_ascii=False,indent=2))
  for rel,path in files:z.write(path,rel)
 if mark_exported:
  for entry in done:
   c.execute("INSERT OR REPLACE INTO export_state(item_id,product_id,fingerprint,exported_at,archive_id,status) VALUES(?,?,?,?,?,'exported')",(entry['item_id'],entry['product_id'],entry['fingerprint'],now,archive_id))
  c.commit()
 return {"count":len(products),"products":products,"entries":done,"excluded":excluded,"archive_id":archive_id,"path":str(out)}
def export_zip(c,out,catalog=None):
 return export_archive(c,out,catalog=catalog,mark_exported=True)["count"]

def export_pending(c):
 """Website picks not yet exported/uploaded: (ready, waiting). 'waiting' = full photos still downloading."""
 try:
  approved={r[0] for r in c.execute("SELECT item_id FROM upload_items WHERE status IN ('approved','failed')")}
  exported={r[0] for r in c.execute("SELECT item_id FROM export_state WHERE status='exported'")};approved-=exported
 except Exception:approved=set()
 ready=[];waiting=[]
 for r in c.execute("SELECT i.id,i.code,i.block_reason,i.status FROM items i JOIN picks p ON p.item_id=i.id WHERE COALESCE(p.target,'website')='website' ORDER BY p.created_at,i.id"):
  if r[0] not in approved:continue  # manual review gate: unapproved never exports
  if r[2] or r[3] in ("alert","ignored"):continue  # blocked never exports
  ph=[dict(x) for x in c.execute("SELECT * FROM photos WHERE item_id=? ORDER BY msg_id",(r[0],))]
  _u=c.execute("SELECT review FROM upload_items WHERE item_id=?",(r[0],)).fetchone()
  try:_plan=json.loads(_u[0]) if _u and _u[0] else None
  except Exception:_plan=None
  _sel=[]
  for _c in ((_plan or {}).get('colors') or []):
   _sel += [int(x) for x in (_c.get('photo_indexes') or ([_c['photo_index']] if _c.get('photo_index') else []))]
  if not _sel:_sel=list(range(1,len(ph)+1))  # legacy approved plan without colours
  (ready if _sel and all(1<=i<=len(ph) and is_original_photo(ph[i-1].get('full_path'),ph[i-1].get('thumb')) for i in _sel) else waiting).append((r[0],r[1]))
 return ready,waiting

class AIFallback:
 def __init__(self,providers):self.providers=providers
 def classify(self,text):
  h=hashlib.sha256(text.encode()).hexdigest()
  for p in self.providers:
   try:
    r=p(text)
    if r:return r
   except Exception:continue
  return "review"

def repair(c):
 """Re-parse/filter main-section rows already pulled (ads/men ->
 ignored, dividers/no-price/zero-photo -> explicit block reason,
 prices fixed incl. «بدلا من» never becoming the shop price).
 Legacy rows under a removed section are skipped untouched."""
 n=0
 for r in list(c.execute("SELECT i.id,i.text,ch.folder,i.section,i.photo_count,i.status,i.duplicate_of_msg_id,ch.name,i.channel_id,i.category FROM items i LEFT JOIN channels ch ON ch.id=i.channel_id WHERE "+_main_section_sql())):
  text=r[1] or "";d=parse_details(text,section=r[3],channel_id=r[8],photo_count=r[4],category=r[9],channel_name=r[7])
  excluded=exclusion_reason(text,r[2] or "",r[3],r[7],r[4],channel_id=r[8])
  if not excluded and d.get("extraction_status")=="excluded":
   excluded="مستبعد: رجالي/أطفالي أو إعلان — محفوظ للمراجعة ومش هيدخل اختيار ولا رفع"
  _dup=r[6] if d.get("code") else None  # stale fake-code duplicate clears
  block=excluded or item_block_reason(text,r[4],r[3],d["price"],d["code"],_dup,r[7])
  if excluded:
   d=dict(d);d["extraction_status"]="excluded"
   d["extraction_reasons"]=list(dict.fromkeys(list(d.get("extraction_reasons") or [])+["excluded_men_kids" if (men_kids(text) or is_men_kids_channel(r[7] or "",r[8])) else "excluded_ad_or_divider"]))
  picked=bool(c.execute("SELECT 1 FROM picks WHERE item_id=?",(r[0],)).fetchone())
  if excluded:
   if not picked:c.execute("UPDATE items SET status='ignored',code=?,price=?,price_shop=?,sizes=?,block_reason=? WHERE id=?",(d["code"],d["price"],d["price_shop"],d["sizes"],block,r[0]))
   else:c.execute("UPDATE items SET code=?,price=?,price_shop=?,sizes=?,block_reason=? WHERE id=?",(d["code"],d["price"],d["price_shop"],d["sizes"],block,r[0]))
  else:
   st="new" if r[5] in ("alert","ignored") and not picked else r[5]
   c.execute("UPDATE items SET status=?,code=?,price=?,price_shop=?,sizes=?,block_reason=? WHERE id=?",(st,d["code"],d["price"],d["price_shop"],d["sizes"],block,r[0]))
  c.execute("UPDATE items SET duplicate_of_msg_id=?,extraction_status=?,extraction_reasons=?,color_sizes_json=?,written_colors_json=?,price_scope=?,profile_layer=? WHERE id=?",(_dup,d.get("extraction_status"),json.dumps(d.get("extraction_reasons") or [],ensure_ascii=False),json.dumps(d.get("color_sizes") or {},ensure_ascii=False),json.dumps(d.get("written_colors") or [],ensure_ascii=False),d.get("price_scope"),d.get("profile_layer"),r[0]))
  n+=1
 c.commit()
 try:repair_orphan_duplicates(c)
 except Exception:pass
 return n


def final_price_ambiguity(text):
 """'السعر 300 بدلا من 250' (new price HIGHER than the old one) is contradictory: never pick a number silently."""
 t=norm(text or '')
 def n(x):return float(x.replace(',',''))
 m=re.search(r'(\d[\d,]*)\s*(?:بدل(?:ا)?(?:\s*من)?|بدلاً\s*من)\s*(\d[\d,]*)',t)
 if m and n(m.group(1))>=100 and n(m.group(2))>=100 and n(m.group(1))>n(m.group(2)):
  return f"سعر التاجر متناقض ({m.group(1)} بدلا من {m.group(2)}) — اتأكد من المنشور"
 return None
def sizes_from_text(s):
 """Sizes typed by hand in the review form: '37-41' = 37..41 (never just the two ends)."""
 return parse_caption_sizes("مقاس "+(s or ""))["sizes"]
def size_tokens(text):
 """Every shoe-size-looking number the merchant wrote (after prices, codes, phones, dimensions are removed)."""
 t=_fold(text or "")
 t=re.sub(r'https?://\S+|t\.me/\S+|wa\.me/\S+',' ',t)
 t=re.sub(r'(?:\+?20)?0?1[0125]\d[\s\-]?\d{3}[\s\-]?\d{4}',' ',t)
 t=re.sub(r'\b\d{1,2}\s*[*x×]\s*\d{1,2}\b',' ',t)
 t=strip_prices(t)
 t=re.sub(r'\b(art|coda|code|الكود|كود|رقم الموديل)\b\s*[.:;#\-]*\s*[a-z0-9]+(?:-[a-z0-9]+)*',' ',t)
 t=re.sub(r'(?m)^\s*(?:[a-z]{1,5}\d{2,9}|\d{1,9}[a-z]{1,4}|[a-z]+(?:-[a-z0-9]+)+)\s*$',' ',t)  # bare code line
 t=re.sub(r'\b(?:19|20)\d{2}\b',' ',t)
 return {_size_value(m.group(1)) for m in SIZE_RE.finditer(t)}
def plan_size_gap(text,plan_sizes):
 """Sizes written in the merchant text that the plan does not carry (the '38 39 40 instead of 37-41' failure)."""
 have=set()
 for x in plan_sizes or []:
  try:have.add(_size_value(str(x).strip()))
  except Exception:pass
 return [int(x) if float(x).is_integer() else float(x) for x in sorted(size_tokens(text)-have)]
