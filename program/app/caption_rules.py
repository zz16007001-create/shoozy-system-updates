#!/usr/bin/env python3
"""Merged strong caption extractor used by the original program; review gates remain.
Copy of the 2026-12-21 extractor with only the documented review gaps fixed:
single colour-size, labelled year-like codes, gated short gold prices,
decimal/sane bag dimensions, colour->sizes map. Main channels only.
No network, no media. Colours are returned only when written in text.
"""
import json, os, re, unicodedata
AR=str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹','01234567890123456789')
COLORS=['اسود','أسود','ابيض','أبيض','اوف وايت','بيج','هافان','بني','بنى','كافيه','جملي','رمادي','فضي','دهبي','ذهبي','احمر','أحمر','نبيتي','عنابي','برجاندي','برجندي','بينك','وردي','فوشيا','موف','بنفسجي','ازرق','أزرق','لبني','سماوي','اخضر','أخضر','زيتي','اصفر','أصفر','برتقالي','جينز','كحلي','شفاف','سيلفر','جولد','روز جولد','كافية','روز','چينز','جينز فاتح','جينز غامق','لبنى','رمادى','نبيتى','هفان','بنك','سلفر','كافي','بلو','اوكسيدي','جراي','فضى','بيچ','نبنتي','سليفر','اورانج','تايجر','مينت','منت','بيبي بلو','فيروزي','تركوازي','رصاصي','خشبي','فسفوري','مستردة','شامبين','نحاسي','كريمي','سكري','طوبي','خردلي','لافندر','خوخي','كاكي','مارون','ليموني','فانيلا','لاتيه','قهوي','ليلكي','عسلي','كشمير','سيمون','اوفوايت','بني غامق','بني فاتح','رمادي غامق','رمادي فاتح','اخضر غامق','زيتي غامق']
MENKIDS=['رجالي','رجالى','رجال','اطفالي','أطفالي','اطفال','أطفال','kids','children','men']
def norm(t):
 t=unicodedata.normalize('NFKC',t or '').translate(AR)
 t=t.replace('ـ','').replace('\ufe0f','').replace('\u200f','').replace('\u200e','')
 return t
def _uniq(xs):
 out=[]
 for x in xs:
  if x not in out: out.append(x)
 return out

_CODE_BAD_SUFFIX=("LE","EGP","CM","MM","ML","KG","PCS","PC","EU","FR","US","UK","K","L","G","X")
def _bad_code_candidate(cand,following="",labelled=False):
 c=re.sub(r'\s+','',cand or '').upper(); f=(following or '').lstrip()
 if (following or '')[:1].isdigit():return True
 if re.fullmatch(r'01[0125]\d{8}',c):return True
 # Labelled letter-first «Code : LE9» is a code; digit-first amounts
 # («115LE») and unlabelled LE100 stay rejected (measured idx98).
 if re.match(r'(?:LE|EGP)\d',c) and not (labelled and re.fullmatch(r'(?:LE|EGP)\d{1,7}',c)):return True
 m=re.fullmatch(r'\d+(?:\.\d+)?([A-Z]{1,3})',c)
 if m and m.group(1) in _CODE_BAD_SUFFIX:return True
 if re.match(r'(?:LE|EGP|CM|MM|ML|KG|PCS|PC|EU|FR|US|UK)(?![A-Za-z])',f,re.I):return True
 if re.match(r'-\s*(?:3\d|4[0-5])(?!\d)',f) and re.fullmatch(r'(?:3\d|4[0-5])',c):return True
 return False
def extract_code(t):
 t=norm(t); cands=[]
 # labelled codes, incl colon/dash variants; preserve leading zeros
 for m in re.finditer(r'(?i)(?:\bArt\b|\bCode\b|\bCoda\b|كود\s*الموديل|الكود|كود)\s*[:\-/]?\s*\(?\s*([A-Za-z]{1,5}\s*[- ]?\d{1,7}[A-Za-z]?|\d{1,7}-[A-Za-z0-9]{1,4}|\d{3,7}(?:/\d{1,3})?)\)?',t):
  v=re.sub(r'\s+','',m.group(1)).upper()
  # amount/unit/grade/quantity/phone is never a code, even labelled
  if _bad_code_candidate(v,t[m.end():m.end()+12],labelled=True): continue
  if re.fullmatch(r'(?:3\d|4[0-5])-(?:3\d|4[0-5])',v): continue  # size range, not a code
  # explicit label wins over year-like shape, e.g. Art 1951
  cands.append(v)
 if not cands:
  for line in t.splitlines():
   m=re.fullmatch(r'\s*([A-Za-z]{1,4}-?\d{3,7})\s*',line)
   if m and not _bad_code_candidate(m.group(1)): cands.append(m.group(1).upper())
 cands=_uniq(cands)
 if len(cands)==1: return cands[0],cands,[]
 if len(cands)>1: return None,cands,['multiple_codes']
 return None,[],[]
def _num(s):
 s=str(s).replace(',','')
 return float(s) if '.' in s else int(s)

# --- experimental merged fixes (documented gaps only) ---
_GOLD_REJECT=('شحن','زيادة','زياده','توصيل','حجز','عربون','واتس','هاتف','تليفون','عيار','مقاس','خصم الشحن')
_GOLD_WORDS=('طقم','انسيال','إنسيال','سلسلة','سلسله','خاتم','حلق','كوليه','اسورة','إسورة','اسوره','خلخال','قطعة','قطعه','استلس','استانلس','دهب','ذهب','صيني','غويشة','غويشه','دبلة','دبله','تعليقة','تعليقه','بريمة','بريمه')
def _gold_context_reject(line):
 return any(w in line for w in _GOLD_REJECT)
