"use strict";

(function (global) {
  async function api(method, url, options) {
    options = options || {};
    var headers = Object.assign({}, options.headers || {});
    var init = { method: method, headers: headers, credentials: "same-origin" };
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    var response;
    try {
      response = await fetch(url, init);
    } catch (_networkError) {
      var netError = new Error("Network error. Please check your connection and try again.");
      netError.status = 0;
      throw netError;
    }
    var raw = await response.text();
    var data = null;
    if (raw) {
      try { data = JSON.parse(raw); } catch (_parseError) { data = null; }
    }
    if (!response.ok) {
      var detail = "Request failed (" + response.status + ")";
      if (data && data.detail) {
        detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
      }
      var error = new Error(detail);
      error.status = response.status;
      error.data = data;
      throw error;
    }
    return data;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function fmtDateTime(iso) {
    if (!iso) return "—";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    try {
      return new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric",
        hour: "2-digit", minute: "2-digit", hour12: true
      }).format(d);
    } catch (_err) {
      return d.toISOString().replace("T", " ").slice(0, 16) + " UTC";
    }
  }

  function fmtTime(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    try {
      return new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: true
      }).format(d);
    } catch (_err) {
      return d.toISOString().slice(11, 16) + " UTC";
    }
  }

  function fmtMinutes(minutes) {
    if (minutes === null || minutes === undefined || isNaN(Number(minutes))) return "—";
    var m = Number(minutes);
    if (m < 1) return "<1 min";
    if (m < 60) return Math.round(m) + " min";
    var h = Math.floor(m / 60);
    var rem = Math.round(m % 60);
    return rem ? (h + "h " + rem + "m") : (h + "h");
  }

  function fmtInr(value) {
    if (value === null || value === undefined) return "—";
    var n = Number(value);
    if (!isFinite(n)) return "—";
    if (n > 0 && n < 0.01) return "₹<0.01";
    if (n > 0 && n < 1) return "₹" + n.toFixed(4);
    return "₹" + n.toLocaleString("en-IN", { maximumFractionDigits: 2, minimumFractionDigits: 2 });
  }

  function fmtNumber(value) {
    if (value === null || value === undefined) return "—";
    var n = Number(value);
    return isFinite(n) ? n.toLocaleString("en-IN") : "—";
  }

  global.NDR = {
    api: api,
    el: el,
    clear: clear,
    fmtDateTime: fmtDateTime,
    fmtTime: fmtTime,
    fmtMinutes: fmtMinutes,
    fmtInr: fmtInr,
    fmtNumber: fmtNumber
  };
})(window);
