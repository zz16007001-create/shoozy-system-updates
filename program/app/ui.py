"""Mobile UI — local SQLite only. No Telethon/asyncio in handlers.
White & Blue Professional Dashboard (Design 02, approved 21 Dec 2026):
موديلات / معاينة / مراجعة / خصومات / حالة الرفع / المزيد + shoe inventory.
Gold: one post = one card. Discounts: final selling price per model,
written on the selected original photo and downloaded to the gallery.
Approved website models upload as one program-imported ZIP.
"""
import html, io, json, os, re, secrets, subprocess, sys, threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote
from app.core import (sizes_from_text, DB_PATH, SECTIONS, db, connect, digest, pick, preview_items, repair,
                      channel_section, color_sizes, color_ranges, search_code, image_search,
                      dhash_bytes, get_setting, set_sync_progress, sync_status,
                      queue_job, retention_days, request_sync_cancel,
                      photo_ids_by_ordinal, rehash_all, DEFAULT_DAYS, burn_alerts, override_deficiency_block,
                      item_color_sizes, item_extraction_reasons, digest_window)
from app.ai_upload import (masked_secrets, save_secrets, upload_status, CATEGORIES,
                           review_queue, review_counts, approve_item, skip_item, save_review_edit,
                           release_exported_item, test_ai_keys, compare_providers, PROVIDER_INFO,
                           review_warnings)
from app.updater import current_version, check_update, apply_update

PAGE = 30
db_path_global = [DB_PATH]
def _local_token(db_path):
    p=Path(db_path).parent/'ui-token.txt'
    try:
        if p.exists() and len(p.read_text().strip())>=24:return p.read_text().strip()
    except Exception:pass
    tok=secrets.token_urlsafe(32);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(tok);os.chmod(p,0o600);return tok
CSS = """
:root{--primary:#2459A6;--primary-dark:#1B2A41;--primary-light:#E7EEF8;--background:#F5F8FC;--surface:#FFFFFF;--text-primary:#1B2A41;--text-secondary:#53657C;--border:#E1E8F1;--success:#20704F;--success-bg:#E7F5EF;--warning:#D97706;--danger:#DC4545}
*{box-sizing:border-box}html,body{max-width:100%;overflow-x:hidden}
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0 auto;padding:10px 12px 128px;background:var(--background);color:var(--text-primary);max-width:1200px;font-size:15px;line-height:1.45}
a{color:var(--primary)}h3,h4{color:var(--primary-dark);margin:12px 2px 8px}h3{font-size:22px}h4{font-size:18px}
.top{position:sticky;top:0;z-index:30;background:var(--background);padding:4px 0 8px}
.brandrow{display:flex;align-items:center;gap:8px}
.brand{font-size:21px;font-weight:800;color:var(--primary-dark);letter-spacing:.4px;white-space:nowrap}
.brand small{display:block;font-size:12px;color:var(--text-secondary);letter-spacing:0}
.iconbtn{width:44px;height:44px;flex:none;display:inline-flex;align-items:center;justify-content:center;border:1px solid var(--border);border-radius:12px;background:var(--primary-light);color:var(--primary);cursor:pointer;padding:0}
.iconbtn svg{width:21px;height:21px}
.spacer{flex:1}
#syncbar{display:flex;align-items:center;gap:8px;margin-top:8px}
#syncTxt{flex:1;min-width:0;background:var(--surface);border:1px solid var(--border);border-radius:999px;padding:7px 12px;font-size:12.5px;color:var(--text-secondary);overflow-wrap:anywhere}
#syncDot{width:8px;height:8px;border-radius:50%;background:var(--success);flex:none}
#syncbar form{margin:0}
#updBtn{min-height:44px;padding:9px 16px;border-radius:10px;border:0;background:var(--primary);color:#fff;font-weight:700;white-space:nowrap;cursor:pointer}
#updBtn:disabled{opacity:.55}
#stopBtn{min-height:44px;padding:9px 12px;border-radius:10px;border:1px solid var(--danger);background:#fff;color:var(--danger);font-weight:700;white-space:nowrap}
#syncProg{height:5px;background:var(--primary-light);border-radius:99px;margin-top:8px;display:none;overflow:hidden}
#syncFill{height:100%;background:var(--primary);width:0;transition:width .4s}
.updStrip,.note,.warn{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:12px;margin:10px 0;box-shadow:0 2px 10px rgba(27,42,65,.05)}
.updStrip h4{margin-top:0}.updDays{display:flex;align-items:center;gap:8px;font-size:14px;margin:6px 0}
.updDays input{width:90px!important;margin:0!important;text-align:center}
.chanlist{max-height:44vh;overflow:auto;border:1px solid var(--border);border-radius:12px;padding:8px;margin:8px 0;background:#fff}
.chanlist h5{margin:10px 4px 4px;color:var(--primary);font-size:13px}
.chanlist label{display:flex;align-items:center;gap:9px;padding:8px 4px;border-bottom:1px solid var(--border);font-size:14px;min-height:44px}
.chanlist input[type=checkbox]{width:22px;height:22px;flex:none;margin:0;accent-color:var(--primary)}
.updBtns{display:flex;gap:8px}.updBtns button{flex:1;min-height:48px;padding:12px;border-radius:10px;border:0;background:var(--primary);color:#fff;font-weight:700;font-size:15px}
.updBtns button.alt{background:var(--primary-light);color:var(--primary)}
.updTools{display:flex;gap:8px}.updTools button{flex:1;min-height:44px;padding:9px;border-radius:10px;border:1px solid var(--border);background:#fff;color:var(--primary);font-weight:600}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-top:10px}
@media(min-width:768px){.grid{gap:12px}}
.card{min-width:0;background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:7px;font-size:12.5px;overflow-wrap:anywhere;box-shadow:0 2px 10px rgba(27,42,65,.05)}
.card b{font-size:13.5px;color:var(--primary-dark)}
.card .price{color:var(--primary);font-weight:800;font-size:14px}
.card img{display:block;width:100%;height:118px;object-fit:contain;border-radius:10px;background:var(--primary-light)}
@media(min-width:640px){.card img{height:170px}}
.noimg{display:flex;width:100%;height:118px;align-items:center;justify-content:center;text-align:center;border-radius:10px;background:var(--primary-light);color:var(--primary);padding:8px;text-decoration:none;font-weight:700;font-size:12px}
.pickrow{display:flex;align-items:center;gap:6px;min-height:34px}
.pickrow input[type=checkbox]{width:24px;height:24px;accent-color:var(--primary);flex:none;margin:0}
.badge{display:inline-block;border-radius:999px;padding:1px 8px;font-size:11px;font-weight:700;background:var(--primary-light);color:var(--primary)}
.badge.ok{background:var(--success-bg);color:var(--success)}
.badge.warnb{background:#FEF3E2;color:var(--warning)}
.badge.bad{background:#FDECEC;color:var(--danger)}
.blocked{color:var(--danger);font-size:11.5px}
input,select,button,textarea{font:inherit;min-width:0}
input:not([type=checkbox]),select,textarea{display:block;width:100%;max-width:100%;min-height:46px;padding:10px;margin:4px 0;border-radius:10px;border:1px solid var(--border);background:#fff;color:var(--text-primary)}
input:focus,select:focus,textarea:focus{outline:2px solid var(--primary);outline-offset:1px}
.card input:not([type=checkbox]){min-height:44px;padding:8px;font-size:13px}
input[type=checkbox]{accent-color:var(--primary)}
.done{width:100%;min-height:48px;padding:13px;font-size:16px;border-radius:10px;border:0;background:var(--primary);color:#fff;font-weight:800;margin-top:8px;cursor:pointer}
.filtersBtn{width:100%;min-height:46px;padding:10px;border-radius:12px;border:1px solid var(--border);background:var(--surface);color:var(--primary);font-weight:700;font-size:14px;margin:8px 0 0;box-shadow:0 2px 10px rgba(27,42,65,.05)}
.sheet{position:fixed;left:0;right:0;bottom:0;z-index:50;background:var(--surface);border-top:1px solid var(--border);border-radius:18px 18px 0 0;padding:14px 14px calc(18px + env(safe-area-inset-bottom));max-height:86vh;overflow:auto;box-shadow:0 -6px 24px rgba(27,42,65,.12);max-width:760px;margin:0 auto}
.sheet h4{margin:0 0 10px}
.sheet .close{float:left;background:var(--primary-light);color:var(--primary);border:0;border-radius:9px;min-height:40px;padding:7px 14px;font-weight:700}
.bottomnav{position:fixed;bottom:0;left:0;right:0;z-index:40;display:flex;background:var(--surface);border-top:1px solid var(--border);padding:4px 2px calc(4px + env(safe-area-inset-bottom));box-shadow:0 -3px 14px rgba(27,42,65,.07)}
.bottomnav a,.bottomnav button{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1px;color:var(--text-secondary);padding:5px 1px;border-radius:12px;font-weight:600;text-decoration:none;font-size:11px;background:none;border:0;position:relative;min-height:56px}
.bottomnav svg{width:21px;height:21px}
.bottomnav a.on,.bottomnav button.on{color:var(--primary);background:var(--primary-light)}
.navbadge{position:absolute;top:2px;inset-inline-end:calc(50% - 22px);background:var(--danger);color:#fff;border-radius:999px;font-size:10px;font-weight:800;padding:0 6px;line-height:16px}
.seg{display:flex;gap:6px;margin:8px 0}
.seg a,.seg button{flex:1;min-height:46px;display:flex;align-items:center;justify-content:center;padding:10px 6px;border-radius:11px;border:1px solid var(--border);background:var(--primary-light);color:var(--primary);font-weight:700;text-decoration:none;text-align:center}
.seg a.on,.seg button.on{background:var(--primary);color:#fff;border-color:var(--primary)}
.selbar{display:none;gap:8px;position:sticky;bottom:82px;margin-top:10px;z-index:20;background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:8px;box-shadow:0 4px 16px rgba(27,42,65,.12);align-items:center}
.selbar.show{display:flex}
.selbar .selcount{flex:1;font-size:13px;color:var(--text-secondary);font-weight:600}
.selbar button{flex:1;min-height:48px;padding:12px 8px;border-radius:10px;background:var(--primary);color:#fff;font-weight:800;border:0;font-size:15px}
.pagerwrap{margin:16px 4px 8px}.pager{display:flex;flex-wrap:wrap;gap:6px;justify-content:center;align-items:center;margin:0}
.pagercap{text-align:center;margin:8px 0 0;color:var(--text-secondary);font-size:13px}
.pager a,.pager span{min-width:44px;height:44px;padding:0 10px;display:inline-flex;align-items:center;justify-content:center;border:1px solid var(--border);border-radius:10px;background:#fff;color:var(--primary);font-weight:700;text-decoration:none}
.pager .on{background:var(--primary);color:#fff;border-color:var(--primary)}.pager .dots{border:0;background:none;min-width:20px}
.fgrid{display:grid;grid-template-columns:1fr 1fr;gap:4px 10px;margin-top:6px}
.fgrid label{font-size:13px;color:var(--text-secondary);font-weight:600}.fgrid .wide{grid-column:1/-1}
.fgrid button{grid-column:1/-1;width:100%;min-height:48px;padding:12px;font-size:16px;font-weight:800;border-radius:10px;background:var(--primary);color:#fff;border:0;margin-top:6px}
.catrow{display:flex;gap:6px;margin:8px 0 0;align-items:stretch}
.catrow a{flex:1;display:flex;align-items:center;justify-content:center;min-height:46px;color:var(--primary);padding:9px 2px;border:1px solid var(--border);border-radius:999px;font-weight:700;text-decoration:none;font-size:15px;background:var(--primary-light)}
.catrow a.on{background:var(--primary);color:#fff;border-color:var(--primary)}
.statefilter{flex:none;width:auto!important;min-height:46px!important;margin:0!important;border-radius:999px!important;background:#fff;color:var(--primary);font-weight:700;padding:8px 10px!important}
a.big,button.big{display:flex;align-items:center;justify-content:center;text-align:center;width:100%;min-height:48px;padding:13px;border-radius:10px;background:var(--primary);color:#fff;font-weight:800;font-size:15px;border:0;text-decoration:none;margin:8px 0}
.hint{font-size:12px;color:var(--text-secondary);margin:6px 0 0}
.res{display:flex;gap:10px;background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:9px;margin:8px 0;font-size:13.5px;box-shadow:0 2px 10px rgba(27,42,65,.05)}
.res img{width:104px;height:128px;object-fit:contain;border-radius:10px;flex:none;background:var(--primary-light)}
.res .noimg{width:104px;height:128px;flex:none}
.res>div{min-width:0;overflow-wrap:anywhere;flex:1}
details.merchant{margin-top:6px}
details.merchant summary{cursor:pointer;list-style:none;display:inline-flex;align-items:center;min-height:36px;padding:6px 12px;border-radius:999px;background:var(--primary-light);color:var(--primary);font-weight:700;font-size:12.5px}
details.merchant summary::-webkit-details-marker{display:none}
details.merchant pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;background:var(--background);border:1px solid var(--border);padding:10px;border-radius:10px;margin:6px 0 0;color:var(--text-primary)}
.review{max-width:900px;margin:6px auto}
.revgrid{display:grid;grid-template-columns:1fr;gap:12px}
@media(min-width:640px){.revgrid{grid-template-columns:1fr 1fr}}
.revcard{background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:12px;box-shadow:0 2px 12px rgba(27,42,65,.06)}
.review .photos{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.review figure{margin:0;background:var(--background);border:1px solid var(--border);border-radius:12px;padding:8px;text-align:center}
.review figure img{width:100%;height:230px;object-fit:contain;border-radius:10px;background:var(--primary-light)}
.review figcaption{font-size:15px;font-weight:700;padding:7px;color:var(--primary-dark)}
.review figure .noimg{height:230px}
.warn{background:#FEF3E2;border-color:#F3D9AE;color:#7A4A00}
.revbtns{display:grid;grid-template-columns:1.5fr 1fr 1fr;gap:8px;margin:12px 0 2px}
.revbtns button,.revbtns a{min-height:50px;display:flex;align-items:center;justify-content:center;padding:13px 6px;border-radius:11px;border:1px solid var(--border);background:#fff;color:var(--primary);font-weight:800;font-size:15px;text-align:center;text-decoration:none}
.revbtns .ok{background:var(--success);border-color:var(--success);color:#fff}
.stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin:10px 0}
.stat{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:10px 6px;text-align:center;box-shadow:0 2px 10px rgba(27,42,65,.05)}
.stat b{display:block;font-size:20px;color:var(--primary-dark)}
.stat span{font-size:11.5px;color:var(--text-secondary);font-weight:600}
.upgrid{display:grid;grid-template-columns:1fr;gap:10px;margin-top:10px}
@media(min-width:640px){.upgrid{grid-template-columns:1fr 1fr}}
.upcard{display:flex;gap:10px;background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:10px;box-shadow:0 2px 10px rgba(27,42,65,.05);min-width:0}
.upcard img{width:86px;height:104px;object-fit:contain;border-radius:10px;background:var(--primary-light);flex:none}
.upcard .noimg{width:86px;height:104px;flex:none}
.upcard>div{min-width:0;overflow-wrap:anywhere;flex:1;font-size:13.5px}
.morelist{display:grid;gap:8px;margin-top:8px}
.morelist a,.morelist button{display:flex;align-items:center;gap:10px;min-height:52px;padding:12px;border:1px solid var(--border);border-radius:12px;background:#fff;color:var(--text-primary);font-weight:700;text-decoration:none;font-size:15px;text-align:right;width:100%}
.morelist svg{width:21px;height:21px;color:var(--primary);flex:none}
label{display:block;margin:8px 0;font-weight:600;color:var(--text-secondary);font-size:13.5px}
label input[type=checkbox]{width:22px;height:22px;vertical-align:middle;margin-inline-end:6px}
"""

