#!/usr/bin/python3
# Test stand-in for Claude Code (claude), for test/run-agent.sh. FAKE (default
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
