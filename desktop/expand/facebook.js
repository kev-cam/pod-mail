// Facebook notifications. Every link of the mail is a redirect (/nd/); the
// site's link_text picks one that only shows something ("View profile",
// "See post", "View comments": never "Confirm" or "Add friend"), and it ends
// on the page read here, whose address the hub puts with what is found:
//  - a profile (a friend suggestion, "NAME: Suggested for you"): the name and
//    the intro (lives in, from, works at, studied at, mutual friends);
//  - anything else (a post, a photo, a comment, a memory, an event): the post
//    with who wrote it, and the comments shown with it.
// The starting script: when Facebook changes its pages and this finds too
// little, Claude writes the next one (see mailhub-expand).
async (ctx) => {
  await waitFor("[role='main'] h1, [role='article'], h1", 15000);
  await sleep(1500);
  const main = $("[role='main']") || document.body;
  const all = text(main);
  if (/this content isn.t available|this page isn.t available|link you followed may be broken/i.test(all))
    return {title: "Not available on Facebook", author: "", text: "", comments: []};
  const clean = t => t.replace(/^\(\d+\+?\)\s*/, "").replace(/\s*\|\s*Facebook\s*$/, "");
  const u = new URL(location.href), p = u.pathname.replace(/\/$/, "");
  const profile = (p === "/profile.php" && !!u.searchParams.get("id")) || /^\/people\/[^/]+\/\d+$/.test(p) ||
    (/^\/[A-Za-z0-9.]+$/.test(p) &&
     !/^\/(home|watch|groups|marketplace|notifications|settings|messages|events|pages|search|memories|photo|reel)(\.php)?$/.test(p) &&
     !/^\/(permalink|story)\.php$/.test(p));

  if (profile) {
    // The person's name: the heading that is the name in the subject ("NAME: Suggested for you"),
    // else one that is not the site's own ("(20+) Facebook", the count of notifications).
    const want = ((ctx.subject || "").match(/^(.+?):\s*suggested for you/i) || [])[1] || "";
    const heads = $$("h1", main).concat($$("h1")).map(h => text(h)).filter(Boolean);
    const own = t => /^(\(\d+\+?\)\s*)?facebook$/i.test(t) || /notifications?$/i.test(t);
    const name = heads.find(t => want && t.toLowerCase().startsWith(want.toLowerCase())) ||
      heads.find(t => !own(t)) || want || clean(document.title);
    const facts = /^(lives in|from|works at|worked at|work(s|ed)? as|studie[sd]|studied at|went to|goes to|married|in a relationship|engaged|joined|followed by)\b|\bmutual friends?\b|^[\d.,]+[KM]? (friends|followers|following)\b/i;
    const lines = [];
    for (const l of all.split("\n").map(x => x.replace(/\s+/g, " ").trim())) {
      if (l && l.length < 200 && facts.test(l) && !lines.includes(l)) lines.push(l);
      if (lines.length >= 15) break;
    }
    const head = /suggested for you/i.test(ctx.subject || "") ? "Suggested for you as a friend." : "";
    return {title: name, author: "", text: [name, head, ...lines].filter(Boolean).join("\n"),
            comments: [], complete: true};
  }

  // A post (in a dialog over the page when it is a photo or a comment link).
  const scope = $("[role='dialog'] [role='article']") ? $("[role='dialog']") : main;
  const post = $$("[role='article']", scope).find(a => !/^comment by/i.test(a.getAttribute("aria-label") || "")) || scope;
  for (const b of $$("[role='button']", post).filter(b => /^see more$/i.test(text(b)))) b.click();
  await sleep(600);
  const author = text($("h2 a, h3 a, h4 a, strong a, h2, h3", post));
  const body = $$("[data-ad-preview='message'], [data-ad-comet-preview='message'], [data-ad-rendering-role='story_message']", post)
    .map(text).filter(Boolean).join("\n\n");
  let t = body;
  if (!t) {
    // no marked message: the article's own lines, up to its reactions and comments
    const lines = [];
    for (const l of text(post).split("\n").map(x => x.trim()).filter(Boolean)) {
      if (/^(like|comment|share|reply|all reactions:?|most relevant|write a comment)/i.test(l)) break;
      if (l !== author && !lines.includes(l)) lines.push(l);
    }
    t = lines.join("\n");
  }
  const comments = $$("[role='article']", scope).filter(a => /^comment by/i.test(a.getAttribute("aria-label") || ""))
    .slice(0, 20).map(c => ({
      author: (c.getAttribute("aria-label").match(/^comment by (.+?)( \d| a | an |$)/i) || [])[1] || "",
      text: $$("div[dir='auto']", c).map(text).filter(Boolean).join("\n") || text(c),
    }));
  return {title: clean(document.title) || ctx.subject || "", author, text: t, comments,
          complete: !!t && t.length < 40};
}
