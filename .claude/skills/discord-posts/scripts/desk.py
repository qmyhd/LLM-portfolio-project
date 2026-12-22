"""Post desk: build Discord paste kits, and learn from what actually got posted.

Standard library only, so it runs on any computer with Python 3.9+.

  setup    point this computer at the private desk folder
  status   what is in the desk and how fresh it is
  sql      print the read-only query that fetches new posts
  sync     load posts from a saved query result
  review   compare drafts with posts: what was cut, changed, added, skipped
  find     search past posts (what was already said about a ticker or topic)
  recent   list the last few days of posts
  lint     check a kit file against the style rules
  build    lint a kit file, then write the HTML page with copy buttons
  import-html  load drafts out of older HTML kits

Posts and drafts are private. They live in the desk folder, never in this repo.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import html
import json
import re
import shutil
import statistics
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
LOCAL = REPO / "data" / "post-desk"  # data/ is gitignored
POINTER = LOCAL / "home.txt"
OUT = REPO / "data" / "research"
LIMIT = 2000  # Discord's hard limit
LONG = 1250  # about three quarters of real posts are shorter than this
CHANNELS = ("market-news", "trading-picks")
MATCH = 0.35  # share of a post's 3-word runs that must appear in a draft

# (key, pattern, advice). Each one is something that kept getting cut before posting.
RULES = [
    ("clock", r"\b\d{1,2}:\d\d ?[ap]\.?m\.?(?: ?ET)?", "clock time: stale by the time it's posted"),
    ("daymove", r"\([+-]\d+(?:\.\d+)?%\)", "day-move tag after a price: use the plain price, or the move only if it is the story"),
    ("mytake", r"(?i)\bmy (?:take|read)\b", "'My take' label: just say it, or 'Read,' in a wrap-up title"),
    ("label", r"(?i)\*\*(?:why|what|how)\b[^*\n]{0,60}\*\*", "explainer label: cut it and keep the sentence"),
    ("check", r"(?im)^\s*(?:-\s*)?(?:\*\*)?(?:fact|check|the checks?|source|sources|charts?|position|context)s?(?:\*\*)?\s*:", "admin label"),
    ("meta", r"(?i)couldn'?t (?:find|confirm|verify)|unconfirmed|haven'?t (?:confirmed|verified)|i found no|checks? out\b|not (?:checked|verified)|as of this writing", "verification talk: put it in a note:, not in the post"),
    ("image", r"(?i)\((?:the |see )?(?:image|chart|table in the image)s?\)", "pointing at the image"),
    ("board", r"(?i)\*\*where (?:they|it|each|we|things)[^*\n]{0,30}\*\*", "scoreboard of where each level sits"),
    ("prefix", r"(?m)^\s*-\s*(?:\*\*)?([A-Z][a-z]\w*(?: [A-Z]\w*)?)(?:\*\*)?: [\s\S]*?^\s*-\s*(?:\*\*)?\1(?:\*\*)?: ", "same speaker named on several bullets: name them once, in the title or intro"),
    ("sourceurl", r"(?m)^\s*(?:-\s*)?(?:sources?:?\s*)?<https?://\S+>\s*$", "source link line"),
]


# ---------------------------------------------------------------- storage


def home() -> Path:
    if POINTER.exists():
        p = Path(POINTER.read_text(encoding="utf-8").strip())
        if p.exists():
            return p
        sys.exit(f"The desk folder {p} is missing. Run: desk.py setup --home <folder>")
    LOCAL.mkdir(parents=True, exist_ok=True)
    return LOCAL


def load(name: str, default):
    f = home() / name
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else default


def save(name: str, obj) -> None:
    f = home() / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def config() -> dict:
    c = load("config.json", {})
    if not c.get("author"):
        sys.exit(f"Fill in 'author' in {home() / 'config.json'} (run setup first).")
    return c


def drafts() -> list[dict]:
    out = []
    for f in sorted((home() / "drafts").glob("*.json")):
        k = json.loads(f.read_text(encoding="utf-8"))
        for i, m in enumerate(k["messages"]):
            out.append({"kit": k["kit"], "date": k["date"], "n": i + 1, **m})
    return sorted(out, key=lambda d: (d["date"], d["kit"], d["n"]))


# ---------------------------------------------------------------- matching


def shingles(s: str, n: int = 3) -> set:
    w = re.findall(r"[a-z0-9$.%]+", (s or "").lower())
    return {tuple(w[i : i + n]) for i in range(max(1, len(w) - n + 1))} if w else set()


def match(posts: list[dict], ds: list[dict]) -> dict[int, list[dict]]:
    """Map draft index -> posts made from it. Newest draft wins a tie."""
    sh = [shingles(d["text"]) for d in ds]
    by: dict[int, list[dict]] = {}
    for p in posts:
        a, best = shingles(p["content"]), (0.0, -1)
        if len(a) < 4:
            continue
        for i, d in enumerate(ds):
            if d["date"] <= p["t"][:10]:
                c = len(a & sh[i]) / len(a)
                if c and c >= best[0]:
                    best = (c, i)
        if best[0] > MATCH:
            by.setdefault(best[1], []).append(p)
    return by


def lines(s: str) -> list[str]:
    return [x.strip() for x in s.split("\n") if x.strip()]


def core(s: str) -> str:
    return re.sub(r"[*_#`>\-\s]+", " ", s).strip().lower()


def word_diff(a: str, b: str) -> str:
    x, y, out = re.findall(r"\S+|\s+", a), re.findall(r"\S+|\s+", b), ""
    for op, i, j, k, m in difflib.SequenceMatcher(None, x, y, autojunk=False).get_opcodes():
        if op == "equal":
            t = "".join(x[i:j])
            out += t if len(t) < 70 else t[:30] + " ... " + t[-30:]
        else:
            cut, add = "".join(x[i:j]).strip(), "".join(y[k:m]).strip()
            out += (f"[-{cut}-]" if cut else "") + (f"{{+{add}+}}" if add else "") + " "
    return out


def compare(draft: str, post: str) -> dict:
    """Pair lines by similarity, so a line that only moved isn't reported as cut and added."""
    a, b = lines(draft), lines(post)
    left, cut, edits = list(range(len(b))), [], []
    for x in a:
        best = max(((difflib.SequenceMatcher(None, core(x), core(b[j])).ratio(), j) for j in left), default=(0, -1))
        if best[0] >= 0.55:
            left.remove(best[1])
            if x != b[best[1]]:
                edits.append(word_diff(x, b[best[1]]))
        else:
            cut.append(x)
    return {"cut": cut, "edited": edits, "added": [b[j] for j in left]}