def _gold_short_prices(t):
 """Short gold price forms, gated by context. Returns candidate values.
 Accepts 'ب50' / 'ب 50' and a bare number on a gold-product line or alone
 on its own line. Rejects shipping/increase/booking/phone/grade contexts,
 the stainless grade 316, phones and year-like numbers."""
 cands=[]
 for line in t.splitlines():
  if _gold_context_reject(line): continue
  if re.search(r'01\d{9}',line): continue
  for m in re.finditer(r'(?<![\u0600-\u06FFA-Za-z0-9])بـ?\s*(\d{2,4})(?!\d)',line):
   v=int(m.group(1))
   if 10<=v<=10000 and v!=316 and not (1900<=v<=2099): cands.append(v)
  # bare number: whole line, or trailing number on a gold-product line
  m=re.fullmatch(r'\s*(\d{2,4})\s*(?:جنيه|ج)?[^\u0600-\u06FFA-Za-z0-9]*',line)
  if m:
   v=int(m.group(1))
   if 10<=v<=10000 and v!=316 and not (1900<=v<=2099): cands.append(v)
   continue
  if any(w in line for w in _GOLD_WORDS):
   m=re.search(r'(?<!\d)(\d{2,4})\s*(?:جنيه|ج)?\s*$',line.strip())
   if m:
    v=int(m.group(1))
    # trailing 316 after a product word is the stainless grade, not a price
    if 10<=v<=10000 and v!=316 and not (1900<=v<=2099): cands.append(v)
 return _uniq(cands)
_COLOR_CANON={'أسود':'اسود','أبيض':'ابيض','أحمر':'احمر','أزرق':'ازرق','أخضر':'اخضر','أصفر':'اصفر','بنى':'بني','ذهبي':'دهبي','كافية':'كافيه','چينز':'جينز','لبنى':'لبني','رمادى':'رمادي','نبيتى':'نبيتي','هفان':'هافان','بنك':'بينك','سلفر':'سيلفر','كافي':'كافيه','فضى':'فضي','بيچ':'بيج','نبنتي':'نبيتي','سليفر':'سيلفر','رصاصي':'رمادي','منت':'مينت','بلو':'ازرق','برجاندي':'برجندي','اوفوايت':'اوف وايت'}
def _canon_color(c):
 c=c.strip()
 if c.startswith('ال') and c[2:] in COLORS: c=c[2:]
 return _COLOR_CANON.get(c,c)

# --- jeans: material word, colour only in colour position (22 Dec 2026) ---
# Measured: «كوتشي فاشون چينز خطير» (BRAVO idx16) and «خامه چينز» (bags)
# are material/style, NOT a written colour; «اسود چينز» (SHOEZK idx32) and
# «اسود بيج چينز» are a colour list, so jeans IS a colour there. No
# «لون جينز» occurs in the 7,298-message raw pull, but an explicit colour
# label («لون جينز») and a shade («جينز فاتح/غامق») stay colours.
_JEANS_WORDS=('جينز','چينز')
_JEANS_FILLER={'متاح','متوفر','متوفره','متوفرة','موجود','موجوده','موجودة','فقط','و','في','فى','ف','x','لون','اللون','الوان','ألوان','الوانه','ألوانه','لونه','باللون','بلون','مقاس','مقاسات','المقاس','المقاسات','size','sizes','قالب','مظبوط','السعر','سعر','price','code','art','كود','فاتح','غامق','black','white','beige','brown','camel','navy','blue','red','pink','green','olive','yellow','orange','gray','grey','silver','gold','burgundy'}
def _jeans_token(tok):
 t=tok.strip()
 for pre in ('وال','ال','و'):
  if t.startswith(pre) and t[len(pre):] in _JEANS_WORDS:return 'جينز'
 return 'جينز' if t in _JEANS_WORDS else None
def _colour_token(tok):
 t=tok.strip()
 if _jeans_token(t):return 'جينز'
 for pre in ('وال','ال','و'):
  if t.startswith(pre) and (t[len(pre):] in COLORS or t[len(pre):] in _JEANS_FILLER):t=t[len(pre):];break
 if t in COLORS:return _canon_color(t)
 if t in _JEANS_FILLER:return t
 return None
def jeans_colour_written(text):
 """True only when جينز/چينز is written AS a colour: explicit colour
 label («لون جينز»), a shade («جينز فاتح», not after a material word),
 or a colour-list line whose words are colours/filler only («اسود
 چينز», «اسود بيج چينز 37 38», «چينز» alone, «چينز 37-41»). Material/
 style wording («خامه چينز», «كوتشي فاشون چينز خطير», «ستايل چينز»,
 a shop name, a hashtag) is never a written colour."""
 t=norm(text or '').lower()
 t=re.sub(r'https?://\S+|t\.me/\S+|#\S+',' ',t)
 if not any(w in t for w in _JEANS_WORDS):return False
 # explicit colour label, with no material word between label and jeans
 for m in re.finditer(r'(?:باللون|بلون|اللون|لون|ألوانه|الوانه|ألوان|الوان|لونه)([^\n]{0,24}?)(?<![\u0600-\u06FF])(?:وال|و|ال)?(?:جينز|چينز)(?![\u0600-\u06FF])',t):
  if not re.search(r'خام[ةه]|ماتريال|قماش|ستايل|ثابت',m.group(1)):return True
 # shade, unless a material word directly precedes it; a conjunction
 # prefix («... وروز جولد وجينز فاتح», audit S30) is still a shade
 for m in re.finditer(r'(?<![\u0600-\u06FF])(?:وال|و|ال)?(?:جينز|چينز)\s+(?:ال)?(?:فاتح|غامق)(?![\u0600-\u06FF])',t):
  if not re.search(r'(?:خام[ةه]|ماتريال|قماش|ستايل)\s*$',t[:m.start()]):return True
 # jeans with its own sizes, in list position (line start, after a
 # colour/availability word, or after a size range): «چينز 37 38» is a
 # colour with a partial list and must reach the conflict gate, while
 # «كوتشي چينز 37:41» (product noun before it) stays material + range.
 _J=r'(?:وال|و|ال)?(?:جينز|چينز)'
 _SZ=r'(?:3\d|4[0-5])(?!\d)'
 if re.search(r'(?m)^\s*'+_J+r'\s*[:\-]?\s*'+_SZ,t):return True
 _pre_col='|'.join(re.escape(c) for c in sorted(COLORS,key=len,reverse=True))
 if re.search(r'(?<![\u0600-\u06FF])(?:'+_pre_col+r'|متاح|متوفر|'+_SZ+r'(?:\s*[-:]\s*'+_SZ+r')?)\s+'+_J+r'\s*[:\-]?\s*'+_SZ,t):return True
 if re.search(r'(?<![\u0600-\u06FF])'+_J+r'\s+(?:'+_pre_col+r')\s*[:\-]?\s*'+_SZ,t):return True
 # embedded colour list on a descriptive line: jeans beside another
 # colour and then price/code/size/end («... اسود بيج چينز السعر 300»);
 # a descriptive word after it («اسود جينز خطير») keeps it material.
 _tail=r'(?=\s*(?:$|\n|السعر|سعر|price|code|art|كود|'+_SZ+r'))'
 if re.search(r'(?<![\u0600-\u06FF])(?:'+_pre_col+r')\s+(?:(?:'+_pre_col+r')\s+)?'+_J+_tail,t,re.I):return True
 if re.search(r'(?<![\u0600-\u06FF])'+_J+r'\s+(?:'+_pre_col+r')'+_tail,t,re.I):return True
 # colour-list line: every word is a colour or filler (numbers ignored)
 for line in t.splitlines():
  toks=re.findall(r'[A-Za-z\u0600-\u06FF]+',line)
  if not any(_jeans_token(x) for x in toks):continue
  if all(_colour_token(x) for x in toks):return True
 return False

