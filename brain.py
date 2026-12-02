#!/usr/bin/env python3
"""brain: local memory for Claude Code. One SQLite file, no server, stdlib only.

  brain import            load memory files + dale lessons (cheap, mtime-gated)
  brain recall <text>     dry-run what a prompt would inject (logs nothing)
  brain show <id>         full text of one memory, plus its links
  brain add <name> <kind> <gist> <text>   save a memory for the project of the current dir
                          (kind: feedback | user | project | reference)
  brain stats             counts + injection totals
  brain savings           scan transcripts, write ~/.brain/savings.html, open it
  brain map               write ~/.brain/map.html (live graph + feed of every hook run), open it
  brain hook              Claude Code hook (SessionStart / UserPromptSubmit), JSON on stdin
"""
import glob, hashlib, json, os, re, sqlite3, sys, time
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
DIR = os.path.join(HOME, ".brain")  # outside the repo: holds work memory text
DB = os.path.join(DIR, "brain.db")
PROJECTS = os.path.join(HOME, ".claude/projects")
DALE = os.path.join(HOME, ".dale")
GO_LIVE = "2026-12-02"  # brain + handoff went live
# True only while Claude Code's own auto memory loads MEMORY.md (then brain skips those gists).
# Off since 2026-12-02 (autoMemoryEnabled: false): brain is the only memory source.
HARNESS_LOADS_MEMORY = False
PROMPT_BUDGET = 400  # tokens per prompt injection
START_BUDGET = 500  # tokens at session start
START_TOP = 10
MIN_TERMS = 3  # shorter prompts inject nothing
WEIGHT = dict(inp=1, out=5, cw=1.25, cr=0.1)  # input-equivalent cost weight

SECRET = re.compile(
    r"sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}|xox[abprs]-[\w-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\."
    r"|(?i:password|passwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*['\"]?[^\s'\"]{8,}"
)
STOP = set("""a about above after again all also am an and any are as at be because been before being below between
both but by can could did do does doing done down during each few for from further had has have having he her here
hers him his how i if in into is it its itself just let like me more most my no nor not now of off on once only or
other our out over own same she should so some such than that the their them then there these they this those through
to too under until up very was we were what when where which while who whom why will with would you your yours yes ok
okay please thanks want need make get got use using one two new see check also still look try think know going go
dont doesnt cant wont im ive its thats whats lets could would should may might must shall really much many just
file files code change changes thing things way time work working run running add fix""".split())


def enc(path):
    # Claude Code's project-dir naming: every non-alphanumeric char becomes '-'.
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(os.path.expanduser(path)))


def tok(s):
    return len(s) // 4 + 1


def db():
    os.makedirs(DIR, exist_ok=True)
    c = sqlite3.connect(DB, timeout=2)
    c.row_factory = sqlite3.Row
    c.execute("pragma journal_mode=wal")
    c.executescript("""
    create table if not exists memories(id integer primary key, key text unique, gist text, text text,
      project text, kind text, source text, automem int default 0, activation real default 0, last_used real, mtime real);
    create virtual table if not exists memories_fts using fts5(gist, text, content='memories', content_rowid='id',
      tokenize='porter unicode61');
    create trigger if not exists m_ai after insert on memories begin
      insert into memories_fts(rowid, gist, text) values (new.id, new.gist, new.text); end;
    create trigger if not exists m_ad after delete on memories begin
      insert into memories_fts(memories_fts, rowid, gist, text) values ('delete', old.id, old.gist, old.text); end;
    create trigger if not exists m_au after update of gist, text on memories begin
      insert into memories_fts(memories_fts, rowid, gist, text) values ('delete', old.id, old.gist, old.text);
      insert into memories_fts(rowid, gist, text) values (new.id, new.gist, new.text); end;
    create table if not exists links(src integer, dst text, type text, strength real default 1, primary key(src, dst, type));
    create table if not exists sources(path text primary key, mtime real);
    create table if not exists injections(session text, memory_id integer, tokens integer, ts real, event text,
      primary key(session, memory_id));
    create table if not exists calls(id text primary key, ts text, cat text, project text, session text,
      inp int, out int, cw int, cr int, ctx int);
    create table if not exists prompts(uuid text primary key, ts text, project text, session text);
    create table if not exists scanned(path text primary key, offset int);
    create table if not exists events(id integer primary key, ts real, session text, event text, project text,
      terms text, cands text, note text);
    """)
    return c