ICONS={
 'models':'<path d="M4 7h16M4 12h16M4 17h10"/>',
 'preview':'<path d="M21 4 3 11l6 2 2 6 3-5 5 4z"/>',
 'review':'<path d="M5 12l4 4L19 6"/>',
 'discounts':'<path d="M19 5 5 19"/><circle cx="7" cy="7" r="2.5"/><circle cx="17" cy="17" r="2.5"/>',
 'upload':'<path d="M12 16V4m0 0 4 4m-4-4L8 8"/><path d="M4 16v4h16v-4"/>',
 'more':'<circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="19" cy="12" r="1.6"/>',
 'search':'<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
 'settings':'<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.5 4.5l2 2M17.5 17.5l2 2M19.5 4.5l-2 2M6.5 17.5l-2 2"/>',
 'jard':'<path d="M4 5h16M4 12h16M4 19h16"/><path d="M8 5v14M16 5v14"/>',
 'image':'<rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m5 17 5-5 3 3 3-3 3 3"/>',
 'code':'<path d="m8 8-4 4 4 4M16 8l4 4-4 4"/>',
}
def icon(name):
    return (f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICONS.get(name,"")}</svg>')
def merchant_text(it):
    """Hidden «نص التاجر» button: the verbatim caption alone, nothing beside it."""
    text = (it or {}).get('text') or ''
    if not str(text).strip(): return ''
    return (f"<details class=merchant><summary>نص التاجر</summary>"
            f"<pre>{html.escape(str(text))}</pre></details>")
def clean_sync_label(label):
    """Header status without the models/thumbnails counts sentence (user note)."""
    out = str(label or '')
    out = re.sub(r'\s*—\s*(جديد|رسائل|مصغرات)\s*[^—]*', '', out)
    out = re.sub(r'\s*\(~[^)]*كيلوبايت\)', '', out)
    return out.strip(' —') or out

def when_cairo(iso):
    if not iso: return ''
    try:
        from zoneinfo import ZoneInfo; tz = ZoneInfo('Africa/Cairo')
        d = datetime.fromisoformat(str(iso).replace('Z', '+00:00')).astimezone(tz); today = datetime.now(tz).date()
    except Exception: return str(iso)[:16]
    hm = d.strftime('%H:%M')
    if d.date() == today: return f'اليوم {hm}'
    if d.date() == today - timedelta(days=1): return f'أمس {hm}'
    return f'{d.day}/{d.month} {hm}'

def search_card(it, badge=''):
    """Result row for code / image search: image opens the Telegram post,
    merchant caption behind the hidden «نص التاجر» button only."""
    link = telegram_link(it)
    if it.get('thumb') or it.get('thumb_fallback'):
        img = (f"<a href='{link}' target=_blank rel=noopener><img loading=lazy src='/thumb/{it['id']}' alt=''></a>")
    else:
        img = f"<a class=noimg href='{link}' target=_blank rel=noopener>افتح البوست</a>"
    rep_ = f" <span class='badge warnb'>اتكرر {it['repeat_count']} مرة</span>" if it.get('repeat_count', 1) > 1 else ''
    price = f"<span class=price>السعر: {fmt(it['price'])}</span>" if it.get('price') is not None else ''
    if it.get('price_shop') is not None: price += f" · محل: {fmt(it['price_shop'])}"
    ev = ''
    if it.get('section') in ('shoes_jard', 'shoes_discounts'):
        ev = ''.join(f"<br>{html.escape(k)}: {' '.join(map(str, v))}" for k, v in item_color_sizes(it).items())
    sz = ('<br>مقاس: ' + html.escape(str(it['sizes']))) if it.get('sizes') and not ev else ''
    if it.get('block_reason'): sz += f"<br><span class=blocked>{html.escape(str(it['block_reason']))}</span>"
    return (f"<div class=res>{img}<div><b>{html.escape(str(it.get('code') or 'بدون كود'))}</b> {badge}{rep_}<br>"
            f"{price}{sz}{ev}{merchant_text(it)}</div></div>")

def fmt(v): return str(int(v)) if isinstance(v, (int, float)) and float(v).is_integer() else str(v)
def telegram_link(it):
    cid = str(it.get('channel_id') or '')
    if cid.startswith('-100'): cid = cid[4:]
    elif cid.startswith('100') and len(cid) > 10: cid = cid[3:]
    return f"https://t.me/c/{cid}/{it['msg_id']}" if cid and it.get('msg_id') else '#'

def _card_img(it):
    link = telegram_link(it)
    _thumb = it.get('thumb') or it.get('thumb_fallback')
    if _thumb:
        try:
            _st = Path(_thumb).stat(); _ver = f"{int(_st.st_mtime)}-{_st.st_size}"
        except Exception:
            _ver = 'missing'
        return (f"<a href='{link}' target=_blank rel=noopener>"
                f"<img loading=lazy src='/thumb/{it['id']}?v={_ver}' alt='' "
                f"onerror=\"this.outerHTML='<span class=noimg>الصورة لسه ما وصلتش<br>دوس افتح البوست</span>'\"></a>")
    return f"<a class=noimg href='{link}' target=_blank rel=noopener>الصورة لسه ما وصلتش<br>دوس افتح البوست</a>"

def _color_sizes_html(it):
    cs = item_color_sizes(it)
    if not cs: return ''
    return '<br>' + '<br>'.join(f"{html.escape(str(k))}: {' '.join(map(str, v))}" for k, v in cs.items())

def card(it, mode='website'):
    """Minimal card data per the approved design; the rest stays in the
    program but is not shown. Photo opens the Telegram post."""
    img = _card_img(it)
    code = html.escape(str(it.get('code') or 'بدون كود'))
    photos = it.get('photo_count') or 0
    blocked = override_deficiency_block(it.get('block_reason'), it.get('grouping_warning'))
    warn = ''
    if it.get('grouping_warning'):
        warn += f"<br><span class=blocked>{html.escape(str(it['grouping_warning']))}</span>"
    if blocked and blocked != it.get('grouping_warning'):
        warn += f"<br><span class=blocked>{html.escape(str(blocked))}</span>"
    price = fmt(it['price']) if it.get('price') is not None else '-'
    if mode in ('jard', 'discount'):
        body = f"<b>{code}</b><br><span class=price>السعر: {price}</span>{_color_sizes_html(it)}{warn}"
    elif it['category'] == 'shoes':
        body = (f"<b>{code}</b><br><span class=price>السعر: {price}</span>"
                f"<br>مقاس: {html.escape(str(it.get('sizes') or '-'))}{warn}")
    elif it['category'] == 'bags':
        parts = [f"<b>{code}</b>"]
        if it.get('price') is not None: parts.append(f"<span class=price>أونلاين: {fmt(it['price'])}</span>")
        if it.get('price_shop') is not None: parts.append(f"محل: {fmt(it['price_shop'])}")
        if it.get('price') is None and it.get('price_shop') is None: parts.append("<span class=price>السعر: -</span>")
        body = '<br>'.join(parts) + warn
    else:  # gold: price only, size only when really written (ring/bracelet)
        body = f"<span class=price>السعر: {price}</span>"
        _gsize = it.get('sizes')
        if not _gsize:
            _m = re.search(r'مقاس\s*[:]?\s*(\d{1,2}(?:\s*[-/،,]\s*\d{1,2})*)', str(it.get('text') or ''))
            _gsize = _m.group(1) if _m else None
        if _gsize: body += f"<br>مقاس: {html.escape(str(_gsize))}"
        body += warn
    merchant = merchant_text(it)
    if blocked:
        return (f"<div class=card>{img}<div class=pickrow><input type=checkbox disabled>"
                f"<span class='badge bad'>محجوب</span></div>{body}{merchant}</div>")
    if mode == 'discount':
        _cs = item_color_sizes(it)
        _sz_prefill = ' '.join(sorted({str(x) for v in _cs.values() for x in v}, key=lambda x: float(x))) if _cs else ''
        extra = (f"<input type=number step=any name=final_price_{it['id']} placeholder='سعر البيع النهائي'>"
                 f"<input name=sizes_{it['id']} value=\"{html.escape(_sz_prefill)}\" placeholder='مقاسات اللون المختار'>"
                 f"<a href='/photos?id={it['id']}' target=_blank>صور الموديل ({photos}) — حدد رقم اللون</a>"
                 f"<input name=photo_{it['id']} placeholder='رقم/أرقام صور اللون (2 أو 1,3)'>"
                 f"<label><input type=checkbox name=label_{it['id']} value=1 checked> اكتب المقاس وسعر البيع على الصورة</label>")
        return (f"<div class=card>{img}<div class=pickrow><input type=checkbox name=pick value={it['id']}></div>"
                f"{body}{merchant}{extra}</div>")
    return (f"<div class=card>{img}<div class=pickrow><input type=checkbox name=pick value={it['id']}></div>"
            f"{body}{merchant}<input type=number step=any name=price_{it['id']} placeholder='سعر الموقع'></div>")

