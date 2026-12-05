const BASE_URL = (import.meta.env.VITE_API_URL ?? "http://localhost:8000").replace(/\/$/, "");

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

/**
 * An ApiError from a failed response, with FastAPI's `detail` as the message
 * ("No LLM provider is configured (503)") rather than the raw JSON body.
 */
async function httpError(res: Response): Promise<ApiError> {
  const text = await res.text().catch(() => "");
  let detail: string = text || res.statusText;
  try {
    const body = JSON.parse(text) as { detail?: unknown };
    if (typeof body.detail === "string") detail = body.detail;
    else if (Array.isArray(body.detail)) {
      // Validation errors (422): a list of {loc, msg}.
      detail = body.detail.map((d: { msg?: string }) => d.msg ?? JSON.stringify(d)).join("; ");
    }
  } catch {
    // Not JSON: keep the text as it is.
  }
  return new ApiError(res.status, `${detail} (${res.status})`);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, {
    ...init,
    headers: {
      ...(init.body && !(init.body instanceof FormData) ? { "Content-Type": "application/json" } : {}),
      ...(init.headers ?? {}),
    },
  });
  if (!res.ok) throw await httpError(res);
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

// ===== Types =====
export type UUID = string;

export interface Case {
  id: UUID;
  name: string;
  client_name: string | null;
  matter_type: string | null;
  description: string | null;
  document_count?: number;
  memory_count?: number;
}

export interface Memory {
  id: UUID;
  case_id: UUID;
  kind: string; // rule | client_context | judge_order | firm_kb
  content: string;
}

export interface EmailPreview {
  from_addr: string | null;
  to_addrs: string | null;
  subject: string | null;
  body: string | null;
  timestamp: string | null;
}

export interface Document {
  id: UUID;
  case_id: UUID | null;
  email_id?: UUID | null;
  title: string;
  author?: string | null;
  source_type: string;
  production_type?: "own" | "opposing";
  storage_path: string;
  mime: string | null;
  page_count: number | null;
  chunk_count: number;
  signed_url?: string | null;
  email?: EmailPreview | null;
  created_at?: string | null;
  last_opened_at?: string | null;
  relevancy_label?: RelevanceLabel | null;
  /** Own production only: whether it goes out (and so gets redaction review). */
  in_production?: boolean | null;
  production_note?: string | null;
}

export type RelevanceLabel = "relevant" | "uncertain" | "irrelevant";

export interface RelevanceEvidence {
  quote: string;
  issue: string | null;
}

/** Search signals used to order the review queue; never decide a label. */
export interface RelevanceSignals {
  issue_similarity: Record<string, number>;
  terms: string[];
  people: string[];
  sent_at: string | null;
  in_date_range: boolean | null;
  priority: number;
}

export interface CaseDocument {
  id: UUID;
  title: string;
  author?: string | null;
  source_type: string;
  production_type?: "own" | "opposing";
  page_count: number | null;
  email_id?: string | null;
  relevancy_label?: RelevanceLabel | null;
  /** The reviewer's confidence in the label (0-1), not a similarity score. */
  relevancy_score?: number | null;
  relevancy_reasoning?: string | null;
  relevancy_issues?: string[];
  relevancy_evidence?: RelevanceEvidence[];
  /** duplicate: copied from an exact duplicate (relevancy_basis_id). */
  relevancy_source?: "ai" | "lawyer" | "duplicate" | null;
  relevancy_signals?: RelevanceSignals | null;
  relevancy_basis_id?: string | null;
  /** Not relevant on its own, but produced with a relevant family member. */
  relevancy_family_relevant?: boolean;
  /** An AI decision made under an older rubric version. */
  relevancy_stale?: boolean;
  created_at: string | null;
  last_opened_at: string | null;
}

export interface RedactionChallenge {
  id: UUID;
  case_id: UUID;
  redaction_id: UUID;
  run_id: UUID;
  challenge_question: string;
  suggested_answer: string | null;
  legal_basis: string | null;
  risk_flag: string | null;
  difficulty: "priority_inconsistency" | "hard_low_confidence" | "standard" | string;
  inconsistency_peer_id: UUID | null;
  lawyer_status: "pending" | "prepared" | "needs_work" | "will_revise" | string;
  lawyer_notes: string | null;
  redaction: {
    id: UUID;
    label: string;
    confidence: number | null;
    confidence_band: string;
    text_span: string;
    page: number | null;
    document_id: UUID;
  } | null;
}