# ---------- import ----------

def frontmatter(raw):
    m = re.match(r"---\n(.*?)\n---\n?(.*)", raw, re.S)
    if not m:
        return {}, raw
    meta = dict(re.findall(r"^[ \t]*(\w+):[ \t]*(.+?)[ \t]*$", m.group(1), re.M))  # [ \t]: never across lines
    return meta, m.group(2).strip()


def dale_roots():
    roots = {}
    for ws in glob.glob(os.path.join(DALE, "workspaces/*/workspace.md")):
        m = re.search(r"^root:\s*(\S+)", open(ws).read(), re.M)
        if m:
            roots[os.path.dirname(ws)] = enc(m.group(1))
    return roots


def sources():
    """Yield (path, list of memory dicts) for every source file."""
    for f in sorted(glob.glob(os.path.join(PROJECTS, "*/memory/*.md"))):
        if os.path.basename(f) == "MEMORY.md":
            continue
        proj = f.split("/")[-3]
        meta, body = frontmatter(open(f, errors="ignore").read())
        name = meta.get("name") or os.path.basename(f)[:-3]
        gist = meta.get("description", body[:160]).strip('"')
        yield f, [dict(key=f"mem:{proj}/{name}", gist=gist, text=body,
                       project=proj, kind=meta.get("type", "memory"), automem=1,
                       links=re.findall(r"\[\[([^\]]+)\]\]", body))]
    roots = dale_roots()
    lessons = [(os.path.join(DALE, "lessons.md"), "")] + [(os.path.join(d, "lessons.md"), p) for d, p in roots.items()]
    for f, proj in lessons:
        if not os.path.exists(f):
            continue
        items = []
        for b in re.findall(r"^- (.+(?:\n(?!- |#).+)*)", open(f, errors="ignore").read(), re.M):
            b = " ".join(b.split())
            gist = re.split(r"(?<=\.)\s", b, maxsplit=1)[0][:200]
            items.append(dict(key="lesson:" + hashlib.sha1((proj + b).encode()).hexdigest()[:12], gist=gist, text=b,
                              project=proj, kind="lesson", automem=0, links=[]))
        yield f, items


def do_import(c, quiet=False):
    known = dict(c.execute("select path, mtime from sources").fetchall())
    changed = skipped = 0
    for f, items in sources():
        mt = os.path.getmtime(f)
        if known.get(f) == mt:
            continue
        keys = []
        for it in items:
            if SECRET.search(it["gist"] + " " + it["text"]):
                skipped += 1
                print(f"brain: skipped (looks like a secret): {it['key']}", file=sys.stderr)
                continue
            keys.append(it["key"])
            c.execute("""insert into memories(key, gist, text, project, kind, source, automem, mtime)
                values (?,?,?,?,?,?,?,?) on conflict(key) do update set gist=excluded.gist, text=excluded.text,
                project=excluded.project, kind=excluded.kind, mtime=excluded.mtime""",
                      (it["key"], it["gist"], it["text"], it["project"], it["kind"], f, it["automem"], mt))
            mid = c.execute("select id from memories where key=?", (it["key"],)).fetchone()[0]
            c.execute("delete from links where src=?", (mid,))
            for name in it["links"]:
                c.execute("insert or ignore into links(src, dst, type) values (?,?,'mentions')",
                          (mid, f"mem:{it['project']}/{name}"))
        q = ",".join("?" * len(keys))
        c.execute(f"delete from memories where source=? and key not in ({q})", (f, *keys))
        c.execute("insert or replace into sources values (?,?)", (f, mt))
        changed += 1
    gone = [p for p in known if not os.path.exists(p)]
    for p in gone:
        c.execute("delete from memories where source=?", (p,))
        c.execute("delete from sources where path=?", (p,))
    c.commit()
    if not quiet:
        n = c.execute("select count(*) from memories").fetchone()[0]
        print(f"brain: {changed} sources updated, {len(gone)} removed, {skipped} secrets skipped, {n} memories")


