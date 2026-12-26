#!/usr/bin/env python3
"""pod-mail's docs (docs/*.md, README.md) as man pages and as HTML for the
admin interface's Help pages.

    mdlite.py man  OUTDIR FILE.md...    # OUTDIR/manN/NAME.N
    mdlite.py html OUTDIR FILE.md...    # OUTDIR/NAME.html (fragments) + index.json

Only the Markdown the docs use: # headings, paragraphs, "- " lists (nested
by two spaces), code indented four spaces, | tables |, and inline `code`,
**bold**, *emphasis*, [text](link) and <url>. A file names its man page in
its first line:  <!-- man: NAME SECTION one-line description -->
A link to another doc (admin.md, docs/admin.md) becomes NAME(SECTION) in a
man page and /help/NAME in HTML.

SPDX-License-Identifier: GPL-3.0-or-later
"""
import html
import json
import os
import re
import sys
import time

HEAD = re.compile(r"<!--\s*man:\s*(\S+)\s+(\d)\s+(.*?)\s*-->")


# --- blocks

def indent(line):
    return len(line) - len(line.lstrip(" "))


def parse(lines):
    """lines (no newlines) -> blocks: ("h", level, text) ("p", text)
    ("code", text) ("ul", [blocks, ...]) ("table", rows)"""
    out, i, n = [], 0, len(lines)
    prev_blank = True
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            prev_blank = True
            continue
        ind = indent(line)
        if prev_blank and ind >= 4:
            code = []
            while i < n and (not lines[i].strip() or indent(lines[i]) >= 4):
                code.append(lines[i][4:])
                i += 1
            while code and not code[-1].strip():
                code.pop()
            out.append(("code", "\n".join(code)))
            prev_blank = True
            continue
        s = line.strip()
        m = re.match(r"(#{1,4})\s+(.*)", s)
        if m and ind == 0:
            out.append(("h", len(m.group(1)), m.group(2)))
            i += 1
            prev_blank = True
            continue
        if s.startswith("|") and ind == 0:
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-+:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            out.append(("table", rows))
            prev_blank = True
            continue
        if line.startswith("- "):
            items = []
            while i < n and lines[i].startswith("- "):
                item = ["  " + lines[i][2:]]
                i += 1
                while i < n:
                    if lines[i].strip() and indent(lines[i]) >= 2:
                        item.append(lines[i])
                        i += 1
                    elif not lines[i].strip():
                        j = i
                        while j < n and not lines[j].strip():
                            j += 1
                        if j < n and indent(lines[j]) >= 2:
                            item.extend(lines[i:j])
                            i = j
                        else:
                            break
                    else:
                        break
                items.append(parse([l[2:] for l in item]))
                while i < n and not lines[i].strip() and i + 1 < n and lines[i + 1].startswith("- "):
                    i += 1
            out.append(("ul", items))
            prev_blank = False
            continue
        para = []
        while i < n and lines[i].strip() and not lines[i].startswith("- ") \
                and not re.match(r"#{1,4}\s", lines[i]) and not lines[i].strip().startswith("|"):
            para.append(lines[i].strip())
            i += 1
        out.append(("p", " ".join(para)))
        prev_blank = False
    return out


# --- inline

INLINE = re.compile(r"`([^`]+)`|\*\*(.+?)\*\*|(?<![\w*])\*([^*\s][^*]*?)\*(?![\w*])"
                    r"|\[([^\]]+)\]\(([^)\s]+)\)|<(https?://[^>\s]+)>")


def inline(text, esc, code, bold, em, link):
    out, pos = [], 0
    for m in INLINE.finditer(text):
        out.append(esc(text[pos:m.start()]))
        if m.group(1) is not None:
            out.append(code(m.group(1)))
        elif m.group(2) is not None:
            out.append(bold(inline(m.group(2), esc, code, bold, em, link)))
        elif m.group(3) is not None:
            out.append(em(inline(m.group(3), esc, code, bold, em, link)))
        elif m.group(4) is not None:
            out.append(link(m.group(4), m.group(5)))
        else:
            out.append(link(m.group(6), m.group(6)))
        pos = m.end()
    out.append(esc(text[pos:]))
    return "".join(out)


class Docs:
    def __init__(self, files):
        self.files = []
        self.names = {}         # basename.md -> (name, section, description)
        for f in files:
            text = open(f, encoding="utf-8").read()
            m = HEAD.search(text.split("\n", 1)[0])
            if not m:
                raise SystemExit(f"{f}: no <!-- man: NAME SECTION description --> first line")
            self.names[os.path.basename(f)] = m.groups()
            self.files.append((f, m.groups(), text.split("\n", 1)[1] if "\n" in text else ""))

    def target(self, url):
        base = os.path.basename(url.split("#")[0])
        if not re.match(r"[a-z]+://", url) and base in self.names:
            return self.names[base]
        return None


# --- man

def man_esc(s):
    s = s.replace("\\", "\\e").replace("-", "\\-")
    return s


def man_line(s):
    """one roff text line: no line may start with . or '"""
    return re.sub(r"(?m)^([.'])", r"\\&\1", s)


