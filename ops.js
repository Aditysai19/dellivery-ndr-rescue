"use strict";

(function () {
  var API = window.NDR;
  var state = {
    user: "",
    view: "all",
    q: "",
    detailId: null,
    section: "inbox",
    loadingList: false,
    timelineLoaded: false
  };

  var STATUS_LABELS = {
    "new": "New",
    awaiting_customer: "Awaiting customer",
    in_progress: "In progress",
    confirming: "Confirming",
    resolved: "Resolved",
    rto: "RTO",
    opted_out: "Opted out",
    closed: "Closed",
    handed_over: "Handed over"
  };
  var STATUS_CLASS = {
    "new": "badge-gray",
    awaiting_customer: "badge-blue",
    in_progress: "badge-amber",
    confirming: "badge-amber",
    resolved: "badge-green",
    rto: "badge-amber",
    opted_out: "badge-red",
    closed: "badge-gray",
    handed_over: "badge-amber"
  };
  var OUTCOME_LABELS = {
    reattempt: "Reattempt scheduled",
    address_update: "Address updated",
    prepaid: "Prepaid link issued",
    rto: "RTO confirmed",
    opt_out: "Opted out (STOP)",
    close_politely: "Closed politely",
    handover: "Handover"
  };
  var LANGUAGE_LABELS = { en: "English", hinglish: "Hinglish", hi: "Hindi", ta: "Tamil" };
  var ROLE_LABELS = {
    customer: "Customer", agent: "AI agent", ops: "Support agent (human)", system: "System"
  };
  var ACTOR_LABELS = {
    customer: "customer", agent: "agent", ops: "ops", system: "system", tms: "tms"
  };
  var JOB_LABELS = {
    reattempt: "Reattempt", address: "Address update", prepaid: "Switch to prepaid",
    rto: "RTO", opt_out: "Opt-out"
  };
  var JOB_BADGE = {
    pending: "badge-amber", sending: "badge-blue", confirmed: "badge-green",
    failed: "badge-red", superseded: "badge-gray"
  };
  var VIEW_LABELS = {
    all: "conversations", active: "active conversations", handover: "handover conversations",
    resolved: "resolved conversations", opted_out: "opted-out conversations"
  };

  var metricsCards = document.getElementById("metrics-cards");
  var metricsNote = document.getElementById("metrics-note");
  var metricsGenerated = document.getElementById("metrics-generated");
  var convList = document.getElementById("conv-list");
  var convCount = document.getElementById("conv-count");
  var convSearch = document.getElementById("conv-search");
  var convSearchForm = document.getElementById("conv-search-form");
  var startChatForm = document.getElementById("start-chat-form");
  var startChatAwb = document.getElementById("start-chat-awb");
  var convRefresh = document.getElementById("conv-refresh");
  var detailPanel = document.getElementById("detail-panel");
  var sectionInbox = document.getElementById("section-inbox");
  var sectionTimeline = document.getElementById("section-timeline");
  var timelineForm = document.getElementById("timeline-form");
  var timelineAwb = document.getElementById("timeline-awb");
  var timelineCaption = document.getElementById("timeline-caption");
  var timelineResults = document.getElementById("timeline-results");
  var toastEl = document.getElementById("toast");
  var opsUserEl = document.getElementById("ops-user");

  var toastTimer = null;

  function toast(message, isError) {
    if (!toastEl) return;
    toastEl.textContent = message;
    toastEl.classList.toggle("toast-error", Boolean(isError));
    toastEl.hidden = false;
    if (toastTimer !== null) window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () {
      toastEl.hidden = true;
      toastTimer = null;
    }, 4200);
  }

  function handleApiError(err) {
    if (err && err.status === 401) {
      window.location.href = "/ops/login";
      return;
    }
    toast((err && err.message) ? err.message : "Something went wrong.", true);
  }

  function badge(text, cls) {
    return API.el("span", "badge " + (cls || "badge-gray"), text);
  }

  function statusLabel(conv) {
    if (conv.status === "handed_over") {
      if (conv.takeover_by === "auto") return "Auto handover";
      if (conv.takeover_by) return "Human takeover";
      return "Handed over";
    }
    return STATUS_LABELS[conv.status] || conv.status || "Unknown";
  }

  function statusClass(conv) {
    if (conv.status === "handed_over") {
      if (conv.takeover_by === "auto") return "badge-amber";
      if (conv.takeover_by) return "badge-purple";
    }
    return STATUS_CLASS[conv.status] || "badge-gray";
  }

  function languageLabel(code) {
    return LANGUAGE_LABELS[code] || code || "—";
  }

  // ------------------------------------------------------------------ metrics
  function metricCard(label, value, sub) {
    var card = API.el("div", "metric-card");
    card.appendChild(API.el("div", "metric-label", label));
    card.appendChild(API.el("div", "metric-value", value));
    card.appendChild(API.el("div", "metric-sub", sub));
    return card;
  }

  function renderMetrics(m) {
    API.clear(metricsCards);
    var ttr = m.time_to_resolve || {};
    var llm = m.llm || {};
    metricsCards.appendChild(metricCard(
      "Contacted", API.fmtNumber(m.contacted),
      "of " + API.fmtNumber(m.total_conversations) + " conversations"
    ));
    metricsCards.appendChild(metricCard(
      "Contact SLA", (m.contact_sla_pct !== undefined ? m.contact_sla_pct : 0) + "%",
      API.fmtNumber(m.contacted_within_sla) + " of " + API.fmtNumber(m.contacted) +
        " within " + m.contact_sla_target_minutes + " min of first seen"
    ));
    metricsCards.appendChild(metricCard(
      "Rescued", API.fmtNumber(m.rescued),
      (m.rescued_pct !== undefined ? m.rescued_pct : 0) + "% of contacted · confirmed saving writes"
    ));
    metricsCards.appendChild(metricCard(
      "Resolved", API.fmtNumber(m.resolved),
      (m.resolved_pct !== undefined ? m.resolved_pct : 0) + "% of contacted · incl. RTO/opt-out/close"
    ));
    metricsCards.appendChild(metricCard(
      "Median time to resolve", API.fmtMinutes(ttr.median_minutes),
      "p90 " + API.fmtMinutes(ttr.p90_minutes) + " · n=" + API.fmtNumber(ttr.samples)
    ));
    metricsCards.appendChild(metricCard(
      "AI cost / rescued", API.fmtInr(llm.notional_cost_per_rescued_inr),
      "notional Gemini list · actual " + API.fmtInr(llm.actual_cost_per_rescued_inr) +
        " (free tier) · " + API.fmtNumber(llm.calls) + " calls"
    ));
    metricsGenerated.textContent = m.generated_at ? ("As of " + API.fmtDateTime(m.generated_at)) : "";
    metricsNote.textContent =
      "Rescued = confirmed saving write (reattempt, address update or prepaid link). " +
      "Resolved also counts RTO, opt-out and politely closed. Cost uses the notional Gemini " +
      "list price from recorded tokens; actual free-tier cost is ₹0.";
  }

  async function loadMetrics() {
    try {
      var m = await API.api("GET", "/api/ops/metrics");
      renderMetrics(m);
    } catch (err) {
      handleApiError(err);
    }
  }

  // --------------------------------------------------------------------- list
  function renderList(data) {
    var counts = data.counts || {};
    document.querySelectorAll("[data-count]").forEach(function (node) {
      var key = node.dataset.count;
      node.textContent = counts[key] !== undefined ? String(counts[key]) : "0";
    });
    var total = data.total || 0;
    var shown = (data.items || []).length;
    var caption = total + " " + (total === 1 ? "conversation" : "conversations");
    if (shown < total) caption += " (showing " + shown + ")";
    if (state.q) caption += " for “" + state.q + "”";
    else caption += " · " + (VIEW_LABELS[state.view] || state.view);
    convCount.textContent = caption;

    API.clear(convList);
    var items = data.items || [];
    if (!items.length) {
      state.detailId = null;
      convList.appendChild(API.el("div", "empty-list", "No conversations match this view."));
      renderDetailEmpty("Select a conversation to view the transcript, jobs and timeline.");
      return;
    }
    var hasSelected = items.some(function (c) { return c.id === state.detailId; });
    if (!hasSelected) state.detailId = null;

    items.forEach(function (conv) {
      var btn = API.el("button", "conv-item" + (conv.id === state.detailId ? " selected" : ""));
      btn.type = "button";
      btn.dataset.id = String(conv.id);
      var top = API.el("div", "conv-top");
      top.appendChild(API.el("span", "conv-awb", conv.awb));
      var badges = API.el("span", "conv-badges");
      badges.appendChild(badge(statusLabel(conv), statusClass(conv)));
      if (conv.pending_jobs > 0) badges.appendChild(badge("Write pending", "badge-blue"));
      if (conv.has_draft && conv.outcome === null) badges.appendChild(badge("Draft", "badge-gray"));
      top.appendChild(badges);
      btn.appendChild(top);

      var name = conv.customer_name || "Unknown customer";
      btn.appendChild(API.el("div", "conv-name", name));

      var meta = API.el("div", "conv-meta");
      var left = conv.phone_masked + " · " + (OUTCOME_LABELS[conv.outcome] || conv.reason_code || "");
      meta.appendChild(API.el("span", "conv-reason", left));
      meta.appendChild(API.el("span", "", API.fmtDateTime(conv.updated_at)));
      btn.appendChild(meta);

      btn.addEventListener("click", function () { selectConversation(conv.id); });
      convList.appendChild(btn);
    });

    if (state.detailId === null) {
      state.detailId = items[0].id;
      var first = convList.querySelector('.conv-item[data-id="' + state.detailId + '"]');
      if (first) first.classList.add("selected");
      loadDetail(state.detailId);
    }
  }

  async function loadList() {
    if (state.loadingList) return;
    state.loadingList = true;
    try {
      var url = "/api/ops/conversations?view=" + encodeURIComponent(state.view) +
        "&q=" + encodeURIComponent(state.q) + "&limit=100";
      var data = await API.api("GET", url);
      renderList(data);
    } catch (err) {
      handleApiError(err);
    } finally {
      state.loadingList = false;
    }
  }

  function selectConversation(id) {
    if (state.detailId === id) return;
    state.detailId = id;
    convList.querySelectorAll(".conv-item").forEach(function (node) {
      node.classList.toggle("selected", node.dataset.id === String(id));
    });
    loadDetail(id);
  }

  // ------------------------------------------------------------------- detail
  function renderDetailEmpty(message) {
    API.clear(detailPanel);
    detailPanel.appendChild(API.el("div", "detail-empty", message));
  }

  function infoCard(title, lines) {
    var card = API.el("div", "info-card");
    card.appendChild(API.el("h3", "", title));
    lines.forEach(function (line) { card.appendChild(API.el("p", "", line)); });
    return card;
  }

  function draftPairs(draft) {
    var order = [
      "kind", "awaiting", "date", "slot", "line1", "landmark", "city", "pincode",
      "suggested", "reason", "requested", "unclear_count", "abuse_count"
    ];
    var seen = {};
    var pairs = [];
    order.forEach(function (key) {
      if (Object.prototype.hasOwnProperty.call(draft, key)) {
        seen[key] = true;
        pairs.push([key, formatDraftValue(draft[key])]);
      }
    });
    Object.keys(draft).forEach(function (key) {
      if (!seen[key]) pairs.push([key, formatDraftValue(draft[key])]);
    });
    return pairs;
  }

  function formatDraftValue(value) {
    if (value === null || value === undefined) return "—";
    if (typeof value === "boolean") return value ? "yes" : "no";
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
  }

  function renderRole(role) {
    return ROLE_LABELS[role] || role || "Unknown";
  }

  function renderTimelineEvent(ev) {
    var actor = ACTOR_LABELS[ev.actor] || "system";
    var item = API.el("div", "timeline-event");
    item.appendChild(API.el("div", "event-when", API.fmtDateTime(ev.at)));
    var body = API.el("div", "event-body");
    var head = API.el("div", "event-head");
    head.appendChild(API.el("span", "actor-badge actor-" + actor, actor));
    head.appendChild(API.el("span", "event-code", ev.event || "event"));
    body.appendChild(head);
    if (ev.detail) body.appendChild(API.el("div", "event-detail", ev.detail));
    item.appendChild(body);
    return item;
  }

  function buildJobCard(job) {
    var card = API.el("div", "job-card");
    var head = API.el("div", "job-head");
    head.appendChild(API.el("span", "job-name", (JOB_LABELS[job.action] || job.action) + " · #" + job.id));
    head.appendChild(badge(job.status || "unknown", JOB_BADGE[job.status] || "badge-gray"));
    card.appendChild(head);
    card.appendChild(API.el(
      "div", "job-meta",
      job.summary + " · attempts " + job.attempts + "/" + job.max_attempts +
        " · created " + API.fmtDateTime(job.created_at)
    ));
    if (job.confirmed_at) {
      card.appendChild(API.el("div", "job-meta", "Confirmed " + API.fmtDateTime(job.confirmed_at)));
    }
    if (job.sent_at && !job.confirmed_at) {
      card.appendChild(API.el("div", "job-meta", "Last sent " + API.fmtDateTime(job.sent_at)));
    }
    if (job.idempotency_key) {
      card.appendChild(API.el("div", "job-meta mono", "Idempotency-Key: " + job.idempotency_key));
    }
    if (job.last_error_code || job.last_error) {
      card.appendChild(API.el(
        "div", "job-error",
        (job.last_error_code || "ERROR") + (job.last_error ? ": " + job.last_error : "")
      ));
    }
    return card;
  }

  function renderDetail(data) {
    var oldInput = document.getElementById("reply-input");
    var draftText = oldInput ? oldInput.value : "";
    var hadFocus = oldInput !== null && document.activeElement === oldInput;

    var conv = data.conversation;
    var ndr = data.ndr || {};
    var ownedByMe = Boolean(conv.human_takeover && conv.takeover_by === state.user);
    var optedOut = conv.outcome === "opt_out" || conv.status === "opted_out";

    API.clear(detailPanel);
    var wrap = API.el("div", "detail-inner");

    // Header
    var header = API.el("div", "detail-header");
    var titleBox = API.el("div", "");
    var title = API.el("h2", "detail-title");
    title.appendChild(API.el("span", "mono", conv.awb));
    title.appendChild(badge(statusLabel(conv), statusClass(conv)));
    if (conv.outcome) {
      title.appendChild(badge(OUTCOME_LABELS[conv.outcome] || conv.outcome, "badge-green"));
    }
    if (ownedByMe) title.appendChild(badge("Your thread", "badge-purple"));
    titleBox.appendChild(title);
    titleBox.appendChild(API.el(
      "p", "detail-sub",
      (conv.customer_name || "Unknown customer") + " · " + conv.phone_masked +
        " · " + (conv.reason_code || "") + " · " + languageLabel(conv.language)
    ));
    header.appendChild(titleBox);

    var actions = API.el("div", "detail-actions");
    var chatLink = API.el("a", "btn btn-small", "Open customer chat");
    chatLink.href = data.chat_url;
    chatLink.target = "_blank";
    chatLink.rel = "noopener";
    actions.appendChild(chatLink);
    if (!ownedByMe && !optedOut) {
      var takeBtn = API.el("button", "btn btn-primary btn-small", "Take over");
      takeBtn.type = "button";
      takeBtn.addEventListener("click", async function () {
        takeBtn.disabled = true;
        var ok = await takeoverConversation(conv.id);
        if (!ok) takeBtn.disabled = false;
      });
      actions.appendChild(takeBtn);
    }
    header.appendChild(actions);
    wrap.appendChild(header);

    // Info cards
    var grid = API.el("div", "info-grid");
    var customerLines = [
      "Phone: " + conv.phone_masked,
      "Language: " + languageLabel(conv.language),
      "City / PIN: " + [ndr.address_city || conv.city || "—", ndr.address_pincode || conv.pincode || "—"].join(" / ")
    ];
    if (ndr.address_line1) customerLines.push("Address: " + ndr.address_line1);
    grid.appendChild(infoCard("Customer", customerLines));

    var shipmentLines = [
      "NDR: " + conv.ndr_id,
      "Reason: " + (conv.reason_code || "—"),
      "Brand: " + (conv.brand || "—"),
      "COD: " + (conv.cod_amount === null || conv.cod_amount === undefined ? "—" : API.fmtInr(conv.cod_amount)),
      "Payment: " + (ndr.payment_mode || conv.payment_mode || "—") + " · TMS " + (ndr.tms_status || "—"),
      "First seen: " + API.fmtDateTime(conv.first_seen_at)
    ];
    if (ndr.courier_remark) shipmentLines.push("Courier remark: " + ndr.courier_remark);
    grid.appendChild(infoCard("Shipment", shipmentLines));

    var reminderLines;
    if (data.reminder) {
      var rem = data.reminder;
      reminderLines = [
        "Status: " + (rem.status || "—"),
        "Due: " + API.fmtDateTime(rem.due_at),
        "Deadline: " + API.fmtDateTime(rem.deadline_at)
      ];
      if (rem.sent_at) reminderLines.push("Sent: " + API.fmtDateTime(rem.sent_at));
      if (rem.note) reminderLines.push("Note: " + rem.note);
    } else {
      reminderLines = ["No reminder row"];
    }
    grid.appendChild(infoCard("Reminder", reminderLines));

    var ownerLine = conv.human_takeover
      ? "Human takeover by " + (conv.takeover_by || "unknown") + " at " + API.fmtDateTime(conv.takeover_at)
      : "AI agent owns the thread";
    var assignmentLines = [
      ownerLine,
      "Pending write jobs: " + conv.pending_jobs,
      "Opened: " + API.fmtDateTime(conv.created_at),
      "First contacted: " + API.fmtDateTime(conv.first_contacted_at),
      "Last customer: " + API.fmtDateTime(conv.last_customer_at),
      "Last AI message: " + API.fmtDateTime(conv.last_agent_at)
    ];
    if (conv.handover_reason) assignmentLines.splice(1, 0, "Handover reason: " + conv.handover_reason);
    grid.appendChild(infoCard("Ownership", assignmentLines));
    wrap.appendChild(grid);

    // Transcript
    var transcriptSection = API.el("div", "section");
    var trTitle = API.el("h3", "section-title");
    trTitle.appendChild(document.createTextNode("Transcript"));
    trTitle.appendChild(API.el("span", "tag", (data.messages || []).length + " messages"));
    transcriptSection.appendChild(trTitle);
    if (!data.messages || !data.messages.length) {
      transcriptSection.appendChild(API.el("div", "empty-panel", "No messages."));
    } else {
      var transcript = API.el("div", "transcript");
      data.messages.forEach(function (msg) {
        var row = API.el("div", "tmsg msg-" + msg.role);
        var head = API.el("div", "tmsg-head");
        head.appendChild(API.el("span", "tmsg-role role-" + msg.role, renderRole(msg.role)));
        var right = API.fmtDateTime(msg.created_at);
        if (msg.template_id) right += " · " + msg.template_id;
        head.appendChild(API.el("span", "", right));
        row.appendChild(head);
        row.appendChild(API.el("div", "tmsg-body", msg.body));
        transcript.appendChild(row);
      });
      transcriptSection.appendChild(transcript);
    }
    wrap.appendChild(transcriptSection);

    // Pending draft
    if (data.draft && Object.keys(data.draft).length) {
      var draftSection = API.el("div", "section");
      var dTitle = API.el("h3", "section-title");
      dTitle.appendChild(document.createTextNode("Pending proposal"));
      dTitle.appendChild(API.el("span", "tag", "not sent to TMS until the customer confirms"));
      draftSection.appendChild(dTitle);
      var draftBox = API.el("div", "draft-box");
      var dl = API.el("dl", "draft-grid");
      draftPairs(data.draft).forEach(function (pair) {
        dl.appendChild(API.el("dt", "", pair[0]));
        dl.appendChild(API.el("dd", "", pair[1]));
      });
      draftBox.appendChild(dl);
      draftSection.appendChild(draftBox);
      wrap.appendChild(draftSection);
    }

    // Write jobs
    var jobsSection = API.el("div", "section");
    var jobsTitle = API.el("h3", "section-title");
    jobsTitle.appendChild(document.createTextNode("TMS write jobs"));
    jobsTitle.appendChild(API.el("span", "tag", (data.jobs || []).length + " jobs"));
    jobsSection.appendChild(jobsTitle);
    if (!data.jobs || !data.jobs.length) {
      jobsSection.appendChild(API.el("div", "empty-panel", "No TMS writes yet."));
    } else {
      var jobList = API.el("div", "job-list");
      data.jobs.forEach(function (job) { jobList.appendChild(buildJobCard(job)); });
      jobsSection.appendChild(jobList);
    }
    wrap.appendChild(jobsSection);

    // Timeline
    var timelineSection = API.el("div", "section");
    var tlTitle = API.el("h3", "section-title");
    tlTitle.appendChild(document.createTextNode("Shipment timeline"));
    tlTitle.appendChild(API.el("span", "tag", (data.timeline || []).length + " events"));
    timelineSection.appendChild(tlTitle);
    if (!data.timeline || !data.timeline.length) {
      timelineSection.appendChild(API.el("div", "empty-panel", "No timeline events."));
    } else {
      var tlList = API.el("div", "timeline-list");
      data.timeline.forEach(function (ev) { tlList.appendChild(renderTimelineEvent(ev)); });
      timelineSection.appendChild(tlList);
    }
    wrap.appendChild(timelineSection);

    // Human reply
    var replySection = API.el("div", "reply-form");
    if (optedOut) {
      replySection.appendChild(API.el(
        "div", "empty-panel",
        "Customer opted out (STOP). The thread is permanently closed; no further messages can be sent."
      ));
    } else if (!ownedByMe) {
      var ownerHint = "Take over this conversation to reply as a human. The AI agent is silent while a human owns the thread.";
      if (conv.human_takeover && conv.takeover_by === "auto") {
        ownerHint = "Auto-handover is waiting for a human. Take over to reply; the AI is already silent.";
      } else if (conv.human_takeover) {
        ownerHint = "This thread is owned by " + (conv.takeover_by || "another operator") + ".";
      }
      replySection.appendChild(API.el("div", "empty-panel", ownerHint));
    } else {
      var form = API.el("form", "reply-form-inner");
      form.id = "reply-form";
      var label = API.el("label", "sr-only", "Reply as human support agent");
      label.htmlFor = "reply-input";
      var replyInput = API.el("textarea");
      replyInput.id = "reply-input";
      replyInput.maxLength = 4000;
      replyInput.rows = 3;
      replyInput.placeholder = "Write a reply as the support agent…";
      replyInput.value = draftText;
      form.appendChild(label);
      form.appendChild(replyInput);
      var replyActions = API.el("div", "reply-actions");
      replyActions.appendChild(API.el(
        "span", "reply-hint",
        "Sends as a human support agent. The AI stays silent while you own the thread."
      ));
      var sendBtn = API.el("button", "btn btn-primary btn-small", "Send reply");
      sendBtn.type = "submit";
      sendBtn.id = "reply-send";
      replyActions.appendChild(sendBtn);
      form.appendChild(replyActions);
      form.addEventListener("submit", async function (event) {
        event.preventDefault();
        var text = replyInput.value.trim();
        if (!text) {
          toast("Type a reply first.", true);
          replyInput.focus();
          return;
        }
        sendBtn.disabled = true;
        var ok = await sendReply(conv.id, text);
        if (ok) {
          replyInput.value = "";
          await refreshAll(true);
        } else {
          sendBtn.disabled = false;
          replyInput.focus();
        }
      });
      replySection.appendChild(form);
      if (draftText && hadFocus) {
        window.setTimeout(function () {
          var fresh = document.getElementById("reply-input");
          if (fresh) { fresh.focus(); }
        }, 0);
      }
    }
    wrap.appendChild(replySection);

    detailPanel.appendChild(wrap);
  }

  async function loadDetail(id) {
    try {
      var data = await API.api("GET", "/api/ops/conversations/" + id);
      if (state.detailId === id) renderDetail(data);
    } catch (err) {
      if (err && err.status === 401) { handleApiError(err); return; }
      if (err && err.status === 404) {
        if (state.detailId === id) {
          state.detailId = null;
          renderDetailEmpty("Conversation not found.");
        }
        return;
      }
      handleApiError(err);
    }
  }

  async function takeoverConversation(id) {
    try {
      await API.api("POST", "/api/ops/conversations/" + id + "/takeover", { body: {} });
      toast("You now own this thread. The AI agent is silent.");
      await refreshAll(true);
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  async function sendReply(id, text) {
    try {
      await API.api("POST", "/api/ops/conversations/" + id + "/reply", { body: { text: text } });
      toast("Reply sent as support agent.");
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  // ----------------------------------------------------------------- timeline
  function renderTimeline(events) {
    API.clear(timelineResults);
    if (!events.length) {
      timelineResults.appendChild(API.el("div", "empty-panel", "No timeline events found."));
      return;
    }
    events.forEach(function (ev) { timelineResults.appendChild(renderTimelineEvent(ev)); });
  }

  async function loadTimeline(awb) {
    var url = "/api/ops/timeline?limit=200";
    if (awb) url += "&awb=" + encodeURIComponent(awb);
    try {
      var data = await API.api("GET", url);
      state.timelineLoaded = true;
      renderTimeline(data.events || []);
      if (data.awb) {
        timelineCaption.textContent = (data.events || []).length + " events for " + data.awb + " (oldest first)";
      } else {
        timelineCaption.textContent = "Latest " + (data.events || []).length + " events across shipments";
      }
    } catch (err) {
      handleApiError(err);
    }
  }

  // ------------------------------------------------------------------ refresh
  async function refreshAll(forceDetail) {
    var replyInput = document.getElementById("reply-input");
    var editing = replyInput !== null && document.activeElement === replyInput && replyInput.value.trim() !== "";
    var tasks = [loadMetrics(), loadList()];
    if (state.detailId !== null && !state.loadingList && (forceDetail || !editing)) {
      tasks.push(loadDetail(state.detailId));
    }
    await Promise.allSettled(tasks);
  }

  async function loadMe() {
    try {
      var data = await API.api("GET", "/api/ops/me");
      state.user = data.username;
      opsUserEl.textContent = data.username;
      return true;
    } catch (err) {
      handleApiError(err);
      return false;
    }
  }

  // ------------------------------------------------------------------ events
  function bindEvents() {
    document.querySelectorAll(".filter-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        document.querySelectorAll(".filter-btn").forEach(function (b) { b.classList.remove("active"); });
        btn.classList.add("active");
        state.view = btn.dataset.filter || "all";
        state.detailId = null;
        renderDetailEmpty("Select a conversation to view the transcript, jobs and timeline.");
        loadList();
      });
    });

    document.querySelectorAll(".nav-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.section = btn.dataset.section || "inbox";
        document.querySelectorAll(".nav-btn").forEach(function (b) { b.classList.remove("active"); });
        btn.classList.add("active");
        if (sectionInbox && sectionTimeline) {
          sectionInbox.hidden = state.section !== "inbox";
          sectionTimeline.hidden = state.section !== "timeline";
        }
        if (state.section === "timeline" && !state.timelineLoaded) loadTimeline("");
      });
    });

    if (convSearchForm) {
      convSearchForm.addEventListener("submit", function (event) {
        event.preventDefault();
        state.q = convSearch.value.trim();
        state.detailId = null;
        loadList();
      });
    }

    if (startChatForm) {
      startChatForm.addEventListener("submit", async function (event) {
        event.preventDefault();
        var awb = startChatAwb.value.trim();
        if (!awb) {
          toast("Enter an AWB first.", true);
          startChatAwb.focus();
          return;
        }
        try {
          var data = await API.api("POST", "/api/ops/conversations", { body: { awb: awb } });
          startChatAwb.value = "";
          state.view = "all";
          state.q = "";
          if (convSearch) convSearch.value = "";
          document.querySelectorAll(".filter-btn").forEach(function (b) {
            b.classList.toggle("active", b.dataset.filter === "all");
          });
          state.detailId = data.conversation.id;
          toast(data.created ? ("Chat started for " + awb + ".") : ("Chat already existed for " + awb + "."));
          await loadMetrics();
          await loadList();
          await loadDetail(data.conversation.id);
        } catch (err) {
          handleApiError(err);
        }
      });
    }

    if (convRefresh) {
      convRefresh.addEventListener("click", function () { refreshAll(true); });
    }

    if (timelineForm) {
      timelineForm.addEventListener("submit", function (event) {
        event.preventDefault();
        loadTimeline(timelineAwb.value.trim());
      });
    }
  }

  async function init() {
    bindEvents();
    var ok = await loadMe();
    if (!ok) return;
    await loadMetrics();
    await loadList();
    window.setInterval(function () {
      if (!document.hidden) refreshAll(false);
    }, 8000);
  }

  init();
})();