export interface AuditEvent {
  id: UUID;
  case_id: UUID | null;
  document_id: UUID | null;
  actor: string;
  action: string;
  target_type: string | null;
  target_id: string | null;
  summary: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface EmailAttachment {
  id: UUID;
  title: string;
  source_type: string;
}

export interface Email {
  id: UUID;
  case_id: UUID;
  from_addr: string | null;
  to_addrs: string | null;
  subject: string | null;
  body: string | null;
  timestamp: string | null;
  production_type?: "own" | "opposing";
  created_at: string;
  attachments: EmailAttachment[];
}

export interface Redaction {
  id: UUID;
  document_id: UUID;
  chunk_id: UUID | null;
  page: number | null;
  bbox: number[] | null;
  text_span: string;
  label: string;
  confidence: number | null;
  reasoning: string | null;
  status: "pending" | "accepted" | "rejected" | "modified";
  modified_span?: string | null;
}

export interface Citation {
  n: number;
  chunk_id: UUID;
  document_id: UUID;
  page: number | null;
  bbox: number[] | null;
  score: number;
  preview: string;
}

export interface ChatReply {
  conversation_id: UUID;
  reply: string;
  model: string;
  citations: Citation[];
  usage: {
    provider: string;
    prompt_tokens: number;
    cached_prompt_tokens: number;
    completion_tokens: number;
  };
}

export interface Memo {
  document_id: UUID;
  content: string;
  model: string | null;
}

export interface StrengthsWeaknesses {
  document_id: UUID;
  content: {
    strengths: Array<{ point: string; detail: string; citations: number[]; confidence: number }>;
    weaknesses: Array<{ point: string; detail: string; citations: number[]; confidence: number }>;
  };
  model: string | null;
}

/** NDJSON reader shared by every streaming endpoint. Yields each JSON event
 * as soon as it hits a newline boundary. */
async function* ndjsonStream<E extends { type: string } = StreamEvent>(
  url: string,
  init: RequestInit = {},
): AsyncGenerator<E> {
  const res = await fetch(url, init);
  if (!res.ok) throw await httpError(res);
  if (!res.body) throw new ApiError(res.status, "Empty response stream");
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, idx).trim();
      buf = buf.slice(idx + 1);
      if (!line) continue;
      try {
        yield JSON.parse(line) as E;
      } catch (err) {
        console.warn("bad ndjson line", line, err);
      }
    }
  }
  if (buf.trim()) {
    try {
      yield JSON.parse(buf.trim()) as E;
    } catch {
      /* ignore */
    }
  }
}

// ===== Streaming event types =====
export interface WebResult {
  type: "web_result";
  title: string;
  url: string;
  score: number;
  snippet: string;
}

export interface ConsolidatedAggregate {
  counts: {
    own_documents: number;
    opposing_documents: number;
    accepted_redactions: number;
    redactions_unprepared: number;
    opposing_challenges: number;
    opposing_gaps: number;
    qa_run: string | null;
  };
  privilege_log: Array<{
    document: string;
    span: string;
    basis: string;
    confidence: number | null;
    status: string;
    qa_status: string | null;
    qa_question: string | null;
    qa_risk_flag: string | null;
  }>;
  strengths_weaknesses: Array<{ document: string; content: StrengthsWeaknesses["content"] }>;
  opposing_leverage: Array<{
    document: string;
    challenges: OpposingChallenge[];
    gaps: OpposingGap[];
  }>;
}

export interface ConsolidatedBrief {
  case_id: UUID;
  brief: string;
  aggregate: ConsolidatedAggregate;
  model: string | null;
  created_at: string | null;
}

export type StreamEvent =
  | { type: "started"; total?: number; total_batches?: number; chunk_count?: number; doc_title?: string; stage_plan?: string[]; case_id?: string; case_name?: string; query_preview?: string }
  | { type: "aggregate"; aggregate: ConsolidatedAggregate }
  | { type: "brief"; content: string; model?: string; provider?: string }
  | { type: "stage"; stage: string; doc_count?: number }
  | { type: "batch_start"; batch: number; total_batches: number }
  | { type: "batch_done"; batch: number; created: number; rejected?: number; provider?: string; model?: string; error?: string }
  | { type: "redaction"; redaction: Redaction }
  | { type: "chunk_summarised"; ordinal: number; page?: number | null; summary: string }
  | { type: "memo"; content: string; model?: string; provider?: string }
  | { type: "gap"; gap: OpposingGap }
  | WebResult
  | { type: "web_query"; query: string; note?: string }
  | { type: "inconsistency_scan"; pairs: number }
  | { type: "done"; total?: number; challenges?: number; gaps?: number; run_id?: string }
  | { type: "error"; message: string };