def channels_data(conn):
    rows = []
    for r in conn.execute("SELECT id,name,folder,section FROM channels ORDER BY name"):
        d = dict(r); d['section'] = d.get('section') or channel_section(d['folder'], d['name']); rows.append(d)
    return rows

def _head(conn, tab):
    st = sync_status(conn)
    running = st.get('status') in ('running', 'stopping') and not st.get('stale')
    try:
        review_n = conn.execute(
            "SELECT count(*) FROM upload_items WHERE status IN ('awaiting_review','skipped')").fetchone()[0]
    except Exception:
        review_n = 0
    def _nav(key, label, href, ic):
        on = 'on' if tab == key else ''
        badge = f"<span class=navbadge>{review_n}</span>" if key == 'review' and review_n else ''
        return f'<a class="{on}" href="{href}">{icon(ic)}<span>{label}</span>{badge}</a>'
    nav = (_nav('index', 'موديلات', '/?cat=shoes', 'models')
           + _nav('telegram', 'معاينة', '/?tab=telegram', 'preview')
           + _nav('review', 'مراجعة', '/review', 'review')
           + _nav('discounts', 'خصومات', '/?tab=discounts', 'discounts')
           + _nav('upload', 'حالة الرفع', '/upload-status', 'upload')
           + f'<button id=moreBtn type=button class="{"on" if tab == "more" else ""}">{icon("more")}<span>المزيد</span></button>')
    _groups = {}
    for _ch in channels_data(conn): _groups.setdefault(_ch['section'], []).append(_ch)
    _chan_html = ''.join(
        f"<h5>{html.escape(SECTIONS.get(sec, sec))} ({len(rows)})</h5>" + ''.join(
            f"<label><input type=checkbox name=channel value={c['id']}> {html.escape(str(c['name']))}</label>" for c in rows)
        for sec, rows in _groups.items() if rows) or '<p>لسه مفيش قنوات متسجلة — حدّث الكل أول مرة</p>'
    _sec = masked_secrets(db_path_global[0]) if db_path_global[0] else {}
    def _st(k): return '— متسجل' if _sec.get(k) else '— مش متسجل'
    email_state, pw_state = _st('site_admin_email'), _st('site_admin_password')
    def _prov_opts(current, empty_label):
        return (f'<option value=""{" selected" if not current else ""}>{empty_label}</option>'
                + ''.join(f'<option value="{k}"{" selected" if current == k else ""}>{v["label"]}</option>'
                          for k, v in PROVIDER_INFO.items()))
    primary_opts = _prov_opts(_sec.get('ai_primary'), 'لسه ما اخترتش')
    backup_opts = _prov_opts(_sec.get('ai_backup'), 'بدون احتياطي')
    text_opts = _prov_opts(_sec.get('ai_text_provider'), 'جيميني (المقترح للنص)')
    image_opts = _prov_opts(_sec.get('ai_image_provider'), 'لسه ما اخترتش')
    mode_single = ' selected' if (_sec.get('ai_mode') or 'single') != 'layered' else ''
    mode_layered = ' selected' if _sec.get('ai_mode') == 'layered' else ''
    prov_fields = ''.join(
        f"<label>مفتاح {v['label']} {_st(v['key_field'])}"
        f"<input type=password name={v['key_field']} autocomplete=off placeholder='الصق المفتاح هنا'></label>"
        f"<label>نموذج {v['label']} (لازم يكون نموذج صور)"
        f"<input name={v['model_field']} value=\"{html.escape(str(_sec.get(v['model_field']) or ''))}\"></label>"
        f"<button class=done type=submit formaction=/settings/test-keys name=test_provider value={k}>اختبار مفتاح {v['label']}</button>"
        for k, v in PROVIDER_INFO.items())
    prov_deletes = ''.join(
        f"<label><input type=checkbox name=delete_{v['key_field']} value=1> امسح مفتاح {v['label']}</label>"
        for v in PROVIDER_INFO.values())
    return (f"""<!doctype html><html lang=ar dir=rtl><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><link rel=manifest href=/manifest.json><title>شوزي SHOOZY</title><style>{CSS}</style></head><body>
<header class=top>
<div class=brandrow><div class=brand>SHOOZY<small>شوزي — العمار ستور سابقًا</small></div><div class=spacer></div>
<button id=searchBtn class=iconbtn type=button aria-label="بحث بالكود">{icon('search')}</button>
<button class=iconbtn type=button aria-label="الإعدادات" onclick="document.getElementById('setSheet').hidden=false">{icon('settings')}</button></div>
<div id=syncbar><span id=syncDot></span><span id=syncTxt>{html.escape(clean_sync_label(st.get('label')))}</span><form id=stopForm method=post action=/update-stop {'hidden' if not running else ''}><button id=stopBtn type=submit {'disabled' if st.get('status')=='stopping' else ''}>{'بيوقف…' if st.get('status')=='stopping' else 'وقف التحديث'}</button></form><button id=updBtn type=button {'disabled' if running else ''} onclick="const u=document.getElementById('updStrip');u.hidden=!u.hidden">{'بيحدّث…' if running else 'تحديث القنوات'}</button></div>
<div id=syncProg style="display:{'block' if running else 'none'}"><div id=syncFill style="width:{st.get('percent') or 0}%"></div></div>
<div id=updStrip class=updStrip hidden>
<h4>تحديث القنوات</h4>
<form method=post action=/update>
<label class=updDays>المختار: آخر <input type=number name=selected_days min=1 max=365 required value="1"> يوم</label>
<label class=updDays>كل القنوات/الحفظ: آخر <input type=number name=all_days min=1 max=365 required value="{retention_days(conn)}"> يوم</label>
<p class=hint>المعاينة اليدوية افتراضيًا يوم واحد. الحدود: 5000 رسالة للقناة كحد أقصى، صورة غلاف مصغرة واحدة لكل موديل، وخصومات الأحذية حتى 12 مصغرة؛ الأصلية لا تنزل للمعاينة. تحديث المختار لا يمسح شيئًا؛ تحديث الكل بأيام أقل يمسح الأقدم.</p>
<div class=updTools style="margin-top:6px"><button type=button onclick="document.querySelectorAll('#updStrip input[name=channel]').forEach(x=>x.checked=true)">علّم على الكل</button><button type=button onclick="document.querySelectorAll('#updStrip input[name=channel]').forEach(x=>x.checked=false)">شيل العلامات</button></div>
<div class=chanlist>{_chan_html}</div>
<div class=updBtns><button type=submit name=scope value=selected>حدّث المختار</button><button type=submit name=scope value=all class=alt>حدّث كل القنوات</button></div>
</form>
</div>
</header>
<nav class=bottomnav>{nav}</nav>
<div id=moreSheet class=sheet hidden>
<button class=close type=button onclick="document.getElementById('moreSheet').hidden=true">إغلاق</button>
<h4>المزيد</h4>
<div class=morelist>
<a href="/?tab=telegram&section=shoes_jard&search=1">{icon('jard')} جرد الأحذية</a>
<button type=button onclick="document.getElementById('moreSheet').hidden=true;document.getElementById('codeSheet').hidden=false">{icon('code')} بحث بالكود أو بالصورة</button>
<button type=button onclick="document.getElementById('moreSheet').hidden=true;document.getElementById('setSheet').hidden=false">{icon('settings')} الإعدادات</button>
<button type=button onclick="document.getElementById('moreSheet').hidden=true;const u=document.getElementById('updStrip');u.hidden=false;window.scrollTo(0,0)">{icon('upload')} تحديث القنوات</button>
<button type=button onclick="document.getElementById('moreSheet').hidden=true;document.getElementById('progUpdSheet').hidden=false">{icon('upload')} تحديث البرنامج — الإصدار الحالي {current_version()}</button>
</div></div>
<div id=progUpdSheet class=sheet hidden>
<button class=close type=button onclick="document.getElementById('progUpdSheet').hidden=true">إغلاق</button>
<h4>تحديث البرنامج</h4>
<p class=hint>الإصدار الحالي: <b>{current_version()}</b>. التحديث مش بيحصل لوحده أبدًا؛ افحص الأول، ولو فيه جديد هتشوف تعديلاته وحجمه وتدوس «حدّث دلوقتي» بنفسك. بياناتك وإعداداتك ومفاتيحك وجلسة تيليجرام والمصغرات مش هتتلمس.</p>
<form method=post action=/program-update-check><button class=done>افحص التحديثات</button></form>
</div>
<div id=setSheet class=sheet hidden>
<button class=close type=button onclick="document.getElementById('setSheet').hidden=true">إغلاق</button>
<h4>مزود الذكاء والمفاتيح وبيانات الموقع</h4>
<p class=hint>مفيش مزود مفروض عليك. اختر الأساسي والاحتياطي بنفسك بعد ما تقارنهم على صور موديلاتك؛ لحد ما تختار، التجهيز هيعمل مسودة يدوية بس. المفاتيح بتتسجل على تليفونك بس ومش بتطلع في ملف البرنامج، وسيب خانة المفتاح فاضية لو مش عايز تغيرها.</p>
<form method=post action=/settings>
<label>طريقة شغل الذكاء<select name=ai_mode>
<option value=single{mode_single}>مزود أساسي واحتياطي واحد</option>
<option value=layered{mode_layered}>طبقات: نص غامض لوحده وصور لوحدها</option>
</select></label>
<p class=hint>الطبقات: قواعد الكابشن الحتمية الأول بلا ذكاء، مزود الصور يراجع الألوان والنوع والصورة المجمعة وربط اللون بالمقاس للموديلات المختارة بس، ومزود النص ما يشتغلش غير لو نص البائع غامض. اختلاف الطبقتين أو عدم التأكد بيعلّم الموديل لمراجعتك وبيمنع الاعتماد لحد ما تأكد بنفسك في «عدل».</p>
<label>المزود الأساسي (وضع الأساسي والاحتياطي)<select name=ai_primary>{primary_opts}</select></label>
<label>المزود الاحتياطي الواحد<select name=ai_backup>{backup_opts}</select></label>
<label>مزود النص الغامض (وضع الطبقات)<select name=ai_text_provider>{text_opts}</select></label>
<label>مزود الصور المستقل (وضع الطبقات)<select name=ai_image_provider>{image_opts}</select></label>
{prov_fields}
<button class=done type=submit formaction=/settings/test-keys>اختبار كل المفاتيح</button>
<p class=hint>كل اختبار طلب صغير لوحده، وبيختبر اللي كتبته في الخانات أو المحفوظ لو الخانة فاضية، وبيقول السبب بالعربية من غير ما يعرض المفتاح.</p>
<button class=done type=submit formaction=/ai-compare>قارن المزودين على الموديلات المختارة</button>
<p class=hint>المقارنة بتجرب كل مزود له مفتاح على نفس مصغرات الموديلات المختارة للموقع (أول 10) وبتعرض النوع والألوان وصورة كل لون والتحذيرات جنب بعض، من غير حفظ أو اعتماد أو رفع. عدد الطلبات = عدد الموديلات × عدد المزودين اللي لهم مفاتيح.</p>
<label>بريد إدارة الموقع {email_state}<input type=email name=site_admin_email autocomplete=off></label>
<label>كلمة سر إدارة الموقع {pw_state}<input type=password name=site_admin_password autocomplete=off></label>
<p class=hint>حذف صريح: علّم على اللي عايز تمسحه من التليفون.</p>
{prov_deletes}
<label><input type=checkbox name=delete_site_admin_email value=1> امسح بريد الموقع</label>
<label><input type=checkbox name=delete_site_admin_password value=1> امسح كلمة سر الموقع</label>
<button class=done>حفظ على التليفون</button>
<button type=button onclick="document.getElementById('setSheet').hidden=true;document.getElementById('progUpdSheet').hidden=false">تحديث البرنامج — الإصدار الحالي {current_version()}</button>
</form>
</div>
<div id=codeSheet class=sheet hidden>
<button class=close type=button onclick="document.getElementById('codeSheet').hidden=true">إغلاق</button>
<h4>بحث</h4>
<div class=seg><button id=segCode type=button class=on>بالكود</button><button id=segImg type=button>بالصورة (دهب)</button></div>
<form id=codeForm method=get action=/><input name=code placeholder='ابحث بالكود في كل القنوات'><button class=done>بحث بالكود</button></form>
<form id=imgForm method=post action=/image-search enctype=multipart/form-data hidden><input type=file name=photo accept=image/*><button class=done>بحث بالصورة (دهب)</button></form>
<p class=hint>التحديث التلقائي كل 30 دقيقة، ويقف قبل دايجست 10 و4 حتى لا يعمل معه على نفس الحساب</p>
</div>
<script>
const _tok='{{TOKEN}}';document.addEventListener('submit',e=>{{const i=document.createElement('input');i.type='hidden';i.name='_token';i.value=_tok;e.target.appendChild(i);}});
const cs=document.getElementById('codeSheet');
document.getElementById('searchBtn').onclick=()=>{{cs.hidden=!cs.hidden;if(!cs.hidden)document.querySelector('#codeForm input').focus()}};
document.getElementById('moreBtn').onclick=()=>{{const m=document.getElementById('moreSheet');m.hidden=!m.hidden}};
const sc=document.getElementById('segCode'),si=document.getElementById('segImg');
sc.onclick=()=>{{sc.classList.add('on');si.classList.remove('on');document.getElementById('codeForm').hidden=false;document.getElementById('imgForm').hidden=true}};
si.onclick=()=>{{si.classList.add('on');sc.classList.remove('on');document.getElementById('codeForm').hidden=true;document.getElementById('imgForm').hidden=false}};
function refreshSelbar(){{
 const picks=[...document.querySelectorAll('input[name=pick]:checked')];
 const priced=picks.filter(x=>{{const f=document.querySelector('input[name="price_'+x.value+'"],input[name="final_price_'+x.value+'"]');return f&&parseFloat(f.value)>0}}).length;
 document.querySelectorAll('.selbar').forEach(x=>{{x.classList.toggle('show',picks.length>0);
  const c=x.querySelector('.selcount');if(c)c.textContent='مختار '+picks.length+' · مسعّر '+priced;}});
}}
document.addEventListener('change',refreshSelbar);
document.addEventListener('input',refreshSelbar);
let wasRunning={str(running).lower()};
async function poll(){{
 try{{
  const r=await fetch('/sync-status',{{cache:'no-store'}});const d=await r.json();
  const run=(d.status=='running'||d.status=='stopping')&&!d.stale;
  const clean=t=>t.replace(/ *— *(جديد|رسائل|مصغرات) *[^—]*/g,'').replace(/ *\\(~[^)]*كيلوبايت\\)/,'');
  document.getElementById('syncTxt').textContent=clean(d.label);
  if(wasRunning&&!run&&d.status=='done'){{const busy=document.querySelectorAll('input[name=pick]:checked').length>0||(document.activeElement&&['INPUT','SELECT','TEXTAREA'].includes(document.activeElement.tagName))||document.querySelector('.sheet:not([hidden])');
   if(busy)document.getElementById('syncTxt').textContent=clean(d.label)+' — اعمل تحديث للصفحة لعرض الجديد';else location.reload();}}
  const bar=document.getElementById('syncProg');bar.style.display=run?'block':'none';
  document.getElementById('syncFill').style.width=(d.percent||0)+'%';
  const b=document.getElementById('updBtn');b.disabled=run;b.textContent=run?'بيحدّث…':'تحديث القنوات';
  const sf=document.getElementById('stopForm');sf.hidden=!run;
  const sb=document.getElementById('stopBtn');sb.disabled=d.status=='stopping';sb.textContent=d.status=='stopping'?'بيوقف…':'وقف التحديث';
  if(run)wasRunning=true;
 }}catch(e){{}}
}}
setInterval(poll,3000);
</script>""").replace('{TOKEN}',_local_token(db_path_global[0]) if db_path_global[0] and db_path_global[0]!=':memory:' else 'test-token')


