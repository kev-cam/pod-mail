#!/usr/bin/python3
# Test stand-in for Claude Code (claude), for test/run-agent.sh and test/run-expand.sh
# (asked for a page script, it gives the next line of FAKE/scripts.jsonl). FAKE (default
# /fake) holds signed-in (present: signed in), and gets last-args and
# last-prompt. The answer depends on the message's subject:
#   Invoice ...   no reply, and a rule: subject contains "Invoice" -> no reply
#   Unsure ...    a draft
#   Bad rule ...  a reply, and a rule the hub must refuse (a 1-character value)
#   Fail ...      an error, every time
#   anything else a reply, tagged answered
import json
import os
import sys

FAKE = os.environ.get("FAKE", "/fake")
a = sys.argv[1:]
if a[:2] == ["auth", "status"]:
    on = os.path.exists(os.path.join(FAKE, "signed-in"))
    print(json.dumps({"loggedIn": on, "authMethod": "claude.ai" if on else "none",
                      **({"email": "owner@example.com", "subscriptionType": "max"} if on else {})}))
    sys.exit(0 if on else 1)
if a[:1] == ["--version"]:
    print("9.9.9 (Claude Code)")
    sys.exit(0)
prompt = sys.stdin.read()
with open(os.path.join(FAKE, "last-args"), "w") as f:
    json.dump(a, f)
with open(os.path.join(FAKE, "last-prompt"), "w") as f:
    f.write(prompt)
if "JavaScript page scripts" in " ".join(a):
    # mailhub-expand asking for a new script: the next of FAKE/scripts.jsonl
    path = os.path.join(FAKE, "scripts.jsonl")
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    if not lines:
        print(json.dumps({"type": "result", "is_error": True, "result": "no script to give (test)"}))
        sys.exit(1)
    open(path, "w").write("".join(l + "\n" for l in lines[1:]))
    print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": json.loads(lines[0])}))
    sys.exit(0)
if "Site actions you may take" in prompt:
    # an expanded message with site actions offered: comment on the first post
    # listed, and try one page that was not offered (the hub must refuse it)
    import re
    offered = re.findall(r"^- action '(\w+)' \(.*\), url (\S+)$", prompt, re.M)
    url = next(u for a, u in offered if a == "comment")
    d = {"action": "none", "reason": "the owner asked for a comment on the post",
         "site_actions": [{"action": "comment", "url": url, "text": "Good point about the physics. (test)"},
                          {"action": "comment", "url": "http://127.0.0.1:8099/post/1", "text": "Not offered."}]}
    print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": d}))
    sys.exit(0)
subject = next((l[9:] for l in prompt.splitlines() if l.startswith("Subject: ")), "")
if subject.startswith("Fail"):
    print(json.dumps({"type": "result", "is_error": True, "result": "Rate limited (test)"}))
    sys.exit(1)
if subject.startswith("Invoice"):
    d = {"action": "none", "reason": "bills are for the owner",
         "new_rule": {"name": "Invoices", "match": "all", "action": "no reply",
                      "conditions": [{"field": "subject", "op": "contains", "value": "Invoice"}]}}
elif subject.startswith("Unsure"):
    d = {"action": "draft", "reply": "Let me check and come back to you.", "reason": "needs the owner"}
elif subject.startswith("Bad rule"):
    d = {"action": "reply", "reply": "Hello.", "reason": "simple",
         "new_rule": {"name": "Everything", "match": "all", "action": "no reply",
                      "conditions": [{"field": "subject", "op": "contains", "value": "e"}]}}
else:
    d = {"action": "reply", "reply": "Thanks for asking: yes, we do.\n\nSim Guru", "reason": "a simple question",
         "tags": ["answered"]}
print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": d, "total_cost_usd": 0.01}))
