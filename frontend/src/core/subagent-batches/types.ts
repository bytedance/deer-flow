export type SubagentBatchStatus =
  | "queued"
  | "running"
  | "paused"
  | "completed"
  | "failed"
  | "cancelled";

export type SubagentBatchItemStatus =
  | "pending"
  | "queued"
  | "leased"
  | "running"
  | "succeeded"
  | "outcome_unknown"
  | "failed"
  | "cancelled";

export type SubagentBatchCounts = Record<
  Exclude<SubagentBatchItemStatus, "outcome_unknown">,
  number
> & { outcome_unknown?: number };

export type SubagentBatch = {
  id: string;
  title: string;
  subagent_type: string;
  status: SubagentBatchStatus;
  total_items: number;
  max_live_items: number;
  max_running_items: number;
  max_attempts: number;
  recovery_policy?: "retry" | "conservative";
  counts: SubagentBatchCounts;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
  continuation_status?:
    | "pending"
    | "dispatching"
    | "dispatched"
    | "suppressed"
    | "cancelled";
  continuation_run_id?: string | null;
};

export type SubagentBatchItem = {
  id: string;
  batch_id: string;
  item_key: string;
  position: number;
  status: SubagentBatchItemStatus;
  attempt: number;
  attempt_id?: string | null;
  dispatch_started_at?: string | null;
  model_name: string | null;
  result_preview: string | null;
  acceptance_criteria?: string[] | null;
  acceptance_verdict?: Record<string, unknown> | null;
  result_truncated: boolean;
  error: string | null;
  stop_reason: string | null;
  token_usage: Record<string, number> | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
};

export type SubagentBatchEvidenceSource = {
  id: string;
  provider: "ragflow";
  dataset_id: string;
  document_id: string;
  chunk_id: string;
  dataset_name: string;
  document_name: string;
  text: string;
  pages: number[];
  truncated: boolean;
};

export type SubagentBatchEvidence = {
  version: 1;
  sources: SubagentBatchEvidenceSource[];
  omitted_count: number;
};

export type SubagentBatchItemDetail = {
  id: string;
  item_key: string;
  position: number;
  status: SubagentBatchItemStatus;
  attempt: number;
  attempt_id?: string | null;
  dispatch_started_at?: string | null;
  model_name: string | null;
  report: string | null;
  report_truncated: boolean;
  error: string | null;
  stop_reason: string | null;
  acceptance_criteria: string[] | null;
  acceptance_verdict: Record<string, unknown> | null;
  evidence: SubagentBatchEvidence | null;
  started_at: string | null;
  completed_at: string | null;
  updated_at: string;
};

export function summarizeBatchChecks({
  acceptance_criteria: criteria,
  acceptance_verdict: verdict,
}: Pick<SubagentBatchItem, "acceptance_criteria" | "acceptance_verdict">) {
  if (criteria === null || (Array.isArray(criteria) && criteria.length === 0)) {
    return verdict == null ? "none" : "unavailable";
  }
  if (
    !Array.isArray(criteria) ||
    criteria.some((c) => typeof c !== "string" || !c.trim())
  ) {
    return "unavailable";
  }

  // The checker emits one leaf per criterion in order. `unchecked` repeats
  // inconclusive leaves; missing or mismatched evidence cannot prove a check.
  const leaves = Array.isArray(verdict?.leaves) ? verdict.leaves : [];
  if (leaves.length > criteria.length) return "unavailable";
  let passed = 0;
  let failed = 0;
  for (const [index, criterion] of criteria.entries()) {
    const leaf = leaves[index];
    if (leaf?.criterion !== criterion || leaf.checked !== true) continue;
    if (leaf.holds === true) passed++;
    if (leaf.holds === false) failed++;
  }
  return { passed, failed, unverified: criteria.length - passed - failed };
}

export function isActiveSubagentBatch(batch: SubagentBatch): boolean {
  return (
    ["queued", "running", "paused"].includes(batch.status) ||
    batch.continuation_status === "pending" ||
    batch.continuation_status === "dispatching"
  );
}

export function completedSubagentBatchItems(batch: SubagentBatch): number {
  return batch.counts.succeeded + batch.counts.failed + batch.counts.cancelled;
}

export function subagentBatchProgress(batch: SubagentBatch): number {
  if (!Number.isFinite(batch.total_items) || batch.total_items <= 0) return 0;
  const completed = completedSubagentBatchItems(batch);
  if (!Number.isFinite(completed)) return 0;
  return Math.min(100, Math.max(0, (completed / batch.total_items) * 100));
}
