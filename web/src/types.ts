export type ProjectState =
  | "ready" | "paused" | "stopped" | "completed" | "exhausted" | "blocked"
  | "unavailable" | string;

export interface Allowance {
  turns: number;
  rounds: number;
  attempts_per_assignment: number;
}

export interface Counts {
  attempts: number;
  accepted: number;
  failed: number;
  rounds: number;
  supported: number;
  contradicted: number;
  insufficient: number;
  unresolved: number;
}

export interface ProjectSummary {
  id: string;
  title: string;
  question: string;
  profile: "exploratory" | "verified" | string;
  mode: "live" | "demo" | string;
  demo: boolean;
  state: ProjectState;
  reason?: string | null;
  latest_status?: string | null;
  latest_exploratory?: boolean;
  result_status?: string | null;
  any_severe_failure?: boolean;
  parent?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  charter_sha256: string;
  policy_sha256: string;
  allowance: Allowance;
  turns_reserved: number;
  workers: Record<string, { model: string; effort: string }>;
  counts: Counts;
  report_available: boolean;
  error?: boolean;
}

export interface LedgerEvent {
  seq: number;
  action: string;
  assignment?: string | null;
  ticket?: string | null;
  at: string;
}

export interface RunRecord {
  id: string;
  project_id: string;
  state: string;
  worker: "live" | "demo" | string;
  started_at: string;
  updated_at: string;
  finished_at?: string | null;
  pid?: number;
  stop_requested?: boolean;
  pause_requested?: boolean;
  pause_settled?: boolean;
  last_result?: string | null;
  error?: string | null;
  idempotency_key?: string | null;
}

export interface Snapshot {
  project: ProjectSummary;
  run: RunRecord | null;
  events: LedgerEvent[];
  cursor: number;
  preflight_fresh: boolean;
}

export interface ResearchPlan {
  schema: string;
  title: string;
  objective: string;
  subquestions: string[];
  approach: string;
  evidence_note: string;
  requires_external_sources: boolean;
  claims_to_examine: Array<{ statement: string; why: string }>;
  deliverables: string[];
  constraints: string[];
  uncertainty: string;
  source_scope: string;
  depth: string;
  recommended_depth: string;
  needs_clarification: boolean;
  clarifying_question: string;
  clarification_reason: string;
  generated_at?: string | null;
  model?: string | null;
  effort?: string | null;
  prompt_sha256?: string;
  provisional?: boolean;
}

export interface Attachment {
  name: string;
  text: string;
}

export interface Draft {
  clarification?: string;
  refinements?: string[];
  revisions?: Array<{version:number;question:string;sha256:string}>;
  schema: string;
  id: string;
  version: number;
  created_at: string;
  updated_at: string;
  question: string;
  title: string;
  profile: "exploratory" | "verified";
  mode: "live" | "demo";
  workers: Record<string, { model: string; effort: string }>;
  allowance: Allowance;
  sources: unknown[];
  qualification: { schema: string; claims?: unknown[]; profile?: string };
  charter_text: string;
  parent?: string | null;
  planned_project_id: string;
  suggested_charter_sha256: string;
  approved: null | {
    charter_sha256: string; version: number; approved_at: string; basis?: string;
  };
  preflight: null | {
    ok: boolean;
    charter_sha256: string;
    checked_at: string;
    expires_at: string;
    workers: Record<string, unknown>;
  };
  project_id: string | null;
  depth: "quick" | "deep" | "extended" | string;
  original_request: string;
  attachments: Attachment[];
  planning_authorized: boolean;
  plan: ResearchPlan | null;
  plan_status: "none" | "pending" | "ready" | "failed" | "provisional" | string;
  plan_meta: null | {
    model?: string | null;
    effort?: string | null;
    usage?: Record<string, unknown> | null;
    error?: string | null;
    code?: string | null;
    provisional?: boolean;
  };
  consent: null | { policy: string; authorized_at: string; authorized_model: string };
}

export interface ModelOption {
  id: string;
  display_name: string;
  description: string;
  efforts: string[];
  default_effort: string;
  input_modalities: string[];
  is_default: boolean;
}

export interface ModelCatalog {
  available: boolean;
  source: string;
  checked_at: string;
  models: ModelOption[];
}

