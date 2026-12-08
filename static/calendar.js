// One calendar for every date on the site.
//
// A date field shows as a button with the chosen date in words. Clicking it opens the calendar in
// a small panel; choosing closes it again. Two kinds:
//   - a single date: every <input type="date"> is upgraded automatically (add data-native-date to opt out)
//   - a range: a [data-range-picker] block naming its start and end inputs
// Mouse: click a day, or for a range click the first day and then the last, or drag across.
// Touch: tap the first day, then the last. Dragging a finger scrolls the page and selects nothing.
// Keyboard: arrow keys move by a day or a week, Page Up/Down by a month, Enter or Space chooses,
// Escape closes.
(() => {
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  const WEEKDAYS = ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"];
  const WEEKDAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const parse = (value) => {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value || "")) return null;
    const [y, m, d] = value.split("-").map(Number);
    const made = new Date(y, m - 1, d);
    return made.getMonth() === m - 1 ? made : null;
  };
  const pretty = (value) => {
    const d = parse(value);
    return d ? `${MONTHS[d.getMonth()].slice(0, 3)} ${d.getDate()}, ${d.getFullYear()}` : "";
  };
  const spoken = (value) => {
    const d = parse(value);
    return d ? `${WEEKDAY_NAMES[d.getDay()]}, ${MONTHS[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}` : "";
  };
  const addDays = (value, count) => {
    const d = parse(value);
    d.setDate(d.getDate() + count);
    return iso(d);
  };
  // Calendar months back from a date. Jan 31 less one month is Dec 31; Mar 31 less one month is the
  // last day of February, not a day in March.
  const addMonths = (value, count) => {
    const d = parse(value);
    const target = new Date(d.getFullYear(), d.getMonth() + count, 1);
    const lastDay = new Date(target.getFullYear(), target.getMonth() + 1, 0).getDate();
    return iso(new Date(target.getFullYear(), target.getMonth(), Math.min(d.getDate(), lastDay)));
  };
  const daysBetween = (a, b) => Math.round((parse(b) - parse(a)) / 86400000) + 1;
  const arrow = (direction) => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", direction < 0 ? "M10 3 L5 8 L10 13" : "M6 3 L11 8 L6 13");
    svg.append(path);
    return svg;
  };

  let openPanel = null;
  const closeOpen = (returnFocus) => { if (openPanel) openPanel.close(returnFocus); };
  document.addEventListener("pointerdown", (event) => {
    if (openPanel && !openPanel.root.contains(event.target)) closeOpen(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && openPanel) { event.preventDefault(); closeOpen(true); }
  });

  // options: { root, trigger, panel, range, min, max, months, get(): {start, end}, set(start, end), placeholder }
  const build = (options) => {
    const { root, trigger, panel, range } = options;
    const min = options.min || "";
    const max = options.max || "";
    let { start, end } = options.get();
    let before = { start, end };
    let hover = "";
    let dragFrom = "";
    let focusDate = "";
    let view;

    const disabled = (value) => (min && value < min) || (max && value > max);
    const clamp = (value) => (min && value < min ? min : max && value > max ? max : value);
    const inRange = (value) => {
      const last = end || hover;
      if (!range || !start || !last) return false;
      const [a, b] = start <= last ? [start, last] : [last, start];
      return value >= a && value <= b;
    };
    const showMonthOf = (value) => {
      const d = parse(value) || new Date();
      // A range shows two months: keep the chosen day in the left one, unless that hides the last month with readings.
      view = new Date(d.getFullYear(), d.getMonth(), 1);
      if (range && options.months === 2 && max && !start) {
        const last = parse(max);
        view = new Date(last.getFullYear(), last.getMonth() - 1, 1);
      }
    };

    const label = () => {
      trigger.replaceChildren();
      const strong = document.createElement("strong");
      const note = document.createElement("span");
      if (range && start && end) {
        strong.textContent = start === end ? pretty(start) : `${pretty(start)} to ${pretty(end)}`;
        const count = daysBetween(start, end);
        note.textContent = `${count} day${count === 1 ? "" : "s"}`;
      } else if (range && start) {
        strong.textContent = `${pretty(start)} to …`;
        note.textContent = "Now choose the last day";
      } else if (!range && start) {
        strong.textContent = pretty(start);
      } else {
        strong.textContent = options.placeholder || (range ? "Choose the first and last day" : "Choose a date");
        strong.classList.add("is-empty");
      }
      trigger.append(strong);
      if (note.textContent) trigger.append(note);
      trigger.setAttribute("aria-expanded", openPanel && openPanel.root === root ? "true" : "false");
    };

    const monthGrid = (first) => {
      const wrap = document.createElement("div");
      wrap.className = "range-month";
      const title = document.createElement("p");
      title.className = "range-month-title";
      title.textContent = `${MONTHS[first.getMonth()]} ${first.getFullYear()}`;
      wrap.append(title);
      const grid = document.createElement("div");
      grid.className = "range-grid";
      WEEKDAYS.forEach((w) => {
        const head = document.createElement("span");
        head.className = "range-weekday";
        head.textContent = w;
        grid.append(head);
      });
      for (let i = 0; i < first.getDay(); i += 1) grid.append(document.createElement("span"));
      const daysInMonth = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
      for (let day = 1; day <= daysInMonth; day += 1) {
        const value = iso(new Date(first.getFullYear(), first.getMonth(), day));
        const button = document.createElement("button");
        button.type = "button";
        button.className = "range-day";
        button.textContent = String(day);
        button.dataset.date = value;
        button.setAttribute("aria-label", spoken(value));
        button.tabIndex = value === focusDate ? 0 : -1;
        if (disabled(value)) button.disabled = true;
        if (inRange(value)) button.classList.add("in-range");
        const last = end || hover;
        const chosen = range ? value === start || (start && value === last) : value === start;
        if (value === start) button.classList.add("is-start");
        if (range ? start && value === last : value === start) button.classList.add("is-end");
        button.setAttribute("aria-pressed", chosen ? "true" : "false");
        grid.append(button);
      }
      wrap.append(grid);
      return wrap;
    };

    const render = (keepFocus) => {
      panel.replaceChildren();
      const nav = document.createElement("div");
      nav.className = "range-nav";
      const step = (direction, name) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "range-step";
        button.setAttribute("aria-label", name);
        button.title = name;
        button.append(arrow(direction));
        button.addEventListener("click", () => {
          view = new Date(view.getFullYear(), view.getMonth() + direction, 1);
          focusDate = "";
          render(false);
        });
        return button;
      };
      const spacer = document.createElement("span");
      spacer.className = "range-nav-space";
      nav.append(step(-1, "Earlier month"), step(1, "Later month"), spacer);
      if (start && !options.required) {
        const clear = document.createElement("button");
        clear.type = "button";
        clear.className = "range-clear";
        clear.textContent = "Clear";
        clear.addEventListener("click", () => { start = ""; end = ""; hover = ""; before = { start, end }; commit(); render(false); });
        nav.append(clear);
      }
      const months = document.createElement("div");
      months.className = options.months === 2 ? "range-months" : "range-months is-single";
      months.append(monthGrid(view));
      if (options.months === 2) months.append(monthGrid(new Date(view.getFullYear(), view.getMonth() + 1, 1)));
      if (!focusDate || !months.querySelector(`[data-date="${focusDate}"]`)) {
        // One day is always reachable with Tab: the chosen one if it is showing, else the first open day.
        const fallback = months.querySelector(".range-day.is-start:not(:disabled)") || months.querySelector(".range-day:not(:disabled)");
        if (fallback) { fallback.tabIndex = 0; focusDate = fallback.dataset.date; }
      }
      panel.append(nav, months);
      if (keepFocus) panel.querySelector(`[data-date="${focusDate}"]`)?.focus();
    };

    const paintPreview = () => {
      panel.querySelectorAll(".range-day").forEach((button) => {
        const value = button.dataset.date;
        button.classList.toggle("in-range", inRange(value));
        button.classList.toggle("is-end", Boolean(start) && value === (end || hover));
      });
    };

    const commit = () => {
      options.set(start, end);
      label();
    };

    const choose = (value) => {
      if (!range) {
        start = value; end = "";
        commit();
        api.close(true);
        return;
      }
      if (!start || end) {
        start = value; end = ""; hover = "";
        commit();
        focusDate = value;
        render(true);
        return;
      }
      if (value < start) { end = start; start = value; } else { end = value; }
      before = { start, end };
      commit();
      api.close(true);          // A finished range closes; half a range stays open.
    };

    const api = {
      root,
      open() {
        if (openPanel && openPanel !== api) closeOpen(false);
        ({ start, end } = options.get());
        before = { start, end };
        hover = "";
        focusDate = start || "";
        showMonthOf(end || start || max || "");
        openPanel = api;
        panel.hidden = false;
        root.classList.add("is-open");
        render(false);
        // Keep the panel on the screen when the field sits near the right-hand edge.
        root.classList.remove("opens-left");
        if (panel.getBoundingClientRect().right > document.documentElement.clientWidth - 8) root.classList.add("opens-left");
        label();
        panel.querySelector(`[data-date="${focusDate}"]`)?.focus({ preventScroll: true });
      },
      close(returnFocus) {
        if (range && start && !end) { ({ start, end } = before); commit(); }      // Half a range is not a choice: put back what was there.
        panel.hidden = true;
        root.classList.remove("is-open");
        if (openPanel === api) openPanel = null;
        label();
        if (returnFocus) trigger.focus({ preventScroll: true });
      },
      refresh() { ({ start, end } = options.get()); label(); },
    };

    trigger.addEventListener("click", () => (openPanel === api ? api.close(false) : api.open()));
    panel.addEventListener("click", (event) => {
      if (dragFrom === "done") { dragFrom = ""; return; }     // The drag already chose; this is its trailing click.
      const button = event.target.closest(".range-day");
      if (!button || button.disabled) return;
      choose(button.dataset.date);
    });
    panel.addEventListener("pointerdown", (event) => {
      const button = event.target.closest(".range-day");
      if (!range || !button || button.disabled || event.pointerType !== "mouse" || (start && !end)) return;
      dragFrom = button.dataset.date;
    });
    panel.addEventListener("pointerup", (event) => {
      const button = event.target.closest(".range-day");
      const from = dragFrom;
      dragFrom = "";
      if (!range || !from || from === "done" || !button || button.disabled || button.dataset.date === from) return;
      start = from < button.dataset.date ? from : button.dataset.date;
      end = from < button.dataset.date ? button.dataset.date : from;
      hover = "";
      before = { start, end };
      commit();
      dragFrom = "done";
      setTimeout(() => { if (dragFrom === "done") dragFrom = ""; }, 0);
      api.close(true);
    });
    panel.addEventListener("mouseover", (event) => {
      const button = event.target.closest(".range-day");
      if (!range || !button) return;
      if (dragFrom && dragFrom !== "done" && (!start || end)) { start = dragFrom; end = ""; }
      if (!start || end) return;
      hover = button.dataset.date;
      paintPreview();
    });
    panel.addEventListener("mouseleave", () => {
      if (end || !hover) return;
      hover = "";
      paintPreview();
    });
    panel.addEventListener("keydown", (event) => {
      const button = event.target.closest(".range-day");
      if (!button) return;
      const moves = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };
      let target = "";
      if (event.key in moves) target = addDays(button.dataset.date, moves[event.key]);
      else if (event.key === "PageUp") target = addMonths(button.dataset.date, -1);
      else if (event.key === "PageDown") target = addMonths(button.dataset.date, 1);
      else if (event.key === "Home") target = addDays(button.dataset.date, -parse(button.dataset.date).getDay());
      else if (event.key === "End") target = addDays(button.dataset.date, 6 - parse(button.dataset.date).getDay());
      else return;
      event.preventDefault();
      target = clamp(target);
      focusDate = target;
      if (range && start && !end) hover = target;
      const showing = panel.querySelector(`[data-date="${target}"]`);
      if (!showing) {
        const d = parse(target);
        view = new Date(d.getFullYear(), d.getMonth() - (options.months === 2 && target > button.dataset.date ? 1 : 0), 1);
      }
      render(true);
    });

    panel.hidden = true;
    label();
    return api;
  };

  // --- A single date: every date input on the page ------------------------------------------
  const upgradeSingle = (input) => {
    if (input.dataset.calendarReady || input.dataset.nativeDate !== undefined || input.closest("[data-range-picker]")) return;
    input.dataset.calendarReady = "yes";
    const root = document.createElement("span");
    root.className = "date-field";
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "date-trigger";
    trigger.setAttribute("aria-haspopup", "dialog");
    const name = input.getAttribute("aria-label") || input.closest("label")?.querySelector("span")?.textContent?.trim() || "Date";
    trigger.setAttribute("aria-label", `${name}: choose a date`);
    const panel = document.createElement("div");
    panel.className = "date-panel range-calendar";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", `Choose ${name.toLowerCase()}`);
    input.insertAdjacentElement("afterend", root);
    root.append(trigger, panel);
    const required = input.required;
    input.required = false;         // A hidden required field stops the form without saying why; the check is made below.
    input.hidden = true;
    input.tabIndex = -1;
    if (input.id) { trigger.id = `${input.id}-button`; }
    const picker = build({
      root, trigger, panel, range: false, months: 1,
      min: input.min, max: input.max, required,
      get: () => ({ start: parse(input.value) ? input.value : "", end: "" }),
      set: (start) => {
        input.value = start;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));
      },
    });
    // A value put in by other code (the Guide filling in the day being looked at) shows on the button too.
    input.addEventListener("calendar:refresh", () => picker.refresh());
    input.form?.addEventListener("reset", () => setTimeout(() => picker.refresh()));
    input.form?.addEventListener("submit", (event) => {
      if (!required || input.value) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      trigger.classList.add("is-error");
      picker.open();
    }, true);
    input.addEventListener("change", () => trigger.classList.remove("is-error"));
  };

  // --- A range: two inputs, one button ---------------------------------------------------------
  const ranges = new Map();
  const upgradeRange = (block) => {
    const startInput = block.querySelector(`input[name="${block.dataset.startName}"]`);
    const endInput = block.querySelector(`input[name="${block.dataset.endName}"]`);
    const panel = block.querySelector("[data-range-calendar]");
    const summary = block.querySelector("[data-range-summary]");
    const fallback = block.querySelector("[data-range-fallback]");
    if (!startInput || !endInput || !panel) return;
    const optional = block.dataset.optional !== undefined;
    const root = document.createElement("div");
    root.className = "date-field is-range";
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "date-trigger";
    trigger.setAttribute("aria-haspopup", "dialog");
    const title = block.querySelector(".range-title")?.textContent?.trim() || "Dates";
    trigger.setAttribute("aria-label", `${title}: choose the first and last day`);
    panel.classList.add("date-panel");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", `Choose ${title.toLowerCase()}`);
    panel.before(root);
    root.append(trigger, panel);
    if (fallback) fallback.hidden = true;
    if (summary) summary.hidden = true;
    startInput.required = false;      // Checked on submit below, with a message, instead of silently by the browser.
    endInput.required = false;
    const say = (message) => {
      if (!summary) return;
      summary.textContent = message;
      summary.hidden = !message;
      summary.classList.toggle("is-error", Boolean(message));
    };
    const picker = build({
      root, trigger, panel, range: true, months: window.matchMedia("(max-width: 720px)").matches ? 1 : 2,
      min: block.dataset.min, max: block.dataset.max, required: !optional,
      get: () => ({ start: startInput.value || "", end: endInput.value || "" }),
      set: (start, end) => {
        startInput.value = start;
        endInput.value = start && end ? end : "";
        if (start && end) say("");
        block.dispatchEvent(new CustomEvent("calendar:range", { bubbles: true, detail: { start, end } }));
      },
    });
    ranges.set(block, picker);
    block.closest("form")?.addEventListener("submit", (event) => {
      if (optional || (startInput.value && endInput.value)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      say("Choose both the first and the last day for this period.");
      picker.open();
    }, true);
  };

  // --- Quick comparisons: the later period, set against the same days earlier -----------------
  const presets = (holder) => {
    const form = holder.closest("form");
    const source = form?.querySelector(`[data-range-picker][data-start-name="${holder.dataset.sourceStart}"]`);
    const target = form?.querySelector(`[data-range-picker][data-start-name="${holder.dataset.targetStart}"]`);
    if (!source || !target) return;
    const field = (block, which) => block.querySelector(`input[name="${block.dataset[which]}"]`);
    const min = target.dataset.min || "";
    const max = target.dataset.max || "";
    const note = holder.querySelector("[data-preset-note]");
    const row = holder.querySelector("[data-preset-buttons]");
    const choices = [
      ["1 week earlier", (d) => addDays(d, -7)], ["3 weeks earlier", (d) => addDays(d, -21)],
      ["1 month earlier", (d) => addMonths(d, -1)], ["6 months earlier", (d) => addMonths(d, -6)],
      ["1 year earlier", (d) => addMonths(d, -12)], ["2 years earlier", (d) => addMonths(d, -24)],
    ];
    // Further years are offered only as far back as the saved readings go.
    if (min && max) {
      const years = parse(max).getFullYear() - parse(min).getFullYear();
      for (let back = 3; back <= Math.min(years, 10); back += 1) choices.push([`${back} years earlier`, (d) => addMonths(d, -12 * back)]);
    }
    const paint = () => {
      const start = field(source, "startName").value;
      const end = field(source, "endName").value;
      row.replaceChildren();
      if (!start || !end) {
        note.textContent = "Choose the later period first. These then fill in the earlier period for you.";
        holder.classList.add("is-waiting");
        return;
      }
      holder.classList.remove("is-waiting");
      const length = daysBetween(start, end);
      let offered = 0;
      choices.forEach(([name, shift]) => {
        const from = shift(start);
        const to = addDays(from, length - 1);       // The same number of days, starting on the shifted day.
        const button = document.createElement("button");
        button.type = "button";
        button.className = "range-preset";
        button.textContent = name;
        const missing = (min && from < min) || (max && to > max);
        if (missing) {
          button.disabled = true;
          button.title = `That would be ${pretty(from)} to ${pretty(to)}. Saved readings run from ${pretty(min)} to ${pretty(max)}.`;
        } else {
          offered += 1;
          button.title = `${pretty(from)} to ${pretty(to)}`;
          button.addEventListener("click", () => {
            field(target, "startName").value = from;
            field(target, "endName").value = to;
            ranges.get(target)?.refresh();
            const summary = target.querySelector("[data-range-summary]");
            if (summary) { summary.hidden = true; summary.textContent = ""; }
            note.textContent = `Earlier period set to ${pretty(from)} to ${pretty(to)}: ${name.replace(" earlier", "")} before the later period, the same ${length} day${length === 1 ? "" : "s"} long.`;
          });
        }
        row.append(button);
      });
      note.textContent = offered
        ? `Later period is ${pretty(start)} to ${pretty(end)}. Greyed-out choices fall outside the saved readings.`
        : `Saved readings run from ${pretty(min)} to ${pretty(max)}, which is not far enough back for any of these.`;
    };
    holder.hidden = false;
    source.addEventListener("calendar:range", paint);
    paint();
  };

  const start = () => {
    document.querySelectorAll("[data-range-picker]").forEach(upgradeRange);
    document.querySelectorAll('.hew-app input[type="date"]').forEach(upgradeSingle);
    document.querySelectorAll("[data-range-presets]").forEach(presets);
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