# --- double size range «38-39 : 42-43» = the full span 38..43 ---
# The merchant writes the two END pairs of the range (measured FARIDA
# idx53, GT 38-43; the same grammar size_groups already used). Inner
# pairs are adjacent sizes, the outer separator differs from the inner
# one (so an explicit list «37-38-39-40» is never a double range), and
# the pairs ascend. Anything else pair-shaped is reversed/ambiguous and
# must stay gated, never silently expanded.
_DOUBLE_RANGE_RE=re.compile(
 r'(?<![0-9])(3\d|4[0-5])\s*([-–—~〰️:/])\ufe0f?\s*(3\d|4[0-5])'
 r'\s*([:\-/–—~〰️]|الى|إلى|الي|لـ?|to)\ufe0f?\s*'
 r'(3\d|4[0-5])\s*([-–—~〰️:/])\ufe0f?\s*(3\d|4[0-5])(?![0-9])',re.I)
def double_size_ranges(text):
 """All double-range occurrences: [{start,end,lo,hi,kind}] where kind
 is 'valid' (expand lo..hi) or 'reversed' (gate, never expand)."""
 t=norm(text or ''); out=[]
 for m in _DOUBLE_RANGE_RE.finditer(t):
  a,b,c,d=(int(m.group(i)) for i in (1,3,5,7))
  if m.group(2)!=m.group(6) or m.group(4).strip()==m.group(2):continue
  if abs(b-a)!=1 or abs(d-c)!=1:continue
  if b==a+1 and d==c+1 and c>b and d-a<=15:
   out.append({'start':m.start(),'end':m.end(),'lo':a,'hi':d,'kind':'valid'})
  else:
   out.append({'start':m.start(),'end':m.end(),'lo':a,'hi':d,'kind':'reversed'})
 return out
def extract_color_sizes(t):
 """Structured colour -> sizes map from written colour lines.
 e.g. 'بيج 37 39 / رمادي 38' -> {'بيج':[37,39],'رمادي':[38]}.
 A single size after a colour counts. Sizes are 35-46 (optional .5);
 a written range after a colour is expanded. Price/code words end a segment."""
 t=norm(t); out={}
 colors=sorted(COLORS,key=len,reverse=True)
 one='(?<![\\u0600-\\u06FF])و?(?:ال)?(?:'+'|'.join(re.escape(c) for c in colors)+r')(?![\u0600-\u06FF])'
 pat=re.compile(r'('+one+r'(?:\s*(?:x|\*)\s*|\s+(?:فى|في|ف)\s+)'+one+r'|'+one+r')')
 for line in t.splitlines():
  if re.search(r'(?i)price|code|art|كود',line) and not re.search(r'\d{2}\s*[/ ]',line):
   # still allow colour sizes before a code on the same line; segments are cut below
   pass
  matches=list(pat.finditer(line)); pending=[]
  for i,m in enumerate(matches):
   seg=line[m.end():(matches[i+1].start() if i+1<len(matches) else len(line))]
   seg=re.split(r'(?i)سعر|price|بدل|art|code|كود|جنيه',seg)[0]
   sizes=[]
   for _dr in double_size_ranges(seg):
    if _dr['kind']=='valid':
     sizes=list(range(_dr['lo'],_dr['hi']+1))
     seg=seg[:_dr['start']]+' '+seg[_dr['end']:]
     break
   rm=re.search(r'(?:من\s*)?(3[5-9]|4[0-6])\s*(?:-|–|—|ل|الى|إلى|لحد)\s*(3[5-9]|4[0-6])(?!\d)',seg) if not sizes else None
   if rm and int(rm.group(1))<=int(rm.group(2)) and int(rm.group(2))-int(rm.group(1))<=11:
    sizes=list(range(int(rm.group(1)),int(rm.group(2))+1))
    seg=seg[:rm.start()]+' '+seg[rm.end():]
   for n in re.findall(r'(?<!\d)(3[5-9]|4[0-6])(?:[.,]5)?(?!\d)',seg):
    v=float(n+'.5') if re.search(re.escape(n)+r'[.,]5(?!\d)',seg) else int(n)
    if v not in sizes: sizes.append(v)
   key='x'.join(_canon_color(part) for part in re.split(r'\s*(?:x|\*)\s*|\s+(?:فى|في|ف)\s+',m.group(1)))
   before=line[max(0,m.start()-14):m.start()]
   if re.search(r'نفد|خلص|انتهى|انتهت|غير متاح',before) or re.search(r'خلص|نفد|انتهى|انتهت',seg):
    pending=[]; continue  # sold-out colour is not available stock
   if sizes:
    for k in pending+[key]:
     cur=out.setdefault(k,[])
     for v in sizes:
      if v not in cur: cur.append(v)
    pending=[]
   elif seg.strip() in ('','و','/','و/','،','و،'):
    pending.append(key)  # اسود وبيج 37 38: sizes are shared
   else:
    pending=[]
 for k in out: out[k]=sorted(out[k])
 if not jeans_colour_written(t):
  for k in [k for k in out if k in ('جينز','چينز','جينز فاتح','جينز غامق')]:del out[k]
 return out
