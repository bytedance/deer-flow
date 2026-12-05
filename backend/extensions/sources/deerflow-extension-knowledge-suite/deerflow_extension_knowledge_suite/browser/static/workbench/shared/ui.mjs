/** Scoped native DOM, focus-safe dialogs and one-shot form submissions. */
import { definiteWriteRejection, transport } from "./transport.mjs";

/** Keep an element in the native top layer until its own CSS exit ends. */
export function beginDialogExit(node) {
  if (!node.open) return null;
  node.setAttribute("data-drawer-closing", "");
  node.inert = true;
  const animation = node.getAnimations?.().find(item =>
    ["kb-model-drawer-out", "kb-dialog-out", "kb-popover-out"].includes(item.animationName));
  return animation ? animation.finished.catch(() => {}) : null;
}

/** A short, non-blocking notification inside the current native dialog. */
export function mountStatusToast(el, container, signal) {
  const node = el("div", "", { class: "kb-settings-toast", role: "status", "aria-atomic": "true" });
  container.append(node);
  let timer;
  function clear() {
    clearTimeout(timer);
    node.replaceChildren();
  }
  function show(message, tone = "success") {
    if (signal.aborted) return;
    clear();
    node.setAttribute("data-tone", tone);
    node.append(el("span", tone === "error" ? "×" : "✓", { class: "kb-settings-toast-icon", "aria-hidden": "true" }),
      el("span", message));
    timer = setTimeout(clear, 2600);
  }
  signal.addEventListener("abort", clear, { once: true });
  return { show, clear };
}

