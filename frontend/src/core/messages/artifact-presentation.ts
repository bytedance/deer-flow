import type { Message } from "@langchain/langgraph-sdk";

import { getMessageRunId } from "./run-duration";
import { getToolCalls } from "./tool-calls";
import { isErrorToolMessage } from "./tool-error";
import { indexToolResults } from "./tool-result";

export type IntermediateOutputVersions = ReadonlyMap<
  string,
  ReadonlySet<string>
>;

const SHA256 = /^[0-9a-f]{64}$/;
const OUTPUT_PREFIX = "/mnt/user-data/outputs/";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Match the producer's explicit call argument, even while a result streams. */
export function isMarkedIntermediate(markers: unknown, path: string): boolean {
  if (!isRecord(markers) || !Object.hasOwn(markers, path)) return false;
  const digest = markers[path];
  return typeof digest === "string" && SHA256.test(digest);
}

/** Read successful host receipts only, scoped to the owning run and path.
 * A missing history page or ambiguous result leaves the normal audit summary
 * visible. The hash compares versions of ONE path, never different files.
 */
export function getIntermediateOutputVersionsByRun(
  messages: readonly Message[],
) {
  const versions = new Map<string, Map<string, Set<string>>>();
  let results: ReturnType<typeof indexToolResults<Message>> | undefined;
  for (const [index, message] of messages.entries()) {
    const runId = getMessageRunId(message);
    if (message.type !== "ai" || !runId) continue;
    const calls = getToolCalls(message);
    for (const call of calls) {
      if (
        call.name !== "present_files" ||
        !call.id ||
        calls.filter((candidate) => candidate.id === call.id).length !== 1
      )
        continue;
      const requested = call.args.intermediate_sha256;
      if (!isRecord(requested)) continue;
      results ??= indexToolResults(messages);
      const matched = (results.get(index) ?? []).filter(
        (result) => result.type === "tool" && result.tool_call_id === call.id,
      );
      const result = matched[0];
      if (
        matched.length !== 1 ||
        result?.type !== "tool" ||
        (result.name != null && result.name !== "present_files") ||
        (getMessageRunId(result) != null &&
          getMessageRunId(result) !== runId) ||
        isErrorToolMessage(result)
      )
        continue;
      const entries: unknown =
        result.additional_kwargs?.deerflow_intermediate_artifacts;
      if (!Array.isArray(entries)) continue;
      const requestedDigests = new Set(Object.values(requested));
      for (const entry of entries) {
        if (
          !isRecord(entry) ||
          typeof entry.path !== "string" ||
          !entry.path.startsWith(OUTPUT_PREFIX) ||
          typeof entry.sha256 !== "string" ||
          !SHA256.test(entry.sha256) ||
          !requestedDigests.has(entry.sha256)
        )
          continue;
        let paths = versions.get(runId);
        if (!paths) {
          paths = new Map();
          versions.set(runId, paths);
        }
        let hashes = paths.get(entry.path);
        if (!hashes) {
          hashes = new Set();
          paths.set(entry.path, hashes);
        }
        hashes.add(entry.sha256);
      }
    }
  }
  return versions;
}
