#!/usr/bin/env python3
"""各府省のRSSを集めて、アーカイブ + 1ページのHTMLを作る。

使い方:
  pip install feedparser
  python build.py
  -> docs/index.html が生成される (GitHub Pagesで公開)
  -> data/items.json に過去分が蓄積される (あとで消された発表も残る)
"""
import html
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import urllib.request
import urllib.error

import feedparser

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent
FEEDS = ROOT / "feeds.json"
DATA = ROOT / "data" / "items.json"
OUT = ROOT / "docs" / "index.html"
UA = "Mozilla/5.0 (compatible; govfeed-aggregator/0.2; personal transparency project)"


def now_iso():
    return datetime.now(JST).isoformat(timespec="seconds")


def entry_time(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    if not t:
        return None
    return datetime.fromtimestamp(time.mktime(t), timezone.utc).astimezone(JST).isoformat(timespec="seconds")


def load_items():
    if DATA.exists():
        return json.loads(DATA.read_text(encoding="utf-8"))
    return {}


def get_feed(url):
    """URLを取得して (feedparserの結果, 失敗理由) を返す。失敗理由はエラー診断用。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            ctype = r.headers.get("Content-Type", "")
            status = r.status
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:  # 接続エラーなど
        return None, f"接続失敗 {type(e).__name__}"
    d = feedparser.parse(body)
    if d.entries:
        return d, None
    head = body[:60].decode("utf-8", "replace").replace("\n", " ")
    return None, f"HTTP {status} / {ctype} / 先頭: {head}"


def fetch_all(items):
    feeds = json.loads(FEEDS.read_text(encoding="utf-8"))
    errors = []
    for f in feeds:
        if not f.get("url") or f.get("disabled"):
            continue
        d, why = None, None
        for u in [f["url"]] + f.get("fallback", []):
            d, why = get_feed(u)
            if d is not None:
                break
        if d is None:
            errors.append(f"{f['name']}: {why}")
            continue
        for e in d.entries:
            link = e.get("link")
            if not link:
                continue
            title = (e.get("title") or "").strip()
            cur = items.get(link)
            if cur is None:
                items[link] = {
                    "source": f["name"],
                    "title": title,
                    "link": link,
                    "published": entry_time(e),
                    "first_seen": now_iso(),
                    "title_history": [],
                }
            elif cur["title"] != title and title:
                # 後からタイトルが書き換えられた場合も記録する
                cur["title_history"].append({"title": cur["title"], "changed": now_iso()})
                cur["title"] = title
            items[link]["last_seen"] = now_iso()
    return errors


# ---------------------------------------------------------------
# 注目候補の印(機械的なルールであり、重要度の判断ではありません)
# ルールを変えたいときは、この下の語リストや条件を編集してください。
# ---------------------------------------------------------------
# タイトルに含まれていたら「内容に動きがありそう」と印を付ける語
KEYWORDS = [
    "廃止", "見直し", "改正", "変更", "引上げ", "引き上げ", "引下げ", "引き下げ",
    "緩和", "強化", "経過措置", "施行", "罰則", "処分", "命令", "勧告", "課徴金",
    "業務改善", "通達", "通知", "指針", "ガイドライン", "中止", "停止", "延期",
    "撤回", "取りやめ", "訂正", "お詫び", "誤り", "漏えい", "流出", "不適切",
    "違反", "リコール", "自主回収", "注意喚起", "緊急",
]
# 定例の発表。印が付きすぎるのを防ぐため、含まれていたら語の印は付けない
ROUTINE = ["入札", "国債金利", "会見の概要", "面会", "統計", "景気予測調査"]


def attention_flags(r):
    """発表1件につき、印の理由(文字列)のリストを返す。"""
    flags = []
    title = r.get("title", "")
    if r.get("title_history"):
        flags.append("タイトルが後から書き換えられた")
    if "非公開" in title:
        flags.append("非公開の会議・手続き")
    pub = r.get("published")
    if pub:
        try:
            t = datetime.fromisoformat(pub)
        except ValueError:
            t = None
        if t:
            dateonly = (t.hour, t.minute) == (0, 0)  # 時刻なし(日付だけ)の可能性
            wd = t.weekday()  # 月0 ... 日6
            if wd >= 5:
                flags.append("土日の公表")
            elif (t.month, t.day) >= (12, 28) or (t.month, t.day) <= (1, 4):
                flags.append("年末年始の公表")
            if not dateonly:
                if wd == 4 and t.hour >= 18:
                    flags.append("金曜18時以降の公表")
                elif wd < 5 and t.hour >= 22:
                    flags.append("平日22時以降の公表")
    if not any(w in title for w in ROUTINE):
        hit = [w for w in KEYWORDS if w in title]
        if hit:
            flags.append("「" + "・".join(hit[:3]) + "」を含む")
    return flags


PAGE = r"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>霞が関フィード - 各府省 新着発表まとめ</title>
<style>
:root{--bg:#fff;--fg:#1d2433;--mut:#5b6475;--line:#e6e7ea;--nav:#14213d;--navfg:#e8ebf3;--navon:#2b3b66;--card:#fff8ee;--cardline:#f0d9b8;--chip:#ffe3bd;--chipfg:#7a3f00;--tag:#8a4b00;--err:#c33}
@media(prefers-color-scheme:dark){:root{--bg:#15171c;--fg:#e8eaf0;--mut:#9aa3b5;--line:#2a2e38;--nav:#0d1426;--navfg:#dfe4f0;--navon:#26365e;--card:#2a2218;--cardline:#4a3a22;--chip:#5a3d12;--chipfg:#ffd9a3;--tag:#e0a050;--err:#ff8a80}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif}
.p{display:flex;min-height:100vh}
nav{width:230px;flex:none;background:var(--nav);color:var(--navfg);padding:24px 14px;position:sticky;top:0;align-self:flex-start;height:100vh;overflow-y:auto}
nav b{display:block;font-size:17px;margin:0 8px 14px}
nav a{display:flex;justify-content:space-between;gap:8px;color:var(--navfg);text-decoration:none;padding:7px 10px;border-radius:6px;font-size:14px}
nav a.on{background:var(--navon)}
main{flex:1;min-width:0;padding:28px 40px 48px;max-width:1000px}
h1{margin:0 0 4px;font-size:26px}
h2{font-size:16px;margin:28px 0 10px}
.meta{color:var(--mut);font-size:13px;margin:4px 0}
.err{color:var(--err);font-size:13px}
input[type=search]{font:inherit;padding:8px 12px;border:1px solid var(--line);border-radius:8px;width:100%;max-width:320px;background:var(--bg);color:var(--fg);margin:12px 0 4px}
.g{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}
.c{background:var(--card);border:1px solid var(--cardline);border-radius:10px;padding:14px}
.c a{color:var(--fg);font-weight:600}
.why{display:inline-block;font-size:12px;color:var(--chipfg);background:var(--chip);border-radius:999px;padding:1px 10px;margin:0 4px 6px 0}
.s{color:var(--mut);font-size:13px;margin-top:6px}
table{width:100%;border-collapse:collapse}
td{padding:8px 6px;border-bottom:1px solid var(--line);font-size:14px;vertical-align:top}
td:nth-child(1),td:nth-child(2){color:var(--mut);white-space:nowrap;font-size:13px}
td a{color:var(--fg)}
.tag{color:var(--tag);font-size:12px;margin-top:2px}
@media(max-width:760px){
.p{display:block}
nav{width:100%;height:auto;position:static;display:flex;gap:6px;overflow-x:auto;padding:12px}
nav b{display:none}
nav a{white-space:nowrap;gap:6px;border:1px solid #2b3b66}
main{padding:16px}
td:nth-child(2){display:none}
}
</style></head><body>
<div class="p">
<nav aria-label="府省の絞り込み"><b>霞が関フィード</b>__NAV__</nav>
<main>
<h1>各府省 新着発表まとめ</h1>
<p class="meta">各府省が公式に配信しているRSSを自動収集。最終更新: __UPDATED__ / 収録 __COUNT__ 件。内容の正確性は必ずリンク先の一次情報で確認してください。</p>
__ERR__
<input type="search" id="q" placeholder="キーワードで探す" aria-label="キーワード">
<section id="feat">
<h2>最近の注目候補</h2>
<p class="meta">公表の時間帯やタイトルの言葉から機械的に印を付けたものです。重要度や、報道されているかどうかを判断するものではありません。</p>
<div class="g">__CARDS__</div>
</section>
<h2>新着</h2>
<table id="t">__ROWS__</table>
</main></div>
<script>
const q=document.getElementById('q'),feat=document.getElementById('feat'),
links=[...document.querySelectorAll('nav a')],rows=[...document.querySelectorAll('#t tr')];
let cur='';
function f(){const k=q.value.toLowerCase();
rows.forEach(r=>{const ok=!cur||(cur==='__flag__'?r.dataset.f==='1':r.dataset.s===cur);
r.hidden=!(ok&&(!k||r.textContent.toLowerCase().includes(k)))});
feat.hidden=!!(cur||k);
links.forEach(a=>a.classList.toggle('on',a.dataset.s===cur))}
links.forEach(a=>a.onclick=e=>{e.preventDefault();cur=a.dataset.s;f()});
q.oninput=f;f();
</script></body></html>"""


def _when(r):
    return (r.get("published") or r["first_seen"])[:16].replace("T", " ")


def render(items, errors):
    rows = sorted(
        items.values(),
        key=lambda x: x.get("published") or x["first_seen"],
        reverse=True,
    )[:3000]
    esc = html.escape

    # 行と、注目候補の集計
    trs, flagged = [], []
    counts = {}
    for r in rows:
        fl = attention_flags(r)
        counts[r["source"]] = counts.get(r["source"], 0) + 1
        if fl:
            flagged.append((r, fl))
        why = f'<div class="tag">注目候補: {esc(" / ".join(fl))}</div>' if fl else ""
        trs.append(
            f'<tr data-s="{esc(r["source"])}" data-f="{1 if fl else 0}">'
            f"<td>{_when(r)[5:]}</td><td>{esc(r['source'])}</td>"
            f'<td><a href="{esc(r["link"])}" rel="noopener">{esc(r["title"])}</a>{why}</td></tr>'
        )

    # 左のメニュー(件数つき)
    nav = [f'<a href="#" data-s="">すべて <span>{len(rows)}</span></a>',
           f'<a href="#" data-s="__flag__">注目候補 <span>{len(flagged)}</span></a>']
    for name in sorted(counts):
        nav.append(f'<a href="#" data-s="{esc(name)}">{esc(name)} <span>{counts[name]}</span></a>')

    # 注目候補カード: 直近200件から、理由が強い・多いものを最大6件
    def strong(fl):
        return any(x.startswith(("タイトル", "非公開", "「")) for x in fl)
    recent = [(r, fl) for r, fl in flagged if r in rows[:200]]
    recent.sort(key=lambda t: (strong(t[1]), len(t[1]), _when(t[0])), reverse=True)
    cards = []
    for r, fl in recent[:6]:
        chips = "".join(f'<span class="why">{esc(x)}</span>' for x in fl)
        cards.append(
            f'<div class="c">{chips}<br><a href="{esc(r["link"])}" rel="noopener">{esc(r["title"])}</a>'
            f'<div class="s">{esc(r["source"])} ・ {_when(r)[5:]}</div></div>'
        )
    if not cards:
        cards = ['<p class="meta">いまのところ該当なし</p>']

    err = ""
    if errors:
        err = '<p class="err">取得失敗: ' + esc(" / ".join(errors)) + "</p>"

    page = (PAGE.replace("__NAV__", "".join(nav))
                .replace("__UPDATED__", now_iso())
                .replace("__COUNT__", str(len(rows)))
                .replace("__ERR__", err)
                .replace("__CARDS__", "".join(cards))
                .replace("__ROWS__", "".join(trs)))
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