def to_man(docs, path, meta, body):
    name, sec, desc = meta

    def link(text, url):
        t = docs.target(url)
        if t:
            return f"\\fB{man_esc(t[0])}\\fR({t[1]})"
        if text == url:
            return f"\\fI{man_esc(url)}\\fR"
        return f"{inline(text, man_esc, code, bold, em, lambda a, b: man_esc(a))} <\\fI{man_esc(url)}\\fR>"

    def code(s):
        return f"\\fB{man_esc(s)}\\fR"

    def bold(s):
        return f"\\fB{s}\\fR"

    def em(s):
        return f"\\fI{s}\\fR"

    def text(s):
        return man_line(inline(s, man_esc, code, bold, em, link))

    out = ["'\\\" t",
           f'.TH {name.upper()} {sec} "{time.strftime("%Y-%m-%d", time.gmtime(os.path.getmtime(path)))}" '
           f'"pod-mail" "pod-mail manual"',
           ".SH NAME", f"{man_esc(name)} \\- {man_esc(desc)}"]

    def blocks(bs, depth=0):
        first_h1 = True
        for b in bs:
            if b[0] == "h":
                if b[1] == 1 and first_h1 and depth == 0:
                    first_h1 = False        # the title: the NAME line says it
                    continue
                out.append((".SH " if b[1] <= 2 else ".SS ") + text(b[2] if b[1] > 2 else b[2].upper()))
            elif b[0] == "p":
                out.append(".PP")
                out.append(text(b[1]))
            elif b[0] == "code":
                out.append(".PP\n.RS 4\n.nf")
                out.append(man_line(man_esc(b[1])))
                out.append(".fi\n.RE")
            elif b[0] == "table":
                # cells as text blocks (T{ T}), so that they wrap; the column with
                # the most text takes the room left
                cols = max(len(r) for r in b[1])
                width = [sum(len(r[c]) for r in b[1] if c < len(r)) for c in range(cols)]
                wide = width.index(max(width))
                out.append(".TS\nallbox;\n" + " ".join(["lb"] * cols) + "\n"
                           + " ".join("lx" if c == wide else "l" for c in range(cols)) + ".")
                for r in b[1]:
                    out.append("\t".join(f"T{{\n{text(c)}\nT}}" for c in r + [""] * (cols - len(r))))
                out.append(".TE")
            elif b[0] == "ul":
                for item in b[1]:
                    out.append(".IP \\(bu 2")
                    first = True
                    for ib in item:
                        if ib[0] == "p" and first:
                            out.append(text(ib[1]))
                        elif ib[0] == "ul":
                            out.append(".RS 2")
                            blocks([ib], depth + 1)
                            out.append(".RE")
                        elif ib[0] == "p":
                            out.append(".IP \"\" 2")
                            out.append(text(ib[1]))
                        else:
                            out.append(".RS 2")
                            blocks([ib], depth + 1)
                            out.append(".RE")
                        first = False
                out.append(".PP") if depth == 0 else None
    parsed = parse(body.split("\n"))
    rest = [b for b in parsed if not (b[0] == "h" and b[1] == 1)]
    if rest and rest[0][0] != "h":
        out.append(".SH DESCRIPTION")     # (text before the first heading)
    blocks(parsed)
    see =sorted((n, s) for (n, s, d) in docs.names.values() if n != name)
    out.append(".SH SEE ALSO")
    out.append(",\n".join(f".BR {man_esc(n)} ({s})" for n, s in see))
    return "\n".join(x for x in out if x is not None) + "\n"


# --- html

def to_html(docs, meta, body):
    def link(text, url):
        t = docs.target(url)
        href = f"/help/{t[0]}" if t else url
        label = inline(text, html.escape, code, bold, em, lambda a, b: html.escape(a))
        ext = "" if t or url.startswith("/") else ' rel="noopener noreferrer"'
        return f'<a href="{html.escape(href)}"{ext}>{label}</a>'

    def code(s):
        return f"<code>{html.escape(s)}</code>"

    def bold(s):
        return f"<b>{s}</b>"

    def em(s):
        return f"<i>{s}</i>"

    def text(s):
        return inline(s, html.escape, code, bold, em, link)

    def blocks(bs):
        out = []
        for b in bs:
            if b[0] == "h":
                slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"<[^>]+>", "", b[2]).lower()).strip("-")
                out.append(f'<h{b[1]} id="{slug}">{text(b[2])}</h{b[1]}>')
            elif b[0] == "p":
                out.append(f"<p>{text(b[1])}</p>")
            elif b[0] == "code":
                out.append(f"<pre>{html.escape(b[1])}</pre>")
            elif b[0] == "table":
                rows = b[1]
                h = "".join(f"<th>{text(c)}</th>" for c in rows[0])
                r = "".join("<tr>" + "".join(f"<td>{text(c)}</td>" for c in row) + "</tr>" for row in rows[1:])
                out.append(f"<table><tr>{h}</tr>{r}</table>")
            elif b[0] == "ul":
                out.append("<ul>" + "".join(f"<li>{blocks(item)}</li>" for item in b[1]) + "</ul>")
        return "\n".join(out)
    return blocks(parse(body.split("\n")))


def main(argv):
    if len(argv) < 4 or argv[1] not in ("man", "html"):
        raise SystemExit(__doc__)
    mode, outdir, files = argv[1], argv[2], argv[3:]
    docs = Docs(files)
    index = []
    for path, meta, body in docs.files:
        name, sec, desc = meta
        if mode == "man":
            d = os.path.join(outdir, f"man{sec}")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"{name}.{sec}"), "w", encoding="utf-8") as f:
                f.write(to_man(docs, path, meta, body))
        else:
            os.makedirs(outdir, exist_ok=True)
            with open(os.path.join(outdir, f"{name}.html"), "w", encoding="utf-8") as f:
                f.write(to_html(docs, meta, body))
            title = next((l[2:].strip() for l in body.split("\n") if l.startswith("# ")), name)
            index.append({"name": name, "section": sec, "title": title, "description": desc})
    if mode == "html":
        with open(os.path.join(outdir, "index.json"), "w", encoding="utf-8") as f:
            json.dump(index, f, indent=1)


if __name__ == "__main__":
    main(sys.argv)
