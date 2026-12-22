#!/usr/bin/python3
# Test stand-in for a social site, for test/run-expand.sh: http://127.0.0.1:8099
#   /post/1   the layout the built-in test script reads (.v2-text)
#   /post/2   a new layout (.nx-body): the script must be rewritten
#   /post/3   another new layout (.zz-body)
#   /post/4   the new layout, behind a redirect to /login until FAKE/site-signed-in exists
import http.server
import os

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


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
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
