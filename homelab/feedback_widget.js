/*
 * Drop-in feedback button. One classic script tag mounts it.
 * The script never reads or sends a broker token. It posts to the page
 * origin so the host's existing session can authorize the call and the
 * host can add the broker bearer on the server.
 */
(function (root) {
  "use strict";

  var STYLE = [
    ":host{position:fixed;right:12px;bottom:12px;z-index:2147483000;",
    "width:max-content;max-width:calc(100vw - 24px);",
    "color:#3a3a3a;font:13px/1.4 system-ui,-apple-system,sans-serif}",
    ".toggle{opacity:.38;background:transparent;color:inherit;",
    "border:1px solid currentColor;border-radius:999px;padding:2px 8px;",
    "font:inherit;font-size:11px;letter-spacing:.02em;cursor:pointer}",
    ".toggle:hover,.toggle:focus-visible{opacity:.95}",
    ".toggle:focus-visible{outline:2px solid currentColor;outline-offset:2px}",
    ".panel{position:absolute;right:0;bottom:calc(100% + 8px);",
    "width:min(320px,calc(100vw - 24px));box-sizing:border-box;",
    "padding:10px;border:1px solid currentColor;border-radius:10px;",
    "background:canvas;color:canvastext;box-shadow:0 8px 24px rgba(0,0,0,.12)}",
    ".panel[hidden]{display:none !important}",
    "label{display:block;font-size:12px;margin:0 0 6px}",
    "textarea{width:100%;box-sizing:border-box;min-height:88px;resize:vertical;",
    "font:inherit;color:inherit;background:transparent;border:1px solid currentColor;",
    "border-radius:6px;padding:6px}",
    "textarea:focus-visible{outline:2px solid currentColor;outline-offset:1px}",
    ".send{margin-top:8px;font:inherit;font-size:12px;border-radius:999px;",
    "border:1px solid currentColor;background:transparent;color:inherit;padding:4px 10px}",
    ".send:focus-visible{outline:2px solid currentColor;outline-offset:2px}",
    ".status{min-height:1.2em;margin:8px 0 0;font-size:12px}",
    "@media (max-width:420px){:host{right:8px;bottom:8px;max-width:calc(100vw - 16px)}",
    ".panel{width:min(320px,calc(100vw - 16px))}}",
    "@media (prefers-color-scheme:dark){:host{color:#d5d5d5}}",
    "@media (prefers-reduced-motion:reduce){*{transition:none !important;animation:none !important}}",
  ].join("");

  function hostAllowed(hostname) {
    if (hostname === "localhost" || hostname === "127.0.0.1") {
      return true;
    }
    return (
      hostname === "home.feocco.com" ||
      hostname.endsWith(".home.feocco.com") ||
      hostname.endsWith(".ts.net")
    );
  }

  function attr(script, name) {
    var fromScript = script && script.getAttribute(name);
    if (fromScript && fromScript.trim()) {
      return fromScript.trim();
    }
    var host = root.document && root.document.documentElement;
    var fromHost = host && host.getAttribute(name);
    return fromHost && fromHost.trim() ? fromHost.trim() : "";
  }

  function context(script, loc) {
    var route = loc.pathname || "/";
    if (loc.search) {
      route += loc.search;
    }
    return {
      kind: "ui",
      service: attr(script, "data-service"),
      surface: attr(script, "data-surface"),
      item_id: attr(script, "data-item-id"),
      app_version: attr(script, "data-app-version"),
      app_commit: attr(script, "data-app-commit"),
      page: loc.href,
      route: route,
      user_agent: root.navigator && root.navigator.userAgent ? root.navigator.userAgent : "",
    };
  }

  function endpoint(script, loc) {
    var explicit = attr(script, "data-endpoint");
    if (explicit) {
      return explicit;
    }
    return loc.origin + "/v1/feedback";
  }

  function payloadFrom(fields, text) {
    var body = { kind: "ui", service: fields.service, text: text, page: fields.page, route: fields.route };
    ["surface", "item_id", "app_version", "app_commit", "user_agent"].forEach(function (key) {
      if (fields[key]) {
        body[key] = fields[key];
      }
    });
    return body;
  }

  function mount(script) {
    var doc = root.document;
    if (!doc || !doc.body || !script) {
      return null;
    }
    var loc = root.location;
    var fields = context(script, loc);
    var allowed = hostAllowed(loc.hostname);
    var host = doc.createElement("div");
    host.setAttribute("data-homelab-feedback", "");
    var shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML =
      "<style>" +
      STYLE +
      "</style>" +
      '<button type="button" class="toggle" data-toggle aria-expanded="false" aria-controls="homelab-feedback-panel">Feedback</button>' +
      '<form class="panel" id="homelab-feedback-panel" data-panel hidden>' +
      '<label for="homelab-feedback-text">Feedback</label>' +
      '<textarea id="homelab-feedback-text" name="text" required maxlength="8000"></textarea>' +
      '<button type="submit" class="send">Send</button>' +
      '<p class="status" data-status role="status"></p>' +
      "</form>";
    var toggle = shadow.querySelector("[data-toggle]");
    var panel = shadow.querySelector("[data-panel]");
    var status = shadow.querySelector("[data-status]");
    var area = shadow.querySelector("textarea");

    function setOpen(open) {
      panel.hidden = !open;
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      if (open) {
        area.focus();
      }
    }

    toggle.addEventListener("click", function () {
      setOpen(panel.hidden);
    });
    shadow.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && !panel.hidden) {
        event.stopPropagation();
        setOpen(false);
        toggle.focus();
      }
    });
    host.addEventListener("click", function (event) {
      event.stopPropagation();
    });

    panel.addEventListener("submit", function (event) {
      event.preventDefault();
      var text = area.value.trim();
      if (!text) {
        status.textContent = "Write a note before sending.";
        return;
      }
      if (!allowed) {
        status.textContent = "Feedback stays on the tailnet.";
        return;
      }
      if (!fields.service) {
        status.textContent = "Add data-service to the feedback script.";
        return;
      }
      status.textContent = "Sending…";
      var target = endpoint(script, loc);
      root
        .fetch(target, {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(payloadFrom(fields, text)),
        })
        .then(function (response) {
          if (response.status === 401 || response.status === 403) {
            status.textContent =
              "This page cannot submit feedback yet. Proxy POST /v1/feedback through the site's existing auth and add the broker token on the server. The widget does not carry a token.";
            return;
          }
          if (response.status === 404) {
            status.textContent =
              "This site does not proxy POST /v1/feedback yet. The widget does not carry a token.";
            return;
          }
          if (!response.ok) {
            status.textContent = "Feedback was not saved.";
            return;
          }
          status.textContent = "Sent.";
          area.value = "";
        })
        .catch(function () {
          status.textContent = "Feedback was not saved.";
        });
    });

    doc.body.appendChild(host);
    return host;
  }

  var script = root.document && root.document.currentScript;
  function boot() {
    if (script) {
      mount(script);
    }
  }
  if (root.document) {
    if (root.document.body) {
      boot();
    } else {
      root.document.addEventListener("DOMContentLoaded", boot);
    }
  }

  root.homelabFeedback = {
    hostAllowed: hostAllowed,
    context: context,
    endpoint: endpoint,
    payloadFrom: payloadFrom,
    mount: mount,
  };
})(globalThis);