def max_color_size_count(color_sizes):
 return max((len(v) for v in (color_sizes or {}).values()),default=0)

def extract_prices(t,section=None,channel_type='main'):
 t=norm(t); flags=[]; vals={}
 # shipping/deposit/increase amounts are never the product price, any section
 t=re.sub(r'(?<!\d)(\d{1,3})[.,](\d{3})(?!\d)',r'\1\2',t)  # 1,200 thousands
 t=re.sub(r'(?:خصم\s*)?(?:الشحن|شحن|عربون(?:\s*الحجز)?|التوصيل|توصيل|مقدم|جدية\s*حجز|رسوم(?:\s*توصيل)?|مصاريف(?:\s*(?:الشحن|توصيل))?|تكلفة\s*الشحن|زيادة|زياده|بدل\s*شحن)[^0-9\n]{0,20}?\d[\d,]*(?:\.\d+)?\s*(?:جنيه|ج\.?م|ج\b)?',' ',t)
 t=re.sub(r'\d[\d,]*(?:\.\d+)?\s*(?:جنيه|ج\b)\s*(?:شحن|توصيل|عربون)',' ',t)
 # uniform-price wording (a sale post inside a main channel: the price
 # is extracted, the grouping gate in the reader/core holds it)
 m=re.search(r'(?:اي|أي)\s*قطع[ةه][^0-9]{0,30}?ب\s*(\d{2,5})',t)
 if m: vals['uniform']=_num(m.group(1))
 m=re.search(r'سعر\s*موحد[^0-9]{0,30}?(\d{2,5})',t)
 if m: vals.setdefault('uniform',_num(m.group(1)))
 # labelled online/shop, both orders and Arabic labels
 pats={
 'online':[r'(?i)price\s*online\s*[:/]?\s*(\d+(?:\.\d+)?)',r'(?i)online\s*price\s*[:/]?\s*(\d+(?:\.\d+)?)',r'(?i)(?:^|\n)\s*online\s*[:/]\s*(\d+(?:\.\d+)?)',r'(?:سعر\s*(?:البيع\s*)?)?\(?\s*(?:ال)?(?:اونلاين|أونلاين|اون\s*لاين)\s*\)?\s*:?\s*(\d{2,5}(?:\.\d+)?)',r'لتجار\s*الأون\s*لاين\s*:?\s*(\d+(?:\.\d+)?)'],
 'shop':[r'(?i)price\s*shop\s*[:/]?\s*(\d+(?:\.\d+)?)',r'(?i)shop\s*price\s*[:/]?\s*(\d+(?:\.\d+)?)',r'(?i)(?:^|\n)\s*shop\s*[:/]\s*(\d+(?:\.\d+)?)',r'(?:سعر\s*)?(?:المحل|محل)\s*:?\s*(\d{2,5}(?:\.\d+)?)',r'لاصحاب\s*المحلات\s*:?\s*(\d+(?:\.\d+)?)',r'(?:السعر\s*)?الجملة\s*:?\s*(\d+(?:\.\d+)?)'],
 }
 for k,ps in pats.items():
  found=[]
  for p in ps: found += [_num(x) for x in re.findall(p,t,re.I)]
  found=_uniq(found)
  if len(found)==1: vals[k]=found[0]
  elif len(found)>1: flags.append(f'multiple_{k}_prices'); vals[k+'_candidates']=found
 # final price after/before; X بدل من Y, X بدلا من Y, بعد الخصم X
 # (merchant wording inside main-channel captions; the final amount
 # is the current price, the old amount never is)
 m=re.search(r'(?:قبل\s*(\d+)\s*(?:ج|جنيه)?\s*)?بعد\s*(\d+)\s*ج',t)
 if m: vals['final_price']=_num(m.group(2))
 m=re.search(r'من\s*اول\s*\d+\s*قطع\s*ب\s*(\d+)',t)
 if m: vals['quantity_price']=_num(m.group(1))
 disc=[]
 for p in [r'(\d+(?:\.\d+)?)\s*(?:جنيه(?!\w)|ج\.م(?!\w)|ج(?!\w)|le\b)?\s*(?:بدل[اًا]*|بدال)\s*(?:من\s*)?\d+',r'بعد\s*(?:ال)?خصم\s*(?:\d+\s*[٪%]\s*=\s*(\d+(?:\.\d+)?)|:?\s*(\d+(?:\.\d+)?)(?!\d|\.\d|\s*[٪%]))',r'السعر\s*داخل\s*العرض\s*:?\s*(\d+(?:\.\d+)?)']:
  disc += [_num(x[0] or x[1]) if isinstance(x,tuple) else _num(x) for x in re.findall(p,t,re.I)]
 disc=_uniq(disc)
 if len(disc)==1: vals['final_price']=disc[0]
 elif len(disc)>1: flags.append('multiple_final_prices'); vals['final_price_candidates']=disc
 for label,key in [(r'(?:سعر\s*)?(?:الدسته|الدستة)\s*:?\s*(\d+)','dozen_price'),(r'(?:سعر\s*(?:الطقم\s*(?:الكامل)?|طقم\s*كامل)|طقم\s*كامل)\s*:?\s*(\d+)','set_price')]:
  m=re.search(label,t)
  if m: vals[key]=_num(m.group(1))
 for label,key in [(r'(?:سعر\s*)?قطاعي\s*:?\s*(\d+)','retail'),(r'(?:سعر\s*)?جملة\s*مشكل\s*:?\s*(\d+)','mixed_wholesale'),(r'سعر\s*الجملة\s*المشكل\s*:?\s*(\d+)','mixed_wholesale'),(r'سعر\s*(?:ال)?جملة(?!\s*مشكل)\s*:?\s*(\d+)','wholesale'),(r'سعر\s*جملة\s*محلات\s*:?\s*(\d+)','shop_wholesale'),(r'سعر\s*جملة\s*مشكل\s*:?\s*(\d+)','mixed_wholesale'),(r'سعر\s*القطعة\s*:?\s*(\d+)','piece')]:
  m=re.search(label,t)
  if m: vals[key]=_num(m.group(1))
 # bundle offer: quantity for one amount is not the piece price
 _QTY=r'(?<!\d)(?:[2-9]|1[0-2]|اتنين|الاتنين|اثنين|الاثنين|تلاتة|ثلاثة|التلاتة|اربعة|أربعة|خمسة|ستة|سبعة|تمانية|ثمانية|تسعة|عشرة|قطعتين|القطعتين|حبتين)(?!\d)'
 _bm=re.search(r'(?:العرض\s*:?\s*)?'+_QTY+r'\s*(?:[^\W\d_]{2,}\s*){0,3}?(?:مع بعض|معًا|معا)?\s*بـ?\s*[.:;#=]*\s*(\d[\d,]*(?:\.\d+)?)',t)
 if _bm:
  vals['bundle_price']=_num(_bm.group(1));flags.append('bundle_price_review')
 # generic labelled price, excluding online/shop words immediately before price
 generic=[]
 for m in re.finditer(r'(?i)(?<!online )(?<!shop )(?:\bprice\b|السعر|سعر)\s*[:/]?\s*(\d+(?:\.\d+)?)',t):
  # skip if this is سعر موحد/مشكل handled / followed by بدل (final already)
  generic.append(_num(m.group(1)))
 # plain Price beside online = shop in some bag channels; only assign if online exists and no shop
 generic += [_num(x) for x in re.findall(r'سعر\s+(?:الخاتم|الكوليه|الانسيال|القطعة|القطعه|السلسلة|السلسله|الشنطة|الشنطه)\s*:?\s*(\d+)',t)]
 generic=_uniq(generic)
 if 'online' in vals and 'shop' not in vals and 'final_price' not in vals:
  others=[x for x in generic if x!=vals['online']]
  if len(others)==1: vals['shop']=others[0]; generic=[]
 if ('dozen_price' in vals or 'set_price' in vals) and generic:
  others=[x for x in generic if x not in (vals.get('dozen_price'),vals.get('set_price'))]
  if len(others)==1: vals['price']=others[0]
  elif len(others)>1: flags.append('set_vs_piece_price'); vals['price_candidates']=others
 elif not any(k in vals for k in ('online','shop','final_price','uniform','shop_wholesale','mixed_wholesale','piece','retail','mixed_wholesale','wholesale')):
  if len(generic)==1: vals['price']=generic[0]
  elif len(generic)>1: flags.append('multiple_prices'); vals['price_candidates']=generic
 if not vals:
  # currency amount, but exclude phones/years/dimensions/heel cm/percent
  cur=[]
  for m in re.finditer(r'(?<!\d)(\d{2,5}(?:\.\d+)?)\s*(?:جنيه(?!\w)|ج\.م(?!\w)|ج(?!\w)|le\b|l\.e(?!\w))',t,re.I):
   v=_num(m.group(1))
   line=t[max(0,t.rfind('\n',0,m.start())+1):].split('\n')[0]
   if any(w in line for w in ('شحن','زيادة','زياده','توصيل','عربون','مقدم','جدية','رسوم','مصاريف')): continue
   if 10<=v<=10000: cur.append(v)
  cur=_uniq(cur)
  if len(cur)==1: vals['price']=cur[0]
  elif len(cur)>1: flags.append('multiple_currency_amounts'); vals['price_candidates']=cur
 if not vals:
  # mixed wholesale
  m=re.search(r'(?:سعر\s*مشكل|جمله\s*مشكل|جملة\s*مشكل)\s*:?\s*(\d+)',t)
  if m: vals['price']=_num(m.group(1))
 if not vals and section=='gold':
  # short gold forms ('ب50', bare number) only with context gate
  short=_gold_short_prices(t)
  if len(short)==1: vals['price']=short[0]
  elif len(short)>1: flags.append('multiple_prices'); vals['price_candidates']=short
 # set vs piece ambiguity in gold
 if re.search(r'(?:سعر\s*(?:الطقم|طقم)|للطقم|القطعة|للقطعة|سعر\s*القطعه)',t) and len([k for k in vals if not k.endswith('candidates')])>=1:
  # only flag if both set and piece prices appear or wording unclear with 2 amounts
  if re.search(r'طقم',t) and re.search(r'قطع',t): flags.append('set_vs_piece_price')
 if len([k for k in vals if k in ('shop_wholesale','mixed_wholesale','piece','retail','wholesale')])>=3: flags.append('multiple_price_tiers')
 _inv=re.search(r'قبل(?:\s*الخصم)?\s*(\d[\d,]*)[^\n]{0,20}?بعد(?:\s*الخصم)?\s*(\d[\d,]*)',t)
 _inv2=re.search(r'(\d[\d,]*)\s*(?:جنيه\s*)?(?:بدلا\s*من|بدل\s*من|بدلاً\s*من)\s*(\d[\d,]*)',t)
 _inv3=re.search(r'(?:السعر|سعر)\s*(\d[\d,]*)[^\n]{0,15}?بعد\s*الخصم\s*(\d[\d,]*)',t)
 if (_inv and float(_inv.group(2).replace(',',''))>=float(_inv.group(1).replace(',',''))) or (_inv2 and float(_inv2.group(1).replace(',',''))>=float(_inv2.group(2).replace(',',''))) or (_inv3 and float(_inv3.group(2).replace(',',''))>=float(_inv3.group(1).replace(',',''))):
  flags.append('final_price_inverted_review')
 if re.search(r'(?:السعر|سعر)\s*(?:من\s*)?\d[\d,]*\s*(?:/|-|:|ل|الى|إلى)\s*\d[\d,]*',t) or re.search(r'من\s*\d[\d,]*\s*(?:الى|إلى|ل)\s*\d[\d,]*\s*(?:جنيه|ج\b)',t):
  flags.append('price_range_review')
 if re.search(r'(?:للجملة|للحمله|جملة|جمله)\s*فقط',t) and not any(k in vals for k in ('online','piece','retail','final_price')):
  flags.append('wholesale_price_only')
 if len([k for k in vals if k in ('shop','online')])==2 and vals.get('shop')==vals.get('online'):
  pass
 # sanity
 for k,v in list(vals.items()):
  if isinstance(v,(int,float)) and not (5<=v<=20000): flags.append('price_out_of_range')
 return vals,flags