def hits(text: str) -> list[tuple[str, str, str]]:
    out = []
    for key, pat, why in RULES:
        found = [m.group(0).strip() for m in re.finditer(pat, text)]
        if found:
            out.append((key, why, "; ".join(dict.fromkeys(found))[:110]))
    return out


# ---------------------------------------------------------------- kit files


def parse_kit(path: Path) -> dict:
    """See references/kit-format.md."""
    kit: dict = {"title": path.stem, "file": path.stem, "messages": []}
    cur, body = None, False
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        if raw.startswith("=== "):
            ch, _, title = raw[4:].partition("|")
            cur, body = {"channel": ch.strip().lstrip("#"), "title": title.strip(), "images": [], "notes": [], "text": []}, False
            if cur["channel"] not in CHANNELS:
                sys.exit(f"Unknown channel '{cur['channel']}'. Use one of: {', '.join(CHANNELS)}")
            kit["messages"].append(cur)
        elif cur is None:
            k, sep, v = raw.partition(":")
            if sep and k.strip() in ("title", "file", "intro"):
                kit[k.strip()] = v.strip()
        elif body:
            cur["text"].append(raw)
        elif raw.strip() == "---":
            body = True
        elif raw.startswith("img:"):
            cur["images"].append([x.strip() for x in raw[4:].split("|")])
        elif raw.startswith("note:"):
            cur["notes"].append(raw[5:].strip())
        elif raw.strip():
            sys.exit(f"Unexpected line before '---' in '{cur['title']}': {raw[:80]}")
    for m in kit["messages"]:
        m["text"] = "\n".join(m["text"]).strip()
        if not m["text"]:
            sys.exit(f"'{m['title']}' has no text. Put '---' before the message body.")
    if not kit["messages"]:
        sys.exit("No messages found. Each one starts with '=== channel | title'.")
    d = re.search(r"\d{4}-\d\d-\d\d", kit["file"])
    kit["date"] = d.group(0) if d else dt.date.today().isoformat()
    return kit


