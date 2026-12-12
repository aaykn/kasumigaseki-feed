#!/usr/bin/env python3
"""各府省のRSSを集めて、アーカイブ + 1ページのHTMLを作る。

使い方:#!/usr/bin/env python3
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


def render(items, errors):
    rows = sorted(
        items.values(),
        key=lambda x: x.get("published") or x["first_seen"],
        reverse=True,
    )
    sources = sorted({r["source"] for r in rows})
    opts = "".join(f'<option value="{html.escape(s)}">{html.escape(s)}</option>' for s in sources)
    trs = []
    for r in rows[:3000]:
        when = (r.get("published") or r["first_seen"])[:16].replace("T", " ")
        flag = " ⚠改題" if r.get("title_history") else ""
        trs.append(
            f'<tr data-s="{html.escape(r["source"])}">'
            f"<td>{when}</td><td>{html.escape(r['source'])}</td>"
            f'<td><a href="{html.escape(r["link"])}" rel="noopener">{html.escape(r["title"])}</a>{flag}</td></tr>'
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
.err{{color:#c33}} .meta{{color:var(--mut);font-size:13px}}
</style></head><body>
<h1>各府省 新着発表まとめ</h1>
<p class="meta">各府省が公式に配信しているRSSを自動収集。最終更新: {now_iso()} / 収録 {len(rows)} 件。
内容の正確性は必ずリンク先の一次情報で確認してください。</p>
{err}
<input id="q" placeholder="キーワード"><select id="s"><option value="">全府省</option>{opts}</select>
<table id="t">{''.join(trs)}</table>
<script>
const q=document.getElementById('q'),s=document.getElementById('s'),rows=[...document.querySelectorAll('#t tr')];
function f(){{const k=q.value.toLowerCase(),v=s.value;
rows.forEach(r=>{{r.hidden=!((!v||r.dataset.s===v)&&(!k||r.textContent.toLowerCase().includes(k)))}})}}
q.oninput=f;s.onchange=f;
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

import feedparser

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent
FEEDS = ROOT / "feeds.json"
DATA = ROOT / "data" / "items.json"
OUT = ROOT / "docs" / "index.html"
UA = "govfeed-aggregator/0.1 (personal transparency project)"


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


def fetch_all(items):
    feeds = json.loads(FEEDS.read_text(encoding="utf-8"))
    errors = []
    for f in feeds:
        if not f.get("url") or f.get("disabled"):
            continue
        d = feedparser.parse(f["url"], agent=UA)
        if d.bozo and not d.entries:
            errors.append(f"{f['name']}: {d.get('bozo_exception')}")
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


def render(items, errors):
    rows = sorted(
        items.values(),
        key=lambda x: x.get("published") or x["first_seen"],
        reverse=True,
    )
    sources = sorted({r["source"] for r in rows})
    opts = "".join(f'<option value="{html.escape(s)}">{html.escape(s)}</option>' for s in sources)
    trs = []
    for r in rows[:3000]:
        when = (r.get("published") or r["first_seen"])[:16].replace("T", " ")
        flag = " ⚠改題" if r.get("title_history") else ""
        trs.append(
            f'<tr data-s="{html.escape(r["source"])}">'
            f"<td>{when}</td><td>{html.escape(r['source'])}</td>"
            f'<td><a href="{html.escape(r["link"])}" rel="noopener">{html.escape(r["title"])}</a>{flag}</td></tr>'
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
.err{{color:#c33}} .meta{{color:var(--mut);font-size:13px}}
</style></head><body>
<h1>各府省 新着発表まとめ</h1>
<p class="meta">各府省が公式に配信しているRSSを自動収集。最終更新: {now_iso()} / 収録 {len(rows)} 件。
内容の正確性は必ずリンク先の一次情報で確認してください。</p>
{err}
<input id="q" placeholder="キーワード"><select id="s"><option value="">全府省</option>{opts}</select>
<table id="t">{''.join(trs)}</table>
<script>
const q=document.getElementById('q'),s=document.getElementById('s'),rows=[...document.querySelectorAll('#t tr')];
function f(){{const k=q.value.toLowerCase(),v=s.value;
rows.forEach(r=>{{r.hidden=!((!v||r.dataset.s===v)&&(!k||r.textContent.toLowerCase().includes(k)))}})}}
q.oninput=f;s.onchange=f;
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
