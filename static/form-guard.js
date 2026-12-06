// One submission per click.
//
// Every POST form gets a random id. A second click while the first request is on its way is
// stopped here, and if one still gets through (or the browser re-sends the request), the server
// recognises the id and answers with the first result instead of doing the work twice.
// The buttons show "Working…" while the request is pending and come back if the page is restored
// or the request does not finish.
(() => {
  const FIELD = "_submit_id";
  const RESTORE_AFTER_MS = 20000;

  const newId = () => {
    const bytes = new Uint8Array(18);
    (window.crypto || window.msCrypto).getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  };

  const isPost = (form) => (form.getAttribute("method") || "").toLowerCase() === "post";

  const stamp = (form) => {
    if (!isPost(form) || form.hasAttribute("data-no-submit-guard")) return;
    let field = form.querySelector(`input[name="${FIELD}"]`);
    if (!field) {
      field = document.createElement("input");
      field.type = "hidden";
      field.name = FIELD;
      form.appendChild(field);
    }
    field.value = newId();
  };

  const buttonsOf = (form) => Array.from(form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]'));

  const restore = (form) => {
    if (form.dataset.submitting !== "1") return;
    delete form.dataset.submitting;
    form.removeAttribute("aria-busy");
    buttonsOf(form).forEach((button) => {
      button.disabled = button.dataset.guardWasDisabled === "1";
      delete button.dataset.guardWasDisabled;
      if (button.dataset.guardLabel !== undefined) {
        if (button.tagName === "INPUT") button.value = button.dataset.guardLabel;
        else button.innerHTML = button.dataset.guardLabel;
        delete button.dataset.guardLabel;
      }
    });
  };

  const lock = (form, submitter) => {
    form.dataset.submitting = "1";
    form.setAttribute("aria-busy", "true");
    const buttons = buttonsOf(form);
    buttons.forEach((button) => { button.dataset.guardWasDisabled = button.disabled ? "1" : "0"; });
    const active = submitter && buttons.includes(submitter) ? submitter : buttons.find((button) => !button.disabled);
    if (active) {
      if (active.tagName === "INPUT") {
        active.dataset.guardLabel = active.value;
        active.value = "Working…";
      } else {
        active.dataset.guardLabel = active.innerHTML;
        active.textContent = "Working…";
      }
    }
    // Disabling right away would drop the clicked button's own name and action from the request.
    window.setTimeout(() => buttons.forEach((button) => { button.disabled = true; }), 0);
    window.setTimeout(() => restore(form), RESTORE_AFTER_MS);
  };

  document.querySelectorAll("form").forEach(stamp);

  // Registered on the document so it runs after each form's own submit handlers (validation,
  // confirmations). If one of those cancelled the submit, nothing is locked.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !isPost(form) || form.hasAttribute("data-no-submit-guard")) return;
    if (event.defaultPrevented) return;
    if (form.dataset.submitting === "1") {
      event.preventDefault();
      return;
    }
    if (form.target && form.target !== "_self") return;
    if (!form.querySelector(`input[name="${FIELD}"]`)) stamp(form);
    lock(form, event.submitter);
  });

  // Back/forward restores the page as it was left: give it working buttons and fresh ids, so
  // submitting again from here is a new, deliberate submission.
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    document.querySelectorAll("form").forEach((form) => {
      restore(form);
      stamp(form);
    });
  });
})();
