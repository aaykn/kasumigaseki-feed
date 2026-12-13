#!/usr/bin/env python3
"""各府省の新着情報を集めて、アーカイブ + 1ページのHTMLを作る。

使い方:
  pip install feedparser
  python build.py
  -> docs/index.html が生成される (GitHub Pagesで公開)
  -> data/items.json に過去分が蓄積される (あとで消された発表も残る)

feeds.json の各項目:
  RSSの場合:  {"name": "表示名", "url": "RSSのURL", "fallback": ["予備URL"], "note": "メモ"}
  HTMLの場合: {"name": "表示名", "type": "html", "url": "一覧ページのURL",
               "link_pattern": "記事URLの正規表現", "note": "メモ"}
  "disabled": true か url が空の項目は取得しない。
"""
import calendar
import html
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import feedparser

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent
FEEDS = ROOT / "feeds.json"
DATA = ROOT / "data" / "items.json"
OUT = ROOT / "docs" / "index.html"
UA = "Mozilla/5.0 (compatible; govfeed-aggregator/0.3; personal transparency project)"
UA_TOKEN = "govfeed-aggregator"   # robots.txt の判定に使う名前
HTML_MAX_ITEMS = 100              # HTML一覧ページ1つから取り込む上限
NEW_HOURS = 24                    # この時間内に初めて見つけた項目に「NEW」を付ける

# タイトルから自動で付ける分類(上から順に最初に当てはまったもの)。目安であり正確ではない。
CATEGORIES = [
    ("会見・談話", r"記者会見|会見|談話|動静"),
    ("会議・開催案内", r"開催|会議|検討会|審議会|部会|委員会|分科会|ワーキンググループ|WG|フォーラム|セミナー|説明会"),
    ("公募・入札・募集", r"公募|募集|入札|調達|採択"),
    ("人事", r"人事|発令|異動|採用"),
    ("処分・注意喚起", r"処分|勧告|命令|注意喚起|リコール|措置"),
    ("統計・調査結果", r"統計|調査|白書|速報|月報|結果"),
]
OTHER = "その他"


def now_jst():
    return datetime.now(JST)


def now_iso():
    return now_jst().isoformat(timespec="seconds")


def entry_time(e):
    """feedparserの日時(UTC)をJSTのISO文字列にする。"""
    t = e.get("published_parsed") or e.get("updated_parsed")
    if not t:
        return None
    return datetime.fromtimestamp(calendar.timegm(t), timezone.utc).astimezone(JST).isoformat(timespec="seconds")


def load_items():
    if DATA.exists():
        return json.loads(DATA.read_text(encoding="utf-8"))
    return {}


