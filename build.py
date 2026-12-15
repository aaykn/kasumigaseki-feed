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


def render(items, errors):
    rows = sorted(
        items.values(),
        key=lambda x: x.get("published") or x["first_seen"],
        reverse=True,
    )
    sources = sorted({r["source"] for r in rows})
    opts = "".join(f'<option value="{html.escape(s)}">{html.escape(s)}</option>' for s in sources)
    trs = []
    n_flag = 0
    for r in rows[:3000]:
        when = (r.get("published") or r["first_seen"])[:16].replace("T", " ")
        fl = attention_flags(r)
        n_flag += 1 if fl else 0
        badge = ""
        if fl:
            badge = '<div class="why">注目候補: ' + html.escape(" / ".join(fl)) + "</div>"
        trs.append(
            f'<tr data-s="{html.escape(r["source"])}" data-f="{1 if fl else 0}">'
            f"<td>{when}</td><td>{html.escape(r['source'])}</td>"
            f'<td><a href="{html.escape(r["link"])}" rel="noopener">{html.escape(r["title"])}</a>{badge}</td></tr>'
        )
    err = ""
    if errors:
        err = "<p class=err>取得失敗: " + html.escape(" / ".join(errors)) + "</p>"
    page = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>各府省 新着発表まとめ</title>
<style>
:root{{--bg:#fff;--fg:#222;--line:#ddd;--mut:#666}}
@media(prefers-color-scheme:dark){{:root{{--bg:#181818;--fg:#e8e8e8;--line:#333;--mut:#999}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.6 system-ui,sans-serif;margin:0 auto;max-width:960px;padding:16px}}
table{{border-collapse:collapse;width:100%}}
td{{border-bottom:1px solid var(--line);padding:6px 8px;vertical-align:top}}
td:nth-child(1),td:nth-child(2){{white-space:nowrap;color:var(--mut);font-size:13px}}
a{{color:inherit}} input,select{{font:inherit;padding:4px;margin:0 6px 8px 0}}
.err{{color:#c33}} .meta{{color:var(--mut);font-size:13px}}\n.why{{color:#b25e00;font-size:12px;margin-top:2px}}\n@media(prefers-color-scheme:dark){{.why{{color:#e0a050}}}}\nlabel{{margin-right:8px;font-size:14px}}
</style></head><body>
<h1>各府省 新着発表まとめ</h1>
<p class="meta">各府省が公式に配信しているRSSを自動収集。最終更新: {now_iso()} / 収録 {len(rows)} 件。
内容の正確性は必ずリンク先の一次情報で確認してください。</p>
{err}
<input id="q" placeholder="キーワード"><select id="s"><option value="">全府省</option>{opts}</select>\n<label><input type="checkbox" id="a"> 注目候補のみ({n_flag}件)</label>\n<p class="meta">「注目候補」は、公表の時間帯やタイトルの言葉から機械的に印を付けたものです。重要度や、報道されているかどうかを判断するものではありません。印の理由は各行に表示しています。</p>
<table id="t">{''.join(trs)}</table>
<script>
const q=document.getElementById('q'),s=document.getElementById('s'),a=document.getElementById('a'),rows=[...document.querySelectorAll('#t tr')];
function f(){{const k=q.value.toLowerCase(),v=s.value,o=a.checked;
rows.forEach(r=>{{r.hidden=!((!v||r.dataset.s===v)&&(!o||r.dataset.f==='1')&&(!k||r.textContent.toLowerCase().includes(k)))}})}}
q.oninput=f;s.onchange=f;a.onchange=f;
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
