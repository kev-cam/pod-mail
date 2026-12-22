// LinkedIn: a post (feed/update, posts), an article (pulse), an event or a
// message thread. The starting script: when LinkedIn changes its pages and
// this finds too little, Claude writes the next one (see mailhub-expand).
async (ctx) => {
  await waitFor("main", 10000);
  const out = {title: document.title.replace(/\s*\|\s*LinkedIn\s*$/, ""), author: "", text: "", comments: []};
  const path = location.pathname;
  if (/\/messaging\//.test(path)) {
    await waitFor(".msg-s-message-list, .msg-s-event-listitem", 10000);
    out.text = $$(".msg-s-event-listitem").slice(-10).map(m => {
      const who = text($(".msg-s-message-group__name", m));
      const body = text($(".msg-s-event-listitem__body", m));
      return body ? (who ? who + ": " : "") + body : "";
    }).filter(Boolean).join("\n\n");
    out.complete = true;   // a message thread may be one short message
    return out;
  }
  if (/\/(pulse|events)\//.test(path)) {
    out.author = text($(".article-main__author, .publisher-author-card h3, [data-test-id='article-author']"));
    out.text = text($("article") || $("main"));
    return out;
  }
  const post = await waitFor(".feed-shared-update-v2, [data-urn^='urn:li:activity'], [data-id^='urn:li:activity']", 15000);
  if (!post) return out;
  for (const b of $$("button.feed-shared-inline-show-more-text__see-more-less-toggle, button[aria-label*='see more' i]", post)) b.click();
  await sleep(500);
  out.author = text($(".update-components-actor__title span[aria-hidden='true'], .update-components-actor__name", post));
  out.text = text($(".update-components-text, .feed-shared-update-v2__description, .feed-shared-text", post));
  const more = $("button.comments-comments-list__load-more-comments-button", post);
  if (more) { more.click(); await sleep(1500); }
  // "Most relevant" (the default) can show none of a post's comments; "Most
  // recent" shows them all. Only the view changes.
  const comment = "article.comments-comment-entity, article.comments-comment-item";
  const sort = $(".comments-sort-order-toggle__trigger", post);
  if (sort && !$(comment, post)) {
    sort.click(); await sleep(800);
    const recent = $$("[role='option'], li", $(".comments-sort-order-toggle__content", post) || post)
      .find(o => /^most recent/i.test((o.textContent || "").trim()));
    if (recent) { recent.click(); await waitFor(comment, 5000); }
  }
  out.comments = $$(comment, post).slice(0, 20).map(c => ({
    author: text($(".comments-comment-meta__description-title, .comments-post-meta__name-text", c)),
    text: text($(".comments-comment-item__main-content, .update-components-text", c)),
  }));
  return out;
}
