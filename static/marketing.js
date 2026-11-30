(function () {
  const header = document.querySelector("[data-hew-header]");
  const toggle = document.querySelector("[data-hew-menu-toggle]");
  if (header && toggle) {
    toggle.addEventListener("click", () => {
      const open = header.classList.toggle("is-open");
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      toggle.setAttribute("aria-label", open ? "Close menu" : "Open menu");
    });
  }
  // Close the Resources menu when clicking elsewhere.
  document.addEventListener("click", (event) => {
    document.querySelectorAll(".hew-nav details[open]").forEach((menu) => {
      if (!menu.contains(event.target)) {
        menu.removeAttribute("open");
      }
    });
  });
})();

(() => {
  // Share kit: copy a link, post or HTML snippet with one click.
  document.querySelectorAll("[data-copy]").forEach((button) => {
    const source = document.querySelector(`[data-copy-source="${button.dataset.copy}"]`);
    if (!source) return;
    const label = button.innerHTML;
    button.addEventListener("click", async () => {
      const text = "value" in source && source.tagName === "TEXTAREA" ? source.value : source.textContent.trim();
      try {
        await navigator.clipboard.writeText(text);
      } catch (error) {
        if (source.tagName === "TEXTAREA") { source.focus(); source.select(); }
        return;
      }
      button.textContent = "Copied";
      setTimeout(() => { button.innerHTML = label; }, 1800);
    });
  });
})();