def lint_kit(kit: dict) -> bool:
    """Print findings. True if the kit can be built."""
    ok, posts = True, load("posts.json", [])
    since = (dt.date.fromisoformat(kit["date"]) - dt.timedelta(days=14)).isoformat()
    old = [(p, shingles(p["content"])) for p in posts if p["t"][:10] >= since and len(p["content"]) > 200]
    for m in kit["messages"]:
        n = len(m["text"])
        print(f"\n#{m['channel']} | {m['title']} | {n} characters")
        if n > LIMIT:
            ok = False
            print(f"  ERROR over Discord's {LIMIT} limit by {n - LIMIT}")
        elif n > LONG:
            print(f"  long: most posts are under {LONG}. Cut, or be sure it earns it")
        for key, why, eg in hits(m["text"]):
            print(f"  {key}: {why}  [{eg}]")
        for img in m["images"]:
            if not Path(img[0]).exists():
                ok = False
                print(f"  ERROR image not found: {img[0]}")
        a = shingles(m["text"])
        for p, b in old:
            if a and len(a & b) / len(a) > 0.3:
                print(f"  repeat: overlaps a post from {p['t'][:10]}: {lines(p['content'])[0][:70]}")
    return ok


CSS = """:root{--bg:#fafaf8;--fg:#1d1f23;--mut:#63676f;--line:#dcdcd6;--card:#fff;--news:#1f6feb;--picks:#0f7b4f;--note:#fff6dc;--btn:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#16181c;--fg:#e6e7ea;--mut:#9a9fa8;--line:#30343b;--card:#1e2126;--news:#6ea8ff;--picks:#4cc38a;--note:#3a3216;--btn:#101216}}
body{background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;max-width:860px;margin:0 auto;padding:24px 16px 80px}
h1{font-size:1.5rem}h2{margin-top:2rem}h3{font-size:1rem;margin:0}.mut{color:var(--mut)}
section{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--news);border-radius:8px;padding:14px;margin:14px 0}
section.trading-picks{border-left-color:var(--picks)}header{display:flex;gap:12px;align-items:center;flex-wrap:wrap}header h3{flex:1 1 260px}
button{font:inherit;font-weight:600;padding:8px 14px;border:0;border-radius:6px;background:var(--news);color:var(--btn);cursor:pointer}
.trading-picks button{background:var(--picks)}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.5 ui-monospace,Consolas,monospace;margin:12px 0 0}
.note{background:var(--note);border-radius:6px;padding:8px 12px;margin:10px 0 0;font-size:.92rem}figure{margin:12px 0 0}img{max-width:100%;height:auto;border:1px solid var(--line)}figcaption{color:var(--mut);font-size:.85rem}"""
JS = """document.querySelectorAll('button').forEach(b=>b.onclick=async()=>{const t=document.getElementById(b.dataset.t).textContent;
try{await navigator.clipboard.writeText(t)}catch{const r=document.createRange();r.selectNodeContents(document.getElementById(b.dataset.t));const s=getSelection();s.removeAllRanges();s.addRange(r);document.execCommand('copy')}
const l=b.textContent;b.textContent='Copied';setTimeout(()=>b.textContent=l,1500)})"""


