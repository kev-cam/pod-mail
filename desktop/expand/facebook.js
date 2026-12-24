// Facebook notifications. Every link of the mail is a redirect (/nd/); the
// site's link_text picks one that only shows something ("View profile",
// "See post", "View comments": never "Confirm" or "Add friend"), and it ends
// on the page read here, whose address the hub puts with what is found:
//  - a profile (a friend suggestion, "NAME: Suggested for you"): the name and
//    the intro (lives in, from, works at, studied at, mutual friends), and
//    the profile picture, cover photo and a few photos;
//  - anything else (a post, a photo, a comment, a memory, an event): the post
//    with who wrote it, its photos, and the comments shown with it.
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
  // The pictures under root that are photographs (large enough: not icons, emoji or small avatars),
  // largest first: [{src, alt}]. The profile picture is an SVG <image>, the rest <img>.
  const pictures = (root, n, first = [], skip = () => false) => {
    const found = [], seen = new Set();
    const add = (src, alt, w, h, rank) => {
      if (!src || w < 120 || h < 120) return;
      let key;
      try { const u = new URL(src, location.href); src = u.href; key = u.pathname.split("/").pop() || src; }
      catch (e) { return; }
      // one picture in two sizes has two addresses but one file name
      if (!/^https?:/.test(src) || seen.has(key)) return;
      seen.add(key);
      found.push({src, alt: (alt || "").replace(/\s+/g, " ").trim().slice(0, 200), rank, area: w * h});
    };
    for (const [el, alt] of first) {
      if (!el) continue;
      const r = el.getBoundingClientRect();
      const src = el.tagName.toLowerCase() === "image" ? (el.href && el.href.baseVal) || el.getAttribute("xlink:href")
                                                       : el.currentSrc || el.src;
      add(src, alt, Math.max(r.width, el.naturalWidth || 0), Math.max(r.height, el.naturalHeight || 0), 0);
    }
    for (const im of $$("img", root)) {
      if (skip(im)) continue;
      const r = im.getBoundingClientRect();
      add(im.currentSrc || im.src, im.alt, Math.max(r.width, im.naturalWidth || 0), Math.max(r.height, im.naturalHeight || 0), 1);
    }
    found.sort((a, b) => a.rank - b.rank || b.area - a.area);
    return found.slice(0, n).map(({src, alt}) => ({src, alt}));
  };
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
    // the profile picture and cover photo, then a few photos (the Photos card loads as the page scrolls)
    const face = $$("svg image", main).find(im => im.getBoundingClientRect().width >= 120);
    const cover = $("img[data-imgperflogname='profileCoverPhoto']", main);
    window.scrollBy(0, 1400);
    await sleep(1500);
    window.scrollTo(0, 0);
    const images = pictures(main, 6, [[face, `${name}: profile picture`], [cover, `${name}: cover photo`]]);
    return {title: name, author: "", text: [name, head, ...lines].filter(Boolean).join("\n"),
            comments: [], complete: true, images};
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
  // the post's own photos (not those in its comments)
  const images = pictures(post, 4, [], im => !!im.closest("[aria-label^='Comment by'], [aria-label^='comment by']"));
  return {title: clean(document.title) || ctx.subject || "", author, text: t, comments,
          complete: !!t && t.length < 40, images};
}
