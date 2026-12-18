import { privateDownload, request } from "../../api";

type Pair = [number, number];
export type Method = {
  id: string;
  label: string;
  score: number;
  screen: Pair;
  reason: string;
  disputed: boolean;
  authorized: boolean;
};
export type Spec = {
  objective: string;
  source: string;
  allowance: number;
  strata: [string, string];
  weights: Pair;
  methods: { label: string; screen: Pair; authorized: boolean; samples: [number[], number[]] }[];
};
export type Entry = {
  id: string;
  objective: string;
  revision: number;
  paused: boolean;
  updated: string;
  error?: string;
};
type Proposal = {
  revision: number;
  author: string;
  rank: string[];
  prediction: string;
  rival: string;
  reason: string;
  source_sha256?: string;
};
type Budget = { search: number; check: number };
type Decision = {
  id: string;
  selected: string;
  basis: string;
  weights: Pair;
  ranking: string[];
  rank_sum: string | null;
  reason: string;
  deferred: string[];
  remaining: Budget;
};
type Finding = {
  method: string;
  total: number;
  sums: Pair;
  reported: number | null;
  agrees: boolean | null;
  measured_at: number;
  measured_total: number;
  claim: string;
  anchor: string;
  receipt: string;
};
type Step = {
  action: string;
  step: number;
  captured: string;
  reason: string | null;
  method: string | null;
  weights: Pair | null;
};
type Review = { subject: string; change: string; disposition: string };
export type Journal = Omit<Spec, "methods"> & {
  id: string;
  head: string;
  revision: number;
  methods: Method[];
  remaining: Budget;
  status: Record<string, string>;
  proposals: Proposal[];
  proposed: number;
  sealed: boolean;
  decisions: Decision[];
  eligible: string[];
  recommended: string | null;
  rank_sum: string | null;
  retained: string | null;
  reconsidered: string[];
  selected: string | null;
  verified: Finding[];
  suspended: string[];
  leader: string | null;
  paused: boolean;
  reviews: Review[];
  dispositions: (Review & { reason: string })[];
  pending: string | null;
  draft: Pair | null;
  stale: boolean;
  history: Step[];
  steps_left: number;
  provider_requests: number;
};

export type Command = { action: string } & Record<string, unknown>;
export type Actions = { view: Journal; busy: boolean; commit: (command: Command) => Promise<boolean> };
export function name(view: Journal, method: string | null) {
  return view.methods.find((m) => m.id === method)?.label ?? "None";
}

const base = "/api/recovery";
function post(path: string, body: string) {
  return request<Journal>(base + path, { method: "POST", body });
}

export const records = {
  list: () => request<Entry[]>(base),
  example: () => request<Spec>(base + "/example"),
  show: (id: string) => request<Journal>(base + "/" + encodeURIComponent(id)),
  // Keep supplied JSON intact for strict duplicate-key and integer checks on the server.
  start: (raw: string) => post("", '{"spec":' + raw + "}"),
  restore: (raw: string, head: string) =>
    post("/restore", '{"head":' + JSON.stringify(head) + ',"history":' + raw + "}"),
  step: ({ id, head }: Journal, command: Command) =>
    post("/" + encodeURIComponent(id), JSON.stringify({ head, command })),
  download: ({ id, head }: Journal) =>
    privateDownload(base + "/" + encodeURIComponent(id) + "/export", { head, private: true }, id + ".json"),
};