def render(kit: dict) -> str:
    e, out = html.escape, []
    for ch in CHANNELS:
        ms = [m for m in kit["messages"] if m["channel"] == ch]
        if ms:
            out.append(f"<h2>#{ch}</h2>")
        for i, m in enumerate(ms, 1):
            notes = "".join(f'<p class="note"><b>Note for you, not copied:</b> {e(n)}</p>' for n in m["notes"])
            figs = "".join(f'<figure><img src="{e(x["file"])}" alt="{e(x["caption"])}"><figcaption>{e(x["caption"])}</figcaption></figure>' for x in m["shown"])
            out.append(
                f'<section class="{ch}"><header><h3>{i} of {len(ms)}: {e(m["title"])}</h3><span class="mut">{len(m["text"])} characters</span>'
                f'<button data-t="{ch}-{i}">Copy</button></header>{notes}<pre id="{ch}-{i}">{e(m["text"])}</pre>{figs}</section>'
            )
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(kit["title"])}</title><style>{CSS}</style></head>'
        f'<body><h1>{e(kit["title"])}</h1><p class="mut">{e(kit.get("intro", "Copy each message into the channel it names. Attach the images shown under it."))}</p>{"".join(out)}<script>{JS}</script></body></html>'
    )


# ---------------------------------------------------------------- commands


def cmd_setup(a) -> None:
    p = Path(a.home).expanduser().resolve()
    p.mkdir(parents=True, exist_ok=True)
    LOCAL.mkdir(parents=True, exist_ok=True)
    POINTER.write_text(str(p), encoding="utf-8")
    if not (p / "config.json").exists():
        save("config.json", {"author": "", "supabase_project_id": "", "start": "2026-11-03"})
    print(f"Desk folder: {p}\nConfig: {p / 'config.json'}")


def cmd_status(a) -> None:
    posts, ds = load("posts.json", []), drafts()
    print("Desk folder:", home())
    print("Posts:", len(posts), "| newest", max((p["t"] for p in posts), default="none"))
    print("Drafts:", len(ds), "| newest kit", max((d["date"] for d in ds), default="none"))
    print("Last review:", load("state.json", {}).get("last_review", "never"))
    print("Lessons file:", "yes" if (home() / "lessons.md").exists() else "MISSING")


def query() -> str:
    c = config()
    posts = load("posts.json", [])
    # Re-read two days so late rows aren't missed. Rows are keyed by id, so repeats are harmless.
    since = c.get("start", "2026-11-03")
    if posts:
        since = (dt.date.fromisoformat(max(p["t"] for p in posts)[:10]) - dt.timedelta(days=2)).isoformat()
    author = c["author"].replace("'", "''")
    ch = "case " + " ".join(f"when channel like '%{x}' then '{x}'" for x in CHANNELS) + " end"
    where = " or ".join(f"channel like '%{x}'" for x in CHANNELS)
    return (
        f"select message_id, {ch} as ch, to_char(created_at,'YYYY-MM-DD HH24:MI') as t, content, "
        "(attachments is not null and attachments not in ('','[]')) as att from discord_messages "
        f"where author='{author}' and created_at >= '{since}' and ({where}) order by created_at"
    )


def cmd_sql(a) -> None:
    c = config()
    print("Supabase project:", c.get("supabase_project_id") or "(not set in config.json)")
    print(query() + ";")


def rows_from(text: str) -> list[dict]:
    """Accept a plain JSON list, or the connector's saved result with the rows wrapped in text."""
    try:
        o = json.loads(text)
        if isinstance(o, list):
            return o
        text = o.get("result", text)
    except json.JSONDecodeError:
        pass
    i, j = text.find("[{"), text.rfind("}]")
    return json.loads(text[i : j + 2]) if i >= 0 and j > i else []


