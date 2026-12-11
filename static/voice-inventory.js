(() => {
  const root = document.getElementById("voice-inventory");
  if (!root) return;

  const startButton = root.querySelector("[data-voice-start]");
  const stopButton = root.querySelector("[data-voice-stop]");
  const status = root.querySelector("[data-voice-status]");
  const transcript = root.querySelector("[data-voice-transcript]");
  const proposalsForm = root.querySelector("[data-voice-proposals]");
  const itemsBox = root.querySelector("[data-voice-items]");
  const saveStatus = root.querySelector("[data-voice-save-status]");
  const typeForm = root.querySelector("[data-voice-type]");
  const csrf = root.dataset.csrf || "";

  let socket = null;
  let micStream = null;
  let captureContext = null;
  let playbackContext = null;
  let playbackTime = 0;
  let playing = [];
  let lastLine = null;
  let appliances = [];

  const setStatus = (text) => { status.textContent = text; };

  const addLine = (role, text) => {
    if (!text) return;
    if (lastLine && lastLine.dataset.role === role) {
      lastLine.querySelector("p").textContent += ` ${text}`;
    } else {
      const line = document.createElement("div");
      line.className = `voice-line is-${role}`;
      line.dataset.role = role;
      const who = document.createElement("span");
      who.textContent = role === "user" ? "You" : "Guide";
      const body = document.createElement("p");
      body.textContent = text;
      line.append(who, body);
      transcript.append(line);
      lastLine = line;
    }
    transcript.scrollTop = transcript.scrollHeight;
  };

  const field = (labelText, input) => {
    const label = document.createElement("label");
    const span = document.createElement("span");
    span.textContent = labelText;
    label.append(span, input);
    return label;
  };

  const addProposal = (item) => {
    proposalsForm.hidden = false;
    const card = document.createElement("fieldset");
    card.className = "voice-item";
    const keep = document.createElement("input");
    keep.type = "checkbox";
    keep.checked = true;
    keep.dataset.field = "keep";
    keep.setAttribute("aria-label", `Save ${item.label}`);
    const name = document.createElement("select");
    name.required = true; name.dataset.field = "label";
    const placeholder = document.createElement("option");
    placeholder.value = ""; placeholder.textContent = "Choose an appliance";
    name.append(placeholder);
    (appliances.length ? appliances : [item.label]).forEach((label) => {
      const option = document.createElement("option");
      option.value = label; option.textContent = label;
      if (label === item.label) option.selected = true;
      name.append(option);
    });
    const quantity = document.createElement("input");
    quantity.type = "number"; quantity.min = "1"; quantity.max = "1000"; quantity.step = "1"; quantity.required = true; quantity.value = item.quantity; quantity.dataset.field = "quantity";
    const watts = document.createElement("input");
    watts.type = "number"; watts.min = "1"; watts.max = "1000000"; watts.step = "1"; watts.required = true; watts.value = item.watts_each; watts.dataset.field = "watts_each";
    const always = document.createElement("input");
    always.type = "checkbox"; always.checked = Boolean(item.always_on); always.dataset.field = "always_on";
    // How an item runs is asked on the equipment list once it is saved (hours, loads, or not in use),
    // so there is no "runs all the time" tick here. The value is still sent, unseen, for older servers.
    always.hidden = true;
    const meta = document.createElement("p");
    meta.className = "voice-item-meta";
    const source = { from_label: "From the label", customer_said: "You said", typical_estimate: "Typical estimate" }[item.confidence] || "Estimate";
    meta.textContent = [item.room, source, item.notes].filter(Boolean).join(" · ");
    card.dataset.notes = [item.room, item.notes].filter(Boolean).join(". ").slice(0, 1000);
    card.append(keep, field("Item", name), field("How many", quantity), field("Watts each", watts), always, meta);
    itemsBox.append(card);
  };

  const stopPlayback = () => {
    playing.forEach((source) => { try { source.stop(); } catch (error) { /* already stopped */ } });
    playing = [];
    if (playbackContext) playbackTime = playbackContext.currentTime;
  };

  const playChunk = (base64) => {
    if (!playbackContext) return;
    const bytes = Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
    const samples = new Int16Array(bytes.buffer, 0, Math.floor(bytes.length / 2));
    if (!samples.length) return;
    const buffer = playbackContext.createBuffer(1, samples.length, 24000);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < samples.length; i += 1) channel[i] = samples[i] / 0x8000;
    const source = playbackContext.createBufferSource();
    source.buffer = buffer;
    source.connect(playbackContext.destination);
    const startAt = Math.max(playbackContext.currentTime + 0.02, playbackTime);
    source.start(startAt);
    playbackTime = startAt + buffer.duration;
    playing.push(source);
    source.onended = () => { playing = playing.filter((s) => s !== source); };
  };

  const cleanup = () => {
    micStream?.getTracks().forEach((track) => track.stop());
    micStream = null;
    captureContext?.close();
    captureContext = null;
    socket = null;
    startButton.hidden = false;
    startButton.disabled = false;
    stopButton.hidden = true;
    typeForm.hidden = true;
  };

  const start = async () => {
    startButton.disabled = true;
    setStatus("Getting ready…");
    let session;
    try {
      const response = await fetch(root.dataset.sessionUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ account_number: root.dataset.accountNumber }),
      });
      session = await response.json();
      if (!response.ok) throw new Error(session.error || "Voice inventory isn't available right now.");
      appliances = Array.isArray(session.appliances) ? session.appliances : [];
    } catch (error) {
      setStatus(error.message || "Voice inventory isn't available right now.");
      startButton.disabled = false;
      return;
    }
    try {
      micStream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    } catch (error) {
      setStatus("The microphone is blocked. Allow it in your browser's site settings, then try again.");
      startButton.disabled = false;
      return;
    }
    captureContext = new AudioContext();
    playbackContext = playbackContext || new AudioContext();
    await playbackContext.resume();
    await captureContext.audioWorklet.addModule(root.dataset.workletUrl);
    const capture = new AudioWorkletNode(captureContext, "voice-capture");
    captureContext.createMediaStreamSource(micStream).connect(capture);

    const url = new URL(session.url);
    url.searchParams.set("token", session.token);
    socket = new WebSocket(url);
    socket.binaryType = "arraybuffer";
    capture.port.onmessage = (event) => {
      if (socket && socket.readyState === WebSocket.OPEN) socket.send(event.data);
    };
    socket.onopen = () => {
      socket.send(JSON.stringify({ type: "start", inventory: session.inventory || [] }));
      setStatus("Connecting…");
    };
    socket.onmessage = (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch (error) { return; }
      if (message.type === "ready") {
        setStatus("Listening. Talk naturally and walk room to room.");
        startButton.hidden = true;
        stopButton.hidden = false;
        typeForm.hidden = false;
      } else if (message.type === "transcript") {
        addLine(message.role, message.text);
      } else if (message.type === "audio") {
        playChunk(message.data);
      } else if (message.type === "interrupt") {
        stopPlayback();
      } else if (message.type === "proposal") {
        addProposal(message.item);
      } else if (message.type === "status" || message.type === "error") {
        setStatus(message.message);
      } else if (message.type === "ended") {
        if (!status.textContent || status.textContent.startsWith("Listening")) setStatus("Finished. Check the items and press Save.");
      }
    };
    socket.onclose = () => cleanup();
    socket.onerror = () => setStatus("The voice connection dropped. Press Start talking to try again.");
  };

  startButton.addEventListener("click", () => { start(); });
  stopButton.addEventListener("click", () => {
    if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "stop" }));
    stopPlayback();
    setStatus("Finished. Check the items and press Save.");
  });

  typeForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const input = typeForm.querySelector("input");
    const text = input.value.trim();
    if (!text || !socket || socket.readyState !== WebSocket.OPEN) return;
    socket.send(JSON.stringify({ type: "text", text }));
    addLine("user", text);
    input.value = "";
  });

  proposalsForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!proposalsForm.reportValidity()) return;
    const cards = [...itemsBox.querySelectorAll(".voice-item")].filter((card) => card.querySelector('[data-field="keep"]').checked);
    if (!cards.length) {
      saveStatus.textContent = "Check at least one item to save.";
      return;
    }
    const items = cards.map((card) => ({
      label: card.querySelector('[data-field="label"]').value,
      quantity: Number(card.querySelector('[data-field="quantity"]').value),
      watts_each: Number(card.querySelector('[data-field="watts_each"]').value),
      always_on: card.querySelector('[data-field="always_on"]').checked,
      notes: card.dataset.notes || "",
    }));
    saveStatus.textContent = "Saving…";
    try {
      const response = await fetch(root.dataset.confirmUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ account_number: root.dataset.accountNumber, items, source: "voice" }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Those items could not be saved.");
      cards.forEach((card) => card.remove());
      if (!itemsBox.children.length) proposalsForm.hidden = true;
      saveStatus.textContent = "";
      setStatus(`Saved ${result.saved} item${result.saved === 1 ? "" : "s"}. Refresh the page to see them in your inventory.`);
    } catch (error) {
      saveStatus.textContent = error.message;
    }
  });
})();