# ---------- recall ----------

def terms(text):
    words = re.findall(r"[a-z][a-z0-9_]{2,}", text.lower())
    return list(dict.fromkeys(w for w in words if w not in STOP))[:40]


def visible(project, here):
    # This dir or a parent of it. Global ('') items are dale-run lessons: only `brain recall` shows them.
    return here.startswith(project) if project else here == ""


def loaded_by_harness(row, here):
    return HARNESS_LOADS_MEMORY and row["automem"] and row["project"] == here


def recall(c, prompt, here, session=None, trace=None):
    trace = {} if trace is None else trace
    ts = terms(prompt)
    trace.update(terms=ts, cands=[])
    if prompt.lstrip().startswith(("/", "<")):
        trace["note"] = "command or system text, skipped"
        return []
    if len(ts) < MIN_TERMS:
        trace["note"] = f"only {len(ts)} useful words, need {MIN_TERMS}"
        return []
    need = max(2, (len(ts) + 3) // 4)  # distinct terms a memory must contain: 2, or 25% of a long prompt
    q = " OR ".join(f'"{t}"' for t in ts)
    rows = c.execute("""select m.*, bm25(memories_fts, 2.0, 1.0) as score from memories_fts
        join memories m on m.id = memories_fts.rowid where memories_fts match ? order by score limit 40""", (q,)).fetchall()
    seen = set()
    if session:
        seen = {r[0] for r in c.execute("select memory_id from injections where session=?", (session,))}
    out = []
    cands = {}
    for r in rows:
        gist, body = r["gist"].lower(), r["text"].lower()
        hits = sum(1 for t in ts if re.search(rf"\b{t}", gist + " " + body))
        gist_hits = sum(1 for t in ts if re.search(rf"\b{t}", gist))
        if r["id"] in seen:
            why = "already shown this session"
        elif loaded_by_harness(r, here):
            why = "loaded by harness"
        elif not visible(r["project"], here):
            why = "other project"
        elif hits < need:
            why = f"{hits} words matched, need {need}"
        elif gist_hits < 2:
            why = f"{gist_hits} words in gist, need 2"  # noise floor: two prompt words in the gist
        else:
            why = "over budget"
            out.append((r["score"], -hits, r))  # bm25: more negative = better
        cands[r["id"]] = [r["id"], hits, gist_hits, why]
    out.sort(key=lambda x: x[:2])
    chosen = pick([r for _, _, r in out], PROMPT_BUDGET)
    for r in chosen:
        cands[r["id"]][3] = "injected"
    trace["cands"] = list(cands.values())[:20]
    trace["note"] = f"{len(chosen)} injected of {len(rows)} matches" if rows else "no memory shares a word"
    return chosen


def session_start(c, here, session=None):
    # Rules first (feedback, user), then most used, then newest.
    rows = c.execute("""select * from memories order by kind not in ('feedback', 'user'),
        activation desc, mtime desc""").fetchall()
    rows = [r for r in rows if r["project"] and visible(r["project"], here) and not loaded_by_harness(r, here)]
    return pick(rows, START_BUDGET)[:START_TOP]


def line(r):
    proj = re.sub(r"^-Users-[^-]+-(Documents-)?", "", r["project"]) or "global"
    return f"- #{r['id']} ({proj}, {r['kind']}) {r['gist']}"


def pick(rows, budget):
    out, used = [], 0
    for r in rows:
        t = tok(line(r))
        if used + t > budget:
            break
        out.append(r)
        used += t
    return out


def render(rows, title):
    return f"{title} (gists; full text: `brain show <id>`):\n" + "\n".join(line(r) for r in rows)


def log(c, rows, session, event):
    now = time.time()
    for r in rows:
        c.execute("insert or ignore into injections values (?,?,?,?,?)", (session, r["id"], tok(line(r)), now, event))
        c.execute("update memories set activation = activation + 1, last_used=? where id=?", (now, r["id"]))
    c.commit()


def hook():
    d = json.load(sys.stdin)
    event = d.get("hook_event_name", "")
    session = d.get("session_id", "")
    tp = d.get("transcript_path") or ""
    # The session's project dir decides what the harness already loaded; cwd moves when the shell cds.
    here = os.path.basename(os.path.dirname(tp)) if tp else enc(d.get("cwd") or os.getcwd())
    c = db()
    trace = {}
    if event == "SessionStart":
        do_import(c, quiet=True)
        rows, title = session_start(c, here), "brain: memories for this project"
        trace = dict(terms=[], cands=[[r["id"], 0, 0, "injected"] for r in rows], note=f"{len(rows)} rules and top memories")
    elif event == "UserPromptSubmit":
        prompt = d.get("prompt", "")
        rows, title = recall(c, prompt, here, session, trace), "brain: memories that match this message"
        if SECRET.search(prompt):
            trace = dict(terms=[], cands=trace["cands"], note="prompt looks like it holds a secret, words not kept")
    else:
        return
    if rows:
        log(c, rows, session, event)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": render(rows, title)}}))
    c.execute("insert into events(ts, session, event, project, terms, cands, note) values (?,?,?,?,?,?,?)",
              (time.time(), session, event, here, json.dumps(trace["terms"]), json.dumps(trace["cands"]), trace["note"]))
    c.execute("delete from events where id <= (select max(id) - 500 from events)")
    c.commit()
    write_live(c)


def project_dir(cwd):
    # The longest existing ~/.claude/projects dir that is this dir or a parent; else this dir's own name.
    here = enc(cwd)
    dirs = [d for d in os.listdir(PROJECTS) if here.startswith(d)]
    return max(dirs, key=len) if dirs else here


def add(c, name, kind, gist, text):
    # Memory files stay the source of truth: write one, then import it.
    name = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if SECRET.search(gist + " " + text):
        sys.exit("brain: refused, this looks like it holds a secret")
    d = os.path.join(PROJECTS, project_dir(os.getcwd()), "memory")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name + ".md")
    gist = gist.replace("\n", " ")
    with open(path, "w") as f:
        f.write(f"---\nname: {name}\ndescription: {gist}\nmetadata:\n  type: {kind}\n---\n\n{text.strip()}\n")
    do_import(c, quiet=True)
    write_live(c)
    mid = c.execute("select id from memories where source=?", (path,)).fetchone()
    print(f"brain: saved #{mid[0] if mid else '?'} {path}")


