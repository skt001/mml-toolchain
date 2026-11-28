#!/usr/bin/env python3
"""build_spec.py -- Build each tool's --spec text from the English Markdown documentation.

The English documents are the source of truth; each Python file's SPEC_TEXTS block is generated.

Run these commands from the repository root:
  python3 debug/build_spec.py --show TOOL TOPIC   Print generated specification text
  python3 debug/build_spec.py --apply             Update embedded text in all four scripts
  python3 debug/build_spec.py --check             Check embedded text against the source documents
"""
import ast
import re
import sys
import unicodedata

WIDTH = 100
DOCS = {
    "mml": "doc/mml_dialect_en.md",
    "score": "doc/score_format_en.md",
}
COMMON = ("Common notation", [])
SELECT = {
    "midi2mml": {"mml": [COMMON, ("Notation produced by midi2mml", [])]},
    "score2mml": {
        "mml": [COMMON, ("Notation produced by score2mml", [])],
        "score": [
            COMMON,
            ("Score input accepted by score2mml and scoreplay", ["scoreplay input"]),
            ("Examples", []),
        ],
    },
    "mml2score": {
        "mml": [COMMON, ("Notation accepted by mml2score", []), ("Examples", [])],
        "score": [COMMON, ("Score output by mml2score", []), ("Examples", [])],
    },
    "scoreplay": {
        "score": [
            COMMON,
            ("Score input accepted by score2mml and scoreplay", []),
            ("Examples", []),
        ],
    },
}
ANCHOR = {  # Insertion point used when a generated block is missing.
    "mml2score": 'USAGE_TEXT = """Usage:',
    "score2mml": "NOTE_MIN, NOTE_MAX = 0x21, 0x7E",
    "scoreplay": 'USAGE_TEXT = r"""Usage:',
    "midi2mml": 'USAGE_TEXT = """Usage:',
}
BEGIN = "# --- spec:begin (generated from the English documentation; do not edit by hand) ---"
END = "# --- spec:end ---"
LEGACY_BEGIN = "# --- spec:begin (生成物。正本は mml_dialect_ja.md と score_format_ja.md。手で編集しない) ---"

HEAD = re.compile(r"^(#{1,3})\s+(?:\d+(?:\.\d+)*\.?\s+)?(.*?)\s*$")
TOKEN = re.compile(r"`[^`]*`|[\x21-\x5f\x61-\x7e]+|\s|.", re.S)
UNIT = re.compile(r"`[^`]*`|[\x21-\x5f\x61-\x7e]+")
NOSTART = set("、。,.)」』!?:;")


def cw(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s, w):
    return s + " " * max(0, w - cw(s))


def parse_doc(text):
    doc = {"title": "", "intro": [], "sections": []}
    target, in_code = doc["intro"], False
    for line in text.splitlines():
        if line.startswith("```"):
            in_code = not in_code
        m = None if in_code else HEAD.match(line)
        if m:
            level, title = len(m.group(1)), m.group(2)
            if level == 1:
                doc["title"], target = title, doc["intro"]
            elif level == 2:
                sec = {"title": title, "body": [], "subs": []}
                doc["sections"].append(sec)
                target = sec["body"]
            else:
                if not doc["sections"]:
                    raise SystemExit(f"build_spec: level-3 heading before any level-2 heading: {title!r}")
                sub = {"title": title, "body": []}
                doc["sections"][-1]["subs"].append(sub)
                target = sub["body"]
            continue
        target.append(line)
    return doc


def select(doc, spec):
    out = []
    for title, excl in spec:
        sec = next((s for s in doc["sections"] if s["title"] == title), None)
        if sec is None:
            raise SystemExit(f"build_spec: section not found: {title!r}")
        out.append({"title": sec["title"], "body": sec["body"], "subs": [s for s in sec["subs"] if s["title"] not in excl]})
    return out


def wrap(text, width, first, rest):
    lines, cur, curw = [], first, cw(first)
    for tok in TOKEN.findall(text):
        w = cw(tok)
        if curw + w > width and cur.strip() and tok[0] not in NOSTART:
            lines.append(cur.rstrip())
            cur, curw = rest, cw(rest)
            if tok.isspace():
                continue
        cur += tok
        curw += w
    lines.append(cur.rstrip())
    return lines