def _fmt_dim(x):
 v=float(x); return str(int(v)) if v.is_integer() else ('%g'%v)
def extract_size(t,section,channel_type='main'):
 t=norm(t); flags=[]
 if section=='bags':
  trip=re.findall(r'(?<!\d)(\d{1,3}(?:\.\d+)?)\s*(?:سم)?\s*[*x×]\s*(\d{1,3}(?:\.\d+)?)\s*(?:سم)?\s*[*x×]\s*(\d{1,3}(?:\.\d+)?)(?!\d)',t,re.I)
  if trip and all(8<=float(v)<=80 for v in trip[0]):
   return '×'.join(_fmt_dim(v) for v in trip[0]),flags
  pairs=re.findall(r'(?<!\d)(\d{1,3}(?:\.\d+)?)\s*(?:سم)?\s*[*x×]\s*(\d{1,3}(?:\.\d+)?)\s*(?:سم)?(?!\d)',t,re.I)
  if not pairs:
   pairs=re.findall(r'طول\s*(\d{1,3}(?:\.\d+)?)\s*(?:سم)?[^0-9\n]{0,12}?عرض\s*(\d{1,3}(?:\.\d+)?)',t)
  if not pairs:
   pairs=re.findall(r'(?:size|sizes|مقاس|المقاس)[^0-9]{0,10}(\d{1,3}(?:\.\d+)?)\s*/\s*(\d{1,3}(?:\.\d+)?)',t,re.I)
  # decimal dimensions are valid (24.5×21); implausible ones (2×1 = two faces)
  # are not dimensions: reject them and flag for review instead of guessing
  sane=[]; insane=False
  for a,b in pairs:
   if 8<=float(a)<=80 and 8<=float(b)<=80: sane.append(f'{_fmt_dim(a)}×{_fmt_dim(b)}')
   else: insane=True
  dims=_uniq(sane)
  if insane: flags.append('unreasonable_dimensions')
  if len(dims)==1: return dims[0],flags
  if len(dims)>1: return None,flags+['multiple_dimensions']
  return None,flags
 if section=='gold': return None,flags
 # double range «مقاس من 38-39 : 42-43» is the full span 38..43
 _doubles=double_size_ranges(t); _double_valid=[]
 for _dr in _doubles:
  _pre=t[max(0,_dr['start']-40):_dr['start']]
  _labelled=bool(re.search(r'(?:المقاسات|المقاس|مقاسات|مقاس|sizes?)\b[^0-9\n]{0,18}?(?:من\s*)?$',_pre,re.I)
                 or re.search(r'(?<![\w\u0600-\u06FF])من\s*$',_pre)
                 or re.fullmatch(r'[^\n]*',_pre) and not _pre.rsplit('\n',1)[-1].strip())
  if not _labelled:continue
  if _dr['kind']=='reversed':return None,flags+['reversed_size_range_review']
  if (_dr['lo'],_dr['hi']) not in _double_valid:_double_valid.append((_dr['lo'],_dr['hi']))
 if len(_double_valid)>1:return None,flags+['multiple_size_ranges']
 # explicit ranges
 ranges=[]
 for _m in re.finditer(r'(?:المقاسات|المقاس|مقاسات|مقاس|size)[^0-9]{0,18}?(?:من\s*)?(\d{2}(?:[.,/]5)?)\s*(?:〰+|~+|-|–|—|:|/|ل|لحد|الي|إلى|الى)\s*(\d{2}(?:[.,/]5)?)',t,re.I):
  # explicit list «المقاسات 37-38-39-40-41» (audit S09): no pair of the
  # chain is a range; the list itself is collected below
  if re.match(r'\s*[-–—~:/]\ufe0f?\s*(?:3\d|4[0-5])(?!\d)',t[_m.end(2):]):continue
  if re.search(r'(?:3\d|4[0-5])\s*[-–—~:/]\ufe0f?\s*$',t[:_m.start(1)]):continue
  a,b=_m.group(1),_m.group(2)
  ranges.append((a.replace(',','.').replace('/5','.5'),b.replace(',','.').replace('/5','.5')))
 for a,b in re.findall(r'من\s*(3[0-9]|4[0-9])\s*(?:لـ?|ل|الى|إلى)\s*(3[0-9]|4[0-9])',t): ranges.append((a,b))
 if not ranges:
  for a,b in re.findall(r'\b(3[0-9]|4[0-9])\s*(?:〰+|~+)\s*(3[0-9]|4[0-9])\b',t): ranges.append((a,b))
 ranges=_uniq(ranges)
 if _double_valid:
  _lo,_hi=_double_valid[0]
  ranges=[r for r in ranges if not (_lo<=float(r[0])<=_hi and _lo<=float(r[1])<=_hi)]
  if ranges:return None,flags+['multiple_size_ranges']
  return f'من {_lo:g} ل {_hi:g}',flags
 valid=[]
 for a,b in ranges:
  try:
   if 25<=float(a)<=50 and 25<=float(b)<=50: valid.append(f'من {min(float(a),float(b)):g} ل {max(float(a),float(b)):g}')
  except: pass
 if len(valid)==1: return valid[0],flags
 if len(valid)>1: return None,['multiple_size_ranges']
 # colour-size lines / lists: collect size tokens 35-46 not in price/code/year lines
 sizes=[]
 for line in t.splitlines():
  if re.search(r'(?i)price|سعر|code|art|كود|202\d|كعب|سم|cm',line): continue
  nums=re.findall(r'(?<!\d)(3[5-9]|4[0-6])(?:[.,/]5)?(?!\d)',line)
  # only lines that look like size/colour availability
  if nums and (len(line.split())<=8 or re.search(r'مقاس|متاح|size',line,re.I)):
   for n in nums:
    if n not in sizes: sizes.append(n)
 if len(sizes)>=2: return ' و '.join(sizes),flags
 if len(sizes)==1 and re.search(r'مقاس|size',t,re.I): return sizes[0],flags
 return None,flags
