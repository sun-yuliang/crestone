(() => {
  const key = "crestone-theme";
  const root = document.documentElement;
  function readTheme() {
    try {
      return localStorage.getItem(key) === "dark" ? "dark" : "light";
    } catch {
      return "light";
    }
  }

  // Apply the preference before loading styles, including the sign-in flow.
  root.dataset.theme = readTheme();
  document.addEventListener("DOMContentLoaded", () => {
    const button = document.getElementById("theme");
    function apply(theme) {
      root.dataset.theme = theme;
      const next = theme === "dark" ? "light" : "dark";
      button.title = button.dataset[next];
      button.setAttribute("aria-label", button.title);
    }
    apply(root.dataset.theme);
    button.addEventListener("click", () => {
      apply(root.dataset.theme === "dark" ? "light" : "dark");
      try {
        localStorage.setItem(key, root.dataset.theme);
      } catch {
        // The switch still works when the browser denies persistent storage.
      }
    });
    window.addEventListener("storage", event => {
      if (event.key === key || event.key === null) apply(readTheme());
    });
    window.addEventListener("pageshow", event => {
      if (event.persisted) apply(readTheme());
    });
  });
})();