def fit(nat, minw, avail):
    if sum(nat) <= avail:
        return list(nat)
    w = list(minw)
    rest = avail - sum(w)
    while rest > 0:
        grow = [i for i in range(len(w)) if w[i] < nat[i]]
        if not grow:
            break
        add = max(1, rest // len(grow))
        for i in grow:
            d = min(add, nat[i] - w[i], rest)
            w[i] += d
            rest -= d
            if rest == 0:
                break
    return w


def render_table(rows):
    cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
    header, body = cells[0], cells[2:]
    n = len(header)
    allrows = [header] + body
    nat = [max(cw(r[c]) for r in allrows) for c in range(n)]
    minw = [max([cw(t) for r in allrows for t in UNIT.findall(r[c])] + [2]) for c in range(n)]
    widths = fit(nat, minw, WIDTH - (3 * n + 1))

    def fmt(row):
        cols = [wrap(row[c], widths[c], "", "") for c in range(n)]
        h = max(len(x) for x in cols)
        return ["| " + " | ".join(pad(cols[c][k] if k < len(cols[c]) else "", widths[c]) for c in range(n)) + " |" for k in range(h)]

    out = fmt(header)
    out.append("|" + "|".join("-" * (w + 2) for w in widths) + "|")
    for r in body:
        out += fmt(r)
    return out


def render_blocks(lines):
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            out.append("")
            i += 1
        elif line.startswith("```"):
            j, code = i + 1, []
            while j < len(lines) and not lines[j].startswith("```"):
                code.append(lines[j])
                j += 1
            out += ["  " + c if c else "" for c in code]
            i = j + 1
        elif line.startswith("|"):
            j = i
            while j < len(lines) and lines[j].startswith("|"):
                j += 1
            out += render_table(lines[i:j])
            i = j
        else:
            m = re.match(r"^(\s*)- (.*)$", line)
            if m:
                ind = "  " * (len(m.group(1)) // 2)
                out += wrap(m.group(2), WIDTH, ind + "・", ind + "  ")
            else:
                out += wrap(line, WIDTH, "", "")
            i += 1
    return out


def render(doc, sections):
    parts = [doc["title"], ""] + render_blocks(doc["intro"])
    for n, sec in enumerate(sections, 1):
        parts += ["", f"■ {n}. {sec['title']}", ""] + render_blocks(sec["body"])
        for m, sub in enumerate(sec["subs"], 1):
            parts += ["", f"▼ {n}.{m} {sub['title']}", ""] + render_blocks(sub["body"])
    text, prev = [], None
    for p in parts:  # Collapse consecutive blank lines.
        if p == "" and prev == "":
            continue
        text.append(p)
        prev = p
    out = "\n".join(text).strip("\n") + "\n"
    return out


def build(tool):
    texts = {}
    for topic, spec in SELECT[tool].items():
        doc = parse_doc(open(DOCS[topic], encoding="utf-8").read())
        texts[topic] = render(doc, select(doc, spec))
    return texts


def literal(texts):
    body = ""
    for topic, t in texts.items():
        assert '"""' not in t and not t.rstrip("\n").endswith("\\"), topic
        body += f'    "{topic}": r"""{t}""",\n'
    return f"{BEGIN}\nSPEC_TEXTS = {{\n{body}}}\n{END}\n"


def region(src):
    legacy_pair = re.search(
        re.escape(LEGACY_BEGIN) + r".*?" + re.escape(END) + r"\n\s*"
        + re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n",
        src,
        re.S,
    )
    if legacy_pair:
        return legacy_pair
    return re.search(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n", src, re.S)


def apply():
    for tool in SELECT:
        path = f"{tool}.py"
        src = open(path, encoding="utf-8").read()
        block = literal(build(tool))
        m = region(src)
        if m:
            src = src[: m.start()] + block + src[m.end():]
        else:
            assert src.count(ANCHOR[tool]) == 1, (tool, ANCHOR[tool])
            src = src.replace(ANCHOR[tool], block + "\n" + ANCHOR[tool])
        open(path, "w", encoding="utf-8", newline="").write(src)
        print(f"Updated: {path}")


def check():
    bad = 0
    for tool in SELECT:
        m = region(open(f"{tool}.py", encoding="utf-8").read())
        if not m:
            print(f"FAIL {tool}: generated block is missing")
            bad += 1
            continue
        tree = ast.parse(m.group(0).split("\n", 1)[1].rsplit(END, 1)[0])
        assign = next(n for n in tree.body if isinstance(n, ast.Assign))
        want = build(tool)
        same = ast.literal_eval(assign.value) == want
        print(("OK " if same else "FAIL ") + f"{tool}: {sorted(want)}")
        bad += 0 if same else 1
    return bad


if __name__ == "__main__":
    if sys.argv[1:2] == ["--show"]:
        sys.stdout.write(build(sys.argv[2])[sys.argv[3]])
    elif sys.argv[1:2] == ["--apply"]:
        apply()
    elif sys.argv[1:2] == ["--check"]:
        sys.exit(1 if check() else 0)
    else:
        print(__doc__)
        sys.exit(2)
