const evidence = document.querySelector("#similarity-evidence");
if (evidence) {
  document.addEventListener("click", event => {
    const trigger = event.target.closest(".score-open");
    if (!trigger) return;
    evidence.querySelector(".evidence-body").replaceChildren(trigger.nextElementSibling.content.cloneNode(true));
    evidence.showModal();
    evidence.scrollTop = 0;
  });
  evidence.addEventListener("click", event => {
    if (event.target !== evidence) return;
    const rect = evidence.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom) evidence.close();
  });
}

async function refreshComparisons() {
  const results = document.querySelector("#comparison-results[data-pending]");
  if (!results) return;
  try {
    if (document.hidden || evidence?.open) return;
    const response = await fetch(location.href, {headers: {"X-Fragment": "1"}, signal: AbortSignal.timeout(10000)});
    if (!response.ok) return;
    const doc = new DOMParser().parseFromString(await response.text(), "text/html");
    const next = doc.querySelector("#comparison-results");
    if (next && !evidence.open && !document.hidden) {
      localize(next);
      results.replaceWith(next);
    }
  } catch {
    // Retry temporary connection failures without losing the displayed results.
  } finally {
    if (document.querySelector("#comparison-results[data-pending]")) setTimeout(refreshComparisons, 2000);
  }
}
if (document.querySelector("#comparison-results[data-pending]")) setTimeout(refreshComparisons, 2000);