def _pager(base_q, page, total):
    pages=max(1,(total+PAGE-1)//PAGE); page=min(page,pages-1)
    nums=sorted({0,pages-1,page-2,page-1,page,page+1,page+2}&set(range(pages)))
    out=[]
    if page>0: out.append(f"<a href='/?{base_q}&page={page-1}' aria-label='السابق'>‹</a>")
    prev=None
    for n in nums:
        if prev is not None and n>prev+1: out.append("<span class=dots>…</span>")
        out.append(f"<span class=on>{n+1}</span>" if n==page else f"<a href='/?{base_q}&page={n}'>{n+1}</a>")
        prev=n
    if page<pages-1: out.append(f"<a href='/?{base_q}&page={page+1}' aria-label='التالي'>›</a>")
    return f"<div class=pagerwrap><nav class=pager aria-label='صفحات النتائج'>{''.join(out)}</nav><p class=pagercap>صفحة {page+1} من {pages} — {total} موديل</p></div>"

def burn_alerts_html(conn, channel_id=None, date_from=None, date_to=None):
    """Burn groups: alert only — channel, price, time, link. No pick box."""
    try: rows = burn_alerts(conn, channel_id or None, date_from, date_to)
    except Exception: rows = []
    if not rows: return ''
    out = ["<div class=warn><b>تنبيهات حرق — مجموعات سعر موحد/صور كتير (مش موديلات للاختيار):</b>"]
    for it in rows:
        link = telegram_link(it)
        out.append(f"<br>⚠ {html.escape(str(it.get('channel_name') or ''))} · السعر: {fmt(it['price']) if it.get('price') is not None else '-'} · {when_cairo(it.get('posted_at'))} · صور: {it.get('photo_count') or 0} · <a href='{link}' target=_blank rel=noopener >افتح البوست</a>")
    out.append("</div>")
    return ''.join(out)

def render(conn, cat=None, tab='index', filters=None, error=''):
    filters = filters or {}; page = max(0, int(filters.get('page') or 0)); head = _head(conn, tab)
    if filters.get('code'):
        groups = search_code(conn, filters['code']); out = [_head(conn, 'more'), f"<h3>نتائج الكود: {html.escape(filters['code'])}</h4>"]
        if not groups: out.append('<p>الكود مش موجود في البيانات المحلية</p>')
        for g in groups:
            out.append(f"<h4>{html.escape(str(g['channel_name'] or ''))} — {html.escape(SECTIONS.get(g['section'], g['section'] or ''))}</h4>")
            for it in g['items']:
                out.append(search_card(it))
        return ''.join(out) + '</body></html>'
    if tab == 'discounts':
        when = filters.get('when') or 'today'
        try:
            from zoneinfo import ZoneInfo; tz = ZoneInfo('Africa/Cairo')
        except Exception: tz = timezone(timedelta(hours=2))
        today = datetime.now(tz).date(); day = today if when == 'today' else today - timedelta(days=1)
        rows = preview_items(conn, ('shoes_discounts',), filters.get('channel') or None, day.isoformat(), day.isoformat(), filters.get('price_from'), filters.get('price_to'), q=filters.get('q'), include_excluded=bool(filters.get('excluded')))
        total = len(rows); rows = rows[page*PAGE:(page+1)*PAGE]; cards = ''.join(card(it, 'discount') for it in rows)
        dchans = [c for c in channels_data(conn) if c['section'] == 'shoes_discounts']
        sel_name = next((c['name'] for c in dchans if str(c['id']) == str(filters.get('channel') or '')), 'كل قنوات خصومات الأحذية')
        dopts = '<option value="">كل قنوات خصومات الأحذية</option>' + ''.join(
            f"<option value={c['id']} {'selected' if str(c['id'])==str(filters.get('channel') or '') else ''}>{html.escape(str(c['name']))}</option>" for c in dchans)
        return head + f"""<button class=filtersBtn type=button onclick="document.getElementById('fSheet').hidden=false">خانات الخصومات — {html.escape(sel_name)} — {'النهارده' if when=='today' else 'امبارح'} ▾</button>
<div id=fSheet class=sheet hidden><button class=close type=button onclick="document.getElementById('fSheet').hidden=true">إغلاق</button><h4>خانات الخصومات</h4>
<form class=fgrid method=get><input type=hidden name=tab value=discounts>
<label class=wide>قناة الخصومات<select name=channel>{dopts}</select></label>
<label>اليوم<select name=when><option value=today {'selected' if when=='today' else ''}>النهارده</option><option value=yesterday {'selected' if when=='yesterday' else ''}>امبارح</option></select></label>
<label>السعر من<input type=number name=price_from value="{html.escape(filters.get('price_from',''))}"></label>
<label>السعر إلى<input type=number name=price_to value="{html.escape(filters.get('price_to',''))}"></label>
<label class=wide>كلمة أو صنف<input name=q value="{html.escape(filters.get('q',''))}" placeholder='مثال: كوتشي أو صابو'></label><label class=wide><input type=checkbox name=excluded value=1> إظهار المستبعد بسبب</label>
<button>بحث</button></form></div>
<form method=post action=/discount-done>
<p class=note>سعر القناة بعد الخصم ظاهر في الكارت لمساعدتك؛ اكتب تحت كل موديل سعر البيع النهائي كما سيظهر على الصورة. البرنامج لا يضيف ربحًا من عنده. تنبيه الحرق: خصومات فقط وأكثر من 10 صور، والمقاسات على الصور.</p>
{burn_alerts_html(conn, filters.get('channel') or None, day.isoformat(), day.isoformat())}<div class=grid>{cards or '<p>لا خصومات في اليوم ده</p>'}</div>
<div class=selbar><span class=selcount></span><button>تنزيل المختار لفيسبوك</button></div></form>""" + _pager('&'.join(f"{k}={quote(str(v))}" for k, v in ({'tab':'discounts','when':when,'channel':filters.get('channel',''),'price_from':filters.get('price_from',''),'price_to':filters.get('price_to',''),'q':filters.get('q','')}).items() if v != ''), page, total) + '</body></html>'
    if tab != 'telegram':
        cat = cat if cat in ('shoes', 'bags', 'gold') else 'shoes'
        state = filters.get('state') or 'all'
        rows = digest(conn, cat)
        if state == 'ready':
            rows = [r for r in rows if not r.get('block_reason') and r.get('price') is not None]
        elif state == 'missing_price':
            rows = [r for r in rows if r.get('price') is None]
        elif state == 'blocked':
            rows = [r for r in rows if r.get('block_reason')]
        total = len(rows); rows = rows[page*PAGE:(page+1)*PAGE]; cards = ''.join(card(it) for it in rows)
        catrow = '<div class=catrow>' + ''.join(
            f'<a class="{"on" if cat == k else ""}" href="/?cat={k}">{v}</a>'
            for k, v in (('shoes', 'أحذية'), ('bags', 'شنط'), ('gold', 'دهب')))
        state_opts = ''.join(
            f'<option value={k} {"selected" if state == k else ""}>{v}</option>'
            for k, v in (('all', 'كل الحالات'), ('ready', 'جاهز'), ('missing_price', 'ناقص سعر'), ('blocked', 'محجوب')))
        catrow += (f'<form method=get style="margin:0"><input type=hidden name=cat value={cat}>'
                   f'<select class=statefilter name=state aria-label="فلتر الحالات" onchange="this.form.submit()">{state_opts}</select></form></div>')
        return head + catrow + f"<form method=post action=/done><div class=grid>{cards or '<p>لا موديلات جديدة</p>'}</div><div class=selbar><span class=selcount></span><button>خلصت</button></div></form>" + _pager(f"tab=index&cat={cat}&state={state}", page, total) + '</body></html>'
    chans = channels_data(conn); section = filters.get('section') or 'shoes_main'
    is_jard = section == 'shoes_jard'
    switcher = ('<div class=seg>'
                f'<a class="{"on" if not is_jard else ""}" href="/?tab=telegram&section=shoes_main">قنوات أساسية</a>'
                f'<a class="{"on" if is_jard else ""}" href="/?tab=telegram&section=shoes_jard&search=1">جرد الأحذية</a></div>')
    jard_update = ''
    if is_jard:
        jchans = [c for c in chans if c['section'] == 'shoes_jard']
        jard_update = ('<button class=filtersBtn type=button onclick="document.getElementById(\'jardUpd\').hidden=!document.getElementById(\'jardUpd\').hidden">تحديث قنوات الجرد ▾</button>'
                       '<div id=jardUpd class=updStrip hidden><h4>تحديث قنوات جرد الأحذية</h4>'
                       '<form method=post action=/update>'
                       '<label class=updDays>المختار: آخر <input type=number name=selected_days min=1 max=365 required value="1"> يوم</label>'
                       '<div class=updTools><button type=button onclick="document.querySelectorAll(\'#jardUpd input[name=channel]\').forEach(x=>x.checked=true)">علّم على الكل</button>'
                       '<button type=button onclick="document.querySelectorAll(\'#jardUpd input[name=channel]\').forEach(x=>x.checked=false)">شيل العلامات</button></div>'
                       '<div class=chanlist>' + ''.join(
                           f"<label><input type=checkbox name=channel value={c['id']}> {html.escape(str(c['name']))}</label>" for c in jchans)
                       + '</div><div class=updBtns><button type=submit name=scope value=selected>حدّث المختار</button></div></form>'
                       '<p class=hint>قناة واحدة أو قنوات محددة من الجرد بس، والباقي يفضل زي ما هو من غير تحديث.</p></div>')
    opts = ''.join(f"<option value={k} {'selected' if k==section else ''}>{v}</option>" for k, v in SECTIONS.items())
    searched0 = bool(filters.get('search'))
    form = f"""<button class=filtersBtn type=button onclick="document.getElementById('fSheet').hidden=false">خانات المعاينة — {html.escape(SECTIONS.get(section, section))} ▾</button>
<div id=fSheet class=sheet {'hidden' if searched0 else ''}><button class=close type=button onclick="document.getElementById('fSheet').hidden=true">إغلاق</button><h4>خانات معاينة تيليجرام</h4>
<form class=fgrid method=get><input type=hidden name=tab value=telegram>
<label>القسم<select id=section name=section>{opts}</select></label>
<label>القناة<select id=channel name=channel></select></label>
<label>من تاريخ<input type=date name=from value="{html.escape((filters.get('from','') or '')[:10])}"></label>
<label>إلى تاريخ<input type=date name=to value="{html.escape((filters.get('to','') or '')[:10])}"></label>
<label>السعر من<input type=number name=price_from value="{html.escape(filters.get('price_from',''))}"></label>
<label>السعر إلى<input type=number name=price_to value="{html.escape(filters.get('price_to',''))}"></label>
<label>اللون<input name=color value="{html.escape(filters.get('color',''))}" placeholder='مثال: بيج'></label>
<label>كلمة أو صنف<input name=q value="{html.escape(filters.get('q',''))}" placeholder='مثال: كوتشي'></label>
<label class=wide id=min_sizes_wrap>أقل عدد مقاسات للون واحد<input type=number min=1 max=6 name=min_sizes value="{html.escape(filters.get('min_sizes',''))}"></label><label class=wide><input type=checkbox name=excluded value=1> إظهار المستبعد بسبب</label>
<button type=submit name=search value=1>بحث</button></form></div>
<script>const CH={json.dumps(chans, ensure_ascii=False).replace('</', '<\\/')};const S=document.getElementById('section'),C=document.getElementById('channel'),M=document.getElementById('min_sizes_wrap');function fill(){{C.innerHTML='<option value="">كل قنوات القسم</option>'+CH.filter(x=>x.section==S.value).map(x=>`<option value="${{x.id}}">${{x.name}}</option>`).join('');C.value={json.dumps(str(filters.get('channel','')))};M.style.display=S.value=='shoes_jard'?'block':'none'}}S.onchange=fill;fill();</script>"""
    searched = bool(filters.get('search'))
    rows = preview_items(conn, section, filters.get('channel') or None, filters.get('from') or None, filters.get('to') or None, filters.get('price_from'), filters.get('price_to'), filters.get('min_sizes'), q=filters.get('q'), color=filters.get('color'), include_excluded=bool(filters.get('excluded'))) if searched else []
    total = len(rows); rows = rows[page*PAGE:(page+1)*PAGE]; cards = ''.join(card(it, 'jard' if is_jard else 'website') for it in rows)
    empty = '<p>لا نتائج مطابقة في البيانات المحلية، وسع التاريخ أو السعر أو دوس تحديث الآن</p>' if searched else '<p>اختار القسم والقناة والتاريخ والسعر ودوس بحث</p>'
    count = f"<p>النتائج: {total} موديل</p>" if searched else ''
    base = '&'.join(f"{k}={quote(str(v))}" for k, v in filters.items() if k != 'page')
    alerts = burn_alerts_html(conn, filters.get('channel') or None, filters.get('from') or None, filters.get('to') or None) if str(section).endswith('_discounts') and searched else ''
    return head + switcher + jard_update + form + (f"<p>{html.escape(error)}</p>" if error else '') + count + alerts + f"<form method=post action=/done><div class=grid>{cards or empty}</div><div class=selbar><span class=selcount></span><button>خلصت</button></div></form>" + _pager(base, page, total) + '</body></html>'

def _review_photos(cur, plan, edit):
    """Upload photos exactly as they will upload; photo tap opens the post."""
    link = telegram_link(cur)
    photos_by_idx = {i + 1: ph for i, ph in enumerate(cur.get('photos') or [])}
    cells = []
    def _img(ph):
        if ph.get('msg_id'):
            return (f"<a href='{link}' target=_blank rel=noopener>"
                    f"<img loading=lazy src='/pthumb/{cur['item_id']}/{ph['msg_id']}' alt=''></a>")
        return "<span class=noimg>الصورة مش ظاهرة</span>"
    if edit and plan.get('category') in ('gold', 'watches'):
        chosen = set()
        for color in plan.get('colors') or []:
            chosen.update(int(x) for x in (color.get('photo_indexes') or []))
        for idx in sorted(photos_by_idx):
            ph = photos_by_idx[idx]
            cells.append(f"""<figure>{_img(ph)}<figcaption>
<input type=hidden name=photo_index value={idx}>
صورة {idx}{' (مختارة)' if idx in chosen else ''}
<label><input type=checkbox name=remove_photo value={idx} {'checked' if idx not in chosen else ''}> شيل الصورة دي</label>
</figcaption></figure>""")
        return cells
    for color in plan.get('colors') or []:
        for idx in (color.get('photo_indexes') or ([color.get('photo_index')] if color.get('photo_index') else [])):
            ph = photos_by_idx.get(int(idx)) or {}
            if edit:
                cells.append(f"""<figure>{_img(ph)}<figcaption>
<input type=hidden name=photo_index value={int(idx)}>
<label>اللون<input name=color_name value="{html.escape(str(color.get('name') or ''))}"></label>
<label>مقاسات اللون<input name=color_sizes value="{html.escape(' '.join(color.get('sizes') or []))}" placeholder='37 38 39'></label>
<label><input type=checkbox name=remove_photo value={int(idx)}> شيل الصورة دي</label>
</figcaption></figure>""")
            else:
                cells.append(f"<figure>{_img(ph)}<figcaption>{html.escape(str(color.get('name') or 'بدون لون'))}</figcaption></figure>")
    return cells

def _review_card(cur, pos, total):
    plan = cur.get('plan') or {}
    warnings = review_warnings(plan, cur.get('error') or '', cur.get('status') or '')
    warn_html = ''.join(f"<div class=warn>{html.escape(str(w))}</div>" for w in warnings)
    sizes_txt = ' '.join(plan.get('sizes') or [])
    meta = (f"<p><b>{html.escape(str(plan.get('name') or cur.get('code') or 'موديل'))}</b> "
            f"<span class=badge>{pos + 1} من {total}</span><br>"
            f"{html.escape(str(plan.get('category_name') or ''))} / {html.escape(str(plan.get('subcategory') or 'بدون نوع'))}<br>"
            f"سعرك: <b>{fmt(cur['website_price'])} جنيه</b>"
            + (f"<br>المقاسات: {html.escape(sizes_txt)}" if sizes_txt else '')
            + ("<br><span class='badge warnb'>ده كان متساب قبل كده</span>" if cur['status'] == 'skipped' else '')
            + f"</p><p class=note>{html.escape(str(plan.get('description') or ''))}</p>")
    cells = _review_photos(cur, plan, edit=False)
    return (f"<div class=revcard>{warn_html}{meta}<div class=photos>{''.join(cells)}</div>"
            f"{merchant_text(cur)}"
            f"<form method=post action=/review-action><input type=hidden name=item_id value={cur['item_id']}>"
            f"<div class=revbtns><button class=ok type=submit name=action value=approve>صح، اللي بعده</button>"
            f"<a href=\"/review?id={cur['item_id']}&edit=1\">عدّل</a>"
            f"<button type=submit name=action value=skip>سيبه</button></div></form>"
            f"<form method=post action=/review-reanalyze><input type=hidden name=item_id value={cur['item_id']}>"
            f"<button class=done type=submit>أعد تحليل الموديل ده بالمفاتيح والإعدادات الحالية</button></form></div>")

def render_review(conn, item_id=None, edit=False, error='', per=2):
    """Manual review: two models per screen (switchable to four), exactly
    as they will upload. Edit screen stays one model with all its fields."""
    queue = review_queue(conn); counts = review_counts(conn)
    approved = counts.get('approved', 0); skipped = counts.get('skipped', 0)
    head = _head(conn, 'review')
    upload_btn = (f"<form method=post action=/review-upload><button class=big>ارفع المعتمد بملف واحد ({approved})</button></form>"
                  if approved else '')
    if not queue:
        return head + f"""<div class=review><h3>مراجعة قبل الرفع</h3>
<p class=note>مفيش موديلات مستنية مراجعة دلوقتي. المعتمد: {approved} · اللي اتساب: {skipped}</p>
{upload_btn}<p><a href=/upload-status>حالة الرفع</a> — <a href=/?cat=shoes>رجوع للموديلات</a></p></div></body></html>"""
    pos = 0
    if item_id:
        for i, r in enumerate(queue):
            if r['item_id'] == int(item_id): pos = i; break
    cur = queue[pos]; plan = cur.get('plan') or {}
    progress = (f"<p class=note>لسه للمراجعة: {len(queue)} · اتعتمد {approved} · اتساب {skipped}</p>")
    err_html = f"<div class=warn>{html.escape(error)}</div>" if error else ''
    if not edit:
        per = 4 if int(per or 2) == 4 else 2
        switcher = ('<div class=seg>'
                    f'<a class="{"on" if per == 2 else ""}" href="/review?per=2">موديلين</a>'
                    f'<a class="{"on" if per == 4 else ""}" href="/review?per=4">أربعة</a></div>')
        cards = ''.join(_review_card(queue[i], i, len(queue))
                        for i in range(pos, min(pos + per, len(queue))))
        reanalyze_btn = (f"<form method=post action=/review-reanalyze>"
                         f"<button class=big>أعد تحليل موديلات المراجعة كلها ({len(queue)}) بالمفاتيح والإعدادات الحالية</button></form>"
                         f"<p class=hint>لو جهزت الموديلات قبل ما تحفظ مفاتيح أو تغيّر إعدادات، دوس الزر ده: هيعيد تحليل نفس الموديلات من غير ما تختارها من القنوات تاني، وبنفس أسعارك ومصغراتها. المعتمد والمرفوع مش هيتلمس.</p>")
        return (head + f"<div class=review><h3>مراجعة قبل الرفع</h3>{progress}{err_html}{switcher}{reanalyze_btn}"
                f"<div class=revgrid>{cards}</div>{upload_btn}</div></body></html>")
    warnings = review_warnings(plan, cur.get('error') or '', cur.get('status') or '')
    warn_html = ''.join(f"<div class=warn>{html.escape(str(w))}</div>" for w in warnings)
    cells = _review_photos(cur, plan, edit=True)
    sizes_txt = ' '.join(plan.get('sizes') or [])
    cat_opts = ''.join(f"<option value={k} {'selected' if plan.get('category') == k else ''}>{v[0]}</option>"
                       for k, v in CATEGORIES.items())
    _valid_sub = plan.get('subcategory') in CATEGORIES.get(plan.get('category'), (None, []))[1]
    sub_opts = ('' if _valid_sub else '<option value="" selected>اختار النوع المعتمد بنفسك</option>') + ''.join(f"<option value=\"{html.escape(str(x or ''))}\" {'selected' if plan.get('subcategory') == x else ''}>{html.escape(str(x or 'بدون نوع'))}</option>"
                       for v in CATEGORIES.values() for x in v[1])
    ack_html = ''
    if plan.get('photo_selection_required'):
        ack_html += "<label class=note><input type=checkbox name=photo_selection_confirmed value=1> أنا اخترت صور الدهب بنفسي (المعلّم عليها «شيل» مش هتترفع)</label>"
    if plan.get('layer_review_required'):
        ack_html += "<label class=note><input type=checkbox name=ack_layer_disagreement value=1> راجعت بنفسي اختلاف/عدم تأكد طبقة النص وطبقة الصور، والخطة اللي شايفها دي هي الصح</label>"
    if plan.get('multi_price_review'):
        ack_html += "<label class=note><input type=checkbox name=ack_multi_price value=1> أكدت بنفسي السعر الصح ونطاقه (قطعة/حزمة/طقم/دستة/جملة)</label>"
    if plan.get('general_sizes_unlinked'):
        ack_html += "<label class=note><input type=checkbox name=ack_general_sizes value=1> المقاسات العامة دي لكل الألوان فعلًا</label>"
    if plan.get('gold_catalog_match'):
        ack_html += "<label class=note><input type=checkbox name=ack_gold_match value=1> قارنت صورة الدهب بالموجود على الموقع بنفسي، وده مش نفس المنتج</label>"
    if plan.get('grouping_warning'):
        ack_html += "<label class=note><input type=checkbox name=ack_grouping value=1> اتأكدت بنفسي إن الصور دي بتاعة الموديل ده رغم تحذير التجميع</label>"
    if plan.get('code_zero_variant'):
        _zv = plan['code_zero_variant']
        _zlink = (f" <a href='https://el-ammar-store.pages.dev/#/p/{html.escape(str(_zv.get('product_id')))}' target=_blank>شوف الموجود على الموقع</a>"
                  if _zv.get('product_id') and not str(_zv.get('product_id')).startswith('batch:') else '')
        ack_html += (f"<label class=note><input type=checkbox name=ack_code_zero_variant value=1> "
                     f"قارنت بنفسي: كود الموديل ده ({html.escape(str(_zv.get('item_code') or ''))}) مختلف فعلًا عن الموجود "
                     f"({html.escape(str(_zv.get('existing_code') or ''))}) رغم إن الفرق صفر بادئ بس، وده مش نفس المنتج{_zlink}</label>")
    body = f"""<form method=post action=/review-save>
<input type=hidden name=item_id value={cur['item_id']}>
<label>اسم المنتج<input name=name value="{html.escape(str(plan.get('name') or ''))}"></label>
<label>القسم<select name=category>{cat_opts}</select></label>
<label>النوع<select name=subcategory>{sub_opts}</select></label>
<label>سعرك على الموقع<input type=number step=any name=price value="{fmt(cur['website_price'])}"></label>
<label>المقاسات<input name=sizes value="{html.escape(sizes_txt)}" placeholder='37 38 39 40 41'></label>
<div class=photos>{''.join(cells)}</div>{merchant_text(cur)}{ack_html}
<label>الوصف النهائي<textarea name=description rows=3>{html.escape(str(plan.get('description') or ''))}</textarea></label>
<div class=revbtns><button class=ok type=submit>احفظ التعديل</button>
<a href="/review?id={cur['item_id']}">إلغاء</a>
<button type=submit formaction=/review-action name=action value=skip>سيبه</button></div></form>"""
    return (head + f"<div class=review><h3>تعديل قبل الرفع</h3>{progress}{err_html}{warn_html}"
            + body + upload_btn + "</div></body></html>")

def _spawn_jobs():
    """Run only the queued downloads/uploads (fast). If a sync already holds the lock it exits at once
    and that running sync picks the jobs up itself between channels."""
    subprocess.Popen([sys.executable, '-m', 'app.sync', '--jobs-only'], cwd=str(Path(__file__).resolve().parent.parent),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

def _multipart_file(raw, ctype):
    """First uploaded file of a multipart/form-data body (boundary taken from the header, not guessed)."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype or '')
    if not m: return None
    sep = ('--' + (m.group(1) or m.group(2)).strip()).encode()
    for part in raw.split(sep):
        head, _, body = part.partition(b'\r\n\r\n')
        if b'filename=' in head[:600] and body:
            return body[:-2] if body.endswith(b'\r\n') else body
    return None

def make_handler(conn, db_path=DB_PATH):
    db_path_global[0] = db_path
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _allowed(self, post):
            # Local-only server: refuse foreign Host (DNS rebinding) and cross-site POSTs (CSRF from other web pages)
            host = (self.headers.get('Host') or '').rsplit(':', 1)[0].strip('[]').lower()
            if host not in ('127.0.0.1', 'localhost', '::1'): return False
            org = self.headers.get('Origin')
            return not (post and org and (urlparse(org).hostname or '') not in ('127.0.0.1', 'localhost', '::1'))
        def _run(self, fn, post):
            if not self._allowed(post):
                self.send_html('<meta charset=utf-8>ممنوع', 403); return
            c = connect(db_path) if db_path != ':memory:' else conn   # never share one sqlite connection across threads
            try: fn(c)
            except Exception as e:
                try: self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>حصل خطأ ({html.escape(type(e).__name__)})</h3><a href=/>رجوع</a></html>", 500)
                except Exception: pass
            finally:
                if db_path != ':memory:': c.close()
        def do_GET(self): self._run(self._do_GET, False)
        def do_POST(self): self._run(self._do_POST, True)
        def send_html(self, body, code=200):
            data = body.encode(); self.send_response(code)
            self.send_header('Content-Type', 'text/html; charset=utf-8'); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
        def _do_GET(self, conn):
            path = urlparse(self.path).path
            if path == '/sync-status':
                c2 = connect(db_path)
                try: payload = sync_status(c2)
                finally: c2.close()
                data = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Cache-Control', 'no-store'); self.send_header('Content-Length', str(len(data)))
                self.end_headers(); self.wfile.write(data); return
            if path == '/review':
                q0 = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                self.send_html(render_review(conn, q0.get('id') or None,
                                             edit=bool(q0.get('edit')), error=q0.get('error',''),
                                             per=q0.get('per') or 2)); return
            if path == '/upload-status':
                labels = {'uploaded':'اترفع ✓','duplicate':'موجود قبل كده','repair_needed':'موجود ناقص — إصلاح مطلوب','held':'واقف — محتاج تجهيز','failed':'فشل الرفع','pending':'في الانتظار','awaiting_review':'مستني مراجعتك','skipped':'اتساب للمراجعة بعدين','approved':'معتمد — جاهز للرفع'}
                rows = upload_status(conn)
                cnt = {}
                for r in rows: cnt[r['status']] = cnt.get(r['status'], 0) + 1
                summ = ' · '.join(f"{labels.get(k, k)}: {v}" for k, v in cnt.items()) or 'لسه مفيش رفع'
                retry = ("<form method=post action=/upload-retry><button class=big>أعد المحاولة للواقف والفاشل</button></form>"
                         if (cnt.get('held') or cnt.get('failed') or cnt.get('repair_needed')) else '')
                if cnt.get('awaiting_review') or cnt.get('skipped'):
                    retry += "<a class=big href=/review>راجع الموديلات قبل الرفع</a>"
                if cnt.get('approved'):
                    retry += f"<form method=post action=/review-upload><button class=big>ارفع المعتمد بس ({cnt['approved']})</button></form>"
                def _release_btn(r):
                    if r.get('stage') != 'exported' or r['status'] != 'duplicate': return ''
                    return (f"<form method=post action=/export-release>"
                            f"<input type=hidden name=item_id value={r['item_id']}>"
                            f"<button class=done>الاستيراد اترفض فعلًا — رجّعه للمراجعة (ما تستوردش الملف القديم بعدها)</button></form>")
                _badge_cls = {'uploaded': 'ok', 'approved': 'ok', 'duplicate': 'warnb',
                              'repair_needed': 'bad', 'failed': 'bad', 'held': 'warnb',
                              'awaiting_review': 'warnb'}
                def _up_card(r):
                    link = telegram_link(r)
                    img = (f"<a href='{link}' target=_blank rel=noopener><img loading=lazy src='/thumb/{r['item_id']}' alt=''></a>"
                           if r.get('thumb') else f"<a class=noimg href='{link}' target=_blank rel=noopener>افتح البوست</a>")
                    return (f"<div class=upcard>{img}<div><b>{html.escape(str(r.get('code') or 'بدون كود'))}</b> "
                            f"<span class='badge {_badge_cls.get(r['status'], '')}'>{labels.get(r['status'], r['status'])}</span>"
                            + (f"<br><a href='{html.escape(r['product_url'])}' target=_blank>رابط المنتج</a>" if r.get('product_url') else '')
                            + (f"<br><span class=blocked>{html.escape(r['error'])}</span>" if r.get('error') else '')
                            + merchant_text(r) + _release_btn(r) + "</div></div>")
                stats = ''.join(f"<div class=stat><b>{cnt.get(k, 0)}</b><span>{v}</span></div>"
                                for k, v in labels.items())
                body = ''.join(_up_card(r) for r in rows)
                self.send_html(_head(conn, 'upload') + f"<h3>حالة الرفع على الموقع</h3><div class=stats>{stats}</div>{retry}<div class=upgrid>"
                               + (body or '<p>لسه مفيش رفع</p>') + "</div></body></html>"); return
            if path == '/manifest.json':
                data = json.dumps({"name": "شوزي", "short_name": "شوزي", "start_url": "/", "display": "standalone", "background_color": "#F5F8FC", "theme_color": "#2459A6", "icons": []}).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/manifest+json'); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
            if path.startswith('/pthumb/'):
                try:
                    _, _, iid, mid = path.split('/')[:4]
                    row = conn.execute('SELECT thumb,full_path FROM photos WHERE item_id=? AND msg_id=?', (int(iid), int(mid))).fetchone()
                    data = b''
                    if row and row[0] and Path(row[0]).exists():
                        data = Path(row[0]).read_bytes()
                    elif row and row[1] and Path(row[1]).exists():
                        # Legacy original already on phone: shrink locally
                        # for display; never send the full file to review.
                        from PIL import Image
                        with Image.open(row[1]) as _im:
                            _im = _im.convert('RGB'); _im.thumbnail((320, 320))
                            _buf = io.BytesIO(); _im.save(_buf, 'JPEG', quality=75)
                            data = _buf.getvalue()
                except Exception: data = b''
                self.send_response(200 if data else 404); self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Cache-Control', 'public, max-age=86400' if data else 'no-store')
                self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
            if path == '/photos':
                q0 = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                iid = int(q0.get('id') or 0)
                it = conn.execute('SELECT * FROM items WHERE id=?', (iid,)).fetchone()
                phs = list(conn.execute('SELECT msg_id,thumb FROM photos WHERE item_id=? ORDER BY msg_id', (iid,)))
                cells = ''.join(f"<div class=card><img loading=lazy src='/pthumb/{iid}/{r['msg_id']}' alt=''>"
                                + f"<br><b>صورة رقم {n}</b></div>" for n, r in enumerate(phs, 1))
                self.send_html(_head(conn, 'discounts') + f"<h3>صور {html.escape(str((it['code'] if it else '') or 'الموديل'))}</h3><p class=hint>اكتب رقم صورة اللون المتاح في خانة الموديل (أو أكتر: 1,3)</p>"
                               + (merchant_text(dict(it)) if it else '')
                               + f"<div class=grid>{cells or '<p>لسه ما فيش معاينة للصور — حدّث القناة</p>'}</div></body></html>"); return
            if path.startswith('/thumb/'):
                try:
                    row = conn.execute('SELECT COALESCE(NULLIF(thumb,\'\'),(SELECT ph.thumb FROM photos ph WHERE ph.item_id=items.id AND ph.thumb IS NOT NULL ORDER BY ph.msg_id LIMIT 1)) FROM items WHERE id=?', (int(path.split('/')[2]),)).fetchone()
                    data = Path(row[0]).read_bytes() if row and row[0] else b''
                except Exception: data = b''
                self.send_response(200 if data else 404); self.send_header('Content-Type', 'image/jpeg')
                # Never cache a missing thumb: after repair the browser
                # must ask again instead of keeping the blank for a day.
                self.send_header('Cache-Control', 'public, max-age=86400' if data else 'no-store')
                self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
            if path in ('/export', '/export.zip'):
                # One daily route only: approved models are imported by the
                # program as one ZIP from review/upload-status. No manual
                # download route remains in the UI.
                self.send_response(303); self.send_header('Location', '/upload-status'); self.end_headers(); return
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            self.send_html(render(conn, q.get('cat'), q.get('tab', 'index'), q))
        def _do_POST(self, conn):
            path = urlparse(self.path).path; n = int(self.headers.get('Content-Length', 0)); raw = self.rfile.read(n)
            _form0 = parse_qs(raw.decode(errors='ignore')) if b'=' in raw[:200000] else {}
            _tok = (_form0.get('_token') or [''])[0] or self.headers.get('X-Shoozy-Token','')
            if not _tok:
                _m=re.search(rb'name="_token"\r\n\r\n([^\r\n]+)',raw); _tok=_m.group(1).decode() if _m else ''
            _want = _local_token(db_path) if db_path != ':memory:' else 'test-token'
            if not secrets.compare_digest(str(_tok), str(_want)):
                self.send_html('<meta charset=utf-8>ممنوع — افتح الصفحة من البرنامج نفسه', 403); return
            if path == '/update-stop':
                st = sync_status(conn)
                if st.get('status') in ('running', 'stopping') and not st.get('stale'):
                    request_sync_cancel(db_path)
                    set_sync_progress(conn, status='stopping', phase='بيوقف التحديث',
                                      done=st.get('done') or 0, total=st.get('total') or 0,
                                      current=st.get('current') or '', new=st.get('new') or 0,
                                      messages=st.get('messages') or 0)
                ref = urlparse(self.headers.get('Referer') or '/')
                back = (ref.path or '/') + (('?' + ref.query) if ref.query else '')
                self.send_response(303); self.send_header('Location', back); self.end_headers(); return
            if path == '/update':
                form_u = parse_qs(raw.decode())
                scope = (form_u.get('scope') or ['all'])[0]
                try: days = int((form_u.get('selected_days' if scope=='selected' else 'all_days') or form_u.get('days') or [''])[0])
                except Exception: days = 0
                if not 1 <= days <= 365:
                    self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>اكتب عدد الأيام الأول</h3><a href=/>رجوع</a></html>", 400); return
                sel = [x for x in form_u.get('channel', []) if str(x).lstrip('-').isdigit()]
                st = sync_status(conn)
                if scope == 'selected' and not sel:
                    self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>علّم على قناة واحدة على الأقل، أو دوس حدّث كل القنوات</h3><a href=/>رجوع</a></html>", 400); return
                if not (st.get('status') in ('running', 'stopping') and not st.get('stale')):
                    # show running immediately; sync process overwrites with real progress
                    set_sync_progress(conn, status='running', phase='بيبدأ التحديث')
                    cmd = [sys.executable, '-m', 'app.sync', '--days', str(days)]
                    if scope == 'selected': cmd += ['--channels', ','.join(sel)]
                    subprocess.Popen(cmd, cwd=str(Path(__file__).resolve().parent.parent), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                ref = urlparse(self.headers.get('Referer') or '/')
                back = (ref.path or '/') + (('?' + ref.query) if ref.query else '')
                self.send_response(303); self.send_header('Location', back); self.end_headers(); return
            if path == '/image-search':
                h = dhash_bytes(_multipart_file(raw, self.headers.get('Content-Type'))) if _multipart_file(raw, self.headers.get('Content-Type')) else None
                rows = image_search(conn, h, 5)
                cards = ''.join(search_card(it, f"<span class=tag>{it['match']}</span>") for it in rows)
                note = '<p class=note>مفيش تطابق قوي: غالبًا الصورة دي مش من اللي نزّلته الفترة دي.</p>' if rows and rows[0]['distance'] > 0.18 * 256 else ''
                self.send_html(_head(conn, 'more') + f"<h3>أقرب نتائج للصورة</h3>{note}{cards or '<p>لا نتائج (حدّث القنوات أولًا)</p>'}</body></html>"); return
            form = parse_qs(raw.decode())
            if path == '/settings/test-keys':
                overrides = {k: (form.get(k) or [''])[0] for k in
                             ('gemini_key', 'openrouter_key', 'zai_key', 'mistral_key',
                              'gemini_model', 'openrouter_model', 'zai_model', 'mistral_model',
                              'ai_primary', 'ai_backup', 'ai_text_provider', 'ai_image_provider', 'ai_mode')}
                try:
                    results = test_ai_keys(db_path, overrides,
                                           only=(form.get('test_provider') or [None])[0])
                    body = ''.join(
                        f"<p class=note>{html.escape(r['message'])}</p>" for r in results)
                except Exception as e:
                    body = f"<p class=warn>تعذر اختبار المفاتيح: {html.escape(type(e).__name__)}</p>"
                self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>نتيجة اختبار المفاتيح</h3>{body}<p class=hint>المفتاح غير الصالح لازم يتعمل مفتاح جديد من مصدره ويتدخل هنا في الإعدادات على التليفون بس، وبعدين احفظ واختبر تاني. ما تبعتش أي مفتاح لحد.</p><a href=/>رجوع</a></html>"); return
            if path == '/ai-compare':
                overrides = {k: (form.get(k) or [''])[0] for k in
                             ('gemini_key', 'openrouter_key', 'zai_key', 'mistral_key',
                              'gemini_model', 'openrouter_model', 'zai_model', 'mistral_model',
                              'ai_primary', 'ai_backup', 'ai_text_provider', 'ai_image_provider', 'ai_mode')}
                try:
                    cmp = compare_providers(conn, db_path, overrides)
                    if not cmp['providers']:
                        body = "<p class=warn>مفيش مزود له مفتاح مسجل أو مكتوب في الخانات — دخّل مفتاح واحد على الأقل واختبره الأول.</p>"
                    elif not cmp['models']:
                        body = "<p class=warn>مفيش موديلات مختارة للموقع دلوقتي — اختر موديلات من المعاينة ودوس خلصت الأول، وبعدين قارن قبل الاعتماد.</p>"
                    else:
                        body = f"<p class=note>اتعمل {cmp['requests']} طلب مقارنة. دي نتيجة للاختيار بس: مفيش حاجة اتحفظت أو اتعتمدت أو اترفعت.</p>"
                        for m in cmp['models']:
                            body += f"<h4>{html.escape(str(m.get('code') or m['item_id']))} — {m['photo_count']} صورة</h4>"
                            if m.get('error'):
                                body += f"<p class=warn>{html.escape(m['error'])}</p>"; continue
                            for r in m['results']:
                                if r['ok']:
                                    cols = '؛ '.join(
                                        f"{c.get('name') or 'بدون لون'} (صورة {c.get('photo_index')}"
                                        + (f"، مقاسات {' '.join(c['sizes'])}" if c['sizes'] else '') + ')'
                                        for c in r['colors']) or 'بلا ألوان'
                                    warns = ''.join(f"<br>تحذير: {html.escape(w)}" for w in r['warnings'])
                                    body += (f"<p class=note><b>{html.escape(r['label'])}</b>: "
                                             f"{html.escape(str(r['category'] or ''))} / {html.escape(str(r['subcategory'] or 'بدون نوع'))}<br>{html.escape(cols)}{warns}</p>")
                                else:
                                    body += (f"<p class=warn><b>{html.escape(r['label'])}</b>: "
                                             f"{html.escape('؛ '.join(r['problems']))}</p>")
                except Exception as e:
                    body = f"<p class=warn>تعذرت المقارنة: {html.escape(type(e).__name__)}</p>"
                self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>مقارنة المزودين على نفس الصور</h3>{body}<p class=hint>احكم على: النوع، الألوان الظاهرة، صورة واحدة لكل لون، استبعاد المجمعة، ربط اللون بالمقاس، وأي خطأ ساكت بلا تحذير. بعدها اختر الأساسي والأدق احتياطيًا من الإعدادات واحفظ.</p><a href=/>رجوع</a></html>"); return
            if path == '/program-update-check':
                try:
                    info = check_update()
                    if info['available']:
                        changes = ''.join(f"<li>{html.escape(c)}</li>" for c in info['changes'])
                        body = (f"<p class=note>في إصدار جديد: <b>{html.escape(info['version'])}</b> "
                                f"(الحالي {html.escape(info['current_version'])}) — الحجم {info['total_size']//1024} كيلوبايت</p>"
                                f"<ul>{changes}</ul>"
                                "<form method=post action=/program-update-apply>"
                                f"<input type=hidden name=_token value={html.escape(_local_token(db_path) if db_path != ':memory:' else 'test-token', quote=True)}>"
                                "<button class=done>حدّث دلوقتي</button></form>"
                                "<p class=hint>هيتعمل نسخة رجوع الأول، والكود بس هو اللي هيتستبدل، وبعدها البرنامج هيعيد تشغيل نفسه.</p>")
                    else:
                        body = f"<p class=note>البرنامج محدث — الإصدار الحالي {html.escape(info['current_version'])} هو الأحدث.</p>"
                except Exception as e:
                    body = f"<p class=warn>{html.escape(str(e))}</p>"
                self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>تحديث البرنامج</h3>{body}<a href=/>رجوع</a></html>"); return
            if path == '/program-update-apply':
                try:
                    info = check_update()
                    if not info['available']:
                        raise RuntimeError('لا يوجد إصدار أحدث من الحالي')
                    result = apply_update(info)
                    self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>اتحدث البرنامج للإصدار {html.escape(result['version'])} ✓</h3><p class=note>البرنامج بيعيد تشغيل نفسه دلوقتي، استنى ثواني وافتح الصفحة من جديد.</p><script>setTimeout(()=>location.href='/',6000)</script></html>")
                    threading.Timer(1.5, lambda: os._exit(0)).start()
                except Exception as e:
                    self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>التحديث ما تمش</h3><p class=warn>{html.escape(str(e))}</p><p class=hint>البرنامج القديم زي ما هو وبياناتك ما اتلمستش.</p><a href=/>رجوع</a></html>", 400)
                return
            if path == '/settings':
                vals = {k: (form.get(k) or [''])[0] for k in
                        ('ai_primary','ai_backup','ai_text_provider','ai_image_provider','ai_mode',
                         'gemini_key','openrouter_key','zai_key','mistral_key',
                         'gemini_model','openrouter_model','zai_model','mistral_model',
                         'site_admin_email','site_admin_password')}
                for _k in list(vals):
                    if (form.get('delete_'+_k) or [''])[0]=='1': vals[_k]='__DELETE__'
                save_secrets(db_path, vals)
                self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>اتحفظت على التليفون بس</h3><a href=/>رجوع</a></html>"); return
            if path == '/export-release':
                # Explicit user declaration: import was rejected / the old
                # file will not be imported. Item returns to manual review.
                try: release_exported_item(conn, int((form.get('item_id') or [0])[0] or 0))
                except Exception: pass
                self.send_response(303); self.send_header('Location', '/review'); self.end_headers(); return
            if path == '/export-retry':
                self.send_response(303); self.send_header('Location', '/upload-status'); self.end_headers(); return
            if path == '/upload-retry':
                # Retry by actual state: photos -> download+prep; held -> prep;
                # failed approved plan -> upload; failed without plan -> prep.
                rows=[dict(r) for r in conn.execute("SELECT item_id,status,stage,review FROM upload_items WHERE status IN ('held','failed','repair_needed')")]
                dl=[r['item_id'] for r in rows if r['stage']=='photos']
                prep=[r['item_id'] for r in rows if not (r['status'] in ('failed','repair_needed') and r.get('review'))]
                if dl: queue_job(conn,'download_thumbs',{'item_ids':dl})
                if prep: queue_job(conn,'ai_upload',{'item_ids':prep})
                if any(r['status'] in ('failed','repair_needed') and r.get('review') for r in rows):
                    queue_job(conn,'upload_approved',{})
                try: _spawn_jobs()
                except Exception: pass
                self.send_response(303); self.send_header('Location', '/upload-status'); self.end_headers(); return
            if path == '/review-upload':
                queue_job(conn, 'upload_approved', {})
                try: _spawn_jobs()
                except Exception: pass
                self.send_response(303); self.send_header('Location', '/upload-status'); self.end_headers(); return
            if path == '/review-reanalyze':
                iid = int((form.get('item_id') or [0])[0] or 0)
                _q = [r['item_id'] for r in review_queue(conn)]
                ids = [iid] if iid in _q else ([] if iid else _q)
                if ids:
                    queue_job(conn, 'ai_upload', {'item_ids': ids, 'reanalyze': True})
                    try: _spawn_jobs()
                    except Exception: pass
                msg = (f"بيعيد تحليل {len(ids)} موديل بالمفاتيح والإعدادات الحالية — استنى ثواني وحدّث الصفحة"
                       if ids else "مفيش موديلات في المراجعة لإعادة تحليلها")
                self.send_response(303)
                self.send_header('Location', f"/review?error={quote(msg)}")
                self.end_headers(); return
            if path == '/review-action':
                iid = int((form.get('item_id') or [0])[0] or 0)
                action = (form.get('action') or [''])[0]
                try:
                    if action == 'approve': approve_item(conn, iid)
                    elif action == 'skip': skip_item(conn, iid)
                    else: raise ValueError('اختيار غير معروف')
                except Exception as e:
                    self.send_response(303)
                    self.send_header('Location', f"/review?id={iid}&error={quote(str(e))}")
                    self.end_headers(); return
                # Queue exhausted -> upload approved automatically; skipped stay pending.
                counts = review_counts(conn)
                if action == 'approve' and not counts.get('awaiting_review') and counts.get('approved'):
                    queue_job(conn, 'upload_approved', {})
                    try: _spawn_jobs()
                    except Exception: pass
                self.send_response(303); self.send_header('Location', '/review'); self.end_headers(); return
            if path == '/review-save':
                iid = int((form.get('item_id') or [0])[0] or 0)
                queue = {r['item_id']: r for r in review_queue(conn)}
                cur = queue.get(iid)
                if not cur:
                    self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>الموديل مش في المراجعة</h3><a href=/review>رجوع</a></html>", 400); return
                plan = dict(cur.get('plan') or {})
                removed = {int(x) for x in form.get('remove_photo', [])}
                indexes = [int(x) for x in form.get('photo_index', [])]
                names = form.get('color_name', []); csizes = form.get('color_sizes', [])
                # gold/watches: several photos share one null colour; keep
                # them grouped unless the user removed individual photos.
                if plan.get('category') in ('gold', 'watches'):
                    kept = [i for i in indexes if i not in removed]
                    colors = [{'name': None, 'photo_index': None, 'photo_indexes': kept, 'sizes': []}] if kept else []
                else:
                    colors = []
                    for n, idx in enumerate(indexes):
                        if idx in removed: continue
                        sz = sizes_from_text(csizes[n] if n < len(csizes) else '')
                        colors.append({'name': (names[n].strip() if n < len(names) else ''),
                                       'photo_index': idx, 'photo_indexes': [idx], 'sizes': sz})
                cat = (form.get('category') or [plan.get('category')])[0]
                if cat not in CATEGORIES: cat = plan.get('category')
                sub = (form.get('subcategory') or [''])[0] or None
                if sub not in CATEGORIES[cat][1]:
                    sub = None  # never silently convert to the first type; approval stays blocked
                if (form.get('photo_selection_confirmed') or [''])[0] == '1': plan['photo_selection_confirmed'] = True
                if (form.get('ack_multi_price') or [''])[0] == '1': plan['ack_multi_price'] = True
                if (form.get('ack_layer_disagreement') or [''])[0] == '1': plan['ack_layer_disagreement'] = True
                if (form.get('ack_general_sizes') or [''])[0] == '1': plan['ack_general_sizes'] = True
                if (form.get('ack_gold_match') or [''])[0] == '1': plan['ack_gold_match'] = True
                if (form.get('ack_grouping') or [''])[0] == '1': plan['ack_grouping'] = True
                if (form.get('ack_code_zero_variant') or [''])[0] == '1' and plan.get('code_zero_variant'):
                    plan['ack_code_zero_variant'] = plan['code_zero_variant'].get('product_id')
                sizes = sizes_from_text((form.get('sizes') or [''])[0])
                plan.update({'name': (form.get('name') or [plan.get('name')])[0].strip(),
                             'category': cat, 'subcategory': sub, 'colors': colors,
                             'sizes': sizes if cat == 'shoes' else [],
                             'description': (form.get('description') or [''])[0].strip()})
                try: price = float((form.get('price') or [0])[0] or 0)
                except Exception: price = 0
                try:
                    save_review_edit(conn, iid, plan, price)
                except Exception as e:
                    self.send_response(303)
                    self.send_header('Location', f"/review?id={iid}&edit=1&error={quote(str(e))}")
                    self.end_headers(); return
                self.send_response(303); self.send_header('Location', f'/review?id={iid}'); self.end_headers(); return
            if path == '/discount-done':
                picked = []; skipped = []
                for pid in form.get('pick', []):
                    row = conn.execute('SELECT * FROM items WHERE id=?', (int(pid),)).fetchone()
                    if not row: continue
                    try: final = float((form.get(f'final_price_{pid}') or [''])[0])
                    except Exception: final = 0
                    if final <= 0:
                        skipped.append(f"{row['code'] or pid}: اكتب سعر البيع النهائي"); continue
                    chosen = photo_ids_by_ordinal(conn, int(pid), (form.get(f'photo_{pid}') or [''])[0])
                    try:
                        pick(conn, int(pid), final, target='facebook', profit=None, sizes_text=(form.get(f'sizes_{pid}') or [''])[0], chosen_photos=chosen, label=bool(form.get(f'label_{pid}')))
                    except ValueError as e:
                        skipped.append(f"{row['code'] or pid}: {e}"); continue
                    picked.append(int(pid))
                if picked:
                    queue_job(conn, 'download_full', {'item_ids': picked})
                    try: _spawn_jobs()
                    except Exception: pass
                sk = f"<p>اتجاهلوا/اتحجبوا: {html.escape('، '.join(skipped))}</p>" if skipped else ''
                self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>اتسجل {len(picked)} موديل خصومات لفيسبوك فقط، والصور الأصلية المختارة بتتنزل في الخلفية وبتتحفظ في معرض الصور (مجلد Shoozy) بسعر البيع النهائي اللي كتبته</h3>{sk}<a href='/?tab=discounts'>رجوع</a></html>"); return
            picked = []; blocked_picks = []
            for pid in form.get('pick', []):
                try: price = float((form.get(f'price_{pid}') or [0])[0] or 0)
                except Exception: price = 0
                if price > 0:
                    try: pick(conn, int(pid), price, target='website'); picked.append(int(pid))
                    except ValueError as e: blocked_picks.append(str(e))
            if picked:
                queue_job(conn, 'download_thumbs', {'item_ids': picked})
                queue_job(conn, 'ai_upload', {'item_ids': picked})
                try:
                    _spawn_jobs()
                except Exception: pass
            blk = f"<p>اتحجب {len(blocked_picks)}: {html.escape('؛ '.join(blocked_picks))}</p>" if blocked_picks else ''
            self.send_html(f"<html lang=ar dir=rtl><meta charset=utf-8><meta name=viewport content=\"width=device-width,initial-scale=1\"><style>{CSS}</style><h3>تمام، اتسجل {len(picked)} موديل. مصغرات صغيرة لكل صورة بتنزل والذكاء بيجهز الشكل النهائي، وبعدها تراجع قبل أي رفع. الصور الأصلية مش هتنزل غير بعد ما تعتمد وتأمر بالرفع، ولنفس الصور اللي راجعتها بس.</h3>{blk}<a href=/review>مراجعة قبل الرفع</a> — <a href=/upload-status>حالة الرفع</a> — <a href=/>رجوع</a></html>")
    return H

def serve(db_path=DB_PATH, port=8765):
    conn = db(db_path); repair(conn)
    try: rehash_all(conn)
    except Exception: pass
    conn.close()
    srv = ThreadingHTTPServer(('127.0.0.1', port), make_handler(None, db_path)); srv.daemon_threads = True; srv.serve_forever()
if __name__ == '__main__': serve()