def cmd_sync(a) -> None:
    got = rows_from(Path(a.file).read_text(encoding="utf-8"))
    need = {"message_id", "ch", "t", "content"}
    if got and not need <= set(got[0]):
        sys.exit(f"Rows need the columns {sorted(need)}. Use the query from: desk.py sql")
    old = {p["message_id"]: p for p in load("posts.json", [])}
    before = len(old)
    for r in got:
        old[str(r["message_id"])] = {"message_id": str(r["message_id"]), "ch": r["ch"], "t": r["t"], "content": r["content"] or "", "att": bool(r.get("att"))}
    save("posts.json", sorted(old.values(), key=lambda p: (p["t"], p["message_id"])))
    print(f"{len(got)} rows read, {len(old) - before} new. {len(old)} posts in the desk.")


def cmd_review(a) -> None:
    posts, ds = load("posts.json", []), drafts()
    if not posts or not ds:
        sys.exit("Nothing to compare yet. Need posts (sync) and drafts (build or import-html).")
    since = a.since or load("state.json", {}).get("reviewed_through") or "0000"
    by = match(posts, ds)
    newest = max(p["t"] for p in posts)[:10]
    rep = [f"# Review: drafts from {since} to {newest}\n"]
    pairs, skipped, seen = [], [], set()
    for i, d in enumerate(ds):
        if not (since <= d["date"] <= newest):
            continue
        ps = by.get(i, [])
        if not ps:
            # The same message is often rebuilt into a later kit. Only flag it if no version was posted.
            if not any(len(shingles(d["text"]) & shingles(ds[j]["text"])) / max(1, len(shingles(d["text"]))) > 0.6 for j in by):
                skipped.append(d)
            continue
        body = "\n".join(dict.fromkeys(p["content"] for p in ps))
        pairs.append((d, body))
        c = compare(d["text"], body)
        where = ", ".join(sorted({p["ch"] for p in ps}))
        moved = f" (drafted for {d['channel']})" if where != d["channel"] else ""
        rep.append(f"\n## {d['date']} {d['title']}\nPosted in {where}{moved}, {len(d['text'])} -> {len(body)} characters")
        if not any(c.values()):
            rep.append("Posted word for word.")
        for k in ("cut", "edited", "added"):
            rep += [f"- {k}: {x}" for x in c[k]]
        seen.update(p["message_id"] for p in ps)
    if skipped:
        rep.append("\n## Never posted")
        rep += [f"- {d['date']} #{d['channel']} {d['title']}" for d in skipped]
    own = [p for p in posts if since <= p["t"][:10] and p["message_id"] not in seen and len(p["content"]) > 60 and not re.fullmatch(r"\s*<?https?://\S+\s*", p["content"])]
    own = [p for p in own if not any(p in v for v in by.values())]
    if own:
        rep.append("\n## Written without a draft (the natural voice)")
        rep += [f"- {p['t'][:10]} #{p['ch']}: {p['content'][:400]}".replace("\n", " / ") for p in own]
    if pairs:
        L = len(pairs)
        rep.append(f"\n## Numbers ({L} drafts posted, {len(skipped)} skipped)")
        rep.append(f"Median length {statistics.median(len(d['text']) for d, _ in pairs):.0f} drafted, {statistics.median(len(b) for _, b in pairs):.0f} posted.")
        rep.append("\n| Rule | In drafts | Still there when posted |\n|---|---|---|")
        for key, pat, _ in RULES:
            x = sum(bool(re.search(pat, d["text"])) for d, _ in pairs)
            y = sum(bool(re.search(pat, b)) for _, b in pairs)
            rep.append(f"| {key} | {100 * x / L:.0f}% | {100 * y / L:.0f}% |")
        rep.append("\nA rule whose two numbers are close isn't something that gets cut: consider dropping it. A pattern that keeps showing up under 'cut' with no rule needs one.")
    f = home() / "reviews" / f"{newest}.md"
    f.parent.mkdir(exist_ok=True)
    f.write_text("\n".join(rep), encoding="utf-8")
    save("state.json", {"last_review": dt.date.today().isoformat(), "reviewed_through": newest})
    print(f"{len(pairs)} posted, {len(skipped)} skipped, {len(own)} written without a draft.\nReport: {f}")


