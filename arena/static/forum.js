(() => {
  const forum = document.querySelector(".forum");
  const body = forum.querySelector("#body");
  if (body) {
    const count = forum.querySelector("#body-count");
    const refresh = () => { count.textContent = body.value.length; };
    body.addEventListener("input", refresh);
    refresh();
    const palette = forum.querySelector(".emoji-palette");
    palette.hidden = false;
    palette.addEventListener("click", event => {
      const emoji = event.target.dataset.emoji;
      if (!emoji || body.value.length - body.selectionEnd + body.selectionStart + emoji.length > body.maxLength) return;
      body.setRangeText(emoji, body.selectionStart, body.selectionEnd, "end");
      body.focus();
      refresh();
    });
  }

  forum.addEventListener("click", async event => {
    const link = event.target.closest("a");
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (link.classList.contains("reply-link") || link.id === "cancel-quote") {
      // Change the reply target without reloading and discarding a draft.
      event.preventDefault();
      const form = forum.querySelector("#compose");
      const quote = form.querySelector("#quote-preview");
      quote.textContent = link.dataset.quote || "";
      quote.hidden = !link.dataset.quote;
      form.querySelector("#cancel-quote").hidden = quote.hidden;
      form.action = link.href;
      body.focus({preventScroll: true});
      form.scrollIntoView({block: "center"});
    } else if (link.classList.contains("share-post")) {
      event.preventDefault();
      try {
        await navigator.clipboard.writeText(link.href);
        link.textContent = en ? "Copied" : "已复制";
        setTimeout(() => { link.textContent = en ? "Copy link" : "复制链接"; }, 1800);
      } catch {
        window.prompt(en ? "Copy this link" : "复制此链接", link.href);
      }
    }
  });

  forum.addEventListener("submit", async event => {
    const form = event.target;
    if (!form.matches(".reactions")) return;
    event.preventDefault();
    if (form.ariaBusy === "true") return;
    form.ariaBusy = "true";
    const button = event.submitter;
    try {
      const response = await fetch(form.action, {
        method: "POST", body: new FormData(form, button), headers: {"X-Requested-With": "XMLHttpRequest"}
      });
      if (!response.ok) throw new Error(response.status);
      const updated = new DOMParser().parseFromString(await response.text(), "text/html").querySelector(".reactions");
      if (!updated) throw new Error("Missing reactions");
      form.replaceWith(updated);
      [...updated.querySelectorAll("button")].find(b => b.value === button.value)?.focus({preventScroll: true});
    } catch {
      form.ariaBusy = "false";
      window.alert(en ? "Could not update reactions. Please refresh and try again." : "表情更新失败，请刷新后重试。");
    }
  });
})();
