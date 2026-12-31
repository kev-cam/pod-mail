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
# With a job register in the prompt (test/run-jobs.sh): see there.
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
if "The approver's answer:" in prompt:
    # an answer to a request for approval (test/run-approval.sh): by the first word of the answer's text
    import datetime
    import re
    items = [int(x) for x in re.findall(r"^Item (\d+):", prompt, re.M)]
    msg = prompt.split("<message>", 1)[1]
    words = msg.split("\n\n", 1)[1].strip().lower()
    now = re.search(r"The current time: \w+ (\d{4}-\d\d-\d\d) (\d\d:\d\d)", prompt)
    midnight = (datetime.date.fromisoformat(now.group(1)) + datetime.timedelta(days=1)).isoformat() + " 00:00"
    if words.startswith("yes") or ("the approver changed this text" in prompt and not words.startswith(("no", "wait"))):
        ds, ans = [{"n": i, "do": "post"} for i in items], "Doing it now."
    elif words.startswith("post it at midnight"):
        ds, ans = [{"n": i, "do": "schedule", "at": midnight} for i in items], "At midnight, then."
    elif words.startswith("change"):
        ds, ans = [{"n": items[0], "do": "post", "text": "Changed as asked. (test)"}], "Changed and done."
    elif words.startswith("no"):
        ds, ans = [{"n": i, "do": "discard"} for i in items], "Dropped."
    else:
        ds, ans = [{"n": i, "do": "wait"} for i in items], "I could not tell what you want done."
    d = {"decisions": ds, "answer": ans, "reason": f"the approver said {words[:20]!r}"}
    print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": d}))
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
if "The job register" in prompt:
    # test/run-jobs.sh: a job offer ("Job: TITLE at PLACE"), a relocation ("Relocate: ..."), or an alert
    import re
    reg = [json.loads(l) for l in prompt.split("The job register", 1)[1].split("\n\n", 1)[0].splitlines()[1:]
           if l.startswith("{")]
    body = prompt.split("<message>", 1)[1]
    if subject.startswith("Relocate:"):
        d = {"action": "none", "reason": "needs relocating, no consultancy angle", "file_to": "Trash",
             "job": {"same_as": "", "title": subject[9:].strip(), "relocation": True}}
    elif subject.startswith("Job:"):
        title = subject[4:].split(" at ")[0].strip()
        same = next((j["id"] for j in reg if j.get("title") == title), "")
        rate = (re.search(r"Rate: (.+)", body) or [None, ""])[1].strip()
        jid = (re.search(r"Job ID: (\S+)", body) or [None, ""])[1].strip()
        job = {"same_as": same, "title": title, "client": "Example Chips" if jid else "",
               "location": "Santa Clara, CA", "rate": rate, "job_id": jid,
               "agency": re.search(r"^From: .*@([^>]+)>", prompt, re.M).group(1)}
        if rate and jid:
            d = {"action": "none", "reason": "rate, id and client given: for the owner", "tags": ["job-serious"],
                 "job": job}
        else:
            d = {"action": "reply", "reason": "no rate or job id",
                 "reply": "Thanks. Before anything else: the rate, the end client and the client's job id, please."
                          + (" Another agency sent this job already." if same else "") + "\n\nKevin",
                 "job": job}
    else:
        d = {"action": "none", "reason": "a job alert", "file_to": "Jobs/Alerts", "tags": ["job-alert"]}
    print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": d}))
    sys.exit(0)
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