def cmd_find(a) -> None:
    pat = re.compile(rf"(?<![\w]){re.escape(a.text)}(?!\w)", re.I)
    got = [p for p in load("posts.json", []) if pat.search(p["content"])][-a.max :]
    for p in got:
        ls = lines(p["content"])
        keep = [x for x in ls if pat.search(x)]
        print(f"\n{p['t'][:10]} #{p['ch']}: {ls[0][:90]}")
        for x in keep[:6]:
            if x != ls[0]:
                print("   ", x[:420])
    print(f"\n{len(got)} posts")


def cmd_recent(a) -> None:
    since = (dt.date.today() - dt.timedelta(days=a.days)).isoformat()
    for p in load("posts.json", []):
        if p["t"][:10] >= since and p["content"].strip():
            print(f"{p['t']} #{p['ch']}: {lines(p['content'])[0][:130]}")


def cmd_lint(a) -> None:
    sys.exit(0 if lint_kit(parse_kit(Path(a.kit))) else 1)


def cmd_build(a) -> None:
    kit = parse_kit(Path(a.kit))
    if not lint_kit(kit):
        sys.exit("\nNot built. Fix the errors above.")
    OUT.mkdir(parents=True, exist_ok=True)
    for m in kit["messages"]:
        m["shown"] = []
        for img in m["images"]:
            src = Path(img[0])
            name = img[1] if len(img) > 1 and img[1] else src.name
            if src.resolve() != (OUT / name).resolve():
                shutil.copy(src, OUT / name)
            m["shown"].append({"file": name, "caption": img[2] if len(img) > 2 else name})
    page = OUT / f"{kit['file']}.html"
    page.write_text(render(kit), encoding="utf-8")
    keep = [{"channel": m["channel"], "title": m["title"], "text": m["text"], "notes": m["notes"]} for m in kit["messages"]]
    save(f"drafts/{kit['file']}.json", {"kit": kit["file"], "date": kit["date"], "messages": keep})
    print(f"\nPage: {page}\nDrafts saved for the next review.")


def cmd_import(a) -> None:
    n = 0
    for f in sorted(Path(a.folder).glob("*.html")):
        d = re.search(r"\d{4}-\d\d-\d\d", f.name)
        ms = re.findall(r'<pre id="([^"]+)"[^>]*>(.*?)</pre>', f.read_text(encoding="utf-8"), re.S)
        if not d or not ms or (home() / "drafts" / f"{f.stem}.json").exists():
            continue
        out = []
        for ident, t in ms:
            t = html.unescape(t).strip()
            out.append({"channel": next((c for c in CHANNELS if ident.startswith(c)), CHANNELS[0]), "title": re.sub(r"^#+\s*", "", lines(t)[0])[:90], "text": t, "notes": []})
        save(f"drafts/{f.stem}.json", {"kit": f.stem, "date": d.group(0), "messages": out})
        n += len(out)
    print(f"Imported {n} drafts.")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *opts):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        for flags, kw in opts:
            p.add_argument(*flags, **kw)

    add("setup", cmd_setup, (["--home"], {"required": True}))
    add("status", cmd_status)
    add("sql", cmd_sql)
    add("sync", cmd_sync, (["file"], {}))
    add("review", cmd_review, (["--since"], {"help": "YYYY-MM-DD"}))
    add("find", cmd_find, (["text"], {}), (["--max"], {"type": int, "default": 8}))
    add("recent", cmd_recent, (["--days"], {"type": int, "default": 7}))
    add("lint", cmd_lint, (["kit"], {}))
    add("build", cmd_build, (["kit"], {}))
    add("import-html", cmd_import, (["folder"], {}))
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