export function ui(root, context) {
  const zh = context.locale.startsWith("zh");
  const t = (en, cn) => zh ? cn : en;
  const el = (tag, text = "", attrs = {}) => {
    const node = document.createElement(tag);
    node.textContent = text ?? "";
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
  };
  const listen = (node, event, callback, signal = context.signal) =>
    node.addEventListener(event, callback, { signal });
  const button = (label, callback, attrs = {}) => {
    const node = el("button", label, { type: "button", ...attrs });
    listen(node, "click", callback);
    return node;
  };
  const field = (form, name, title, options = {}) => {
    const label = el("label", "", options.type === "checkbox" ? { class: "kb-checkbox" } : {});
    const caption = el("span", title);
    const { kind = "input", value = "", choices = [], ...attributes } = options;
    const input = el(kind, "", { name, ...attributes });
    for (const [id, label] of choices) input.append(el("option", label, { value: id }));
    input.value = value;
    label.append(caption, input);
    form.append(label);
    return input;
  };
  const { api, errorText } = transport(context, t);

  const dialogs = el("div", "", { class: "kb-dialogs" });
  let activeDialog;
  function dialog(title, trigger, kind = "drawer", { dismissOnBackdrop = false, dismissOnEscape = true } = {}) {
    activeDialog?.closeNow(false);
    const scope = new AbortController();
    const motion = kind.split(" ").some(part => part === "drawer" || part === "kb-drawer")
      ? "drawer" : kind === "kb-tag-picker" ? "popover" : "modal";
    const node = el("dialog", "", { "aria-labelledby": "df-kb-dialog-title", class: kind, "data-kb-dialog-motion": motion });
    const header = el("header", "", { class: "kb-dialog-header" });
    const panel = el("div", "", { class: "kb-dialog-body" });
    const status = el("p", "", { role: "status" });
    const error = el("p", "", { role: "alert", class: "kb-error" });
    let closed = false, closing = false, inFlight = false, uncertain = false, beforeClose;
    const writeControls = new Set();
    function clear(restore = true) {
      if (closed) return;
      closed = true;
      scope.abort();
      if (activeDialog?.node === node) {
        dialogs.replaceChildren();
        activeDialog = undefined;
        if (restore) trigger?.focus?.();
      }
    }
    function closeNow(restore = true) {
      if (closed) return;
      if (node.open && node.close) node.close();
      clear(restore);
    }
    function close() {
      if (closing || closed) return;
      closing = true;
      const exit = beginDialogExit(node);
      // Stop reads/tests and clear draft credentials before the visual exit.
      // A replacement or navigation can still forcibly remove this node.
      scope.abort();
      if (!exit) { closeNow(); return; }
      return exit.then(() => closeNow());
    }
    const waiting = t("Wait for the current submission to finish.", "请等待当前提交完成。");
    function requestClose() {
      if (closing || closed) return;
      if (inFlight) {
        status.textContent = waiting;
        return;
      }
      if (beforeClose?.(requestClose) === false) return;
      close();
    }
    const setBeforeClose = hook => { beforeClose = hook; };
    const allowsNavigation = () => {
      if (closing || closed) return true;
      if (inFlight) { status.textContent = waiting; return false; }
      return beforeClose?.(requestClose) !== false;
    };
    const heading = el("h2", title, { id: "df-kb-dialog-title" });
    const closeButton = button(t("Close", "关闭"), requestClose);
    header.append(heading, closeButton);
    node.append(header, status, error, panel);
    dialogs.replaceChildren(node);
    listen(node, "close", () => clear(), scope.signal);
    // Keep preventing the browser's default cancel during the exit itself.
    node.addEventListener("cancel", event => {
      event.preventDefault();
      if (dismissOnEscape) requestClose();
    });
    if (dismissOnBackdrop) {
      // A native dialog retargets backdrop pointer events to the dialog.
      // Require both ends of the gesture outside; dragging out from a field
      // or clicking the drawer's own padding must not discard the form.
      const outside = event => {
        if (event.target !== node) return false;
        const { left, right, top, bottom } = node.getBoundingClientRect();
        return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom;
      };
      let startedOutside = false;
      listen(node, "pointerdown", event => { startedOutside = event.button === 0 && outside(event); }, scope.signal);
      listen(node, "pointercancel", () => { startedOutside = false; }, scope.signal);
      listen(node, "click", event => {
        const dismiss = startedOutside && outside(event);
        startedOutside = false;
        if (dismiss) requestClose();
      }, scope.signal);
    }
    node.showModal?.();
    function report(cause, options) {
      if (!scope.signal.aborted && !context.signal.aborted) {
        error.textContent = errorText(cause, options) + (cause.references?.length ? " " + cause.references.join(" · ") : "");
      }
    }
    function run(action) {
      error.textContent = "";
      return Promise.resolve().then(action).catch(cause => report(cause));
    }
    function form(label, action, { write = true } = {}) {
      const form = el("form", "");
      const submit = el("button", label, { type: "submit", class: write ? "kb-primary" : "" });
      if (write) {
        writeControls.add(submit);
        submit.disabled = uncertain;
      }
      listen(form, "submit", event => {
        event.preventDefault();
        if (submit.disabled || scope.signal.aborted || inFlight || (write && uncertain)) return;
        submit.disabled = true;
        inFlight = write;
        void run(async () => {
          try {
            await action(submit);
          } catch (cause) {
            if (write && !scope.signal.aborted && !context.signal.aborted) {
              // Restore deliberate resubmission only when the server rejected the write definitively.
              if (definiteWriteRejection(cause)) submit.disabled = false;
              else {
                uncertain = true;
                for (const control of writeControls) control.disabled = true;
              }
            }
            report(cause, { write });
          } finally {
            inFlight = false;
            if (status.textContent === waiting) status.textContent = "";
            if (!write && !scope.signal.aborted) submit.disabled = false;
          }
        });
      }, scope.signal);
      function finish({ actions, feedback } = {}) {
        if (actions?.length || feedback) {
          const footer = el("footer", "", { class: "kb-dialog-footer" });
          if (feedback) footer.append(feedback);
          const controls = el("div", "", { class: "kb-actions kb-dialog-footer-controls" });
          controls.append(...(actions ?? []), submit);
          footer.append(controls);
          form.append(footer);
        } else form.append(submit);
        panel.append(form);
      }
      return { form, submit, finish };
    }
    return activeDialog = { node, header, heading, closeButton, panel, status, error, signal: scope.signal, run, report, form, close, closeNow, requestClose, setBeforeClose, allowsNavigation };
  }

  return { zh, t, el, listen, button, field, api, errorText, dialogs, dialog, closeDialog: () => activeDialog?.closeNow(),
    allowsNavigation: () => activeDialog?.allowsNavigation() ?? true };
}

export function items(data) {
  return Array.isArray(data?.items) ? data.items : Array.isArray(data) ? data : [];
}

export function safeDate(value, locale) {
  if (!value || typeof value !== "string") return "";
  const date = new Date(value);
  return Number.isNaN(+date) ? "" : new Intl.DateTimeFormat(locale).format(date);
}