_GOLD_COLOUR_RE=re.compile(
 r'(?:لون|اللون)\s+(?:ال)?(?:دهب|ذهب|دهبي|ذهبي)(?![\u0600-\u06FF])'
 r'|(?:باللون|بلون)\s+(?:ال)?(?:دهب|ذهب|دهبي|ذهبي)(?![\u0600-\u06FF])'
 r'|(?:تصميم|شكل|مينا|إطار|اطار|حزام|سوار|خاتم|سلسلة|سلسله|حلق|إسورة|اسورة|اسوره|انسيال|إنسيال|غويشة|غويشه|دبلة|دبله|كوليه|خلخال)\s+(?:ال)?(?:دهبي|ذهبي|دهبية|ذهبية)(?![\u0600-\u06FF])')
def _gold_colour_written(t):
 """Explicit gold COLOUR evidence («لون الدهب», «تصميم ذهبي … مينا أسود»,
 measured idx156/185/194); material wording («دهب صيني») never counts."""
 return bool(_GOLD_COLOUR_RE.search(norm(t or '')))
def extract_colors(t):
 t=norm(t).lower(); t=re.sub(r'جولد\s*بليت[ي]?د|ذهبي[ةه]?\s+(?:يخطف|لمسة)|لمسة\s+ذهبي[ةه]?','',t)
 spans=[]
 for c in sorted(COLORS,key=len,reverse=True):
  # word boundaries: روز inside فيروزي and بني inside لبني are not colours
  for m in re.finditer(r'(?<![\u0600-\u06FFA-Za-z])(?:ال|و)?'+re.escape(c)+r'(?![\u0600-\u06FFA-Za-z])',t):
   if any(m.start()<e and s<m.end() for s,e,_ in spans): continue
   spans.append((m.start(),m.end(),_canon_color(c)))
 found=[]
 for _,_,c in sorted(spans):
  if c not in found: found.append(c)
 if _gold_colour_written(t) and 'دهبي' not in found: found.append('دهبي')
 if any(c in found for c in ('جينز','جينز فاتح','جينز غامق')) and not jeans_colour_written(t):
  found=[c for c in found if c not in ('جينز','جينز فاتح','جينز غامق')]
 return found
