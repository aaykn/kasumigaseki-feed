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
INVEST = ROOT / "invest_keywords.json"   # 「投資」の印を付けるキーワード
NOTES = ROOT / "notes.json"              # 発表ごとの分析メモ(リンクURL → メモ)
CONFIG_ERRORS = []                       # 設定ファイルの読み込みエラー(ページの「取得失敗」欄に出す)


def read_config(path):
    """設定用JSONを読む。書き間違いがあってもページ作成は止めず、エラーとして記録する。"""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("全体が { } で囲まれていない")
        return data
    except (ValueError, json.JSONDecodeError) as ex:
        CONFIG_ERRORS.append(f"{path.name} の書き方に誤りがあるため読み込めませんでした({ex})")
        return {}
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
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        if title:
            parts.append("タイトル: " + html.unescape(title)[:80])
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


def load_notices():
    """feeds.json の "notice"(取得できない理由などのお知らせ)を (府省名, 文) で返す。"""
    feeds = json.loads(FEEDS.read_text(encoding="utf-8"))
    return [(f["name"], f["notice"]) for f in feeds if f.get("notice")]


def linkify(text):
    """文中のURLをリンクにする(文はHTMLエスケープ済みで返す)。"""
    out, pos = [], 0
    for m in re.finditer(r"https?://[\w\-./?=&%#~:]+", text):
        out.append(html.escape(text[pos:m.start()]))
        u = html.escape(m.group(0))
        out.append(f'<a href="{u}" rel="noopener">{u}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


def load_invest_rules():
    """invest_keywords.json を読み、(グループ名, 正規表現) のリストを返す。ファイルがなければ空。"""
    rules = []
    for group, words in read_config(INVEST).items():
        if group.startswith("_") or not isinstance(words, list):
            continue
        pats = []
        for w in words:
            w = unicodedata.normalize("NFKC", str(w)).strip()
            if not w:
                continue
            if re.fullmatch(r"[A-Za-z]+", w):
                # 英字だけの言葉は単語として一致したときだけ(AI が MAIL に一致しないように)
                pats.append(r"(?<![A-Za-z])" + re.escape(w) + r"(?![A-Za-z])")
            else:
                pats.append(re.escape(w))
        if pats:
            rules.append((group, re.compile("|".join(pats), re.I)))
    return rules


def invest_match(title, rules):
    """タイトルに当てはまったグループ名のリスト。"""
    t = unicodedata.normalize("NFKC", title)
    return [g for g, rx in rules if rx.search(t)]


def load_notes():
    """notes.json を読み、{リンクURL: メモ} を返す。_ で始まるキーは無視。"""
    data = read_config(NOTES)
    return {k: str(v) for k, v in data.items()
            if not k.startswith("_") and isinstance(v, str) and v.strip()}


def fmt_stamp(stamp, date_only, this_year):
    """表示用の日時。今年なら「12/13 08:00」、去年以前は「2025/12/13 08:00」。"""
    y, md = stamp[:4], stamp[5:10].replace("-", "/")
    d = md if y == str(this_year) else f"{y}/{md}"
    return d if date_only else f"{d} {stamp[11:16]}"


def render(items, errors):
    now = now_jst()
    e = html.escape
    rows = sorted(items.values(), key=lambda x: sort_stamp(x, now), reverse=True)[:3000]
    new_since = now - timedelta(hours=NEW_HOURS)
    recent_from = (now - timedelta(days=2)).date().isoformat()  # 今日を含む直近3日
    cats = [c for c, _ in CATEGORIES] + [OTHER]
    rules = load_invest_rules()
    notes_map = load_notes()
    errors = list(errors) + CONFIG_ERRORS

    trs, src_count, cat_count = [], {}, {}
    n_new, recent_srcs, n_recent = 0, set(), 0
    for r in rows:
        if is_future(r, now):
            # 取得日時で並べ、配信元の(未来の)日付は補足として出す
            stamp = r["first_seen"]
            pub = r["published"]
            when = (fmt_stamp(stamp, False, now.year)
                    + f'<span class="fut">記載 {fmt_stamp(pub, r.get("date_only"), now.year)}</span>')
        else:
            stamp = r.get("published") or r["first_seen"]
            when = fmt_stamp(stamp, r.get("date_only"), now.year)
        day = stamp[:10]
        cat = classify(r["title"])
        is_new = datetime.fromisoformat(r["first_seen"]) >= new_since
        src_count[r["source"]] = src_count.get(r["source"], 0) + 1
        cat_count[cat] = cat_count.get(cat, 0) + 1
        n_new += is_new
        if day >= recent_from:
            n_recent += 1
            recent_srcs.add(r["source"])
        badge = '<span class="new">NEW</span>' if is_new else ""
        flag = ' <span class="chg" title="公開後にタイトルが変更されています">改題</span>' if r.get("title_history") else ""
        groups = invest_match(r["title"], rules)
        inv = (f'<span class="inv" title="キーワードによる自動判定: {e("・".join(groups))}">投資</span>'
               if groups else "")
        memo = notes_map.get(r["link"])
        memo_html = (f'<div class="memo"><b>当サイトによる分析メモ</b>（各府省の発表ではありません）<br>'
                     f'{linkify(memo).replace(chr(10), "<br>")}</div>') if memo else ""
        trs.append(
            f'<tr data-s="{e(r["source"])}" data-c="{e(cat)}" data-d="{day}" data-n="{1 if is_new else 0}">'
            f'<td class="d">{when}</td><td class="s">{e(r["source"])}</td>'
            f'<td>{badge}{inv}<a href="{e(r["link"])}" rel="noopener">{e(r["title"])}</a>{flag}{memo_html}</td>'
            f'<td><span class="tag">{e(cat)}</span></td></tr>'
        )

    # 左の一覧(件数の多い順)
    src_items = "".join(
        f'<button class="ms" data-k="s" data-v="{e(s_)}">{e(s_)}<span class="n">{n}</span></button>'
        for s_, n in sorted(src_count.items(), key=lambda x: (-x[1], x[0])))
    cat_items = "".join(
        f'<button class="ms" data-k="c" data-v="{e(c)}">{e(c)}<span class="n">{cat_count.get(c, 0)}</span></button>'
        for c in cats)
    ns = load_notices()
    off_items = "".join(
        f'<div class="ms off" title="{e(t)}">{e(name)}<span class="n">—</span></div>' for name, t in ns)
    off_block = (f'<div class="lbl">掲載していない府省</div><div class="list">{off_items}</div>'
                 '') if ns else ""

    notes = ""
    if errors:
        notes += ('<details class="errs" open><summary>今回の取得失敗（' + str(len(errors)) + '件）</summary><ul>'
                  + "".join(f"<li>{e(x)}</li>" for x in errors) + "</ul></details>")
    if ns:
        notes += ('<details><summary>掲載していない府省の理由（' + str(len(ns)) + '件）</summary><ul>'
                  + "".join(f"<li>{linkify(t)}</li>" for _, t in ns) + "</ul></details>")
    err_cls = " bad" if errors else ""

    page = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>各府省 新着発表まとめ</title>
<style>
:root{{--bg:#fff;--side:#fafafa;--fg:#111;--mut:#888;--line:#e5e5e5;--line2:#f0f0f0;--hov:#eee;--tag:#f2f2f2;--sel:#222;--selfg:#fff;--new:#e0453a;--fut:#a06a00;--bad:#c33;--inv:#1d6b4f}}
@media(prefers-color-scheme:dark){{:root{{--bg:#181818;--side:#1f1f1f;--fg:#e8e8e8;--mut:#999;--line:#333;--line2:#2a2a2a;--hov:#2c2c2c;--tag:#2a2a2a;--sel:#e8e8e8;--selfg:#181818;--new:#ff6b5b;--fut:#e0a030;--bad:#ff6b5b;--inv:#5fc79d}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,"Hiragino Sans","Noto Sans JP",system-ui,sans-serif}}
.lay{{display:grid;grid-template-columns:230px 1fr;max-width:1180px;margin:0 auto;min-height:100vh}}
aside{{border-right:1px solid var(--line);padding:18px 14px;background:var(--side)}}
aside h1{{font-size:16px;margin:0 0 2px}}
.upd{{font-size:11px;color:var(--mut);margin-bottom:14px}}
.lbl{{font-size:11px;color:var(--mut);font-weight:700;letter-spacing:.05em;margin:16px 0 4px}}
.ms{{display:flex;justify-content:space-between;width:100%;font:inherit;font-size:13px;text-align:left;color:inherit;background:none;border:0;padding:4px 8px;border-radius:6px;cursor:pointer}}
.ms:hover{{background:var(--hov)}} .ms.on{{background:var(--sel);color:var(--selfg)}}
.ms .n{{color:var(--mut);font-variant-numeric:tabular-nums;margin-left:8px}} .ms.on .n{{color:inherit;opacity:.7}}
.ms.off{{color:var(--mut);opacity:.7;cursor:help}}
main{{padding:18px 22px 60px;min-width:0}}
.kpi{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:14px}}
.k{{border:1px solid var(--line);border-radius:10px;padding:10px 12px}}
.k b{{display:block;font-size:22px;font-variant-numeric:tabular-nums}}
.k span{{font-size:12px;color:var(--mut)}} .k.bad b{{color:var(--bad)}}
a.k{{color:inherit;text-decoration:none}}
.bar{{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px;font-size:14px}}
.bar input{{font:inherit;font-size:14px;padding:6px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:inherit}}
.bar input[type=search]{{flex:1;min-width:180px}}
#cnt{{font-size:12px;color:var(--mut)}}
table{{width:100%;border-collapse:collapse;font-size:14px}}
th{{text-align:left;font-size:12px;color:var(--mut);font-weight:600;border-bottom:1px solid var(--line);padding:6px 8px;position:sticky;top:0;background:var(--bg)}}
td{{border-bottom:1px solid var(--line2);padding:7px 8px;vertical-align:top}}
td.d{{white-space:nowrap;color:var(--mut);font-size:12px;font-variant-numeric:tabular-nums}}
td.s{{white-space:nowrap;font-size:12px}}
td a{{color:inherit;text-decoration:none}} td a:hover{{text-decoration:underline}}
.tag{{font-size:11px;color:var(--mut);background:var(--tag);border-radius:4px;padding:0 5px;white-space:nowrap}}
.new{{font-size:10px;font-weight:700;color:#fff;background:var(--new);border-radius:3px;padding:0 4px;margin-right:4px}}
.inv{{font-size:10px;font-weight:700;color:var(--inv);border:1px solid var(--inv);border-radius:3px;padding:0 4px;margin-right:4px;cursor:help}}
.memo{{margin-top:6px;padding:6px 10px;border-left:3px solid var(--inv);background:var(--tag);font-size:13px;border-radius:0 6px 6px 0}}
.memo b{{font-size:11px;color:var(--inv)}}
.chg{{font-size:10px;color:var(--fut);border:1px solid var(--fut);border-radius:3px;padding:0 3px}}
.fut{{display:block;font-size:11px;color:var(--fut)}}
.notes{{font-size:12px;color:var(--mut);margin-top:12px}}
.notes details{{margin-bottom:6px}} .notes summary{{cursor:pointer}}
.notes ul{{margin:4px 0;padding-left:20px}} .notes a{{color:inherit;word-break:break-all}}
.errs{{color:var(--bad)}}
@media(max-width:760px){{
.lay{{grid-template-columns:1fr}} aside{{border-right:0;border-bottom:1px solid var(--line)}}
.list{{display:flex;flex-wrap:wrap;gap:4px}} .ms{{width:auto;border:1px solid var(--line)}}
.kpi{{grid-template-columns:repeat(2,1fr)}} th:nth-child(4),td:nth-child(4){{display:none}}
}}
</style></head><body>
<div class="lay">
<aside>
<h1>各府省 新着発表まとめ</h1>
<div class="upd">最終更新 {fmt_stamp(now_iso(), False, 0)} ／ 収録 {len(rows)}件</div>
<div class="lbl">府省</div>
<div class="list"><button class="ms on" data-k="s" data-v="">すべて<span class="n">{len(rows)}</span></button>{src_items}</div>
{off_block}
<div class="lbl">分類</div>
<div class="list"><button class="ms on" data-k="c" data-v="">すべて<span class="n">{len(rows)}</span></button>{cat_items}</div>
</aside>
<main>
<div class="kpi">
<div class="k"><b>{n_new}</b><span>直近{NEW_HOURS}時間の新着</span></div>
<div class="k"><b>{n_recent}</b><span>直近3日の発表</span></div>
<div class="k"><b>{len(recent_srcs)}</b><span>直近3日に発表した府省</span></div>
<a class="k{err_cls}" href="#notes"><b>{len(errors)}</b><span>今回の取得失敗</span></a>
</div>
<div class="bar">
<input type="search" id="q" placeholder="キーワード">
<input type="date" id="d1" aria-label="開始日"> 〜 <input type="date" id="d2" aria-label="終了日">
<label><input type="checkbox" id="n"> 新着のみ</label>
<span id="cnt"></span>
</div>
<table><thead><tr><th>日時</th><th>府省</th><th>件名</th><th>分類</th></tr></thead>
<tbody id="t">{''.join(trs)}</tbody></table>
<div class="notes" id="notes">{notes}
<p>各府省が公式に配信しているRSSと、報道発表一覧ページから自動収集しています。内容の正確性は必ずリンク先の一次情報で確認してください。
分類はタイトルからの自動判定で、目安です。「NEW」は直近{NEW_HOURS}時間以内に初めて取得したものです。
配信元の日付が未来(会議の開催日など)のものは取得日時で並べ、「記載」として配信元の日付を併記しています。
「投資」の印は、タイトルに含まれるキーワード(金利・為替・物価・景気／規制・処分・制度変更／補助金・予算・公共投資／食品・農産物・貿易・物流)による自動判定で、目安です。
「当サイトによる分析メモ」は当サイト運営者の個人的な見解で、各府省の発表ではなく、投資の勧誘や助言を目的としたものではありません。</p>
</div>
</main>
</div>
<script>
const $=id=>document.getElementById(id);
const q=$('q'),d1=$('d1'),d2=$('d2'),n=$('n'),cnt=$('cnt');
const rows=[...document.querySelectorAll('#t tr')];
const sel={{s:'',c:''}};
function f(){{const k=q.value.toLowerCase(),a=d1.value,b=d2.value,nn=n.checked;let shown=0;
rows.forEach(r=>{{const ds=r.dataset;const ok=(!sel.s||ds.s===sel.s)&&(!sel.c||ds.c===sel.c)&&(!a||ds.d>=a)&&(!b||ds.d<=b)&&(!nn||ds.n==='1')&&(!k||r.textContent.toLowerCase().includes(k));
r.hidden=!ok;if(ok)shown++}});cnt.textContent=shown+' 件表示'}}
function pick(kind,v){{sel[kind]=v;document.querySelectorAll('.ms[data-k="'+kind+'"]').forEach(b=>b.classList.toggle('on',b.dataset.v===v));f()}}
document.querySelectorAll('button.ms').forEach(b=>b.onclick=()=>pick(b.dataset.k,b.dataset.v));
[q,d1,d2].forEach(x=>x.oninput=f);[n,d1,d2].forEach(x=>x.onchange=f);
f();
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
