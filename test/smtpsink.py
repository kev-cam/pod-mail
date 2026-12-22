#!/usr/bin/python3
# Test SMTP server: accepts every message (no authentication, no TLS) and
# keeps each as OUTDIR/<n>.eml, with the envelope in OUTDIR/<n>.env.
#   smtpsink.py OUTDIR [PORT]
import os
import socketserver
import sys

OUT = sys.argv[1]
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 2525
os.makedirs(OUT, exist_ok=True)


class H(socketserver.StreamRequestHandler):
    def say(self, s):
        self.wfile.write((s + "\r\n").encode())
        self.wfile.flush()

    def handle(self):
        self.say("220 sink ESMTP")
        frm, rcpt = "", []
        while True:
            line = self.rfile.readline()
            if not line:
                return
            cmd = line.decode("utf-8", "replace").strip()
            up = cmd.upper()
            if up.startswith("EHLO"):
                self.wfile.write(b"250-sink\r\n250-8BITMIME\r\n250 SMTPUTF8\r\n")
                self.wfile.flush()
            elif up.startswith("HELO"):
                self.say("250 sink")
            elif up.startswith("MAIL FROM:"):
                frm, rcpt = cmd[10:].strip(), []
                self.say("250 ok")
            elif up.startswith("RCPT TO:"):
                rcpt.append(cmd[8:].strip())
                self.say("250 ok")
            elif up == "DATA":
                self.say("354 go")
                data = []
                while True:
                    l = self.rfile.readline()
                    if not l or l in (b".\r\n", b".\n"):
                        break
                    data.append(l[1:] if l.startswith(b"..") else l)
                n = len([f for f in os.listdir(OUT) if f.endswith(".eml")]) + 1
                open(os.path.join(OUT, f"{n}.env"), "w").write(f"{frm}\n" + "\n".join(rcpt) + "\n")
                open(os.path.join(OUT, f"{n}.eml"), "wb").write(b"".join(data))
                self.say("250 queued")
            elif up == "QUIT":
                self.say("221 bye")
                return
            elif up in ("RSET", "NOOP"):
                self.say("250 ok")
            else:
                self.say("502 no")


socketserver.ThreadingTCPServer.allow_reuse_address = True
socketserver.ThreadingTCPServer(("0.0.0.0", PORT), H).serve_forever()
