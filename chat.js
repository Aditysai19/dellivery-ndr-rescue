"use strict";

(function () {
  var API = window.NDR;
  var en = document.documentElement;
  en.classList.add("js-ready");

  var messagesEl = document.getElementById("chat-messages");
  var composer = document.getElementById("chat-composer");
  var input = document.getElementById("chat-input");
  var sendBtn = document.getElementById("chat-send");
  var noteEl = document.getElementById("chat-note");
  if (!messagesEl || !composer || !input || !sendBtn || !noteEl) return;

  var match = window.location.pathname.match(/^\/chat\/(\d+)\/?$/);
  var conversationId = match ? match[1] : null;
  var fragment = window.location.hash.replace(/^#/, "");
  var token = new URLSearchParams(fragment).get("t") || "";

  var canSend = false;
  var sending = false;
  var refreshing = false;
  var lastSignature = "";
  var fatal = false;
  var pollTimer = null;
  var flashText = "";
  var flashTimer = null;

  function stopPolling() {
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function setComposerEnabled(enabled) {
    input.disabled = !enabled;
    sendBtn.disabled = !enabled;
  }

  function showFatal(message) {
    fatal = true;
    stopPolling();
    canSend = false;
    API.clear(messagesEl);
    messagesEl.appendChild(API.el("div", "chat-empty", message));
    noteEl.textContent = "Chat unavailable";
    noteEl.dataset.mode = "closed";
    setComposerEnabled(false);
  }

  function setFlash(message) {
    flashText = message;
    noteEl.textContent = message;
    noteEl.dataset.mode = "closed";
    if (flashTimer !== null) window.clearTimeout(flashTimer);
    flashTimer = window.setTimeout(function () {
      flashText = "";
      flashTimer = null;
    }, 5000);
  }

  function renderState(data) {
    var human = Boolean(data.human_takeover);
    if (flashText) {
      noteEl.textContent = flashText;
      noteEl.dataset.mode = "closed";
    } else if (human && data.can_send) {
      noteEl.textContent = "A support agent is handling this chat. Your messages go to the support team.";
      noteEl.dataset.mode = "human";
    } else if (human) {
      noteEl.textContent = "A support agent handled this chat. It is now closed.";
      noteEl.dataset.mode = "closed";
    } else if (!data.can_send) {
      noteEl.textContent = "This chat is closed. Thank you for contacting us.";
      noteEl.dataset.mode = "closed";
    } else {
      noteEl.textContent = "AI assistant · replies in your language";
      noteEl.dataset.mode = "normal";
    }
    canSend = Boolean(data.can_send) && !fatal;
    if (!sending) setComposerEnabled(canSend);
    input.placeholder = human ? "Type your message to support…" : "Type your message…";
  }

  function renderMessages(messages) {
    var signature = (messages || []).map(function (m) { return m.id + ":" + m.role; }).join("|");
    if (signature === lastSignature) return;
    lastSignature = signature;
    API.clear(messagesEl);
    if (!messages || !messages.length) {
      messagesEl.appendChild(API.el("div", "chat-empty", "No messages yet."));
      return;
    }
    messages.forEach(function (m) {
      var isCustomer = m.role === "customer";
      var row = API.el("div", "msg-row " + (isCustomer ? "from-customer" : "from-agent"));
      var bubble = API.el("div", "bubble");
      if (m.role === "ops") bubble.classList.add("human");
      bubble.appendChild(API.el("div", "bubble-text", m.body));
      var label = isCustomer ? "You" : (m.role === "ops" ? "Support agent" : "Delivery assistant");
      bubble.appendChild(API.el("div", "bubble-meta", label + " · " + API.fmtTime(m.created_at)));
      row.appendChild(bubble);
      messagesEl.appendChild(row);
    });
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  async function refresh() {
    if (fatal || refreshing) return;
    refreshing = true;
    try {
      var data = await API.api("GET", "/api/chat/conversations/" + conversationId, {
        headers: { "X-Chat-Token": token }
      });
      renderMessages(data.messages || []);
      renderState(data);
    } catch (err) {
      if (err.status === 403) {
        showFatal("This chat link is invalid or missing its access token. Open the chat again from the ops console.");
      } else if (err.status === 404) {
        showFatal("This chat could not be found.");
      } else if (!fatal) {
        noteEl.textContent = "Connection problem. Retrying…";
        noteEl.dataset.mode = "closed";
      }
    } finally {
      refreshing = false;
    }
  }

  async function send() {
    if (!canSend || sending || fatal) return;
    var text = input.value.trim();
    if (!text) return;
    if (text.length > 4000) {
      setFlash("Please keep messages under 4000 characters.");
      return;
    }
    sending = true;
    setComposerEnabled(false);
    try {
      await API.api("POST", "/api/chat/conversations/" + conversationId + "/messages", {
        headers: { "X-Chat-Token": token },
        body: { text: text }
      });
      input.value = "";
      flashText = "";
    } catch (err) {
      if (err.status === 422) {
        setFlash("Please type a valid message (up to 4000 characters).");
      } else if (err.status === 503) {
        setFlash("The assistant is temporarily unavailable. Please try again shortly.");
      } else if (err.status === 403) {
        showFatal("This chat link is invalid. Open the chat again from the ops console.");
      } else {
        setFlash("Message could not be sent. Please try again.");
      }
    } finally {
      sending = false;
      await refresh();
      if (!fatal) {
        setComposerEnabled(canSend);
        if (canSend && document.activeElement !== input) input.focus();
      }
    }
  }

  composer.addEventListener("submit", function (event) {
    event.preventDefault();
    send();
  });

  input.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send();
    }
  });

  if (!conversationId) {
    showFatal("No conversation selected. Open a delivery chat link from the ops console.");
    return;
  }
  if (!token) {
    showFatal("This chat link is missing its access token. Copy the full link from the ops console.");
    return;
  }
  refresh();
  pollTimer = window.setInterval(function () {
    if (!document.hidden) refresh();
  }, 4000);
})();
