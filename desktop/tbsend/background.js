// Mail hub sender (pod-mail, GPLv3): sends what mailhub-tbsend hands out at
// http://127.0.0.1:8095 (the hub's send queue), one message at a time,
// through Thunderbird's own compose and send, so each goes out from the
// account's identity with that account's sign-in and is filed in its Sent
// folder as usual. A reply to a message Thunderbird has is made with
// Thunderbird's Reply, so it is threaded like one written by hand.
const BASE = "http://127.0.0.1:8095";
const IDLE_MS = 5000;
const HDR = {"X-Mailhub-Sender": "1"};

async function report(result) {
  await fetch(BASE + "/done", {method: "POST", headers: HDR, body: JSON.stringify(result)});
}

// where a send got to, kept with the job (shown if it never finishes)
async function step(job, what) {
  await fetch(BASE + "/step", {method: "POST", headers: HDR,
                               body: JSON.stringify({id: job.id, step: what})}).catch(() => {});
}

async function compose(job) {
  const details = {identityId: job.identity, plainTextBody: job.body, isPlainText: true,
                   to: job.to, subject: job.subject};
  if (job.reply_to) {
    await step(job, "looking for the message replied to");
    const found = await messenger.messages.query({headerMessageId: job.reply_to});
    const m = found && found.messages && found.messages[0];
    if (m) {
      await step(job, "opening a reply");
      return await messenger.compose.beginReply(m.id, "replyToSender", details);
    }
  }
  await step(job, "opening a new message");
  return await messenger.compose.beginNew(details);
}

async function sendOne(job) {
  const tab = await compose(job);
  await step(job, "sending");
  const res = await messenger.compose.sendMessage(tab.id, {mode: "sendNow"});
  return {headerMessageId: (res && res.headerMessageId) || null};
}

async function poll() {
  let job = null;
  try {
    const r = await fetch(BASE + "/next", {cache: "no-store", headers: HDR});
    if (r.status !== 200) return false;
    job = await r.json();
  } catch (e) {
    return false;   // mailhub-tbsend not running (yet)
  }
  try {
    const sent = await sendOne(job);
    await report({id: job.id, ok: true, sent: sent});
  } catch (e) {
    await report({id: job.id, ok: false, error: String((e && e.message) || e)}).catch(() => {});
  }
  return true;
}

async function loop() {
  for (;;) {
    let busy = false;
    try { busy = await poll(); } catch (e) { busy = false; }
    await new Promise(r => setTimeout(r, busy ? 500 : IDLE_MS));
  }
}
loop();
