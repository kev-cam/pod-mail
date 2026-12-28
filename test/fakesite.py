#!/usr/bin/python3
# Test stand-in for a social site, for test/run-expand.sh: http://127.0.0.1:8099
#   /post/1   the layout the built-in test script reads (.v2-text)
#   /post/2   a new layout (.nx-body): the script must be rewritten
#   /post/3   another new layout (.zz-body)
#   /post/4   the new layout, behind a redirect to /login until FAKE/site-signed-in exists
#   /thread/1 a message thread (chat.test's layout): the owner shares /post/5 and asks for a comment
#   /post/5   a post with a comment box; what is posted (from it or from the thread's reply box)
#             is appended to FAKE/posted.jsonl and shown on the page
import http.server
import json
import struct
import urllib.parse
import os
import zlib

FAKE = os.environ.get("FAKE", "/fake")
LONG = "This is the post text, long enough to count as a real post on this made-up site."
PAGES = {
    "1": f'<main><article class="v2-post"><span class="who">Pat Poster</span><div class="v2-text">{LONG}</div>'
         '<ul><li class="cmt"><b>Lee</b><p>Nice one, Pat.</p></li></ul></article></main>',
    "2": f'<main><section class="nx-card" data-urn="post:2"><h4 class="nx-actor">Quinn</h4>'
         f'<p class="nx-body">{LONG} (two)</p></section></main>',
    "3": f'<main><div class="zz-wrap"><div class="zz-body">{LONG} (three)</div></div></main>',
    "4": f'<main><section class="nx-card"><h4 class="nx-actor">Sam</h4><p class="nx-body">{LONG} (four)</p></section></main>',
}