def classify(t,photo_count,section,channel_type):
 t=norm(t); low=t.lower(); flags=[]
 code,_,cf=extract_code(t); prices,pf=extract_prices(t,section,channel_type)
 if any(w in low for w in MENKIDS[:-3]) or re.search(r'\b(?:kids|children|men)\b',low) or channel_type=='men_kids': flags.append('men_kids')
 if section.startswith('shoes'):
  _sz=extract_size(t,section,channel_type)[0]
  if _sz:
   _nums=[float(x) for x in re.findall(r'\d+(?:\.\d+)?',_sz)]
   if _nums and (max(_nums)<=36 or min(_nums)>=42) and 'men_kids' not in flags: flags.append('men_kids')
 # Uniform-price / 'اي قطعه' wording inside a main channel is a sale
 # post, not one model: the reader sets the grouping warning that
 # blocks approval until he confirms (unchanged main behaviour).
 if not re.search(r'[A-Za-z\u0600-\u06FF0-9]',t): return 'ad_or_separator',flags
 divider=bool(re.search(r'(?i)new collection|كوليكشن جديد|تشكيل جديد|وصل حديثا|تكرار',t)) and not prices and not code
 ad=False
 if not prices and not code and (re.search(r'https?://|t\.me/|واتس|للتواصل|للطلب|اشترك|قناة|جروب',low) or photo_count==0):
  ad=True
 kind='divider' if divider else 'ad_or_separator' if ad else 'product'
 return kind,flags