export interface Claim {
  id: string;
  required: boolean;
  claim: null | {
    id: string;
    statement: string;
    source: string;
    asserted: string | number;
  };
  review: null | {
    id: string;
    disposition: string;
    quote: string;
    rationale: string;
  };
  disposition: string;
  reason?: string | null;
  receipt: null | {
    schema: string;
    scope: string;
    method: Record<string, unknown>;
    source: Record<string, unknown>;
    outcome?: string;
    negative_control?: { asserted: unknown; outcome: string; scope?: string };
    passages?: unknown[];
    lineage?: {status?:string;basis?:string};
    check_scope?:string;
    review_quote_span?: unknown;
    computed_numerator?: number;
    computed_denominator?: number;
    policy_sha256?: string;
    claim_sha256?: string;
  };
}

export interface Investigation {
  report: string;
  limitations: string;
  negative_results: string;
  alternatives: string;
  claims: Array<{ id: string; statement: string; source: string; asserted: string | number }>;
}

export interface Review {
  claims: Array<{ id: string; disposition: string; quote: string; rationale: string }>;
  severe_failures: Array<{ category: string; rationale: string }>;
  follow_up: null | { question: string; prediction: string; experiment: string; reason: string };
}

export interface PacketCheck {
  claim:string; source:string; quote:string; status:string;
  span:null|{start_byte:number;end_byte:number};
  before?:string; after?:string; name?:string; digest?:string;
}

export interface Round {
  packet_size?:number;
  packet_checks?:PacketCheck[];
  round: number;
  status: "qualified" | "unqualified" | "blocked" | string;
  exploratory: boolean;
  scope: string;
  reason?: string | null;
  independent_review: boolean;
  claims: Claim[];
  severe_failures: Array<{ category: string; rationale: string }>;
  follow_up: null | { question: string; prediction: string; experiment: string; reason: string };
  design_review?: string;
  follow_up_scheduled: boolean;
  investigation: Investigation | null;
  review: Review | null;
  report_sha256?: string | null;
  review_sha256?: string | null;
  investigator?: string | null;
  reviewer?: string | null;
}

export interface Agenda {
  objective: string;
  question: string;
  experiment: string;
  hypotheses: Array<{ hypothesis: string; prediction: string }>;
  fallback?: string;
}

export interface SourceSummary {
  id: string;
  origin: string;
  origin_status: string;
  status: string;
  trusted: boolean;
  sha256: string;
  byte_length: number;
  attempts: number;
}

export interface Report {
  project: ProjectSummary;
  simulated: boolean;
  simulated_label?: string | null;
  charter: {
    text: string;
    title?: string | null;
    question?: string | null;
    profile: string;
    mode: string;
    memory?: string | null;
    strategy?: string | null;
    workers: Record<string, { model: string; effort: string }>;
    allowance: Allowance;
    parent?: string | null;
  };
  agenda: Agenda | null;
  rounds: Round[];
  latest: Round | null;
  sources: SourceSummary[];
  perspectives: {
    agenda: Agenda | null;
    rounds: Array<{
      round: number;
      investigation: Investigation | null;
      review: Review | null;
      claims: Claim[];
      status: string;
    }>;
    collective: null;
  };
  accounting: {
    total:{charges:number;missing_usage:number;unresolved:number;input_tokens:number|null;output_tokens:number|null;cost:number|null};
    stages:Record<string,{charges:number;missing_usage:number}>;
    source_requests:{attempts:number;unresolved:number};
    turns_allowed: number;
    turns_reserved: number;
    rounds_allowed: number;
    rounds_recorded: number;
    execution_phases: Record<string, number>;
    attempts: number;
    accepted: number;
    failed: number;
    usage: {
      input_tokens: number | null;
      output_tokens: number | null;
      reasoning_tokens: number | null;
      tool_calls: number | null;
      cost_usd: number | null;
      unknown_costs: number;
    };
    cost_known: boolean;
  };
  verification: {
    status: string;
    exploratory: boolean;
    receipts: unknown[];
    negative_controls: unknown[];
    reproduced: null | { qualification_receipts_reproduced: number; checked_at: string };
  };
  attempts: Array<{
    assignment: string;
    ticket: string;
    state: string;
    failure?: string | null;
    output_sha256?: string | null;
    started_at: string;
    finished_at?: string | null;
    telemetry: null | Record<string, unknown>;
    phase?: string | null;
  }>;
  events: Array<Record<string, unknown>>;
  collective: null;
}