// Two pipelines emit a "challenge" event with different payloads, so each
// stream gets its own union and `ev.type === "challenge"` narrows correctly.
export type RelevanceStreamEvent =
  | { type: "started"; total: number; skipped: number; duplicates: number; rubric_version: number }
  | {
      type: "doc";
      document_id: string;
      title: string;
      label?: RelevanceLabel;
      confidence?: number | null;
      issues?: string[];
      evidence?: RelevanceEvidence[];
      reasoning?: string;
      parts?: number;
      signals?: RelevanceSignals;
      /** Decision copied from this exact duplicate; not read separately. */
      duplicate_of?: string;
      /** Set when the document could not be reviewed; nothing was recorded. */
      error?: string;
      /** Set when a lawyer decided (or deleted) the document mid-run. */
      skipped?: string;
    }
  | {
      type: "done";
      total: number;
      relevant?: number;
      uncertain?: number;
      irrelevant?: number;
      failed?: number;
      skipped?: number;
      duplicates?: number;
    };

/** Case-level redaction run: per-document redaction events tagged with document_id. */
export type CaseRedactionEvent =
  // The run's own start; each document's start carries its document_id.
  | { type: "started"; documents: number; not_in_production: number; document_id?: undefined }
  | { type: "started"; document_id: string; total_batches: number; chunk_count: number }
  | { type: "document"; document_id: string; title: string; position: number }
  | { type: "redaction"; document_id: string; redaction: Redaction }
  | { type: "batch_start"; document_id: string; batch: number; total_batches: number }
  | {
      type: "batch_done";
      document_id: string;
      batch: number;
      created: number;
      rejected?: number;
      error?: string;
    }
  | { type: "done"; documents?: number; total: number; document_id?: string }
  | { type: "error"; message: string; document_id?: string };

export type QaStreamEvent = StreamEvent | { type: "challenge"; challenge: RedactionChallenge };
export type OpposingStreamEvent = StreamEvent | { type: "challenge"; challenge: OpposingChallenge };

export interface OpposingChallenge {
  chunk_ordinal: number | null;
  redacted_passage: string;
  stated_category: string;
  challenge: string;
  legal_basis: string;
  strength: "strong" | "moderate" | "speculative" | string;
  recommended_action: string;
}

export interface OpposingGap {
  expected_topic: string;
  gap_description: string;
  significance: string;
  recommended_action: string;
}

export interface RubricIssue {
  id: string;
  title: string;
  description: string;
  key_terms: string[];
}

export interface RubricPerson {
  name: string;
  identifiers: string[];
  role: string | null;
}

export interface Rubric {
  issues: RubricIssue[];
  key_people: RubricPerson[];
  date_from: string | null;
  date_to: string | null;
  key_terms: string[];
  not_relevant: string[];
}

/** A saved rubric version, or an unsaved draft (id/version null). */
export interface RubricVersion {
  id: UUID | null;
  version: number | null;
  created_by: string | null;
  created_at: string | null;
  rubric: Rubric;
  /** Every issue id any saved version has used; never reissue one. */
  used_issue_ids: string[];
}

export interface RelevanceDecision {
  document_id: UUID;
  label: RelevanceLabel;
  ai_label: RelevanceLabel | null;
  issues: string[];
  reasoning: string | null;
  duplicates_updated: UUID[];
}

export interface RelevanceSampleDoc {
  id: UUID;
  title: string;
  ai_label: RelevanceLabel | null;
  label: RelevanceLabel | null;
  source: "ai" | "lawyer" | "duplicate" | null;
  /** Still carries the AI label it was sampled under (current rubric). */
  in_pile: boolean;
}

export interface RelevanceSample {
  id: UUID;
  stratum: "relevant" | "irrelevant";
  population: number;
  created_at: string;
  /** Drawn under an older rubric version; not used for estimates. */
  stale: boolean;
  documents: RelevanceSampleDoc[];
}

/** A proportion from a lawyer-checked sample, with its 95% Wilson interval. */
export interface ProportionEstimate {
  k: number;
  n: number;
  value: number | null;
  low: number | null;
  high: number | null;
  sample_size: number;
}

