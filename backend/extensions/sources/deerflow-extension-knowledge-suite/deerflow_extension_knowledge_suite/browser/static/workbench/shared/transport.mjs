/** Host transport: no browser-side provider calls, secret logs, or automatic replay. */
export const API = "/api/extensions/knowledge-platform";
export const enc = encodeURIComponent;

// A timeout, server failure or transport error may occur after a write was accepted.
const definiteRejections = new Set([400, 401, 403, 404, 405, 409, 412, 413, 415, 422, 423, 429]);
export const definiteWriteRejection = error => definiteRejections.has(error?.status);

export function transport(context, t) {
  function errorText(error, { write = false } = {}) {
    if (error?.code === "parse_already_finished") return t("Parsing has already finished. Refresh the status.", "解析已经结束，请刷新状态。");
    if (write && !definiteWriteRejection(error)) return t(
      "The submission outcome is unknown. Close this dialog and refresh to verify the result before submitting again.",
      "无法确认是否提交成功。请关闭弹窗并刷新核对结果，再决定是否重新提交。",
    );
    return ({
      400: t("The submitted values were rejected. Review them before retrying.", "提交的内容未通过校验，请修改后重试。"),
      401: t("Sign in to access the knowledge center.", "请登录后访问知识中心。"),
      403: t("You do not have permission for this action.", "你没有此操作权限。"),
      404: t("This item is no longer available.", "该资源已不可用。"),
      409: t("The resource is in use or has changed. Review and reload.", "资源正在使用或已变更，请核对后刷新。"),
      413: t("The request is too large.", "请求超出大小限制。"),
      415: t("This request format is not supported.", "此请求格式不受支持。"),
      422: t("Check the values and available provider capabilities.", "请核对字段和上游支持的功能。"),
      429: t("Too many requests. Wait before trying again.", "请求过多，请稍等后再试。"),
    })[error?.status] ?? t("The request failed. Refresh to try again.", "请求失败，请刷新后重试。");
  }

  async function api(path, { method = "GET", data, headers, body, signal } = {}) {
    context.signal.throwIfAborted();
    const response = await context.requestBackend(API + path, {
      method,
      headers: data === undefined ? headers : { "Content-Type": "application/json", ...headers },
      body: data === undefined ? body : JSON.stringify(data),
      signal: signal ? AbortSignal.any([signal, context.signal]) : context.signal,
    });
    if (!response.ok) {
      const error = Object.assign(new Error("Knowledge service request failed"), { status: response.status });
      if (response.status === 409) {
        try {
          const obj = await response.json();
          // Structured usage names only; never print an upstream error/body or headers.
          const detail = obj?.detail ?? {};
          if (detail.code === "parse_already_finished") error.code = detail.code;
          if (detail.code === "model_in_use") {
            error.code = detail.code;
            const names = rows => Array.isArray(rows) ? rows.slice(0, 50)
              .map(row => row?.name).filter(name => typeof name === "string" && name.trim()).map(name => name.slice(0, 256)) : [];
            const total = count => Number.isSafeInteger(count) && count > 0 ? count : 0;
            const details = detail.usage;
            error.modelUsage = {
              libraries: names(details?.knowledge_bases), libraryTotal: total(details?.knowledge_base_total),
              agents: names(details?.agents), agentTotal: total(details?.agent_total),
              memory: Array.isArray(details?.long_term_memory?.bindings) &&
                details.long_term_memory.bindings.some(binding => typeof binding === "string" && !!binding),
            };
          }
          const usage = detail.usage ?? detail.details?.usage ?? detail.details ?? obj.usage;
          if (usage && typeof usage === "object") {
            error.references = ["knowledge_bases", "agents"].flatMap(key =>
              Array.isArray(usage[key]) ? usage[key].slice(0, 12).map(row => row?.name ?? row?.title)
                .filter(name => typeof name === "string").map(name => name.slice(0, 120)) : [],
            );
          }
        } catch { /* the status message is the fallback */ }
      }
      throw error;
    }
    return response.status === 204 ? null : response.json();
  }

  return { api, errorText };
}
