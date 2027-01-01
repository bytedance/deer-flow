export type TaskStatus =
  | "queued"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelling"
  | "cancelled";

export type TaskRecord = {
  id: string;
  parent_thread_id: string | null;
  parent_run_id: string | null;
  title: string | null;
  objective: string;
  latest_input_seq?: number;
  status: TaskStatus;
  revision: number;
  updated_at: string;
};

export type TaskArtifact = {
  id: string;
  source_path: string;
};

export type PendingInput = {
  kind: "clarification" | "hitl_approval" | "interrupt";
  interrupt_id?: string | null;
  prompt?: string | null;
  raw_value?: unknown;
  request?: {
    request_id?: string;
    allowed_decisions?: string[];
    actions?: Array<{ request_id?: string }>;
  } | null;
};

export type TaskSummary = {
  task: TaskRecord;
  assignment: { thread_id: string; assistant_id: string } | null;
  execution: {
    id: string;
    status: string;
    run_id: string | null;
    pause_kind: string | null;
    error?: string | null;
    pending_input?: PendingInput | null;
    artifacts?: TaskArtifact[];
  } | null;
  waiting_for_input: boolean;
  authorization_required: boolean;
};

export type TaskPage = {
  tasks: TaskSummary[];
  total: number;
  limit: number;
  offset: number;
};

export type BackgroundTaskReceipt = {
  taskId: string;
  title: string;
  status: TaskStatus;
};