def extract(text,section,photo_count=0,channel_type='main'):
 t=norm(text)
 code,cands,cf=extract_code(t); prices,pf=extract_prices(t,section,channel_type); size,sf=extract_size(t,section,channel_type); colors=extract_colors(t)
 if section=='gold':
  # explicit جولد is a written colour; دهبي only as a listed/adjectival colour,
  # never from دهب صيني material wording
  colors=[c for c in colors if c!='دهبي' or _gold_colour_written(t) or re.search(r'(?:الدهبي|دهبي\s*(?:[-–—]|$)|باللون\s*الدهبي)',t,re.M)]
 if section=='bags': colors=[c for c in colors if c not in ('شفاف',)]
 color_sizes=extract_color_sizes(t) if section.startswith('shoes') else {}
 compounds=[k for k in color_sizes if 'x' in k]
 if compounds:
  # written colours are the components once; the compound stays the
  # colourway key in color_sizes (ابيضxكافيه is not a third colour)
  for k in compounds:
   for q in k.split('x'):
    if q not in colors: colors.append(q)
 kind,kf=classify(t,photo_count,section,channel_type)
 flags=_uniq(cf+pf+sf+kf)
 if section.startswith('shoes') and any(_dr['kind']=='reversed' for _dr in double_size_ranges(t)) and 'reversed_size_range_review' not in flags:
  flags.append('reversed_size_range_review')
 if section=='gold' and re.search(r'عطر|برفان|perfume',t,re.I): flags.append('non_gold_product_review')
 if section=='gold' and len(re.findall(r'(?:سعر|السعر)\s*\d+|(?:الخاتم|السلسلة|السلسله)\s*\d+\s*ج',t))>=2: flags.append('multiple_product_prices')
 if section=='gold' and re.search(r'طقم|combo|كومبو',t,re.I) and 'set_price' not in prices and prices: flags.append('set_scope_review')
 if photo_count>10 and re.search(r'تشكيل[ةه]|تشكيلة',t): flags.append('large_assortment_review')
 if kind=='product':
  if not prices: flags.append('no_price')
  if section.startswith('shoes') and not code and not size: flags.append('missing_code_and_size')
  if section.startswith('shoes') and not size: flags.append('no_size')
  if section=='bags' and not size: flags.append('no_dimensions')
 review_flags=[f for f in flags if f not in ('men_kids','no_dimensions') and not (f=='no_size' and channel_type=='main')]
 if 'men_kids' in flags: status='excluded'
 elif kind in ('ad_or_separator','divider'): status='excluded'
 elif review_flags: status='review'
 else: status='accepted'
 scope=None
 if section=='gold':
  if 'set_price' in prices and 'price' in prices: scope='set_and_piece'
  elif 'set_price' in prices: scope='set'
  elif 'dozen_price' in prices and 'price' in prices: scope='dozen_and_piece'
  elif 'dozen_price' in prices: scope='dozen'
  elif re.search(r'للقطعة|سعر\s*القطع[ةه]|القطع[ةه]\s*ب?\s*\d',t): scope='piece'
  elif prices: scope='unspecified'
 return {'kind':kind,'status':status,'reasons':flags,'code':code,'code_candidates':cands,'prices':prices,'price_scope':scope,'size_or_dimensions':size,'written_colors':colors,'color_sizes':color_sizes,'max_color_size_count':max_color_size_count(color_sizes),'flags':flags}

def load_profiles(base=None):
 base=base or os.path.join(os.path.dirname(os.path.abspath(__file__)),'caption_profiles')
 if not os.path.exists(os.path.join(base,'channels.json')):
  base=os.path.dirname(os.path.abspath(__file__))
 out={}
 for name in ('channels','families','general_rules'):
  path=os.path.join(base,name+'.json')
  if os.path.exists(path):
   with open(path,encoding='utf-8') as fh: out[name]=json.load(fh)
  else: out[name]={}
 return out

def extract_with_profile(text,section,photo_count=0,channel_type='main',channel_id=None,profiles=None):
 profiles=profiles or load_profiles()
 channels=profiles.get('channels',{}).get('channels',[])
 profile=next((c for c in channels if str(c.get('channel_id'))==str(channel_id)),None)
 # Layer order is explicit: channel profile wins for section/type, then
 # family defaults, then general rules in extract(). The extractor itself
 # stays deterministic and offline; profiles only supply trusted metadata.
 # Main channels only: a stale profile for a channel that is no longer
 # a main channel never reclassifies it.
 if profile and profile.get('channel_type') in ('main','men_kids') \
         and profile.get('section') in ('shoes','bags','gold'):
  section=profile.get('section',section); channel_type=profile.get('channel_type',channel_type)
 else:
  profile=None
 family=(profile or {}).get('family')
 families=profiles.get('families',{}).get('families',{})
 if not family:
  for cand in (f'{section}:{channel_type}',):
   if cand and cand in families: family=cand; break
 result=extract(text,section,photo_count,channel_type)
 result['profile']={'channel_id':channel_id,'family':family,
  'layer':'channel' if profile else ('family' if family else 'general'),
  'fingerprint':(profile or {}).get('fingerprint')}
 return result
def fingerprint(text):
 t=norm(text).lower()
 t=re.sub(r'https?://\S+|t\.me/\S+','<URL>',t)
 t=re.sub(r'(?<!\d)01\d{9}(?!\d)','<PHONE>',t)
 t=re.sub(r'(?i)(art|code|coda|كود(?:\s*الموديل)?|الكود)\s*[:\-]?\s*[a-z]{0,5}\s*[- ]?\d{1,7}[a-z]?',r'\1 <CODE>',t)
 t=re.sub(r'\d{1,3}\s*[*x×/]\s*\d{1,3}','<DIMS>',t)
 t=re.sub(r'\d+(?:\.\d+)?','<N>',t)
 t=re.sub(r'([^\w\s])\1+','\\1',t)
 t=re.sub(r'[ \t]+',' ',t)
 t=re.sub(r'\n\s*\n+','\n',t).strip()
 return t
def structural_signature(text,section):
 t=norm(text).lower(); labels=[]
 for line in t.splitlines():
  l=line.strip()
  if not l: continue
  tags=[]
  if re.search(r'(?i)\bart\b|\bcode\b|كود',l): tags.append('CODE')
  if re.search(r'(?i)price online|اونلاين|أونلاين',l): tags.append('PRICE_ONLINE')
  elif re.search(r'(?i)price shop|المحل|الجملة',l): tags.append('PRICE_SHOP')
  elif re.search(r'(?i)price|سعر|بدل|جنيه|\d\s*ج\b',l): tags.append('PRICE')
  if re.search(r'(?i)size|مقاس|مقاسات',l): tags.append('SIZE')
  if re.search(r'\d{1,3}\s*[*x×]\s*\d{1,3}',l): tags.append('DIMS')
  if any(c in l for c in COLORS): tags.append('COLOR')
  if re.search(r'01\d{9}|https?://|t\.me/',l): tags.append('CONTACT')
  if re.search(r'(?i)new collection|كوليكشن|تكرار',l): tags.append('DIVIDER')
  labels.append('+'.join(tags) if tags else 'TEXT')
 # collapse consecutive TEXT
 out=[]
 for x in labels:
  if not out or x!='TEXT' or out[-1]!='TEXT': out.append(x)
 return ' | '.join(out)
