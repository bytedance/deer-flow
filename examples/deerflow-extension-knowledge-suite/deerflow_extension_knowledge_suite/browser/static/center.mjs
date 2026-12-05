import { copy } from "./copy.mjs";

const API = "/api/extensions/knowledge-platform";
const TENANT_SCOPE = "tenant";
const enc = encodeURIComponent;
const MAX_FILE = 16 * 1024 * 1024;

export function libraryLabel(item, words) {
  return typeof item.title === "string" && item.title.trim() ? item.title : words.unnamedLibrary;
}

export function documentPaging(data) {
  return {
    previous: data.page > 1 ? data.page - 1 : null,
    next: data.page * data.page_size < data.total ? data.page + 1 : null,
  };
}

// No host imports, provider credentials, persistence or automatic write retries.
export function mountCenter(root, context) {
  const w = copy[context.locale.startsWith("zh") ? "zh" : "en"];
  const make = (tag, text = "", attrs = {}) => {
    const node = document.createElement(tag);
    node.textContent = text;
    for (const [key, value] of Object.entries(attrs))
      node.setAttribute(key, value);
    return node;
  };
  const listen = (node, event, handler) =>
    node.addEventListener(event, handler, { signal: context.signal });
  const button = (text, handler) => {
    const node = make("button", text, { type: "button" });
    listen(node, "click", handler);
    return node;
  };
  const field = (label, node) => {
    const wrapper = make("label", label);
    wrapper.append(node);
    return wrapper;
  };
  const select = (label, items) => {
    const node = make("select", "", { "aria-label": label });
    for (const [value, text] of items)
      node.append(make("option", text, { value }));
    return node;
  };
  const style = make("link", "", {
    rel: "stylesheet",
    crossorigin: "use-credentials",
    href: new URL("./styles.css", import.meta.url).href,
  });
  const shell = make("div", "", { class: "center" });
  const status = make("p", "", { role: "status" });
  const error = make("p", "", { role: "alert", class: "error" });
  const spaces = select(w.space, []);
  const spaceField = field(w.space, spaces);
  spaceField.hidden = true;
  const bases = select(w.base, []);
  const content = make("div");
  const adminPanel = make("section", "", { class: "admin-panel" });
  adminPanel.hidden = true;
  const adminButton = button(w.admin, () => {
    if (adminPanel.hidden) void run(showAdmin);
    else adminPanel.hidden = true;
  });
  adminButton.hidden = true;
  const reload = button(w.tenantReload, () => void run(loadSpaces));
  const intro = make("p", "", { class: "intro" });
  const selectors = make("div", "", { class: "selectors" });
  selectors.append(spaceField, field(w.base, bases), reload, adminButton);
  shell.append(
    make("h2", w.heading),
    intro,
    selectors,
    status,
    error,
    adminPanel,
    content,
  );
  root.append(style, shell);
  let disposed = false;
  let generation = 0;
  let controller = new AbortController();
  let busy = false;
  let tenantMode = null;
  let scopeLoad = 0;
  const scopeId = () => tenantMode ? TENANT_SCOPE : spaces.value;
  let latestResources = [];
  // Selection-scoped only. No browser storage across accounts or visits.
  let records = new Map();
  const active = (g) =>
    !disposed && !context.signal.aborted && g === generation;
  const message = (cause) =>
    ({
      401: tenantMode === false ? w.denied : w.tenantDenied,
      403: tenantMode === false ? w.denied : w.tenantDenied,
      404: w.unavailable,
      409: w.conflict,
      422: w.invalid,
    })[cause.status] ?? w.failed;
  async function request(path, options = {}) {
    const response = await context.requestBackend(path, {
      ...options,
      signal: controller.signal,
    });
    if (!response.ok)
      throw Object.assign(new Error("Knowledge request failed"), {
        status: response.status,
      });
    return response.json();
  }
  async function run(operation) {
    error.textContent = "";
    const pending = operation();
    const g = generation;
    try {
      await pending;
    } catch (cause) {
      if (active(g) && cause.name !== "AbortError") {
        status.textContent = "";
        error.textContent = message(cause);
      }
    }
  }
  function reset() {
    controller.abort();
    controller = new AbortController();
    generation++;
    records = new Map();
    error.textContent = "";
    status.textContent = "";
    content.replaceChildren();
  }

  async function showAdmin() {
    if (tenantMode !== false || adminButton.hidden) return;
    const openedAt = scopeLoad;
    const stillOpen = () =>
      !disposed && !context.signal.aborted && !adminPanel.hidden && openedAt === scopeLoad;
    adminPanel.hidden = false;
    adminPanel.replaceChildren(make("p", w.loading));
    const revisionData = await request(API + "/admin/access");
    if (!stillOpen()) return;
    const response = await fetch("/api/v1/admin/users", {
      credentials: "same-origin", redirect: "error", signal: context.signal,
    });
    if (!response.ok) throw Object.assign(new Error("Account list denied"), { status: response.status });
    const accounts = await response.json();
    if (!stillOpen()) return;
    const space = select(w.space, revisionData.spaces.map((item) => [item.id, item.title]));
    const resource = select(w.base, []);
    const user = select(w.user, accounts.filter((item) => !item.disabled).map((item) => [item.id, item.email]));
    const info = make("p", "", { role: "status" });
    const connection = select(w.connection, revisionData.connections.map((item) => [item.id, item.id]));
    const candidate = select(w.base, []);
    const rootSpace = select(w.space, revisionData.spaces.filter((item) => item.root).map((item) => [item.id, item.title]));
    let candidateConnection = "";
    const discover = button(w.discover, () => void run(async () => {
      if (!connection.value) return;
      const selected = connection.value;
      candidate.replaceChildren();
      candidateConnection = "";
      const result = await request(API + "/admin/connections/" + enc(selected) + "/candidates");
      if (connection.value !== selected || disposed || adminPanel.hidden) return;
      for (const item of result.items) candidate.append(make("option", libraryLabel(item, w), { value: item.id }));
      candidateConnection = selected;
    }));
    const bind = button(w.bindLibrary, () => void run(async () => {
      if (binding || !rootSpace.value || !candidate.value || candidateConnection !== connection.value) return;
      binding = true;
      bind.disabled = true;
      try {
        await request(API + "/admin/resources", {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ space: rootSpace.value, connection_id: connection.value, base_id: candidate.value, expected_revision: revisionData.revision }),
        });
        await showAdmin();
        status.textContent = w.bound;
      } finally {
        binding = false;
        bind.disabled = false;
      }
    }));
    let binding = false;
    listen(connection, "change", () => {
      candidateConnection = "";
      candidate.replaceChildren();
    });
    const bindingPanel = make("details");
    bindingPanel.append(make("summary", w.bindLibrary), field(w.connection, connection),
      field(w.space, rootSpace), discover, field(w.base, candidate), bind);
    const addViewer = make("input", "", { type: "checkbox" });
    const selections = new Map();
    const checkboxes = make("fieldset");
    checkboxes.append(make("legend", w.permissions));
    for (const op of ["browse", "capabilities", "status", "upload", "url", "manual", "reprocess", "cancel"]) {
      const input = make("input", "", { type: "checkbox" });
      selections.set(op, input);
      checkboxes.append(field(w[op] ?? op, input));
    }
    let saving = false;
    const activeSelection = () => revisionData.grants.find((item) =>
      item.space === space.value && item.resource === resource.value && item.user_id === user.value);
    function update() {
      const selected = activeSelection();
      for (const [op, input] of selections) input.checked = Boolean(selected?.operations.includes(op));
    }
    function updateResources() {
      const selected = revisionData.spaces.find((item) => item.id === space.value);
      resource.replaceChildren();
      for (const item of revisionData.resources.filter((item) => selected?.resources.includes(item.resource_id))) {
        resource.append(make("option", libraryLabel(item, w), { value: item.resource_id }));
      }
      update();
    }
    const save = button(w.saveGrant, () => void writeGrant(false));
    const revoke = button(w.revokeGrant, () => {
      if (globalThis.confirm(w.confirmRevoke)) void writeGrant(true);
    });
    async function writeGrant(revoking) {
      if (saving || !space.value || !resource.value || !user.value) return;
      const operations = revoking ? [] : [...selections].filter(([, input]) => input.checked).map(([op]) => op);
      if (!revoking && operations.length === 0) {
        info.textContent = w.chooseOperation;
        return;
      }
      saving = true;
      save.disabled = revoke.disabled = true;
      try {
        const target = { space: space.value, resource: resource.value, user_id: user.value, operations, expected_revision: revisionData.revision, add_viewer: !revoking && addViewer.checked };
        const data = await request(API + "/admin/access", {
          method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(target),
        });
        revisionData.revision = data.revision;
        revisionData.grants = revisionData.grants.filter((g) => g.space !== target.space || g.resource !== target.resource || g.user_id !== target.user_id);
        if (operations.length) revisionData.grants.push(target);
        update();
        info.textContent = revoking ? w.revoked : w.saved;
      } catch (cause) {
        if (!disposed && !context.signal.aborted) info.textContent = message(cause);
      } finally {
        saving = false;
        save.disabled = revoke.disabled = false;
      }
    }
    listen(space, "change", updateResources);
    listen(resource, "change", update);
    listen(user, "change", update);
    updateResources();
    adminPanel.replaceChildren(make("h3", w.admin), make("p", w.memberHint), field(w.space, space),
      field(w.base, resource), field(w.user, user), field(w.addViewer, addViewer), checkboxes, save, revoke, info, bindingPanel);
  }

  async function loadSpaces() {
    reset();
    const g = generation;
    const load = ++scopeLoad;
    adminButton.hidden = adminPanel.hidden = spaceField.hidden = true;
    adminPanel.replaceChildren();
    spaces.disabled = bases.disabled = true;
    spaces.replaceChildren();
    bases.replaceChildren();
    latestResources = [];
    status.textContent = w.loading;
    const data = await request(`${API}/spaces`);
    if (!active(g)) return;
    tenantMode = data.mode === "tenant_roles";
    intro.textContent = tenantMode ? w.tenantIntro : w.intro;
    reload.textContent = tenantMode ? w.tenantReload : w.reload;
    selectors.setAttribute("data-mode", tenantMode ? "tenant_roles" : "explicit");
    if (tenantMode) {
      // The server's synthetic tenant scope is a route detail, not a selector.
      if (!data.items.some((item) => item.space_id === TENANT_SCOPE)) {
        status.textContent = w.tenantNoBases;
        return;
      }
    } else {
      spaceField.hidden = false;
      for (const item of data.items)
        spaces.append(make("option", item.title, { value: item.space_id }));
      spaces.disabled = data.items.length === 0;
      void context.requestBackend(API + "/admin/access", { signal: context.signal })
        .then((response) => {
          if (!disposed && !context.signal.aborted && load === scopeLoad && response.ok)
            adminButton.hidden = false;
        })
        .catch(() => {});
      if (!data.items.length) {
        status.textContent = w.noSpaces;
        return;
      }
    }
    await run(loadSpace);
  }
  async function loadSpace() {
    reset();
    const g = generation;
    bases.disabled = true;
    bases.replaceChildren();
    status.textContent = w.loading;
    const data = await request(`${API}/spaces/${enc(scopeId())}`);
    if (!active(g)) return;
    for (const item of data.resources) {
      bases.append(make("option", libraryLabel(item, w), { value: item.resource_id }));
    }
    bases.disabled = data.resources.length === 0;
    latestResources = data.resources;
    if (!data.resources.length) {
      status.textContent = tenantMode ? w.tenantNoBases : w.noBases;
      return;
    }
    await loadResource(data.resources);
  }
  async function loadResource(resources) {
    const item = resources.find((r) => r.resource_id === bases.value);
    if (!item) return;
    reset();
    const g = generation;
    const prefix = `${API}/spaces/${enc(scopeId())}/resources/${enc(item.resource_id)}`;
    status.textContent = w.loading;
    const details = make("details");
    details.append(
      make("summary", w.details),
      make(
        "pre",
        JSON.stringify(
          {
            provider: item.provider,
            connection: item.connection_id,
            knowledge_base: item.native_base_id,
            dataset: item.dataset_id,
            processing: item.processing,
          },
          null,
          2,
        ),
      ),
    );
    content.append(details);
    const directory = make("section", "", { class: "directory" });
    async function showDocuments(page, inspect) {
      const data = await request(prefix + "/documents?page=" + enc(page));
      if (!active(g)) return;
      directory.replaceChildren(make("h3", w.documents));
      const list = make("ul", "", { class: "document-list" });
      for (const item of data.items) {
        const row = make("li");
        row.append(make("strong", item.title || w.untitled), make("span", w[item.status] ?? w.unknown));
        if (inspect) row.append(button(w.lookup, () => void run(() => inspect(item.id))));
        list.append(row);
      }
      directory.append(data.items.length ? list : make("p", w.noDocuments));
      const pages = documentPaging(data);
      const nav = make("div", "", { class: "selectors" });
      if (pages.previous) nav.append(button(w.previous, () => void run(() => showDocuments(pages.previous, inspect))));
      if (pages.next) nav.append(button(w.next, () => void run(() => showDocuments(pages.next, inspect))));
      directory.append(nav);
    }
    function loadDirectory(inspect = null) {
      if (item.operations?.includes("browse")) {
        directory.replaceChildren(make("h3", w.documents), make("p", w.loading));
        void run(() => showDocuments(1, inspect));
      }
    }
    content.append(directory);
    const future = make("section", "", { class: "future" });
    future.append(make("h3", w.future), make("p", w.futureText));
    let capabilities;
    try {
      capabilities = await request(`${prefix}/capabilities`);
    } catch (cause) {
      if (!active(g)) return;
      status.textContent = "";
      loadDirectory();
      content.append(
        make("p", cause.status === 403 ? (tenantMode ? w.tenantBrowseOnly : w.browseOnly) : message(cause)),
        future,
      );
      return;
    }
    if (!active(g)) return;
    status.textContent = "";
    const operations = new Set(capabilities.operations);
    const supported = new Set(capabilities.processing_options);
    const section = make("section");
    const taskSection = make("section");
    let uncertain = false;
    let readEpoch = 0;
    const readVersions = new Map();
    const warning = make("div", "", { class: "warning" });
    warning.hidden = true;
    const acknowledge = button(w.reconcile, () => {
      uncertain = false;
      warning.hidden = true;
      controls();
    });
    warning.append(make("p", w.uncertain), acknowledge);
    const mutationControls = [];
    const controls = () => {
      for (const node of mutationControls) node.disabled = busy || uncertain;
      spaces.disabled = bases.disabled = reload.disabled = busy;
    };
    const write = async (action, operation) => {
      if (busy || uncertain || !active(g)) return;
      readEpoch++;
      busy = true;
      controls();
      error.textContent = "";
      let submitted = false;
      try {
        // Refresh capabilities before every explicit write; server admission is authoritative.
        const fresh = await request(`${prefix}/capabilities`);
        if (!active(g)) return;
        if (!fresh.operations.includes(action))
          throw Object.assign(new Error("Unsupported"), { status: 422 });
        submitted = true;
        const result = await operation();
        if (!active(g)) return;
        record(result);
        status.textContent = w.accepted;
      } catch (cause) {
        if (active(g) && cause.name !== "AbortError") {
          error.textContent = message(cause);
          if (submitted) {
            uncertain = true;
            warning.hidden = false;
          }
        }
      } finally {
        busy = false;
        if (active(g)) controls();
      }
    };
    const jsonWrite = (path, body) =>
      request(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    section.append(make("h3", w.import), warning);
    const kinds = ["manual", "url", "upload"].filter((kind) =>
      operations.has(kind),
    );
    if (kinds.length) {
      const form = make("form");
      const kind = select(
        w.import,
        kinds.map((k) => [k, w[k]]),
      );
      const title = make("input", "", { maxlength: "500" });
      const text = make("textarea", "", { rows: "7", maxlength: "1000000" });
      const url = make("input", "", { type: "url" });
      const file = make("input", "", { type: "file" });
      const titleField = field(w.title, title),
        textField = field(w.content, text),
        urlField = field(w.address, url),
        fileField = field(w.file, file);
      form.append(
        field(w.import, kind),
        titleField,
        textField,
        urlField,
        fileField,
      );
      const updateKind = () => {
        titleField.hidden = kind.value === "upload";
        textField.hidden = kind.value !== "manual";
        urlField.hidden = kind.value !== "url";
        fileField.hidden = kind.value !== "upload";
      };
      listen(kind, "change", updateKind);
      updateKind();
      const optionFields = new Map();
      const options = make("details");
      options.append(make("summary", w.options), make("p", tenantMode ? w.tenantDefaults : w.defaults));
      for (const [key, label] of [
        ["summary_enabled", w.summary],
        ["graph_enabled", w.graph],
      ]) {
        if (!supported.has(key)) continue;
        const node = select(label, [
          ["", w.inherit],
          ["true", w.yes],
          ["false", w.no],
        ]);
        options.append(field(label, node));
        optionFields.set(key, node);
      }
      if (supported.has("chunk_size") && supported.has("chunk_overlap")) {
        for (const [key, label, min, max] of [
          ["chunk_size", w.chunkSize, 64, 8192],
          ["chunk_overlap", w.overlap, 0, 4096],
        ]) {
          const node = make("input", "", {
            type: "number",
            min,
            max,
            step: "1",
          });
          options.append(field(label, node));
          optionFields.set(key, node);
        }
      }
      form.append(options);
      const validation = make("p", "", { role: "alert", class: "error" });
      const submit = make("button", w.submit, {
        type: "submit",
        class: "primary",
      });
      mutationControls.push(submit);
      form.append(validation, submit);
      section.append(form);
      listen(form, "submit", (event) => {
        event.preventDefault();
        validation.textContent = "";
        const processing = {};
        for (const [key, node] of optionFields) {
          if (node.value !== "")
            processing[key] = key.startsWith("chunk_")
              ? Number(node.value)
              : node.value === "true";
        }
        const size = processing.chunk_size,
          overlap = processing.chunk_overlap;
        if (
          (size === undefined) !== (overlap === undefined) ||
          (size !== undefined &&
            (!Number.isInteger(size) ||
              size < 64 ||
              size > 8192 ||
              !Number.isInteger(overlap) ||
              overlap < 0 ||
              overlap > 4096 ||
              overlap >= size))
        ) {
          validation.textContent = w.badChunks;
          return;
        }
        const mode = kind.value;
        if (mode === "manual" && (!title.value.trim() || !text.value.trim())) {
          validation.textContent = w.required;
          return;
        }
        if (mode === "url") {
          try {
            const parsed = new URL(url.value);
            if (
              !["http:", "https:"].includes(parsed.protocol) ||
              parsed.username ||
              parsed.password ||
              parsed.hash
            )
              throw new Error();
          } catch {
            validation.textContent = w.badUrl;
            return;
          }
        }
        const selected = file.files?.[0];
        if (
          mode === "upload" &&
          (!selected || !selected.size || selected.size > MAX_FILE)
        ) {
          validation.textContent = w.fileSize;
          return;
        }
        const body = {
          kind: mode,
          title: title.value,
          processing,
          ...(mode === "manual" ? { content: text.value } : { url: url.value }),
        };
        // Serialize now, before async admission, so edits cannot alter the admitted request.
        const encoded = JSON.stringify(body);
        void write(mode, () =>
          mode === "upload"
            ? request(`${prefix}/files?filename=${enc(selected.name)}`, {
                method: "POST",
                headers: {
                  "Content-Type": "application/octet-stream",
                  "X-Processing-Options": JSON.stringify(processing),
                },
                body: selected,
              })
            : request(`${prefix}/documents`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: encoded,
              }),
        );
      });
    } else section.append(make("p", w.noImport));
    taskSection.append(make("h3", w.tasks), make("p", w.taskIntro));
    const rows = make("div", "", { class: "records" });
    const record = (result) => {
      if (
        !result ||
        typeof result.document_id !== "string" ||
        result.provider !== item.provider ||
        result.connection_id !== item.connection_id ||
        result.dataset_id !== item.dataset_id
      )
        throw new Error("Invalid resource response");
      records.set(result.document_id, result);
      if (records.size > 50) records.delete(records.keys().next().value);
      renderRecords();
    };
    const lookup = async (id) => {
      if (busy) return;
      const epoch = readEpoch;
      const version = (readVersions.get(id) ?? 0) + 1;
      readVersions.set(id, version);
      const result = await request(`${prefix}/documents/${enc(id)}`);
      if (
        active(g) &&
        epoch === readEpoch &&
        version === readVersions.get(id) &&
        !busy
      )
        record(result);
    };
    loadDirectory(operations.has("status") ? lookup : null);
    if (operations.has("status")) {
      const form = make("form", "", { class: "lookup" });
      const id = make("input", "", { required: "", maxlength: "256" });
      const submit = make("button", w.lookup, { type: "submit" });
      form.append(field(w.document, id), submit);
      taskSection.append(form);
      listen(form, "submit", (event) => {
        event.preventDefault();
        if (!id.value.trim()) return;
        submit.disabled = true;
        void run(() => lookup(id.value.trim())).finally(() => {
          if (active(g)) submit.disabled = false;
        });
      });
    }
    function renderRecords() {
      rows.replaceChildren();
      mutationControls.splice(
        0,
        mutationControls.length,
        ...mutationControls.filter((node) => content.contains(node)),
      );
      for (const result of records.values()) {
        const row = make("article");
        const stateKey =
          result.state === "failed" ? "failedState" : result.state;
        const state = [
          "unknown",
          "queued",
          "running",
          "completed",
          "failedState",
          "cancelled",
        ].includes(stateKey)
          ? w[stateKey]
          : w.unknown;
        row.append(
          make("h4", result.document_id),
          make(
            "p",
            `${w.state}: ${state} · ${result.searchable === true ? w.searchable : w.notSearchable}`,
          ),
        );
        const raw = make("details");
        raw.append(
          make("summary", w.providerState),
          make("pre", String(result.provider_state)),
        );
        row.append(raw);
        const actions = make("div", "", { class: "actions" });
        if (operations.has("status"))
          actions.append(
            button(w.refresh, () => void run(() => lookup(result.document_id))),
          );
        for (const action of ["reprocess", "cancel"]) {
          if (!operations.has(action)) continue;
          const confirm = make("span", "", { class: "confirmation" });
          confirm.hidden = true;
          const trigger = button(w[action], () => {
            confirm.hidden = false;
          });
          const yes = button(w.confirm, () => {
            confirm.hidden = true;
            void write(action, () =>
              jsonWrite(
                `${prefix}/documents/${enc(result.document_id)}/${action}`,
                {},
              ),
            );
          });
          mutationControls.push(trigger, yes);
          confirm.append(
            make(
              "span",
              action === "cancel" ? w.confirmCancel : w.confirmReprocess,
            ),
            yes,
            button(w.back, () => {
              confirm.hidden = true;
            }),
          );
          actions.append(trigger, confirm);
        }
        row.append(actions);
        rows.append(row);
      }
      controls();
    }
    taskSection.append(rows, make("p", w.snapshots, { class: "note" }));
    content.append(section, taskSection, future);
    controls();
  }
  // One current-resource list; avoid accumulating handlers on repeated reloads.
  listen(spaces, "change", () => {
    if (!busy && tenantMode === false) void run(loadSpace);
  });
  listen(bases, "change", () => {
    if (!busy) void run(() => loadResource(latestResources));
  });
  if (!context.requestBackend) error.textContent = w.oldHost;
  else void run(loadSpaces);
  return {
    dispose() {
      disposed = true;
      controller.abort();
      generation++;
      records.clear();
      root.replaceChildren();
    },
  };
}