export interface RelevanceMetrics {
  /** AI piles are the current rubric's labels; needs_lawyer and awaiting_ai aren't produced yet. */
  counts: {
    ai_relevant: number;
    ai_uncertain: number;
    ai_irrelevant: number;
    needs_lawyer: number;
    awaiting_ai: number;
    lawyer_decided: number;
  };
  precision: ProportionEstimate | null;
  elusion: ProportionEstimate | null;
  recall: {
    value: number;
    low: number;
    high: number;
    estimated_found: number;
    estimated_missed: number;
  } | null;
  /** Why recall isn't reported yet, when it isn't. */
  recall_note: string | null;
  agreement: { decided: number; agreed: number; matrix: { ai: string; lawyer: string; count: number }[] };
  samples: RelevanceSample[];
}

// ===== API =====
export const api = {
  // Cases
  listCases: () => request<Case[]>("/cases"),
  getCase: (id: UUID) => request<Case>(`/cases/${id}`),
  createCase: (data: Partial<Case>) =>
    request<Case>("/cases", { method: "POST", body: JSON.stringify(data) }),

  // Relevance rubric
  getRubric: async (caseId: UUID): Promise<RubricVersion | null> => {
    try {
      return await request<RubricVersion>(`/cases/${caseId}/rubric`);
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return null;
      throw e;
    }
  },
  draftRubric: (caseId: UUID) =>
    request<RubricVersion>(`/cases/${caseId}/rubric/draft`, { method: "POST" }),
  saveRubric: (caseId: UUID, rubric: Rubric) =>
    request<RubricVersion>(`/cases/${caseId}/rubric`, {
      method: "PUT",
      body: JSON.stringify(rubric),
    }),

  // Relevance: lawyer decisions and review quality
  decideRelevance: (
    docId: UUID,
    body: { label: "relevant" | "irrelevant"; reason?: string; issues?: string[] },
  ) =>
    request<RelevanceDecision>(`/documents/${docId}/relevancy`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  drawRelevanceSample: (caseId: UUID, stratum: "relevant" | "irrelevant", size = 20) =>
    request<RelevanceSample>(`/cases/${caseId}/relevancy/samples`, {
      method: "POST",
      body: JSON.stringify({ stratum, size }),
    }),
  relevanceMetrics: (caseId: UUID) =>
    request<RelevanceMetrics>(`/cases/${caseId}/relevancy/metrics`),

  // Memories
  listMemories: (caseId: UUID) => request<Memory[]>(`/cases/${caseId}/memories`),
  createMemory: (caseId: UUID, kind: string, content: string) =>
    request<Memory>(`/cases/${caseId}/memories`, {
      method: "POST",
      body: JSON.stringify({ kind, content }),
    }),
  updateMemory: (caseId: UUID, memoryId: UUID, kind: string, content: string) =>
    request<Memory>(`/cases/${caseId}/memories/${memoryId}`, {
      method: "PUT",
      body: JSON.stringify({ kind, content }),
    }),
  deleteMemory: (caseId: UUID, memoryId: UUID) =>
    request<void>(`/cases/${caseId}/memories/${memoryId}`, { method: "DELETE" }),

  // Documents
  listCaseDocuments: (caseId: UUID, productionType?: "own" | "opposing") => {
    const qs = productionType ? `?production_type=${productionType}` : "";
    return request<CaseDocument[]>(`/cases/${caseId}/documents${qs}`);
  },
  getDocument: (id: UUID) => request<Document>(`/documents/${id}`),
  uploadDocumentWithType: async (
    file: File,
    caseId: UUID | null,
    productionType: "own" | "opposing",
    emailId?: UUID,
  ) => {
    const fd = new FormData();
    fd.append("file", file);
    if (caseId) fd.append("case_id", caseId);
    fd.append("production_type", productionType);
    if (emailId) fd.append("email_id", emailId); // attach to this email's family
    return request<Document>("/documents", { method: "POST", body: fd });
  },

  // Emails
  listEmails: (caseId: UUID, productionType?: "own" | "opposing") => {
    const qs = productionType ? `?production_type=${productionType}` : "";
    return request<Email[]>(`/cases/${caseId}/emails${qs}`);
  },
  createEmail: (
    caseId: UUID,
    data: {
      from_addr?: string;
      to_addrs?: string;
      subject?: string;
      body?: string;
      timestamp?: string;
      production_type?: "own" | "opposing";
    },
  ) =>
    request<Email>(`/cases/${caseId}/emails`, {
      method: "POST",
      body: JSON.stringify(data),
    }),
  deleteEmail: (caseId: UUID, emailId: UUID) =>
    request<void>(`/cases/${caseId}/emails/${emailId}`, { method: "DELETE" }),
  uploadDocument: async (file: File, caseId: UUID | null) => {
    const fd = new FormData();
    fd.append("file", file);
    if (caseId) fd.append("case_id", caseId);
    return request<Document>("/documents", { method: "POST", body: fd });
  },

  // Redactions
  runRedactions: (docId: UUID, batchSize = 5) =>
    request<{ document_id: UUID; created: number; provider: string; model: string }>(
      `/documents/${docId}/redactions/run?batch_size=${batchSize}`,
      { method: "POST" },
    ),
  listRedactions: (docId: UUID) => request<Redaction[]>(`/documents/${docId}/redactions`),
  reviewRedaction: (redactionId: UUID, status: string, modified_span?: string) =>
    request<Redaction>(`/redactions/${redactionId}`, {
      method: "PATCH",
      body: JSON.stringify({ status, modified_span }),
    }),
  streamCaseRedactions: (caseId: UUID, onlyNew = true, signal?: AbortSignal) =>
    ndjsonStream<CaseRedactionEvent>(
      `${BASE_URL}/cases/${caseId}/redactions/stream?only_new=${onlyNew}`,
      { method: "POST", signal },
    ),
  streamRedactions: (docId: UUID, batchSize = 5, signal?: AbortSignal) =>
    ndjsonStream(
      `${BASE_URL}/documents/${docId}/redactions/stream?batch_size=${batchSize}`,
      { method: "POST", signal },
    ),

  streamMemo: (docId: UUID, signal?: AbortSignal) =>
    ndjsonStream(
      `${BASE_URL}/documents/${docId}/memo/stream`,
      { method: "POST", signal },
    ),

  streamOpposingReview: (docId: UUID, signal?: AbortSignal) =>
    ndjsonStream<OpposingStreamEvent>(
      `${BASE_URL}/documents/${docId}/opposing_review/stream`,
      { method: "POST", signal },
    ),

  getOpposingReview: (docId: UUID) =>
    request<{ document_id: UUID; challenges: OpposingChallenge[]; gaps: OpposingGap[]; model: string | null } | null>(
      `/documents/${docId}/opposing_review`,
    ),

  // Relevancy filtering (streaming)
  streamRelevancy: (caseId: UUID, mode: "pending" | "all" = "pending", signal?: AbortSignal) =>
    ndjsonStream<RelevanceStreamEvent>(
      `${BASE_URL}/cases/${caseId}/relevancy/stream?mode=${mode}`,
      { method: "POST", signal },
    ),

  // Audit trail
  listAudit: (caseId: UUID) => request<AuditEvent[]>(`/cases/${caseId}/audit`),
  auditCsvUrl: (caseId: UUID) => `${BASE_URL}/cases/${caseId}/audit.csv`,

  // Pipeline 2 — Q&A Challenge Set
  streamQa: (caseId: UUID, signal?: AbortSignal) =>
    ndjsonStream<QaStreamEvent>(`${BASE_URL}/cases/${caseId}/qa/run`, { method: "POST", signal }),
  listQa: (caseId: UUID) => request<RedactionChallenge[]>(`/cases/${caseId}/qa`),
  reviewChallenge: (id: UUID, lawyer_status: string, lawyer_notes?: string) =>
    request<RedactionChallenge>(`/redaction_challenges/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ lawyer_status, lawyer_notes }),
    }),

  // Consolidated Case Brief
  streamConsolidated: (caseId: UUID, signal?: AbortSignal) =>
    ndjsonStream(`${BASE_URL}/cases/${caseId}/consolidated/stream`, {
      method: "POST",
      signal,
    }),
  getConsolidated: (caseId: UUID) =>
    request<ConsolidatedBrief | null>(`/cases/${caseId}/consolidated`),
  consolidatedPdfUrl: (caseId: UUID) =>
    `${BASE_URL}/cases/${caseId}/consolidated.pdf`,

  // Chat
  chat: (
    message: string,
    opts: { conversation_id?: UUID; document_id?: UUID; case_id?: UUID } = {},
  ) =>
    request<ChatReply>("/chat", {
      method: "POST",
      body: JSON.stringify({ message, ...opts }),
    }),

  // Memo
  generateMemo: (docId: UUID) =>
    request<Memo>(`/documents/${docId}/memo`, { method: "POST" }),
  getMemo: (docId: UUID) => request<Memo | null>(`/documents/${docId}/memo`),

  // Strengths / Weaknesses
  generateSW: (docId: UUID) =>
    request<StrengthsWeaknesses>(`/documents/${docId}/strengths_weaknesses`, { method: "POST" }),
  getSW: (docId: UUID) => request<StrengthsWeaknesses | null>(`/documents/${docId}/strengths_weaknesses`),
};