# ---------- savings ----------

def is_dale(path):
    meta = path[:-6] + ".meta.json"
    try:
        if json.load(open(meta)).get("agentType", "").startswith("dale-"):
            return True
    except (OSError, ValueError):
        pass
    with open(path, errors="ignore") as f:
        return any("dale:{" in f.readline() for _ in range(3))


def scan(c):
    """Append-only transcripts: read each file from where the last scan stopped."""
    done = dict(c.execute("select path, offset from scanned").fetchall())
    files = glob.glob(os.path.join(PROJECTS, "**/*.jsonl"), recursive=True)
    for i, path in enumerate(files):
        size = os.path.getsize(path)
        start = done.get(path, 0)
        if size <= start:
            continue
        sub = "/subagents/" in path
        cat = ("dale" if is_dale(path) else "agent") if sub else "main"
        proj = path[len(PROJECTS) + 1:].split("/")[0]
        with open(path, "rb") as f:
            f.seek(start)
            chunk = f.read()
        end = chunk.rfind(b"\n") + 1  # keep a half-written last line for the next scan
        for raw in chunk[:end].decode("utf-8", "ignore").splitlines():
            if '"usage"' in raw and '"assistant"' in raw:
                add_call(c, raw, cat, proj)
            elif not sub and '"type":"user"' in raw:
                add_prompt(c, raw, proj)
        c.execute("insert or replace into scanned values (?,?)", (path, start + end))
        if i % 50 == 0:
            c.commit()
    c.commit()


