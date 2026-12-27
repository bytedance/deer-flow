import type { Message, Run, Thread } from "@langchain/langgraph-sdk";

import type { ReasoningEffortValue } from "@/core/models/reasoning";

import type { Todo } from "../todos";

/** Gateway status outside the SDK's closed RunStatus union. */
export type AppRunStatus = Run["status"] | "waiting_for_input";
export type AppRun = Omit<Run, "status"> & { status: AppRunStatus };

export interface GoalState {
  objective: string;
  status: "active";
  created_at: string;
  updated_at: string;
  continuation_count: number;
  max_continuations: number;
  no_progress_count: number;
  max_no_progress_continuations: number;
  last_evaluation?: {
    satisfied: boolean;
    blocker:
      | "none"
      | "missing_evidence"
      | "needs_user_input"
      | "run_failed"
      | "external_wait"
      | "goal_not_met_yet";
    reason: string;
    evidence_summary?: string;
    run_id?: string;
    evaluated_at?: string;
    progress_key?: string;
    stand_down_reason?: string;
  };
}

/**
 * The record of the latest met goal (the `goal_outcome` channel). Only the
 * checkpoint write that clears a satisfied goal writes it, and every other
 * goal write removes it; `contracts/thread_goal_contract.json` pins the keys.
 * Named apart from the scheduled-run `GoalOutcome` in `core/scheduled-tasks`.
 */
export interface ThreadGoalOutcome {
  status: "achieved";
  objective: string;
  /** The met goal's `created_at`; empty for a goal stored without one. */
  goal_created_at: string;
  achieved_at: string;
  continuation_count: number;
  max_continuations: number;
  reason: string;
  relied_on_assumption: boolean;
  /** The reply the verdict judged: the latest visible AI message with text. */
  reply_message_id: string | null;
}

export interface ArtifactEntry {
  handle: string;
  tool_name: string;
  tool_call_id: string;
  call_index: number;
  artifact_type: string;
  display_name: string;
  real_ref: string;
  mime_type?: string | null;
  created_at?: string;
  consumed_by?: string[];
}

export interface AgentThreadState extends Record<string, unknown> {
  title: string;
  messages: Message[];
  artifacts?: string[];
  todos?: Todo[];
  goal?: GoalState | null;
  goal_outcome?: ThreadGoalOutcome | null;
  applied_run_inputs?: { run_id: string; ids: string[] } | null;
  tool_artifacts?: ArtifactEntry[];
}

export interface AgentClientContext {
  name?: string;
  capabilities?: Record<string, boolean>;
  preferences?: Record<string, string | number | boolean>;
}

export interface AgentThreadContext extends Record<string, unknown> {
  thread_id: string;
  model_name: string | undefined;
  thinking_enabled: boolean;
  is_plan_mode: boolean;
  subagent_enabled: boolean;
  reasoning_effort?: ReasoningEffortValue;
  tool_approval_mode?: "ask" | "auto" | "full";
  agent_name?: string;
  client?: AgentClientContext;
}

export type ThreadExecutionStatus =
  | "queued"
  | "running"
  | "completed"
  | "failed"
  | "waiting"
  | "stopped";

export interface AgentThread extends Thread<AgentThreadState> {
  /** Missing or null when no owned run is known. */
  execution_status?: ThreadExecutionStatus | null;
  /** Latest owned run admission, used to distinguish newer chat turns from scheduler events. */
  execution_created_at?: string | null;
  /** Thread detail only: identifies the run in the rendered message feed. */
  execution_run_id?: string | null;
  context?: AgentThreadContext;
  /**
   * Thread search only: a server-originated run of the viewer (schedule, IM,
   * GitHub, extension) changed since the viewer last opened the thread.
   * `null`/absent when unknown (another endpoint, or no SQL read state).
   */
  unread?: boolean | null;
}

export interface RunMessage {
  run_id: string;
  seq: number;
  content: Message;
  metadata: {
    caller: string;
    [key: string]: unknown;
  };
  created_at: string;
}

export interface ThreadContextUsageBreakdown {
  total_tokens: number;
  percentage: number | null;
  remaining_tokens: number | null;
  system_prompt_tokens: number;
  builtin_tools_tokens: number;
  mcp_tools_tokens: number;
  skill_body_tokens: number;
  memory_tokens: number;
  task_state_tokens: number;
  other_injection_tokens: number;
  conversation_tokens: number;
  tool_result_tokens: number;
  model_name: string | null;
  context_window: number | null;
  captured_at: string | null;
}

export interface ThreadContextUsage {
  token_count: number;
  max_context_tokens: number | null;
  percentage: number | null;
  breakdown?: ThreadContextUsageBreakdown | null;
}

export interface ThreadTokenUsageResponse {
  thread_id: string;
  active_usage_tracked?: boolean;
  total_tokens: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_runs: number;
  by_model: Record<string, { tokens: number; runs: number }>;
  by_caller: {
    lead_agent: number;
    subagent: number;
    middleware: number;
  };
  context_usage?: ThreadContextUsage | null;
}