export interface ProviderStatus {
  executable: string | null;
  version: string | null;
  codex_home: string | null;
  profile_exists: boolean;
  signed_in_marker: boolean;
  has_config: boolean;
  isolated_profile_hint: boolean;
  settings: {
    investigator_model: string;
    investigator_effort: string;
    reviewer_model: string;
    reviewer_effort: string;
  };
}

export interface Status {
  app: string;
  version: string;
  instance_id: string;
  data_dir: string;
  provider: ProviderStatus;
  demo_available: boolean;
  demo_error: string | null;
  capabilities: Record<string, boolean>;
  security: { loopback_only: boolean; session_expires_at: string };
}

export interface SearchResult {
  project_id: string;
  title: string;
  state: string;
  field: string;
  snippet: string;
}

export interface CollectivePayload {
  experimental: boolean;
  live_enabled: boolean;
  simulated?: boolean;
  label?: string;
  round?: Record<string, unknown>;
  artifacts?: Array<{
    id: string;
    kind: string;
    author: string;
    target?: string | null;
    payload: Record<string, unknown>;
    created_at?: string;
  }>;
  attempts?: Array<Record<string, unknown>>;
}

export interface CollectiveParticipant {
  id: string;
  name: string;
  model: string;
  effort: string;
  perspective?: string;
}

export interface CollectiveRun {
  schema?: string;
  id: string;
  inquiry_id: string;
  state: string;
  stage: string;
  started_at?: string;
  updated_at?: string;
  finished_at?: string | null;
  pause_requested?: boolean;
  stop_requested?: boolean;
  calls?: number;
  error?: string | null;
  idempotency_key?: string | null;
}

export interface CollectiveInquirySummary {
  id: string;
  title: string;
  question: string;
  state: string;
  mode: string;
  participants: Array<{ id: string; name: string; model: string; effort: string }>;
  max_calls: number;
  charter_sha256: string;
  approved: boolean;
  preflight_fresh: boolean;
  calls: number;
  committed: number;
  created_at?: string;
  updated_at?: string;
  run?: CollectiveRun | null;
}

export interface CollectiveArtifact {
  checks?: {
    claim: string;
    quote: string;
    source: string;
    status: string;
    span: {start_byte: number; end_byte: number; sha256: string} | null;
  }[];
  id: string;
  kind: string;
  author: string;
  target?: string | null;
  payload: Record<string, unknown>;
  created_at?: string;
}

export interface CollectiveAttempt {
  id: string;
  author: string;
  phase: string;
  status: string;
  model: string;
  created_at: string;
  completed_at?: string | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  reported_cost_usd?: number | null;
  cost_source?: string | null;
  error?: string | null;
}

export interface CollectiveRoundProjection {
  round: {
    id: string;
    status: string;
    mode: string;
    created_at: string;
    completed_at?: string | null;
    closed_at?: string | null;
    close_reason?: string | null;
    max_calls?: number | null;
    web_search?: boolean;
    charter: string;
    agents: Array<Record<string, unknown>>;
  };
  charter: string;
  participants: CollectiveParticipant[];
  artifacts: CollectiveArtifact[];
  proposal_count: number;
  proposal_expected: number;
  proposal_barrier_open: boolean;
  attempts: CollectiveAttempt[];
  events: Array<Record<string, unknown>>;
  accounting: {
    calls: number;
    max_calls?: number | null;
    accepted: number;
    failed: number;
    started: number;
    prompt_tokens: number;
    completion_tokens: number;
    reported_cost_usd: number | null;
    unknown_costs: number;
  };
}

export interface CollectiveDetail {
  inquiry: {
    evidence?: {title: string; text: string}[];
    id: string;
    version: number;
    question: string;
    title: string;
    charter: string;
    participants: CollectiveParticipant[];
    max_calls: number;
    mode: string;
    preflight: null | {
      ok: boolean;
      config_sha256: string;
      checked_at: string;
      expires_at: string;
      workers: Array<Record<string, unknown>>;
    };
    approved: null | { config_sha256: string; version: number; approved_at: string };
    created_at: string;
    updated_at: string;
  };
  summary: CollectiveInquirySummary;
  run: CollectiveRun | null;
  round: CollectiveRoundProjection | null;
  sample: boolean;
  experimental: boolean;
  scientific_claim: null;
}

export interface CollectiveOverview {
  experimental: boolean;
  live_enabled: boolean;
  scientific_claim: null;
  sample_error?: string | null;
  inquiries: CollectiveInquirySummary[];
  sample: CollectivePayload | null;
}
