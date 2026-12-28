// Nextdoor digests ("Ponderosa Park Trending Posts": one neighbour's post,
// cut short with "... See more"). The link opened is the post's own page,
// nextdoor.com/p/CODE (the mail's other links like, share, rate the mail or
// unsubscribe, and are never opened). Read here: the post in full, who wrote
// it, when and where, its reactions and its photos, and the replies shown
// with it. Signed out, Nextdoor shows the post but not the replies (they sit
// behind a "Sign up or login" dialog, which is left alone); the text then says
// so. The starting script: when Nextdoor changes its pages and this finds too
// little, Claude writes the next one (see mailhub-expand).
async (ctx) => {
  await waitFor("[class*='Text_body'], [data-testid*='post' i]", 15000);
  await sleep(1500);
  const all = text(document.body);
  if (/(this post|this content|the page you('| a)re looking for) (is|was) (no longer available|not available|removed|deleted)|post (not found|has been removed)/i.test(all))
    return {title: "No longer on Nextdoor", author: "", text: "", comments: []};
  const loggedOut = document.body.classList.contains("logged-out") || !!$("[data-testid='header-log-in']");
  // the page's own furniture: the sign-in dialog, the header and the footer
  const furniture = el => !!el.closest("[role='dialog'], header, footer, nav, [data-testid='v2']");
  // open "See more" in posts and replies, and "View more replies" (they only show what is there)
  for (let round = 0; round < 3; round++) {
    const more = $$("button, [role='button'], span, a").filter(b => !furniture(b) && b.children.length <= 2 &&
      /^(see more|view (more|all|\d+ (more )?)?(replies|comments)|show (more )?(replies|comments)|\d+ more repl(y|ies)|more replies)$/i.test(text(b)) &&
      !b.getAttribute("href"));
    if (!more.length) break;
    for (const b of more.slice(0, 15)) b.click();
    await sleep(1200);
  }
  // the bodies of the post and of the replies, in page order
  const bodies = $$("[class*='Text_body']").filter(el => !furniture(el) && text(el) &&
    !el.parentElement.closest("[class*='Text_body']"));
  // the reactions' little pictures are "Avatar for like2", "Avatar for thank"
  const reaction = a => /^Avatar for (like|thank|agree|haha|wow|sad|angry|love|care)\d*$/i.test(a.getAttribute("aria-label"));
  // who wrote a body: the nearest "Avatar for NAME" before it in its own block
  const writer = el => {
    for (let box = el.parentElement; box && box !== document.body; box = box.parentElement) {
      const av = $$("[aria-label^='Avatar for']", box).filter(a => !reaction(a) &&
        (a.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING));
      if (av.length) return av[av.length - 1].getAttribute("aria-label").replace(/^Avatar for\s*/, "").trim();
    }
    return "";
  };
  const subj = (ctx.subject || "").replace(/\s*(—|-|\.\.\.|…)\s*$/, "").trim().toLowerCase();
  // the post: the body the subject starts (digests use its first words), else the longest of the first few
  let post = subj && bodies.find(b => text(b).toLowerCase().replace(/[^\p{L}\p{N} ]/gu, "")
    .includes(subj.replace(/[^\p{L}\p{N} ]/gu, "").slice(0, 30)));
  if (!post) post = bodies.slice(0, 3).sort((a, b) => text(b).length - text(a).length)[0];
  if (!post) return {title: document.title, author: "", text: "", comments: []};
  // its block: the smallest ancestor that also holds the author, the time and the reactions
  let block = post.parentElement;
  while (block && block !== document.body && !$("[aria-label^='Avatar for']", block)) block = block.parentElement;
  const author = writer(post);
  // when and where ("16 hr ago · San Jose, CA") and the reactions, from the block's short lines
  const meta = [];
  for (const l of text(block).split("\n").map(x => x.replace(/^[\s·]+|[\s·]+$/g, "")).filter(Boolean)) {
    if (l === author || l.length > 60 || text(post).includes(l)) continue;
    if (/\b(ago|yesterday|edited)\b|^(\w{3} \d{1,2}|\d{1,2} \w{3})/i.test(l) || /,\s*[A-Z]{2}$/.test(l))
      for (const part of l.split(/\s*·\s*/)) if (part && !meta.includes(part)) meta.push(part);
  }
  const reacts = $$("[aria-label^='Avatar for']", block).filter(reaction);
  let reactions = "";
  if (reacts.length) {
    const n = reacts[0].closest("a, div[role='button']");
    const count = n && (text(n).match(/\d[\d,]*/) || [])[0];
    if (count) reactions = `${count} reactions`;
  }
  // the replies: the other bodies after the post (not in the post's own block)
  const comments = bodies.filter(b => b !== post && (post.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING))
    .slice(0, 20).map(b => ({author: writer(b), text: text(b)}));
  // the post's photos: large pictures in its block, not avatars or the page's banner
  const images = [], seen = new Set();
  for (const im of $$("img", block)) {
    if (im.closest("[aria-label^='Avatar for'], [role='img']")) continue;
    const r = im.getBoundingClientRect();
    const w = Math.max(r.width, im.naturalWidth || 0), h = Math.max(r.height, im.naturalHeight || 0);
    const src = im.currentSrc || im.src;
    if (!src || !/^https?:/.test(src) || w < 150 || h < 150 || seen.has(src)) continue;
    seen.add(src);
    images.push({src, alt: (im.alt || "").replace(/\s+/g, " ").trim().slice(0, 200), area: w * h});
  }
  images.sort((a, b) => b.area - a.area);
  const head = [meta.join(" · "), reactions].filter(Boolean).join(" · ");
  const note = loggedOut && !comments.length ?
    "(Replies are shown only when the desktop's browser is signed in to Nextdoor.)" : "";
  const crumb = $$("nav[aria-label='Breadcrumb'] li").map(text).pop() || "";
  return {title: crumb || (ctx.subject || "").trim() || document.title, author,
          text: [head, text(post), note].filter(Boolean).join("\n\n"), comments,
          complete: text(post).length > 0 && text(post).length < 40,
          images: images.slice(0, 4).map(({src, alt}) => ({src, alt}))};
}
