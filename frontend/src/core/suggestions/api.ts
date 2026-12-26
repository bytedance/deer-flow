import { fetch } from "@/core/api/fetcher";
import { getBackendBaseURL } from "@/core/config";

export interface SuggestionsConfigResponse {
  enabled: boolean;
}

export async function loadSuggestionsConfig(): Promise<SuggestionsConfigResponse> {
  const response = await fetch(`${getBackendBaseURL()}/api/suggestions/config`);
  if (!response.ok) {
    if (response.status === 404) {
      // Fallback to true if the backend is older
      return { enabled: true };
    }
    throw new Error(
      `Failed to load suggestions config: ${response.statusText}`,
    );
  }
  return response.json() as Promise<SuggestionsConfigResponse>;
}

export async function requestSuggestion(
  threadId: string,
  messages: { role: string; content: string }[],
  modelName: string | undefined,
  signal: AbortSignal,
): Promise<string | undefined> {
  const response = await fetch(
    `${getBackendBaseURL()}/api/threads/${encodeURIComponent(threadId)}/suggestions`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ messages, model_name: modelName }),
      signal,
    },
  );
  if (!response.ok) return;
  const { suggestions } = (await response.json()) as { suggestions?: unknown };
  if (Array.isArray(suggestions) && typeof suggestions[0] === "string") {
    return suggestions[0].trim();
  }
}
