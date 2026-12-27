// ==UserScript==
// @name         ApplAI form filler
// @namespace    applai
// @version      1.3.0
// @description  Fills Ashby, Greenhouse, Lever, Personio, Recruitee and JOIN application forms with the answers ApplAI prepared. You check and submit.
// @match        https://jobs.ashbyhq.com/*
// @match        https://job-boards.greenhouse.io/*
// @match        https://boards.greenhouse.io/*
// @match        https://jobs.lever.co/*
// @match        https://jobs.eu.lever.co/*
// @match        https://*.jobs.personio.de/*
// @match        https://*.jobs.personio.com/*
// @match        https://*.recruitee.com/*
// @match        https://*/o/*/c/*
// @match        https://join.com/*
// @grant        GM.xmlHttpRequest
// @grant        GM_xmlhttpRequest
// @connect      __APPLAI_HOST__
// @run-at       document-start
// @noframes
// @updateURL    __APPLAI_BASE__/userscript/applai-fill.user.js
// @downloadURL  __APPLAI_BASE__/userscript/applai-fill.user.js
// ==/UserScript==

// Runs only on a form opened with "Fill & open" in the ApplAI dashboard. It never clicks Submit: after the user
// submits, it watches for the confirmation and tells ApplAI, which records the application as sent.
// Recruitee serves forms on companies' own domains, hence the /o/*/c/* match; without a link's token nothing runs.
(function () {
  "use strict";
  const BASE = "__APPLAI_BASE__";
  const STORE = "applai-fill";
  const SUBMIT_WINDOW_MS = 10 * 60 * 1000;
  const SUCCESS = /thank you for (applying|your application)|application (has been |was )?(successfully )?(submitted|received)|successfully submitted|we('ve| have) received your application|bewerbung wurde (erfolgreich )?(eingesendet|gesendet|übermittelt)/i;

  // ── The link's token: read it before the page's scripts run, then remove it from the address ──
  const here = location.pathname + location.search;
  const match = location.hash.match(/applai=([A-Za-z0-9_-]{20,100})/);
  if (match) {
    sessionStorage.setItem(STORE, JSON.stringify({ token: match[1], page: here }));
    history.replaceState(history.state, "", here);
  }
  let saved;
  try { saved = JSON.parse(sessionStorage.getItem(STORE) || "null"); } catch { saved = null; }
  if (!saved || !saved.token) return;
  // JOIN's form continues on /apply/{step}, also after logging in
  const onFormPage = saved.page === here || (location.host === "join.com" && here.startsWith(saved.page));
  const submittedAt = Number(sessionStorage.getItem(STORE + ":submit-clicked") || 0);
  const awaitingConfirmation = submittedAt && Date.now() - submittedAt < SUBMIT_WINDOW_MS;
  if (!onFormPage && !awaitingConfirmation) return;

  // ── Helpers ──
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  const digits = (s) => (s || "").replace(/\D/g, "");
  async function waitFor(fn, ms = 20000) {
    const end = Date.now() + ms;
    while (Date.now() < end) { const v = fn(); if (v) return v; await sleep(250); }
    return null;
  }
  function gm(method, path, { responseType = "text", body } = {}) {
    return new Promise((resolve, reject) => {
      const fn = (typeof GM !== "undefined" && GM.xmlHttpRequest) ||
        (typeof GM_xmlhttpRequest !== "undefined" && GM_xmlhttpRequest);
      if (!fn) return reject(new Error("This userscript manager can't make requests"));
      fn({
        method, url: BASE + path, responseType, timeout: 30000,
        headers: body ? { "Content-Type": "application/json" } : {},
        data: body ? JSON.stringify(body) : undefined,
        onload: (r) => (r.status >= 200 && r.status < 300 ? resolve(r) : reject(new Error(detail(r)))),
        onerror: () => reject(new Error("ApplAI is not reachable. Is Tailscale on?")),
        ontimeout: () => reject(new Error("ApplAI did not answer in time")),
      });
    });
  }
  function detail(r) {
    try { return JSON.parse(r.responseText).detail || `ApplAI answered ${r.status}`; } catch { return `ApplAI answered ${r.status}`; }
  }
  function setValue(el, value) {
    const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    el.focus();
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
    el.blur();
  }
  function attach(input, file) {
    const dt = new DataTransfer();
    dt.items.add(file);
    input.files = dt.files;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }
  // React comboboxes (react-select) only open on the whole sequence a real click sends
  function press(el) {
    const r = el.getBoundingClientRect();
    const o = { bubbles: true, cancelable: true, composed: true, button: 0, buttons: 1,
      clientX: r.left + 5, clientY: r.top + r.height / 2, pointerId: 1, pointerType: "mouse", isPrimary: true };
    el.dispatchEvent(new PointerEvent("pointerdown", o));
    el.dispatchEvent(new MouseEvent("mousedown", o));
    el.focus();
    el.dispatchEvent(new PointerEvent("pointerup", { ...o, buttons: 0 }));
    el.dispatchEvent(new MouseEvent("mouseup", { ...o, buttons: 0 }));
    el.dispatchEvent(new MouseEvent("click", { ...o, buttons: 0 }));
  }
  async function pickOption(input, value) {
    const offered = () => [...document.querySelectorAll("[role=option]")]
      .filter((n) => n.getBoundingClientRect().height > 0).find((n) => clean(n.textContent) === value);
    press(input);
    let option = await waitFor(offered, 3000);
    if (!option && input.tagName === "INPUT") {
      // Long lists show only a part until something is typed
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
      option = await waitFor(offered, 3000);
    }
    if (!option) return "option not offered on the page";
    option.click();
    await sleep(400);
    return true;
  }
  function setSelectValue(el, value) {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }
  // A native <select>: pick the option that shows this text
  function setSelect(el, text) {
    const option = [...el.options].find((o) => o.value && clean(o.textContent) === text);
    if (!option) return "option not offered on the page";
    setSelectValue(el, option.value);
    return clean(el.selectedOptions[0]?.textContent) === text || "selection not kept";
  }
  // What a checkbox or radio button shows next to it
  const choiceText = (input) => clean((input.closest("label") || input.labels?.[0])?.textContent) || input.value;
  function check(input, on) {
    if (input.checked !== on) input.click();
    return input.checked === on || "not ticked";
  }
  async function tickAll(boxes, values) {
    for (const value of values) {
      const box = boxes.find((b) => choiceText(b) === value);
      if (!box) return `option "${value}" not found`;
      const ticked = check(box, true);
      if (ticked !== true) return ticked;
    }
    return true;
  }
  const bodyText = () => (document.body ? document.body.innerText : "");
  const textLike = (t) => ["text", "email", "phone", "number"].includes(t);
  const sameValue = (e, v) => (e.type === "phone" ? digits(v) === digits(e.value) : clean(v) === clean(e.value));

  // ── Panel (shadow DOM, so the page's CSS can't reach it) ──
  let shadow;
  function panel(title) {
    const host = document.createElement("div");
    host.style.cssText = "all:initial;position:fixed;top:8px;right:8px;z-index:2147483647";
    shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML = `<style>
      .p{display:block;width:min(380px,92vw);max-height:75vh;overflow:auto;background:#14201a;color:#ece7da;
         font:13px/1.45 -apple-system,system-ui,sans-serif;padding:12px;border-radius:10px;box-shadow:0 4px 20px rgba(0,0,0,.4)}
      .l{display:block;margin:2px 0}.h{margin:8px 0 2px;font-weight:600}
      .ok{color:#8fc7a8}.err{color:#f2a08a}.warn{color:#f0cf7a}.soft{color:#a3a696}
      button{float:right;background:#2a3a31;color:#ece7da;border:0;border-radius:4px;font:inherit;padding:2px 8px}
    </style><div class="p"><button>hide</button><b></b><div id="log"></div></div>`;
    shadow.querySelector("b").textContent = title;
    shadow.querySelector("button").onclick = () => { host.style.display = "none"; };
    document.body.appendChild(host);
  }
  function line(text, kind = "", heading = false) {
    const el = document.createElement("div");
    el.className = `l ${kind} ${heading ? "h" : ""}`;
    el.textContent = text;
    shadow.getElementById("log").appendChild(el);
  }

  // ── Adapters: find and set one field ──
  // confirmed(): the page shows that the application was sent
  // shown(key): the text the field holds now
  const ashby = {
    shown(key) { return this.box(key)?.querySelector("textarea, input:not([type=file]):not([type=radio]):not([type=checkbox])")?.value; },
    ready: () => document.querySelector("[data-field-path]"),
    // Ashby replaces the form with a message
    confirmed: () => !document.querySelector("[data-field-path]") && SUCCESS.test(bodyText()),
    box: (key) => document.querySelector(`[data-field-path="${CSS.escape(key)}"]`) ||
      document.querySelector(`[name="${CSS.escape(key)}"], [name$="_${CSS.escape(key)}"]`)?.closest("fieldset, [data-field-path]"),
    pageKeys: () => [...document.querySelectorAll("[data-field-path]")].map((n) => n.getAttribute("data-field-path")),
    async fill(e, file) {
      const box = this.box(e.key);
      if (!box) return "not found on the page";
      if (textLike(e.type) || e.type === "textarea" || e.type === "date") {
        const el = box.querySelector(e.type === "textarea" ? "textarea" : "input:not([type=file]):not([type=radio]):not([type=checkbox])");
        if (!el) return "no input found";
        setValue(el, e.type === "date" ? e.value_us : e.value);
        await sleep(250);
        return e.type === "date" || sameValue(e, el.value) || `the page shows "${el.value}"`;
      }
      if (e.type === "file") {
        attach(box.querySelector("input[type=file]"), file);
        return (await waitFor(() => box.textContent.includes(file.name), 15000)) ? true : "upload not shown";
      }
      if (e.type === "boolean") {
        const button = [...box.querySelectorAll("button")].find((b) => clean(b.textContent) === e.value);
        if (!button) return "no Yes/No buttons found";
        button.click();
        return true;
      }
      if (e.type === "select" || e.type === "multiselect") {
        const values = Array.isArray(e.value) ? e.value : [e.value];
        for (const value of values) {
          const label = [...box.querySelectorAll("label")].find((l) => clean(l.textContent) === value);
          if (label) {
            const input = document.getElementById(label.htmlFor);
            if (!input || !input.checked) label.click();
            continue;
          }
          const combo = box.querySelector("input[role=combobox], input");
          const picked = combo ? await pickOption(combo, value) : "no options found";
          if (picked !== true) return picked;
        }
        return true;
      }
      return "can't fill this type";
    },
  };

  const greenhouse = {
    shown: (key) => document.getElementById(key)?.value,
    // The page's scripts add the country list to the phone field; until then dropdowns don't open and text is lost
    settled: () => !document.getElementById("phone") || document.querySelector(".iti"),
    ready: () => document.getElementById("first_name") || document.querySelector("form input"),
    // Greenhouse moves to a confirmation page
    confirmed: () => /\/confirmation/.test(location.pathname),
    pageKeys: () => [...new Set([...document.querySelectorAll("input[id^=question_], textarea[id^=question_]")]
      .map((n) => n.id.replace(/\[\].*$/, "")))],
    async fill(e, file) {
      if (e.type === "multiselect") {
        const boxes = [...document.querySelectorAll(`input[type=checkbox][id^="${CSS.escape(e.key)}"]`)];
        if (!boxes.length) return "not found on the page";
        for (const value of e.value) {
          const box = boxes.find((b) => clean(document.querySelector(`label[for="${CSS.escape(b.id)}"]`)?.textContent) === value)
            || (boxes.length === 1 ? boxes[0] : null);
          if (!box) return `option "${value}" not found`;
          if (!box.checked) box.click();
        }
        return true;
      }
      const el = document.getElementById(e.key);
      if (!el) return "not found on the page";
      if (e.type === "file") {
        attach(el, file);
        return (await waitFor(() => document.body.textContent.includes(file.name), 15000)) ? true : "upload not shown";
      }
      if (e.type === "select") {
        const picked = await pickOption(el, e.value);
        if (picked !== true) return picked;
        const control = el.closest(".select__control") || el.closest("[class*=control]");
        return clean(control?.textContent).includes(e.value) || "selection not shown";
      }
      setValue(el, e.value);
      await sleep(200);
      return sameValue(e, el.value) || `the page shows "${el.value}"`;
    },
  };

  // Lever: a plain HTML form that the browser posts itself, so a file counts once its input holds it.
  // Lever reads the resume and fills contact fields from it, but only those nobody changed.
  const lever = {
    form: () => document.getElementById("application-form"),
    shown(key) { return this.form()?.querySelector(`[name="${CSS.escape(key)}"]:not([type=hidden])`)?.value; },
    ready() { return this.form(); },
    // Lever's confirmation page is /thanks; its message is the fallback
    confirmed: () => /\/thanks\/?$/.test(location.pathname) ||
      (!document.getElementById("application-form") && SUCCESS.test(bodyText())),
    pageKeys() {
      return [...new Set([...this.form().querySelectorAll("input[name], select[name], textarea[name]")]
        .filter((n) => n.type !== "hidden" && !/^(eeo\[|surveysResponses|h-captcha|g-recaptcha)/.test(n.name))
        .map((n) => n.name))];
    },
    async fill(e, file) {
      const els = [...this.form().querySelectorAll(`[name="${CSS.escape(e.key)}"]`)].filter((n) => n.type !== "hidden");
      const el = els[0];
      if (!el) return "not found on the page";
      if (e.type === "file") {
        attach(el, file);
        return el.files[0]?.name === file.name || "file not kept";
      }
      if (e.type === "select") {
        if (el.tagName === "SELECT") return setSelect(el, e.value);
        const radio = els.find((n) => n.type === "radio" && choiceText(n) === e.value);
        return radio ? check(radio, true) : `option "${e.value}" not found`;
      }
      if (e.type === "multiselect") return tickAll(els.filter((n) => n.type === "checkbox"), e.value);
      if (e.type === "boolean") return check(el, e.value === "Yes");
      setValue(el, e.value);
      await sleep(150);
      return sameValue(e, el.value) || `the page shows "${el.value}"`;
    },
  };

  // Personio: a React form; each field's control has the id field-{name}, documents are documents.{category}
  const personio = {
    form: () => document.querySelector("form [id^=field-]")?.closest("form"),
    shown: (key) => document.getElementById(`field-${key}`)?.value,
    ready() { return this.form(); },
    // The company's thank-you message replaces the form, on the same page
    confirmed() {
      const message = document.querySelector(".application-content");
      return !this.form() && !!message && !!clean(message.textContent);
    },
    pageKeys() {
      const form = this.form();
      return form ? [...new Set([...form.querySelectorAll("input, select, textarea")].map((n) =>
        (n.type === "checkbox" || n.type === "file" ? n.name : n.id.startsWith("field-") ? n.id.slice(6) : "")))]
        .filter(Boolean) : [];
    },
    async fill(e, file) {
      if (e.type === "file") {
        const input = document.querySelector(`input[type=file][name="${CSS.escape(e.key)}"]`);
        if (!input) return "not found on the page";
        attach(input, file);
        return (await waitFor(() => this.form()?.textContent.includes(file.name), 20000)) ? true : "upload not shown";
      }
      if (e.type === "multiselect") {
        const boxes = [...document.querySelectorAll(`input[type=checkbox][name="${CSS.escape(e.key)}"]`)];
        return boxes.length ? tickAll(boxes, e.value) : "not found on the page";
      }
      const el = document.getElementById(`field-${e.key}`);
      if (!el) return "not found on the page";
      if (e.type === "select") return setSelect(el, e.value);
      setValue(el, e.value);
      // Salary and notice period: the amount box sits next to unit dropdowns; the answer is EUR per year, months
      for (const unit of el.closest("[role=group]")?.querySelectorAll("select") || []) {
        const wanted = ["EUR", "YEARLY", "months"].find((v) => [...unit.options].some((o) => o.value === v));
        if (wanted && unit.value !== wanted) setSelectValue(unit, wanted);
      }
      await sleep(200);
      return sameValue(e, el.value) || `the page shows "${el.value}"`;
    },
  };

  // Recruitee: a React form on the company's career site; the inputs keep their names, their ids are generated
  const recruitee = {
    form: () => document.getElementById("offer-application-form"),
    shown(key) { return this.form() ? this.inputs(key)[0]?.value : undefined; },
    ready() { return this.form(); },
    // The server sends the form before its scripts run, and values set until then are lost. The page adds the
    // captcha once they do.
    settled() { return this.form()?.querySelector("[id^='input-captchaToken'] > *"); },
    // A message replaces the form
    confirmed() { return !this.form() && SUCCESS.test(bodyText()); },
    // The button only says "Send", in the site's language
    submits: (button) => !!button.closest("#offer-application-form") && button.type === "submit",
    inputs(key) {
      return [...this.form().querySelectorAll(key ? `[name="${CSS.escape(key)}"]` : "[name^='candidate.']")]
        .filter((n) => n.type !== "hidden");
    },
    pageKeys() { return [...new Set(this.inputs().map((n) => n.name))]; },
    async fill(e, file) {
      const els = this.inputs(e.key);
      const el = els[0];
      if (!el) return "not found on the page";
      if (e.type === "file") {
        attach(el, file);
        return (await waitFor(() => this.form()?.textContent.includes(file.name), 15000)) ? true : "upload not shown";
      }
      if (e.type === "multiselect") return tickAll(els, e.value);
      if (e.type === "boolean" && el.type === "checkbox") return check(el, e.value === "Yes");
      if (e.type === "select" && el.tagName === "SELECT") return setSelect(el, e.value);
      if (e.type === "select" || e.type === "boolean") {
        const radio = els.find((n) => (e.type === "boolean" ? n.value === String(e.value === "Yes") : choiceText(n) === e.value));
        return radio ? check(radio, true) : `option "${e.value}" not found`;
      }
      setValue(el, e.value);
      await sleep(200);
      return sameValue(e, el.value) || `the page shows "${el.value}"`;
    },
  };

  // JOIN: one question per page, /apply/{step}, and the answers' keys are the step names. The user logs in and
  // reviews; the script answers the steps and clicks Continue, but never the button that sends the application.
  const join = {
    CONTINUE: /^(continue|weiter)$/i,
    REMOVE: /^(remove file|datei entfernen)$/i,
    SEND: /apply|bewerben/i,
    step: () => (location.pathname.match(/\/apply\/([\w-]+)/) || [])[1] || "",
    button: (text) => [...document.querySelectorAll("button")]
      .find((b) => text.test(clean(b.textContent)) && b.getBoundingClientRect().height > 0),
    confirmed() { return this.step() === "success"; },
    submits(button) { return this.step() === "review" && this.SEND.test(clean(button.textContent)); },
    async next(step) {
      if (step === "review" || this.step() !== step) return this.step() !== step;
      const button = await waitFor(() => { const b = this.button(this.CONTINUE); return b && !b.disabled ? b : null; }, 5000);
      if (button && this.step() === step) button.click();
      return !!(await waitFor(() => this.step() !== step, 10000));
    },
    async fill(e, file) {
      if (e.type === "file") {
        // JOIN keeps the CV of the last application and offers it again
        this.button(this.REMOVE)?.click();
        const input = await waitFor(() => !this.button(this.REMOVE) && document.querySelector("input[type=file]"), 6000);
        if (!input) return "remove the file JOIN kept, then upload the one from the dashboard";
        attach(input, file);
        const kept = await waitFor(() => this.button(this.REMOVE) && this.button(this.CONTINUE)?.disabled === false, 30000);
        return !!kept || "upload not shown";
      }
      if (["select", "multiselect", "boolean"].includes(e.type)) {
        const wanted = e.type === "boolean" ? [e.value === "Yes" ? 0 : 1] : e.option_index;
        const role = e.type === "multiselect" ? "checkbox" : "radio";
        const options = await waitFor(() => {
          const found = [...document.querySelectorAll(`[role=${role}][aria-checked]`)];
          return found.length > Math.max(...wanted) ? found : null;
        }, 5000);
        if (!options) return "options not found on the page";
        const isOn = (o) => o.getAttribute("aria-checked") === "true";
        const step = this.step();
        for (const [i, option] of options.entries()) {
          // Picking one radio clears the others; a click on a chosen one could clear it
          if (isOn(option) !== wanted.includes(i) && (role === "checkbox" || wanted.includes(i))) { option.click(); await sleep(150); }
        }
        // A single answer moves on by itself
        return this.step() !== step || !!(await waitFor(() => this.step() !== step || wanted.every((i) => isOn(options[i])), 2000))
          || "selection not kept";
      }
      const el = await waitFor(() => document.querySelector("textarea[name], input[type=text][name]"), 5000);
      if (!el) return "no input found";
      setValue(el, e.value);
      await sleep(250);
      return sameValue(e, el.value) || digits(el.value) === String(e.value) || `the page shows "${el.value}"`;
    },
  };

  const adapter = location.host === "jobs.ashbyhq.com" ? ashby
    : location.host === "join.com" ? join
    : /^jobs(\.eu)?\.lever\.co$/.test(location.host) ? lever
    : /\.jobs\.personio\.(de|com)$/.test(location.host) ? personio
    : /\.greenhouse\.io$/.test(location.host) ? greenhouse
    : recruitee;

  // ── Filling ──
  async function documents(data) {
    const files = {};
    for (const [kind, doc] of Object.entries(data.documents || {})) {
      try {
        const r = await gm("GET", doc.url, { responseType: "arraybuffer" });
        files[kind] = new File([r.response], doc.filename, { type: "application/pdf" });
      } catch (error) {
        line(`Could not get the ${kind === "cv" ? "CV" : "cover letter"}: ${error.message}`, "err");
      }
    }
    return files;
  }

  // JOIN's steps, one after the other, until the review
  async function walk(data, files) {
    const answers = new Map(data.fill.map((e) => [e.key, e]));
    const empty = new Map(data.left_empty.map((e) => [e.key, e]));
    const labels = new Map([...data.missing, ...data.by_hand].map((e) => [e.key, e.label]));
    const done = new Set();
    line("Log in to JOIN if it asks. Then I answer step by step and stop at the review.", "soft");
    for (let last = ""; ;) {
      const step = await waitFor(() => { const s = join.step(); return s && s !== last ? s : null; }, 30 * 60 * 1000);
      if (!step) return;
      last = step;
      if (step === "success" || step === "verification") return;
      if (step === "review") {
        const unasked = done.size ? data.fill.filter((e) => !done.has(e.key)) : [];
        if (unasked.length) { line("JOIN did not ask for:", "soft", true); unasked.forEach((e) => line(`• ${e.label}`, "soft")); }
        line("Check every answer and the CV, then send the application yourself. ApplAI records it.", "", true);
        return;
      }
      if (done.has(step)) continue;  // the user went back to change it
      done.add(step);
      await sleep(1000);  // the step slides in
      const entry = answers.get(step), skipped = empty.get(step);
      if (!entry && !skipped) {
        line(`Yours: ${labels.get(step) || step.replace(/([A-Z])/g, " $1").toLowerCase()}. Fill or check it, then Continue.`, "warn");
        continue;
      }
      let result = true;
      if (entry) {
        const file = entry.type === "file" ? files[entry.value] : null;
        if (entry.type === "file" && !file) result = "document not available";
        else { try { result = await join.fill(entry, file); } catch (error) { result = error.message; } }
      }
      if (result !== true) { line(`${entry.label}: ${result}. Please do this step yourself.`, "err"); continue; }
      line(entry ? `✓ ${entry.label}: ${file_name(entry, files) || [].concat(entry.value).join(", ")}`
        : `${skipped.label}: left empty on purpose, prepared "${[].concat(skipped.prepared).join(", ")}"`, entry ? "ok" : "soft");
      await sleep(700);
      if (!(await join.next(step))) line("Please click Continue yourself.", "warn");
    }
  }
  const file_name = (entry, files) => (entry.type === "file" ? files[entry.value]?.name : "");

  async function fill() {
    let data;
    try {
      data = JSON.parse((await gm("GET", `/fill/${saved.token}`)).responseText);
    } catch (error) {
      panel("ApplAI");
      line(error.message, "err");
      return;
    }
    panel(`ApplAI · ${data.title} at ${data.company}`);
    if (adapter === join) return walk(data, await documents(data));
    if (!(await waitFor(() => adapter.ready()))) { line("The form did not appear on this page.", "err"); return; }
    if (adapter.settled && !(await waitFor(() => adapter.settled()))) {
      line("The page was slow to load, so check that every value stayed.", "warn");
    }
    await sleep(800);

    const files = await documents(data);
    const results = new Map();
    const fillOne = async (entry) => {
      const file = entry.type === "file" ? files[entry.value] : null;
      let result;
      if (entry.type === "file" && !file) result = "document not available";
      else {
        try { result = await adapter.fill(entry, file); } catch (error) { result = error.message; }
      }
      results.set(entry, result);
      await sleep(120);
    };
    const uploads = data.fill.filter((e) => e.type === "file");
    for (const entry of data.fill) if (entry.type !== "file") await fillOne(entry);
    for (const entry of uploads) await fillOne(entry);
    // A page whose scripts start late ignores the first dropdowns and files and empties the first text fields:
    // try what failed once more, then type again what is empty
    for (const entry of data.fill.filter((e) => results.get(e) !== true)) {
      const first = results.get(entry);
      await fillOne(entry);
      // An upload still under way hides its input
      if (entry.type === "file" && results.get(entry) === "not found on the page") results.set(entry, first);
    }
    const written = data.fill.filter((e) => textLike(e.type) || e.type === "textarea");
    const emptied = () => written.filter((e) => adapter.shown(e.key) === "");
    for (let round = 0; round < 4; round++) {
      await sleep(1000);
      for (const entry of emptied()) await fillOne(entry);
    }
    emptied().forEach((e) => results.set(e, "the page emptied it"));

    const failed = data.fill.filter((e) => results.get(e) !== true).map((e) => `${e.label}: ${results.get(e)}`);
    const filled = data.fill.length - failed.length;

    line(`Filled ${filled} of ${data.fill.length} fields.`, filled === data.fill.length ? "ok" : "warn");
    if (failed.length) { line("Not filled, please fill these yourself:", "err", true); failed.forEach((f) => line(`• ${f}`, "err")); }
    if (data.missing.length || data.by_hand.length) {
      line("No answer prepared, fill these yourself:", "warn", true);
      [...data.missing, ...data.by_hand].forEach((e) => line(`• ${e.label}${e.required ? " (required)" : ""}`, "warn"));
    }
    if (data.left_empty.length) {
      line("Optional, left empty on purpose:", "soft", true);
      data.left_empty.forEach((e) => line(`• ${e.label}: prepared "${[].concat(e.prepared).join(", ")}"${
        e.reasoning ? ` (${e.reasoning})` : ""}`, "soft"));
    }
    line("Check every field, then click Submit yourself. ApplAI records it once the confirmation shows.", "", true);

    const known = new Set(data.field_keys || []);
    const extra = adapter.pageKeys().filter((k) => k && !known.has(k)).slice(0, 50);
    if (extra.length) gm("POST", `/fill/${saved.token}/fields`, { body: { fields: extra.map((key) => ({ key })) } }).catch(() => {});
  }

  // ── After the user submits: report the confirmation once ──
  document.addEventListener("click", (event) => {
    const button = event.target.closest && event.target.closest("button, input[type=submit]");
    if (button && (adapter.submits?.(button) || /submit|send application/i.test(`${button.textContent || ""} ${button.value || ""}`))) {
      sessionStorage.setItem(STORE + ":submit-clicked", String(Date.now()));
      watchConfirmation();
    }
  }, true);

  let watching = false;
  async function watchConfirmation() {
    if (watching || sessionStorage.getItem(STORE + ":reported") === saved.token) return;
    watching = true;
    const confirmed = await waitFor(() => adapter.confirmed(), 3 * 60 * 1000);
    watching = false;
    if (!confirmed) return;
    sessionStorage.setItem(STORE + ":reported", saved.token);
    // Personio shows the company's own message, in its language
    const text = clean((bodyText().match(SUCCESS) || [""])[0]) ||
      clean(document.querySelector(".application-content")?.textContent).slice(0, 200);
    try {
      const r = JSON.parse((await gm("POST", `/fill/${saved.token}/submitted`, { body: { url: location.href, confirmation: text } })).responseText);
      if (!shadow) panel("ApplAI");
      line(r.filing_error ? `Recorded as sent, but: ${r.filing_error}` : "Recorded as sent in ApplAI.", r.filing_error ? "warn" : "ok", true);
    } catch (error) {
      if (!shadow) panel("ApplAI");
      line(`Submitted, but ApplAI could not record it (${error.message}). Click Applied in the dashboard.`, "err", true);
    }
  }

  // A confirmation served at the form's own address is not filled again
  const start = () => (onFormPage && !(awaitingConfirmation && adapter.confirmed()) ? fill() : Promise.resolve())
    .then(() => { if (awaitingConfirmation) watchConfirmation(); });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, { once: true });
  else start();
})();