def http_get(url, accept="*/*"):
    """(本文bytes, Content-Type, ステータス) を返す。失敗時は例外。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read(), r.headers.get("Content-Type", ""), r.status


def http_error_detail(e):
    """HTTPエラー時に、相手サーバーが返した内容の手がかりを短くまとめる(原因調査用)。"""
    parts = [f"HTTP {e.code}"]
    try:
        hdr = e.headers or {}
        server = hdr.get("Server")
        if server:
            parts.append(f"Server: {server}")
        body = e.read()[:3000].decode("utf-8", "replace")
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        text = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", body))
        text = re.sub(r"\s+", " ", text).strip()
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        if title:
            parts.append("タイトル: " + title[:80])
        if text:
            parts.append(f"本文: {text[:120]}")
    except Exception:
        pass
    return " / ".join(parts)


# ---------- RSS ----------

def get_feed(url):
    """URLを取得して (feedparserの結果, 失敗理由) を返す。"""
    try:
        body, ctype, status = http_get(
            url, "application/rss+xml, application/atom+xml, application/xml, text/xml, */*")
    except urllib.error.HTTPError as e:
        return None, http_error_detail(e)
    except Exception as e:  # 接続エラーなど
        return None, f"接続失敗 {type(e).__name__}"
    d = feedparser.parse(body)
    if d.entries:
        return d, None
    head = body[:60].decode("utf-8", "replace").replace("\n", " ")
    return None, f"HTTP {status} / {ctype} / 先頭: {head}"


def fetch_rss(f):
    """RSSの項目を [(link, title, published, date_only)] で返す。"""
    d, why, used = None, None, None
    for u in [f["url"]] + f.get("fallback", []):
        d, why = get_feed(u)
        if d is not None:
            used = u
            break
    if d is None:
        return None, why
    out = []
    for e in d.entries:
        link = e.get("link")
        if not link:
            continue
        # 防衛省のRSSのようにリンクが相対パスの場合に備えて絶対URLにする
        link = urljoin(used, link.strip())
        out.append((link, (e.get("title") or "").strip(), entry_time(e), False))
    return out, None


# ---------- HTML一覧ページ ----------

_robots_cache = {}


def robots_allows(url):
    """robots.txtで取得が許可されているか。(許可, 理由) を返す。
    robots.txtが404等(4xx)なら制限なしとみなし、5xxや接続失敗なら取得しない。"""
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    if base not in _robots_cache:
        rp = urllib.robotparser.RobotFileParser()
        try:
            body, _, _ = http_get(base + "/robots.txt", "text/plain, */*")
            rp.parse(body.decode("utf-8", "replace").splitlines())
            _robots_cache[base] = (rp, None)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                rp.parse([])  # robots.txt なし = 制限なし
                _robots_cache[base] = (rp, None)
            else:
                _robots_cache[base] = (None, f"robots.txt取得失敗 HTTP {e.code}")
        except Exception as e:
            _robots_cache[base] = (None, f"robots.txt取得失敗 {type(e).__name__}")
    rp, err = _robots_cache[base]
    if rp is None:
        return False, err
    if not rp.can_fetch(UA_TOKEN, url):
        return False, "robots.txtで取得が禁止されている"
    return True, None


def decode_html(body, ctype):
    """文字コードを判定して文字列にする。"""
    cands = []
    m = re.search(r"charset=([\w\-]+)", ctype or "", re.I)
    if m:
        cands.append(m.group(1))
    m = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", body[:4000], re.I)
    if m:
        cands.append(m.group(1).decode("ascii", "ignore"))
    cands += ["utf-8", "cp932", "euc-jp"]
    for c in cands:
        try:
            return body.decode(c)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace")


_DATE_FULL = re.compile(r"(令和\s*(\d+|元)|(\d{4}))\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_DATE_SEP = re.compile(r"(?<!\d)(\d{4})[./](\d{1,2})[./](\d{1,2})(?!\d)")
_DATE_MD = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def find_date(text, today):
    """テキスト中の日付を探して date を返す(なければ None)。
    年がない「12月11日」形式は今年とみなし、未来になる場合は前年にする。"""
    t = unicodedata.normalize("NFKC", text)
    m = _DATE_FULL.search(t)
    if m:
        if m.group(2):
            y = 2018 + (1 if m.group(2) == "元" else int(m.group(2)))
        else:
            y = int(m.group(3))
        mo, d = int(m.group(4)), int(m.group(5))
    else:
        m = _DATE_SEP.search(t)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            m = _DATE_MD.search(t)
            if not m:
                return None
            y, mo, d = today.year, int(m.group(1)), int(m.group(2))
            try:
                if datetime(y, mo, d).date() > today + timedelta(days=2):
                    y -= 1
            except ValueError:
                return None
    try:
        return datetime(y, mo, d).date()
    except ValueError:
        return None


class _ListParser(HTMLParser):
    """ページを先頭から順に読み、リンクの直前に出てきた日付をそのリンクの日付とする。
    (日付が見出しとして並び、その下にリンクが並ぶ一覧ページ向け)"""

    def __init__(self, base, pattern, today):
        super().__init__(convert_charrefs=True)
        self.base, self.pattern, self.today = base, pattern, today
        self.cur_date = None
        self.in_a = False
        self.href = None
        self.atext = []
        self.skip = 0  # script/style の中
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "a":
            self.in_a = True
            self.href = dict(attrs).get("href")
            self.atext = []

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        elif tag == "a" and self.in_a:
            self.in_a = False
            if self.href:
                url = urljoin(self.base, self.href.strip()).split("#")[0]
                title = re.sub(r"\s+", " ", "".join(self.atext)).strip()
                if title and self.pattern.search(url):
                    self.found.append((url, title, self.cur_date))

    def handle_data(self, data):
        if self.skip:
            return
        if self.in_a:
            self.atext.append(data)
        else:
            # リンク文字列の中の日付(「〇月〇日付人事」など)は見出しとして扱わない
            d = find_date(data, self.today)
            if d:
                self.cur_date = d


def fetch_html(f):
    """HTML一覧ページから項目を [(link, title, published, date_only)] で返す。"""
    ok, why = robots_allows(f["url"])
    if not ok:
        return None, why
    try:
        body, ctype, status = http_get(f["url"], "text/html, */*")
    except urllib.error.HTTPError as e:
        return None, http_error_detail(e)
    except Exception as e:
        return None, f"接続失敗 {type(e).__name__}"
    p = _ListParser(f["url"], re.compile(f["link_pattern"]), now_jst().date())
    p.feed(decode_html(body, ctype))
    out, seen = [], set()
    for url, title, d in p.found:
        if url in seen:
            continue
        seen.add(url)
        pub = datetime(d.year, d.month, d.day, tzinfo=JST).isoformat(timespec="seconds") if d else None
        out.append((url, title, pub, True))
        if len(out) >= HTML_MAX_ITEMS:
            break
    if not out:
        return None, f"HTTP {status} / 記事リンクが0件(ページ構成が変わった可能性。link_patternを確認)"
    return out, None


# ---------- 収集 ----------

def fetch_all(items):
    feeds = json.loads(FEEDS.read_text(encoding="utf-8"))
    errors = []
    for f in feeds:
        if not f.get("url") or f.get("disabled"):
            continue
        if f.get("type") == "html":
            got, why = fetch_html(f)
        else:
            got, why = fetch_rss(f)
        if got is None:
            errors.append(f"{f['name']}: {why}")
            continue
        for link, title, published, date_only in got:
            cur = items.get(link)
            if cur is None:
                items[link] = {
                    "source": f["name"],
                    "title": title,
                    "link": link,
                    "published": published,
                    "date_only": date_only,
                    "first_seen": now_iso(),
                    "title_history": [],
                }
            elif cur["title"] != title and title:
                # 後からタイトルが書き換えられた場合も記録する
                cur["title_history"].append({"title": cur["title"], "changed": now_iso()})
                cur["title"] = title
            items[link]["last_seen"] = now_iso()
    return errors


# ---------- 表示 ----------

def classify(title):
    t = unicodedata.normalize("NFKC", title)  # 全角の「ＷＧ」なども判定できるようにする
    for name, pat in CATEGORIES:
        if re.search(pat, t):
            return name
    return OTHER


def sort_stamp(r, now):
    """並べ替えに使う日時。配信元の日付が未来(会議の開催日など)の場合は、
    一番上に居座らないよう、初めて取得した日時を使う。"""
    pub = r.get("published")
    if pub and datetime.fromisoformat(pub) <= now:
        return pub
    return r["first_seen"]


def is_future(r, now):
    pub = r.get("published")
    return bool(pub) and datetime.fromisoformat(pub) > now


def render(items, errors):
    now = now_jst()
    rows = sorted(items.values(), key=lambda x: sort_stamp(x, now), reverse=True)
    sources = sorted({r["source"] for r in rows})
    opts = "".join(f'<option value="{html.escape(s)}">{html.escape(s)}</option>' for s in sources)
    cats = [c for c, _ in CATEGORIES] + [OTHER]
    copts = "".join(f'<option value="{html.escape(c)}">{html.escape(c)}</option>' for c in cats)
    new_since = now_jst() - timedelta(hours=NEW_HOURS)
    trs = []
    for r in rows[:3000]:
        if is_future(r, now):
            # 取得日時を表示し、配信元の(未来の)日付は補足として出す
            stamp = r["first_seen"]
            day = stamp[:10]
            pub = r["published"]
            pub_txt = pub[:10] if r.get("date_only") else pub[:16].replace("T", " ")
            when = (stamp[:16].replace("T", " ")
                    + f'<br><span class="fut">記載日 {pub_txt}</span>')
        else:
            stamp = r.get("published") or r["first_seen"]
            day = stamp[:10]
            when = day if r.get("date_only") else stamp[:16].replace("T", " ")
        cat = classify(r["title"])
        is_new = datetime.fromisoformat(r["first_seen"]) >= new_since
        badge = '<span class="new">NEW</span> ' if is_new else ""
        flag = " ⚠改題" if r.get("title_history") else ""
        trs.append(
            f'<tr data-s="{html.escape(r["source"])}" data-c="{html.escape(cat)}" '
            f'data-d="{day}" data-n="{1 if is_new else 0}">'
            f"<td>{when}</td><td>{html.escape(r['source'])}</td>"
            f'<td>{badge}<a href="{html.escape(r["link"])}" rel="noopener">{html.escape(r["title"])}</a>{flag}'
            f' <span class="cat">{html.escape(cat)}</span></td></tr>'
        )
    err = ""
    if errors:
        err = "<p class=err>取得失敗: " + html.escape(" / ".join(errors)) + "</p>"
    page = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>各府省 新着発表まとめ</title>
<style>
:root{{--bg:#fff;--fg:#222;--line:#ddd;--mut:#666;--tag:#eef1f5;--new:#c0392b}}
@media(prefers-color-scheme:dark){{:root{{--bg:#181818;--fg:#e8e8e8;--line:#333;--mut:#999;--tag:#2a2d33;--new:#ff6b5b}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.6 system-ui,sans-serif;margin:0 auto;max-width:960px;padding:16px}}
table{{border-collapse:collapse;width:100%}}
td{{border-bottom:1px solid var(--line);padding:6px 8px;vertical-align:top}}
td:nth-child(1),td:nth-child(2){{white-space:nowrap;color:var(--mut);font-size:13px}}
a{{color:inherit}} input,select{{font:inherit;padding:4px;margin:0 6px 8px 0}}
label{{margin-right:10px;white-space:nowrap}}
.err{{color:#c33}} .meta{{color:var(--mut);font-size:13px}}
.cat{{background:var(--tag);color:var(--mut);font-size:11px;padding:1px 6px;border-radius:8px;white-space:nowrap}}
.new{{color:var(--new);font-size:11px;font-weight:700;border:1px solid var(--new);border-radius:4px;padding:0 4px}}
#cnt{{color:var(--mut);font-size:13px}}
.fut{{font-size:11px}}
</style></head><body>
<h1>各府省 新着発表まとめ</h1>
<p class="meta">各府省が公式に配信しているRSSと、報道発表一覧ページから自動収集。最終更新: {now_iso()} / 収録 {len(rows)} 件。
内容の正確性は必ずリンク先の一次情報で確認してください。分類はタイトルからの自動判定で、目安です。
「NEW」は直近{NEW_HOURS}時間以内に初めて取得したものです。
配信元の日付が未来(会議の開催日など)のものは取得日時で並べ、「記載日」として配信元の日付を併記しています。</p>
{err}
<div>
<input id="q" placeholder="キーワード">
<select id="s"><option value="">全府省</option>{opts}</select>
<select id="c"><option value="">全分類</option>{copts}</select>
</div>
<div>
<label>期間 <input type="date" id="d1"> 〜 <input type="date" id="d2"></label>
<label><input type="checkbox" id="n"> NEWのみ</label>
<span id="cnt"></span>
</div>
<table id="t">{''.join(trs)}</table>
<script>
const $=id=>document.getElementById(id);
const q=$('q'),s=$('s'),c=$('c'),d1=$('d1'),d2=$('d2'),n=$('n'),cnt=$('cnt');
const rows=[...document.querySelectorAll('#t tr')];
function f(){{const k=q.value.toLowerCase(),v=s.value,cv=c.value,a=d1.value,b=d2.value,nn=n.checked;let shown=0;
rows.forEach(r=>{{const ds=r.dataset;const ok=(!v||ds.s===v)&&(!cv||ds.c===cv)&&(!a||ds.d>=a)&&(!b||ds.d<=b)&&(!nn||ds.n==='1')&&(!k||r.textContent.toLowerCase().includes(k));
r.hidden=!ok;if(ok)shown++}});cnt.textContent=shown+' 件表示'}}
[q,d1,d2].forEach(e=>e.oninput=f);[s,c,n,d1,d2].forEach(e=>e.onchange=f);f();
</script></body></html>"""
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(page, encoding="utf-8")


def main():
    DATA.parent.mkdir(parents=True, exist_ok=True)
    items = load_items()
    errors = fetch_all(items)
    DATA.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    render(items, errors)
    print(f"items={len(items)} errors={len(errors)}")
    for e in errors:
        print("ERR", e, file=sys.stderr)


if __name__ == "__main__":
    main()