def add_call(c, raw, cat, proj):
    try:
        r = json.loads(raw)
    except ValueError:
        return
    m = r.get("message") or {}
    u = m.get("usage") if isinstance(m, dict) else None
    if r.get("type") != "assistant" or not u or not r.get("timestamp"):
        return
    key = f"{m.get('id')}:{r.get('requestId')}"
    v = (u.get("input_tokens", 0), u.get("output_tokens", 0), u.get("cache_creation_input_tokens", 0),
         u.get("cache_read_input_tokens", 0))
    c.execute("insert or ignore into calls values (?,?,?,?,?,?,?,?,?,?)",
              (key, r["timestamp"], cat, proj, r.get("sessionId"), *v, v[0] + v[2] + v[3]))
    # Top-level usage excludes the advisor's own call; it sits in iterations.
    adv = [x for x in u.get("iterations") or [] if x.get("type") == "advisor_message"]
    if adv:
        a = [sum(x.get(k, 0) for x in adv) for k in
             ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
        c.execute("insert or ignore into calls values (?,?,?,?,?,?,?,?,?,?)",
                  (key + ":adv", r["timestamp"], "advisor", proj, r.get("sessionId"), *a, a[0] + a[2] + a[3]))


def add_prompt(c, raw, proj):
    try:
        r = json.loads(raw)
    except ValueError:
        return
    text = (r.get("message") or {}).get("content")
    auto = isinstance(text, str) and text.lstrip().startswith(("<", "Continue from the handoff", "[SYSTEM"))
    real = isinstance(text, str) and not r.get("isMeta") and not auto and r.get("timestamp")
    if real:
        c.execute("insert or ignore into prompts values (?,?,?,?)", (r.get("uuid"), r["timestamp"], proj, r.get("sessionId")))


def local_day(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")


def report(c):
    w = f"inp*{WEIGHT['inp']} + out*{WEIGHT['out']} + cw*{WEIGHT['cw']} + cr*{WEIGHT['cr']}"
    days = {}
    for ts, cat, weight, ctx in c.execute(f"select ts, cat, {w}, ctx from calls"):
        d = days.setdefault(local_day(ts), dict(main=0, agent=0, dale=0, advisor=0, big=0, prompts=0, inj=0, injtok=0))
        d[cat] += weight
        if cat == "main" and ctx > 200_000:
            d["big"] += weight
    for (ts,) in c.execute("select ts from prompts"):
        days.setdefault(local_day(ts), dict(main=0, agent=0, dale=0, advisor=0, big=0, prompts=0, inj=0, injtok=0))
        days[local_day(ts)]["prompts"] += 1
    for ts, t in c.execute("select ts, tokens from injections"):
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        d = days.setdefault(day, dict(main=0, agent=0, dale=0, advisor=0, big=0, prompts=0, inj=0, injtok=0))
        d["inj"] += 1
        d["injtok"] += t
    mem = dict(c.execute("select kind, count(*) from memories group by kind").fetchall())
    return dict(goLive=GO_LIVE, generated=datetime.now().strftime("%Y-%m-%d %H:%M"), weight=WEIGHT,
                days=[dict(day=k, **v) for k, v in sorted(days.items())], memories=mem)


def write_page(name, data):
    # Pages live in ~/.brain, never in the repo: they embed memory text.
    page = open(os.path.join(os.path.dirname(os.path.realpath(__file__)), name)).read()
    out = os.path.join(DIR, name)
    with open(out, "w") as f:
        f.write(page.replace("/*DATA*/null", json.dumps(data).replace("</", "<\\/")))
    print(f"brain: wrote {out}", file=sys.stderr)
    if "--no-open" not in sys.argv:
        os.system(f"open '{out}'")


def savings(c):
    print("brain: scanning transcripts (first run reads everything, later runs only new lines)...", file=sys.stderr)
    scan(c)
    write_page("savings.html", report(c))


def short(project):
    return re.sub(r"^-Users-[^-]+-(Documents-)?(PersonalProjects-|Projects-)?", "", project) or "global"


def write_live(c):
    # map.html re-adds <script src=live.js> every second: file:// pages cannot fetch, but they can load scripts.
    uses = dict(c.execute("select memory_id, count(*) from injections group by memory_id").fetchall())
    keys = dict(c.execute("select key, id from memories").fetchall())
    def name(r):  # lesson keys are hashes: name them by their first words instead
        if r["kind"] == "lesson":
            return "-".join(re.findall(r"[a-z0-9]+", r["gist"].lower())[:4])
        return r["key"].split("/")[-1]

    nodes = [dict(id=r["id"], name=name(r), gist=r["gist"], text=r["text"],
                  kind=r["kind"], uses=uses.get(r["id"], 0), project=short(r["project"]),
                  lastUsed=r["last_used"] and r["last_used"] * 1000, updated=r["mtime"] and r["mtime"] * 1000)
             for r in c.execute("select * from memories")]
    edges = [[src, keys[dst]] for src, dst in c.execute("select src, dst from links") if dst in keys]
    events = [dict(id=r["id"], ts=r["ts"] * 1000, session=r["session"][:8], event=r["event"], project=short(r["project"]),
                   terms=json.loads(r["terms"]), cands=json.loads(r["cands"]), note=r["note"])
              for r in c.execute("select * from events order by id desc limit 150")]
    sessions = c.execute("select count(distinct session) from injections").fetchone()[0]
    data = dict(nodes=nodes, edges=edges, events=events, injections=sum(uses.values()), sessions=sessions,
                generated=time.time() * 1000)
    out = os.path.join(DIR, "live.js")
    tmp = f"{out}.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write("BRAIN_LIVE(" + json.dumps(data).replace("</", "<\\/") + ");\n")
    os.replace(tmp, out)  # atomic: the page never reads half a file


def brain_map(c):
    do_import(c, quiet=True)
    write_live(c)
    write_page("map.html", None)


# ---------- cli ----------

def main():
    a = sys.argv[1:]
    cmd = a[0] if a else "help"
    if cmd == "hook":
        try:
            hook()
        except Exception as e:  # fail open: a broken hook must never block a chat
            print(f"brain hook error: {e}", file=sys.stderr)
        return
    c = db()
    if cmd == "import":
        do_import(c)
    elif cmd == "recall":
        rows = recall(c, " ".join(a[1:]), enc(os.getcwd()))
        print(render(rows, "brain") if rows else "brain: nothing matches")
    elif cmd == "show":
        r = c.execute("select * from memories where id=?", (int(a[1]),)).fetchone()
        if not r:
            sys.exit("brain: no such memory")
        print(f"#{r['id']} {r['key']}  ({r['kind']}, from {r['source']})\n\n{r['text']}")
        for (dst,) in c.execute("select dst from links where src=?", (r["id"],)):
            m = c.execute("select id, gist from memories where key=?", (dst,)).fetchone()
            print(f"  -> #{m['id']} {m['gist']}" if m else f"  -> {dst} (missing)")
    elif cmd == "add":
        if len(a) < 5:
            sys.exit("usage: brain add <name> <kind> <gist> <text>")
        add(c, a[1], a[2], a[3], " ".join(a[4:]))
    elif cmd == "stats":
        for k, n in c.execute("select kind, count(*) from memories group by kind"):
            print(f"{k:10} {n}")
        n, t = c.execute("select count(*), coalesce(sum(tokens), 0) from injections").fetchone()
        print(f"injections {n} ({t} tokens)")
    elif cmd == "savings":
        savings(c)
    elif cmd == "map":
        brain_map(c)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
