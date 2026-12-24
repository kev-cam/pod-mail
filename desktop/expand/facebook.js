// Facebook: a friend suggestion ("NAME: Suggested for you"). Its "View
// profile" link is a redirect; it ends on the person's own page, whose
// address the hub puts with what is read here: the name and the intro (lives
// in, from, works at, studied at, mutual friends). The starting script: when
// Facebook changes its pages and this finds too little, Claude writes the
// next one (see mailhub-expand).
async (ctx) => {
  await waitFor("[role='main'] h1, h1", 15000);
  await sleep(1500);
  const main = $("[role='main']") || document.body;
  const all = text(main);
  if (/this content isn.t available|this page isn.t available|link you followed may be broken/i.test(all))
    return {title: "The profile is not available", author: "", text: "", comments: []};
  // The person's name: the heading that is the name in the subject ("NAME: Suggested for you"),
  // else one that is not the site's own ("(20+) Facebook", the count of notifications).
  const want = ((ctx.subject || "").match(/^(.+?):\s*suggested for you/i) || [])[1] || "";
  const heads = $$("h1", main).concat($$("h1")).map(h => text(h)).filter(Boolean);
  const own = t => /^(\(\d+\+?\)\s*)?facebook$/i.test(t) || /notifications?$/i.test(t);
  const name = heads.find(t => want && t.toLowerCase().startsWith(want.toLowerCase())) ||
    heads.find(t => !own(t)) || want ||
    document.title.replace(/^\(\d+\+?\)\s*/, "").replace(/\s*\|\s*Facebook\s*$/, "");
  const facts = /^(lives in|from|works at|worked at|work(s|ed)? as|studie[sd]|studied at|went to|goes to|married|in a relationship|engaged|joined|followed by)\b|\bmutual friends?\b|^[\d.,]+[KM]? (friends|followers|following)\b/i;
  const lines = [];
  for (const l of all.split("\n").map(x => x.replace(/\s+/g, " ").trim())) {
    if (l && l.length < 200 && facts.test(l) && !lines.includes(l)) lines.push(l);
    if (lines.length >= 15) break;
  }
  const head = ctx.subject && /suggested for you/i.test(ctx.subject) ? "Suggested for you as a friend." : "";
  return {title: name, author: "",
          text: [name, head, ...lines].filter(Boolean).join("\n"),
          comments: [], complete: true};
}
