// Uploading a usage file, and the page that shows it being added.
//
// Two different things are measured and never mixed up:
//   - the file travelling from this browser to the server (a real percentage, from the browser)
//   - the server reading the file and adding its readings (real counts, from the server)
// Nothing here estimates. Where no figure is known yet, none is shown.
(() => {
  const number = (value) => Number(value || 0).toLocaleString("en-US");

  // ---- Sending the file -------------------------------------------------------------------
  const wireUpload = (form) => {
    const panel = form.querySelector("[data-upload-progress]");
    const stage = form.querySelector("[data-upload-stage]");
    const detail = form.querySelector("[data-upload-detail]");
    const bar = form.querySelector("[data-upload-bar]");
    const error = form.querySelector("[data-upload-error]");
    const button = form.querySelector('button[type="submit"]');
    const input = form.querySelector('input[type="file"]');
    const maxMb = Number(form.dataset.maxMb || 0);
    let sending = false;

    const fail = (message) => {
      sending = false;
      panel.hidden = true;
      error.textContent = message;
      error.hidden = false;
      button.disabled = false;
      form.removeAttribute("aria-busy");
    };

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (sending) return;
      const file = input.files && input.files[0];
      if (!file) {
        fail("Choose a usage history file.");
        return;
      }
      if (maxMb && file.size > maxMb * 1024 * 1024) {
        fail(`This file is larger than ${maxMb} MB. Download a shorter date range from your utility and upload it in parts.`);
        return;
      }
      sending = true;
      error.hidden = true;
      button.disabled = true;
      form.setAttribute("aria-busy", "true");
      panel.hidden = false;
      stage.textContent = "Uploading file";
      detail.textContent = "";
      bar.removeAttribute("value");

      const request = new XMLHttpRequest();
      request.open("POST", form.action);
      request.setRequestHeader("Accept", "application/json");
      request.setRequestHeader("X-CSRF-Token", form.querySelector('input[name="_csrf_token"]').value);
      request.upload.addEventListener("progress", (progress) => {
        if (!progress.lengthComputable || !progress.total) return;
        const percent = Math.floor((progress.loaded / progress.total) * 100);
        bar.value = percent;
        detail.textContent = `${percent}%`;
      });
      request.upload.addEventListener("load", () => {
        bar.removeAttribute("value");
        stage.textContent = "File sent";
        detail.textContent = "Waiting for the server to confirm it.";
      });
      request.addEventListener("load", () => {
        let answer = {};
        try {
          answer = JSON.parse(request.responseText);
        } catch (parseError) {
          answer = {};
        }
        if (request.status >= 200 && request.status < 300 && answer.url) {
          window.location.assign(answer.url);
          return;
        }
        if (request.status === 413) {
          fail(`This file is larger than ${maxMb || 25} MB. Download a shorter date range from your utility and upload it in parts.`);
        } else if (request.status === 401) {
          fail("You have been signed out. Sign in again, then upload the file.");
        } else {
          fail(answer.error || "The file could not be uploaded. Please try again.");
        }
      });
      request.addEventListener("error", () => fail("The upload did not finish. Check your connection and try again."));
      request.addEventListener("abort", () => fail("The upload was stopped before it finished."));
      request.send(new FormData(form));
    });
  };

  // ---- Watching it being added --------------------------------------------------------------
  const wireJob = (root) => {
    const advanceUrl = root.dataset.advanceUrl;
    const statusUrl = root.dataset.statusUrl;
    const heading = root.querySelector("[data-import-heading]");
    const message = root.querySelector("[data-import-message]");
    const totals = root.querySelector("[data-import-totals]");
    const actions = root.querySelector("[data-import-actions]");
    const next = root.querySelectorAll("[data-import-next]");
    const hint = root.querySelector("[data-import-hint]");
    const bar = root.querySelector("[data-import-bar]");
    const step = (name) => root.querySelector(`[data-step="${name}"]`);
    const note = (name, text) => {
      const target = step(name).querySelector("[data-step-note]");
      if (target) target.textContent = text;
    };
    const mark = (name, state) => {
      const item = step(name);
      item.classList.remove("is-done", "is-current", "is-stopped");
      if (state) item.classList.add(state);
    };

    let lastChange = Date.now();
    let lastSeen = "";

    const show = (job) => {
      const seen = `${job.status}:${job.processed}`;
      if (seen !== lastSeen) {
        lastSeen = seen;
        lastChange = Date.now();
      }
      const read = job.total !== null;
      mark("reading", read ? "is-done" : job.failed ? "is-stopped" : "is-current");
      note("reading", read ? `${number(job.total)} reading${job.total === 1 ? "" : "s"} found.` : job.failed ? "Stopped." : job.status === "reading" ? "Working…" : "Waiting to start.");
      mark("adding", job.status === "succeeded" ? "is-done" : job.status === "adding" ? "is-current" : job.failed && read ? "is-stopped" : "");
      note("adding", read ? `${number(job.processed)} of ${number(job.total)} checked.` : "");
      mark("complete", job.status === "succeeded" ? "is-done" : "");
      if (read) {
        bar.max = job.total || 1;
        bar.value = job.processed;
      }
      bar.hidden = !read || job.done;
      totals.hidden = !read;
      totals.querySelector('[data-total="total"]').textContent = number(job.total);
      totals.querySelector('[data-total="added"]').textContent = number(job.added);
      totals.querySelector('[data-total="present"]').textContent = number(job.present);
      totals.querySelector('[data-total="conflicts"]').textContent = number(job.conflicts);
      totals.querySelector('[data-total-row="conflicts"]').hidden = !job.conflicts;

      let text = job.message;
      if (!job.done && job.interrupted) {
        text = `This import was interrupted. Picking it up again… ${job.message}`;
      } else if (!job.done && Date.now() - lastChange > 20000) {
        text = `${job.message} Still working. A large file can take a minute at this step.`;
      }
      message.textContent = text;
      message.classList.toggle("import-error", job.failed);
      if (job.done) {
        heading.textContent = job.failed ? "This file could not be added." : job.added ? "Your file was added." : "Nothing new in this file.";
        actions.hidden = false;
        next.forEach((item) => { item.hidden = job.failed; });
        if (hint) hint.hidden = true;
        root.dataset.done = "1";
      }
    };

    const stop = (text) => {
      message.textContent = text;
      message.classList.add("import-error");
    };

    const ask = async (url, method) => {
      const response = await fetch(url, {
        method,
        headers: { Accept: "application/json", "X-CSRF-Token": root.dataset.csrf },
        credentials: "same-origin",
      });
      if (response.status === 401) throw new Error("signed-out");
      if (response.status === 403 || response.status === 404) throw new Error("not-allowed");
      if (!response.ok) throw new Error("retry");
      return response.json();
    };

    const loop = async () => {
      while (root.dataset.done !== "1") {
        try {
          // Each call does a few seconds of work and answers with where the job is. If another
          // request is on the job at this moment, the call only reports, and this page waits.
          const job = await ask(advanceUrl || statusUrl, advanceUrl ? "POST" : "GET");
          show(job);
          if (job.done) return;
          await new Promise((resolve) => setTimeout(resolve, job.working || !advanceUrl ? 1500 : 150));
        } catch (problem) {
          if (problem.message === "signed-out") {
            stop("You have been signed out. Sign in again and come back to this page; the import carries on from where it stopped.");
            return;
          }
          if (problem.message === "not-allowed") {
            stop("This import is not available to this sign-in.");
            return;
          }
          message.textContent = "The connection dropped. Trying again…";
          await new Promise((resolve) => setTimeout(resolve, 3000));
        }
      }
    };
    loop();
  };

  const start = () => {
    document.querySelectorAll("form[data-history-upload]").forEach(wireUpload);
    document.querySelectorAll("[data-import-job]").forEach(wireJob);
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