def png(w, h, rgb):
    """A plain one-colour PNG, w x h."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    rows = b"".join(b"\0" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


# the pictures on the made-up profile and post: a face, a photo, a post's photo, an icon (too small to keep),
# and one that moves elsewhere (never followed)
IMAGES = {"face.png": png(168, 168, (200, 120, 90)), "photo1.png": png(200, 150, (60, 140, 200)),
          "post77.png": png(300, 200, (90, 180, 90)), "icon.png": png(16, 16, (0, 0, 0)),
          "hood1.png": png(320, 240, (180, 150, 60))}


def posted(where):
    try:
        lines = open(os.path.join(FAKE, "posted.jsonl")).read().splitlines()
    except FileNotFoundError:
        return ""
    return "".join(f'<li class="c-item">{json.loads(l)["text"]}</li>' for l in lines if json.loads(l)["where"] == where)


# The site's own page script: a box (contenteditable) and a button that posts it to /posted
def box(where, cls):
    return (f'<div class="{cls}"><div class="{cls}-box" contenteditable="true"></div>'
            f'<button class="{cls}-send" onclick="fetch(\'/posted\', {{method: \'POST\', body: JSON.stringify('
            f'{{where: \'{where}\', text: this.previousElementSibling.innerText}})}}).then(() => location.reload())">'
            'Post</button></div>')


class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/posted":
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            with open(os.path.join(FAKE, "posted.jsonl"), "a") as f:
                f.write(json.dumps({"where": d["where"], "text": d["text"]}) + "\n")
            self.send_response(204)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/thread/1":
            return self.page('<main><ul class="msgs"><li class="m"><a class="who" href="http://127.0.0.1:8099/in/owner">'
                             'Kim Owner</a><p class="body">Comment on this.</p>'
                             '<a class="card" href="http://127.0.0.1:8099/post/5?from=msg">A post</a></li>'
                             f'{posted("thread")}</ul>{box("thread", "reply")}</main>', "Messaging | Chat")
        if path == "/post/5":
            return self.page(f'<main><article class="p5"><span class="author">Pat Poster</span><div class="p5-text">{LONG}'
                             f' (five)</div><ul class="cmts">{posted("post5")}</ul>{box("post5", "cbox")}</article></main>',
                             "Post 5 | Chat")
        if path.startswith("/comm/") or path == "/thread/9":
            # as LinkedIn: a notification's tracking link, or a thread gone, ends on the home feed
            self.send_response(302)
            self.send_header("Location", "/home")
            self.end_headers()
            return
        if path == "/nd/":
            # as Facebook: every link of a notification is this redirect; where it ends depends on the query
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("t", [""])[0]
            if q == "c":           # a link that acts ("Confirm request"): it must never be opened
                open(os.path.join(FAKE, "confirmed"), "w").close()
            self.send_response(302)
            self.send_header("Location", {"p": "/huimin.z?ref=notif&trk=1", "s": "/pat.poster/posts/77?comment_id=9&notif_t=x"}
                             .get(q, "/home"))
            self.end_headers()
            return
        if path.startswith("/img/"):
            name = path[5:]
            if name == "moved.png":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:8099/img/photo1.png?moved")
                self.end_headers()
                return
            if name not in IMAGES:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(IMAGES[name])))
            self.end_headers()
            self.wfile.write(IMAGES[name])
            return
        if path.startswith("/like_post/") or path.startswith("/share_post/"):
            # as Nextdoor: a digest's Like and Share links act; they must never be opened
            open(os.path.join(FAKE, "liked"), "w").close()
            self.send_response(302)
            self.send_header("Location", "/home")
            self.end_headers()
            return
        if path == "/p/Hd7Kq2":
            # as Nextdoor: the post's own page (signed in: the replies under it)
            return self.page('<nav aria-label="Breadcrumb"><ol><li>United States</li><li>Hood City</li>'
                             '<li>Lost cat on Elm Street</li></ol></nav><div><div><div><div role="img" aria-label="Avatar'
                             ' for Dana B.">D</div><span class="Text_detailTitle__1c">Dana B.</span><div>2 hr ago</div>'
                             '<span>·</span><span>Hood City, CA</span></div><span class="Text_body__1cj4">Lost cat on'
                             ' Elm Street. Our grey tabby Milo slipped out last night near Elm and 5th; he is shy but'
                             ' friendly. Please call if you see him.</span><picture><img src="/img/hood1.png?x_size=10"'
                             ' alt="Our cat"></picture><a href="/like_post/1/"><div role="img" aria-label="Avatar for'
                             ' like2"><img src="/img/icon.png"></div><span>12</span></a></div><div class="replies"><div>'
                             '<div role="img" aria-label="Avatar for Lee N.">L</div><span>Lee N.</span><span'
                             ' class="Text_body__1cj4">I saw a grey cat near the park this morning.</span></div></div>'
                             '</div><footer><span class="Text_body__1cj4">© Hood 2026</span></footer>',
                             "Lost cat on Elm Street | Hood")
        if path == "/pat.poster/posts/77":
            return self.page('<div role="main"><div role="article" aria-label="Post"><h3><a href="/pat.poster">Pat Poster</a>'
                             '</h3><div data-ad-preview="message">Our team won the regional final, thanks to everyone'
                             ' who came out to cheer on a cold night.</div><img src="/img/post77.png" alt="The team"><span>Like</span><span>Comment</span>'
                             '<div role="article" aria-label="Comment by Lee Friend 2 hours ago"><span>Lee Friend</span>'
                             '<div dir="auto">Congratulations, well deserved!</div></div></div></div>',
                             "Pat Poster - Our team won | Friends")
        if path == "/huimin.z":
            return self.page('<div role="banner">Friends</div><div role="main"><h1>(20+) Friends</h1><h1>Huimin Zhang</h1>'
                             '<div><span>Intro</span><ul><li>Lives in San Diego, California</li>'
                             '<li>Studied at Example University</li><li>12 mutual friends</li></ul></div>'
                             '<svg width="168" height="168"><image href="/img/face.png" width="168" height="168"/></svg>'
                             '<div>Photos</div><img src="/img/photo1.png" alt="At the beach"><img src="/img/icon.png">'
                             '<img src="/img/moved.png" width="150" height="150" alt="Moved">'
                             '<div>Posts</div><div>Nothing to see here</div></div>', "Huimin Zhang | Friends")
        if path == "/home":
            return self.page(f'<main><article class="p5"><span class="author">Someone Else</span><div class="p5-text">'
                             f'{LONG} (the feed)</div></article></main>', "Feed | Chat")
        if path == "/login":
            return self.page("<main><form><input name=u><button>Sign in</button></form></main>", "Sign in")
        n = path.rsplit("/", 1)[-1]
        if path.startswith("/post/") and n in PAGES:
            if n == "4" and not os.path.exists(os.path.join(FAKE, "site-signed-in")):
                self.send_response(302)
                self.send_header("Location", "/login?next=/post/4")
                self.end_headers()
                return
            return self.page(PAGES[n], f"Post {n} | Social")
        self.send_response(404)
        self.end_headers()

    def page(self, body, title):
        data = f"<!doctype html><html><head><title>{title}</title></head><body>{body}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", 8099), H).serve_forever()
