import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import MDEditor from "@uiw/react-md-editor";
import {
  api,
  type Case,
  type CaseDocument,
  type ConsolidatedAggregate,
  type Email,
  type Memory,
  type RelevanceSignals,
  type RubricIssue,
  type RubricVersion,
} from "../lib/api";
import { cn, errorMessage } from "../lib/utils";
import { EmailModal } from "../components/EmailModal";
import { UploadStepper } from "../components/UploadStepper";
import { Loader } from "../components/Loader";
import { QaPanel } from "../components/QaPanel";
import { RelevanceQc } from "../components/RelevanceQc";
import { RubricEditor } from "../components/RubricEditor";
import { ActivityConsole, type ActivityEvent } from "../components/ActivityConsole";
import { useActivityLog } from "../lib/useActivityLog";
import type { AuditEvent } from "../lib/api";

type TopTab = "ours" | "opposing" | "context" | "qa" | "history" | "consolidated";
type PipelineSub = "documents" | "emails";
type ProductionType = "own" | "opposing";

// Renamed per PRD §4.3 Case Context Memo fields.
const MEMORY_KINDS: Array<{ kind: string; label: string; hint: string }> = [
  { kind: "case_summary", label: "Case summary", hint: "What the case is about (2–5 sentences)." },
  { kind: "parties", label: "Parties", hint: "Client, opposing party, key third parties." },
  { kind: "jurisdiction", label: "Jurisdiction", hint: "Federal or state; if state, which one." },
  { kind: "key_legal_issues", label: "Key legal issues", hint: "Primary claims or defences (e.g. breach, trade secret)." },
  { kind: "privilege_rules", label: "Privilege rules", hint: "Privilege agreements or standing orders that apply." },
  { kind: "key_custodians", label: "Key custodians", hint: "Individuals whose documents are most relevant." },
  { kind: "key_date_range", label: "Key date range", hint: "Time period the case centres on." },
  { kind: "custom_rules", label: "Custom rules", hint: "Extra instructions (e.g. 'flag emails mentioning Project X')." },
];

export default function CasePage() {
  const { caseId } = useParams<{ caseId: string }>();
  const [topTab, setTopTab] = useState<TopTab>("ours");
  const [caseData, setCaseData] = useState<Case | null>(null);
  const [docs, setDocs] = useState<CaseDocument[]>([]);
  const [emails, setEmails] = useState<Email[]>([]);
  const [memories, setMemories] = useState<Memory[]>([]);
  const [rubric, setRubric] = useState<RubricVersion | null>(null);
  // Bumped on every full refresh; panels that aggregate refetch on it.
  const [dataVersion, setDataVersion] = useState(0);
  const [uploading, setUploading] = useState(false);
  const [uploadName, setUploadName] = useState<string | undefined>();
  const { make: makeEvent } = useActivityLog();
  const [events, setEvents] = useState<ActivityEvent[]>([]);
  const [consoleCollapsed, setConsoleCollapsed] = useState(true);
  const [anyRunning, setAnyRunning] = useState(false);
  const pushEvent = (partial: Omit<ActivityEvent, "id" | "t">) =>
    setEvents((prev) => [...prev, makeEvent(partial)]);
  const fileRef = useRef<HTMLInputElement>(null);
  const pendingUploadType = useRef<ProductionType>("own");
  const navigate = useNavigate();

  const refresh = async () => {
    if (!caseId) return;
    const [c, d, e, m, r] = await Promise.all([
      api.getCase(caseId),
      api.listCaseDocuments(caseId),
      api.listEmails(caseId),
      api.listMemories(caseId),
      api.getRubric(caseId),
    ]);
    setCaseData(c);
    setDocs(d);
    setEmails(e);
    setMemories(m);
    setRubric(r);
    setDataVersion((v) => v + 1);
  };

  useEffect(() => {
    refresh();
  }, [caseId]);

  const onUpload = async (file: File, productionType: ProductionType) => {
    if (!caseId) return;
    setUploading(true);
    setUploadName(file.name);
    try {
      const d = await api.uploadDocumentWithType(file, caseId, productionType);
      await new Promise((r) => setTimeout(r, 400));
      navigate(`/cases/${caseId}/documents/${d.id}`);
    } catch (e: unknown) {
      alert("Upload failed: " + errorMessage(e));
    } finally {
      setUploading(false);
    }
  };

  if (!caseData) return <Loader label="Loading case…" />;

  const ownDocs = docs.filter((d) => (d.production_type ?? "own") === "own");
  const opposingDocs = docs.filter((d) => d.production_type === "opposing");
  const ownEmails = emails.filter((e) => (e.production_type ?? "own") === "own");
  const opposingEmails = emails.filter((e) => e.production_type === "opposing");

  const tabs: Array<{ id: TopTab; label: string; count?: number; hint?: string }> = [
    { id: "ours", label: "🛡️ Our Pipeline", count: ownDocs.length + ownEmails.length },
    { id: "opposing", label: "⚔️ Opposing Counsel", count: opposingDocs.length + opposingEmails.length },
    { id: "context", label: "🧠 Case Context", count: memories.length },
    { id: "qa", label: "⚔️ Q&A Rehearsal" },
    { id: "history", label: "📜 Audit Trail" },
    { id: "consolidated", label: "📑 Consolidated Case" },
  ];

  /**
   * Run the AI relevance review and stream results into the table and the
   * activity log. "pending" reviews only documents not yet reviewed under
   * the current rubric; "all" re-reviews everything except lawyer decisions.
   */
  const runRelevancy = async (mode: "pending" | "all") => {
    if (!caseId) return;
    setAnyRunning(true);
    pushEvent({ kind: "info", label: "Relevance review starting", badge: "REL" });
    try {
      for await (const ev of api.streamRelevancy(caseId, mode)) {
        if (ev.type === "started") {
          pushEvent({
            kind: "info",
            label: `Reviewing ${ev.total} document(s) against rubric v${ev.rubric_version}`,
            detail: ev.skipped ? `${ev.skipped} already up to date or decided by a lawyer` : undefined,
            badge: "REL",
          });
        } else if (ev.type === "doc") {
          if (ev.error || ev.skipped) {
            pushEvent({
              kind: ev.error ? "error" : "info",
              label: `${ev.title}: ${ev.error ?? ev.skipped}`,
              badge: "REL",
            });
            continue;
          }
          // Fill the table in as decisions arrive.
          setDocs((prev) =>
            prev.map((d) =>
              d.id === ev.document_id
                ? {
                    ...d,
                    relevancy_label: ev.label,
                    relevancy_score: ev.confidence,
                    relevancy_reasoning: ev.reasoning,
                    relevancy_issues: ev.issues,
                    relevancy_evidence: ev.evidence,
                    relevancy_signals: ev.signals,
                    relevancy_source: ev.duplicate_of ? "duplicate" : "ai",
                    relevancy_basis_id: ev.duplicate_of ?? null,
                    relevancy_stale: false,
                  }
                : d,
            ),
          );
          pushEvent({
            kind: "result",
            label: `[${relevanceText(ev.label)}] ${ev.title}${ev.issues?.length ? ` · ${ev.issues.join(", ")}` : ""}`,
            detail: ev.reasoning,
            badge: "REL",
          });
        } else if (ev.type === "done") {
          const parts = [
            `${ev.relevant ?? 0} relevant`,
            `${ev.uncertain ?? 0} need review`,
            `${ev.irrelevant ?? 0} not relevant`,
            ...(ev.failed ? [`${ev.failed} failed`] : []),
          ];
          pushEvent({ kind: "done", label: `Relevance review done: ${parts.join(", ")}`, badge: "REL" });
        }
      }
    } catch (e: unknown) {
      pushEvent({ kind: "error", label: errorMessage(e, "Relevance review failed"), badge: "REL" });
    } finally {
      setAnyRunning(false);
      await refresh();
    }
  };

  /** Suggest redactions for every produced document (relevant, or in a
   * relevant document's email family) that has none yet. */
  const runCaseRedactions = async () => {
    if (!caseId) return;
    setAnyRunning(true);
    pushEvent({ kind: "info", label: "Redacting the production", badge: "RED" });
    let current = "";
    try {
      for await (const ev of api.streamCaseRedactions(caseId)) {
        if (ev.type === "started" && ev.document_id === undefined) {
          pushEvent({
            kind: "info",
            label: `${ev.documents} produced document(s) to redact`,
            detail: ev.not_in_production
              ? `${ev.not_in_production} not in production (not relevant or awaiting a relevance decision)`
              : undefined,
            badge: "RED",
          });
        } else if (ev.type === "document") {
          current = ev.title;
          pushEvent({ kind: "stage", label: `${ev.position}. ${ev.title}`, badge: "RED" });
        } else if (ev.type === "redaction") {
          pushEvent({
            kind: "result",
            label: `[${ev.redaction.label}] ${ev.redaction.text_span.slice(0, 60)}`,
            detail: current,
            badge: "RED",
          });
        } else if (ev.type === "batch_done" && ev.error) {
          pushEvent({ kind: "error", label: `${current}: batch ${ev.batch} failed`, detail: ev.error, badge: "RED" });
        } else if (ev.type === "error") {
          pushEvent({ kind: "error", label: ev.message, badge: "RED" });
        } else if (ev.type === "done" && ev.documents !== undefined) {
          pushEvent({
            kind: "done",
            label: `Redaction done: ${ev.total} suggestion(s) across ${ev.documents} document(s)`,
            badge: "RED",
          });
        }
      }
    } catch (e: unknown) {
      pushEvent({ kind: "error", label: errorMessage(e, "Redaction run failed"), badge: "RED" });
    } finally {
      setAnyRunning(false);
      await refresh();
    }
  };

  return (
    <div className="max-w-7xl mx-auto px-6 py-6">
      <UploadStepper active={uploading} fileName={uploadName} />
      <input
        ref={fileRef}
        type="file"
        accept=".pdf,.docx"
        className="hidden"
        onChange={(e) => {
          const f = e.target.files?.[0];
          if (f) onUpload(f, pendingUploadType.current);
          e.currentTarget.value = "";
        }}
      />

      <div className="mb-6">
        <Link to="/" className="text-xs text-muted hover:text-ink">
          ← All cases
        </Link>
        <h1 className="text-2xl font-semibold tracking-tight mt-1">
          {caseData.name}
        </h1>
        <div className="text-sm text-muted">
          {caseData.client_name && `Client: ${caseData.client_name}`}
          {caseData.matter_type && ` · ${caseData.matter_type}`}
        </div>
        {caseData.description && (
          <p className="text-sm text-muted mt-2 max-w-3xl">
            {caseData.description}
          </p>
        )}
      </div>

      <div className="flex gap-1 border-b border-line mb-6">
        {tabs.map((t) => (
          <button
            key={t.id}
            onClick={() => setTopTab(t.id)}
            className={cn(
              "px-4 py-3 text-sm border-b-2 -mb-px transition",
              topTab === t.id
                ? "border-ink text-ink font-medium"
                : "border-transparent text-muted hover:text-ink",
            )}
          >
            {t.label}
            {t.count !== undefined && (
              <span className="ml-2 text-xs text-muted">({t.count})</span>
            )}
          </button>
        ))}
      </div>

      {topTab === "ours" && (
        <PipelineTab
          side="own"
          caseId={caseId!}
          docs={ownDocs}
          emails={ownEmails}
          onUploadClick={() => {
            pendingUploadType.current = "own";
            fileRef.current?.click();
          }}
          onChanged={refresh}
          onRunRelevancy={runRelevancy}
          onRunRedactions={runCaseRedactions}
          rubricIssues={rubric?.rubric.issues ?? []}
          dataVersion={dataVersion}
        />
      )}
      {topTab === "opposing" && (
        <PipelineTab
          side="opposing"
          caseId={caseId!}
          docs={opposingDocs}
          emails={opposingEmails}
          onUploadClick={() => {
            pendingUploadType.current = "opposing";
            fileRef.current?.click();
          }}
          onChanged={refresh}
        />
      )}
      {topTab === "context" && (
        <CaseContextTab
          caseId={caseId!}
          memories={memories}
          onChanged={refresh}
        />
      )}
      {topTab === "consolidated" && <ConsolidatedTab caseId={caseId!} />}
      {topTab === "qa" && (
        <QaPanel
          caseId={caseId!}
          pushEvent={pushEvent}
          setAnyRunning={setAnyRunning}
        />
      )}
      {topTab === "history" && <AuditTab caseId={caseId!} />}
      <ActivityConsole
        title="🧠 AI activity"
        events={events}
        running={anyRunning}
        collapsed={consoleCollapsed}
        onToggle={() => setConsoleCollapsed((v) => !v)}
        onClear={() => setEvents([])}
      />
    </div>
  );
}

function DocRow({
  d,
  i,
  caseId,
  basisTitle,
  decide,
}: {
  d: CaseDocument;
  i: number;
  caseId: string;
  basisTitle?: string;
  /** Present on our own production: the lawyer can decide relevance here. */
  decide?: { issues: RubricIssue[]; onDecided: () => void };
}) {
  const [expanded, setExpanded] = useState(false);
  const hasReason = !!d.relevancy_reasoning || !!d.relevancy_family_relevant;
  const canExpand = hasReason || !!decide;
  const del = async () => {
    if (!confirm(`Delete "${d.title}"? This also deletes its chunks, redactions, and challenges.`)) return;
    await fetch(`${(import.meta.env.VITE_API_URL ?? "http://localhost:8000")}/documents/${d.id}`, {
      method: "DELETE",
    });
    window.location.reload();
  };
  return (
    <>
      <tr className="hover:bg-stone-50">
        <td className="px-4 py-2 text-muted align-top">{i + 1}</td>
        <td className="px-4 py-2 align-top">
          <Link
            to={`/cases/${caseId}/documents/${d.id}`}
            className="text-ink hover:underline font-medium"
          >
            📄 {d.title}
          </Link>
          {/* An email's own body has email_id too; only other files are attachments. */}
          {d.email_id && d.source_type !== "email" && (
            <span className="ml-2 text-[10px] text-muted">(email attachment)</span>
          )}
        </td>
        <td className="px-4 py-2 text-muted uppercase align-top">
          {d.source_type}
          {d.page_count ? ` · ${d.page_count}p` : ""}
        </td>
        <td className="px-4 py-2 text-muted align-top">{d.author || "—"}</td>
        <td className="px-4 py-2 align-top">
          <div className="flex items-center gap-2">
            <RelevancyBadge d={d} />
            {canExpand && (
              <button
                onClick={() => setExpanded((v) => !v)}
                className="text-[10px] text-accent hover:underline"
                title={expanded ? "Hide" : "Show reasoning and quoted evidence, and decide"}
              >
                {expanded ? "− hide" : hasReason ? "+ why / decide" : "+ decide"}
              </button>
            )}
          </div>
        </td>
        <td className="px-4 py-2 text-muted align-top whitespace-nowrap">
          {formatDateTime(d.created_at)}
        </td>
        <td className="px-2 py-2 align-top">
          <button
            onClick={del}
            className="text-muted hover:text-rose-600 text-sm"
            title="Delete document"
          >
            🗑
          </button>
        </td>
      </tr>
      {expanded && canExpand && (
        <tr>
          <td colSpan={7} className="px-4 pb-3 bg-stone-50">
            <div className="text-xs border-l-4 border-accent bg-white rounded p-3 text-stone-700">
              {d.relevancy_label && (
                <div className="text-[10px] uppercase tracking-wider text-muted mb-1">
                  {d.relevancy_source === "lawyer"
                    ? "Lawyer decision"
                    : d.relevancy_source === "duplicate"
                    ? `Copied from exact duplicate${basisTitle ? ` “${basisTitle}”` : ""}`
                    : "AI reviewer"}
                  {d.relevancy_score != null && <> · {Math.round(d.relevancy_score * 100)}% confident</>}
                </div>
              )}
              {d.relevancy_reasoning}
              {!!d.relevancy_evidence?.length && (
                <ul className="mt-2 space-y-1">
                  {d.relevancy_evidence.map((ev, j) => (
                    <li key={j} className="pl-2 border-l-2 border-stone-200">
                      {ev.issue && (
                        <span className="font-mono text-[10px] text-sky-800 mr-1">{ev.issue}</span>
                      )}
                      <q className="italic">{ev.quote}</q>
                    </li>
                  ))}
                </ul>
              )}
              <SignalsLine s={d.relevancy_signals} />
              {d.relevancy_family_relevant && (
                <div className="mt-2 text-[11px] text-emerald-800">
                  Produced with its email family: another member of the family is relevant.
                </div>
              )}
              {decide && <LawyerDecision d={d} issues={decide.issues} onDecided={decide.onDecided} />}
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

/**
 * The lawyer's relevance decision on one document: pick the rubric issues it
 * bears on, optionally give a reason, and mark it relevant or not. A reason
 * given when overruling the AI is fed back to it as a precedent.
 */
function LawyerDecision({
  d,
  issues,
  onDecided,
}: {
  d: CaseDocument;
  issues: RubricIssue[];
  onDecided: () => void;
}) {
  const [reason, setReason] = useState("");
  const [picked, setPicked] = useState<string[]>(d.relevancy_issues ?? []);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const decide = async (label: "relevant" | "irrelevant") => {
    setBusy(true);
    setError(null);
    try {
      // Only ids in the current rubric: one the rubric has dropped can't be
      // shown, so it mustn't be sent either.
      const current = picked.filter((id) => issues.some((i) => i.id === id));
      await api.decideRelevance(d.id, {
        label,
        reason: reason.trim() || undefined,
        issues: label === "relevant" ? current : [],
      });
      onDecided();
    } catch (e: unknown) {
      setError(errorMessage(e, "Could not save the decision"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-3 pt-3 border-t border-line first:mt-0 first:pt-0 first:border-t-0">
      <div className="text-[10px] uppercase tracking-wider text-muted mb-1">
        {d.relevancy_source === "lawyer" ? "Change your decision" : "Your decision"}
      </div>
      {issues.length > 0 && (
        <div className="flex flex-wrap gap-1 mb-2">
          {issues.map((issue) => {
            const on = picked.includes(issue.id);
            return (
              <button
                key={issue.id}
                onClick={() => setPicked((p) => (on ? p.filter((x) => x !== issue.id) : [...p, issue.id]))}
                className={cn(
                  "px-1.5 py-0.5 text-[10px] rounded border",
                  on ? "bg-sky-50 text-sky-800 border-sky-300" : "border-line text-muted",
                )}
                title={issue.description || issue.title}
              >
                {issue.id} · {issue.title}
              </button>
            );
          })}
        </div>
      )}
      <input
        className="w-full border border-line rounded-md px-2 py-1 text-xs"
        placeholder="Reason (optional). When you overrule the AI, it learns from this on the next run."
        value={reason}
        onChange={(e) => setReason(e.target.value)}
      />
      <div className="flex items-center gap-2 mt-2">
        <button
          disabled={busy}
          onClick={() => decide("relevant")}
          className="px-3 py-1 text-xs rounded-md bg-emerald-600 text-white disabled:opacity-50"
        >
          Relevant
        </button>
        <button
          disabled={busy}
          onClick={() => decide("irrelevant")}
          className="px-3 py-1 text-xs rounded-md border border-line disabled:opacity-50"
        >
          Not relevant
        </button>
        {error && <span className="text-rose-700">{error}</span>}
      </div>
    </div>
  );
}

/** The search facts that ordered the review queue (terms, people, date). */
function SignalsLine({ s }: { s?: RelevanceSignals | null }) {
  if (!s) return null;
  const parts = [
    ...(s.terms.length ? [`terms: ${s.terms.join(", ")}`] : []),
    ...s.people,
    ...(s.in_date_range === null ? [] : [s.in_date_range ? "in date range" : "outside date range"]),
  ];
  if (!parts.length) return null;
  return (
    <div
      className="mt-2 text-[10px] text-muted"
      title="Found by search before review. Used to order the queue and as hints, never to decide."
    >
      Search signals: {parts.join(" · ")}
    </div>
  );
}

/** Display text for a stored label ("uncertain" is shown as "needs review"). */
function relevanceText(label?: string | null): string {
  if (label === "uncertain") return "NEEDS REVIEW";
  if (label === "irrelevant") return "NOT RELEVANT";
  return (label ?? "").toUpperCase();
}

/** Label, issue chips, and flags for family production, duplicates and
 * decisions made under an older rubric. */
function RelevancyBadge({ d }: { d: CaseDocument }) {
  if (!d.relevancy_label) return <span className="text-[10px] text-muted">not reviewed</span>;
  const cls =
    d.relevancy_label === "relevant"
      ? "bg-emerald-100 text-emerald-800"
      : d.relevancy_label === "uncertain"
      ? "bg-amber-100 text-amber-800"
      : "bg-stone-200 text-stone-600";
  return (
    <span className="inline-flex items-center gap-1 flex-wrap">
      <span className={cn("px-2 py-0.5 text-[10px] font-semibold rounded", cls)}>
        {relevanceText(d.relevancy_label)}
      </span>
      {d.relevancy_issues?.map((id) => (
        <span
          key={id}
          className="px-1.5 py-0.5 text-[10px] font-mono rounded bg-sky-50 text-sky-800 border border-sky-200"
        >
          {id}
        </span>
      ))}
      {d.relevancy_family_relevant && (
        <span
          className="px-1.5 py-0.5 text-[10px] rounded bg-emerald-50 text-emerald-800 border border-emerald-200"
          title="Produced with its email family: another member is relevant"
        >
          + family
        </span>
      )}
      {d.relevancy_source === "duplicate" && (
        <span className="text-[10px] text-muted" title="Decision copied from an exact duplicate">
          · duplicate
        </span>
      )}
      {d.relevancy_stale && (
        <span className="text-[10px] text-amber-700" title="Decided under an older rubric version">
          · outdated
        </span>
      )}
    </span>
  );
}

function AuditTab({ caseId }: { caseId: string }) {
  const [rows, setRows] = useState<AuditEvent[] | null>(null);
  useEffect(() => {
    (async () => setRows(await api.listAudit(caseId)))();
  }, [caseId]);
  if (!rows) return <Loader label="Loading audit trail…" />;
  return (
    <div>
      <div className="mb-4 flex items-center justify-between">
        <div>
          <div className="font-medium">📜 Audit Trail</div>
          <div className="text-xs text-muted">
            Every AI decision and attorney action is logged for court-defensibility.
          </div>
        </div>
        <a
          href={api.auditCsvUrl(caseId)}
          className="px-3 py-1.5 text-xs border border-line rounded-md hover:bg-stone-50"
        >
          ⇣ Export CSV
        </a>
      </div>
      {rows.length === 0 ? (
        <div className="p-8 text-center border border-dashed border-line rounded-lg text-muted">
          No events yet.
        </div>
      ) : (
        <div className="bg-white border border-line rounded-lg overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-stone-50 text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th className="px-4 py-2">When</th>
                <th className="px-4 py-2">Actor</th>
                <th className="px-4 py-2">Action</th>
                <th className="px-4 py-2">Summary</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {rows.map((e) => (
                <tr key={e.id} className="align-top">
                  <td className="px-4 py-2 text-muted whitespace-nowrap">
                    {new Date(e.created_at).toLocaleString()}
                  </td>
                  <td className="px-4 py-2">
                    <span className={cn(
                      "px-2 py-0.5 text-[10px] rounded font-semibold",
                      e.actor === "ai" ? "bg-indigo-100 text-indigo-800" :
                      e.actor === "lawyer" ? "bg-emerald-100 text-emerald-800" :
                      "bg-stone-100 text-stone-700",
                    )}>{e.actor}</span>
                  </td>
                  <td className="px-4 py-2 font-mono text-xs">{e.action}</td>
                  <td className="px-4 py-2 text-muted">{e.summary ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function formatDateTime(iso: string | null | undefined) {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleString(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
    });
  } catch {
    return iso;
  }
}

function PipelineTab({
  side,
  caseId,
  docs,
  emails,
  onUploadClick,
  onChanged,
  onRunRelevancy,
  onRunRedactions,
  rubricIssues = [],
  dataVersion = 0,
}: {
  side: ProductionType;
  caseId: string;
  docs: CaseDocument[];
  emails: Email[];
  onUploadClick: () => void;
  onChanged: () => void;
  onRunRelevancy?: (mode: "pending" | "all") => void;
  onRunRedactions?: () => void;
  rubricIssues?: RubricIssue[];
  dataVersion?: number;
}) {
  const [sub, setSub] = useState<PipelineSub>("documents");
  const isOpposing = side === "opposing";
  return (
    <div>
      <div
        className={cn(
          "mb-5 p-4 rounded-lg border",
          isOpposing
            ? "border-rose-200 bg-rose-50"
            : "border-emerald-200 bg-emerald-50",
        )}
      >
        <div className="font-medium">
          {isOpposing ? "⚔️ Opposing Counsel Pipeline" : "🛡️ Our Document Pipeline"}
        </div>
        <div className="text-xs text-muted mt-1">
          {isOpposing
            ? "Their produced documents. AI finds holes in their production — bad redactions to challenge and argument/evidence gaps to exploit."
            : "Our client's documents. AI writes a memo, filters by relevance, suggests redactions for attorney review, and stress-tests the final set with a Q&A challenge rehearsal."}
        </div>
      </div>

      <div className="flex gap-4 border-b border-line mb-4">
        {(
          [
            { id: "documents" as const, label: `Documents (${docs.length})` },
            { id: "emails" as const, label: `Emails (${emails.length})` },
          ]
        ).map((t) => (
          <button
            key={t.id}
            onClick={() => setSub(t.id)}
            className={cn(
              "py-2 text-xs border-b-2 -mb-px",
              sub === t.id
                ? "border-ink text-ink font-medium"
                : "border-transparent text-muted hover:text-ink",
            )}
          >
            {t.label}
          </button>
        ))}
      </div>

      {sub === "documents" ? (
        <DocumentsTable
          caseId={caseId}
          docs={docs}
          side={side}
          onUploadClick={onUploadClick}
          onRunRelevancy={onRunRelevancy}
          onRunRedactions={onRunRedactions}
          onChanged={onChanged}
          rubricIssues={rubricIssues}
          dataVersion={dataVersion}
        />
      ) : (
        <EmailsTable
          caseId={caseId}
          emails={emails}
          side={side}
          onChanged={onChanged}
        />
      )}
    </div>
  );
}

function DocumentsTable({
  caseId,
  docs,
  side,
  onUploadClick,
  onRunRelevancy,
  onRunRedactions,
  onChanged,
  rubricIssues,
  dataVersion,
}: {
  caseId: string;
  docs: CaseDocument[];
  side: ProductionType;
  onUploadClick: () => void;
  onRunRelevancy?: (mode: "pending" | "all") => void;
  onRunRedactions?: () => void;
  onChanged: () => void;
  rubricIssues: RubricIssue[];
  dataVersion: number;
}) {
  const produced = docs.filter((d) => d.relevancy_label === "relevant" || d.relevancy_family_relevant).length;
  return (
    <div>
      <div className="mb-4 flex items-center gap-3">
        <button
          onClick={onUploadClick}
          className="px-4 py-2 bg-ink text-white text-sm rounded-md"
        >
          + Upload {side === "opposing" ? "Opposing Counsel " : ""}PDF or DOCX
        </button>
        {side === "own" && onRunRelevancy && docs.length > 0 && (
          <>
            <button
              onClick={() => onRunRelevancy("pending")}
              className="px-4 py-2 bg-emerald-600 text-white text-sm rounded-md"
              title="Review documents not yet reviewed (or reviewed under an older rubric) against the case's relevance rubric"
            >
              🎯 Review relevance
            </button>
            <button
              onClick={() => onRunRelevancy("all")}
              className="px-3 py-2 text-xs border border-line rounded-md"
              title="Review every document again. Lawyer decisions are kept."
            >
              Re-review all
            </button>
            {onRunRedactions && (
              <button
                onClick={onRunRedactions}
                disabled={produced === 0}
                className="px-4 py-2 bg-accent text-white text-sm rounded-md disabled:opacity-50"
                title="Suggest redactions for every relevant document (and its family) that has none yet"
              >
                ✂️ Redact production ({produced})
              </button>
            )}
          </>
        )}
        <span className="text-xs text-muted">
          Ingests, chunks, embeds, and labels as <b>{side}</b> production.
        </span>
      </div>
      {side === "own" && <RelevanceQc caseId={caseId} onChanged={onChanged} refreshKey={dataVersion} />}
      {docs.length === 0 ? (
        <div className="p-8 text-center border border-dashed border-line rounded-lg text-muted">
          No documents yet.
        </div>
      ) : (
        <div className="bg-white border border-line rounded-lg overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-stone-50 text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th className="px-4 py-2 w-10">#</th>
                <th className="px-4 py-2">Title</th>
                <th className="px-4 py-2">Type</th>
                <th className="px-4 py-2">Author</th>
                <th className="px-4 py-2">Relevance</th>
                <th className="px-4 py-2">Uploaded</th>
                <th className="px-2 py-2 w-8"></th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {docs.map((d, i) => (
                <DocRow
                  key={d.id}
                  d={d}
                  i={i}
                  caseId={caseId}
                  basisTitle={docs.find((x) => x.id === d.relevancy_basis_id)?.title}
                  decide={side === "own" ? { issues: rubricIssues, onDecided: onChanged } : undefined}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function EmailsTable({
  caseId,
  emails,
  side,
  onChanged,
}: {
  caseId: string;
  emails: Email[];
  side: ProductionType;
  onChanged: () => void;
}) {
  const [adding, setAdding] = useState(false);
  const [active, setActive] = useState<Email | null>(null);
  const [form, setForm] = useState({
    from_addr: "",
    to_addrs: "",
    subject: "",
    body: "",
    timestamp: "",
  });
  const [saving, setSaving] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      const { timestamp, ...rest } = form;
      await api.createEmail(caseId, {
        ...rest,
        production_type: side,
        ...(timestamp ? { timestamp: new Date(timestamp).toISOString() } : {}),
      });
      setForm({ from_addr: "", to_addrs: "", subject: "", body: "", timestamp: "" });
      setAdding(false);
      await onChanged();
    } catch (e: unknown) {
      alert("Save failed: " + errorMessage(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div>
      <div className="mb-4 flex items-center gap-3">
        <button
          onClick={() => setAdding((v) => !v)}
          className="px-4 py-2 bg-ink text-white text-sm rounded-md"
        >
          {adding ? "Cancel" : "+ Add Email Manually"}
        </button>
        <span className="text-xs text-muted">
          Click any row to open the full email · new entries are tagged <b>{side}</b>.
        </span>
      </div>

      {adding && (
        <form
          onSubmit={submit}
          className="mb-6 p-4 bg-white border border-line rounded-lg grid grid-cols-2 gap-3"
        >
          <input
            className="border border-line rounded-md px-3 py-2 text-sm"
            placeholder="From (e.g. jane@acme.com)"
            value={form.from_addr}
            onChange={(e) => setForm({ ...form, from_addr: e.target.value })}
          />
          <input
            className="border border-line rounded-md px-3 py-2 text-sm"
            placeholder="To (comma-separated)"
            value={form.to_addrs}
            onChange={(e) => setForm({ ...form, to_addrs: e.target.value })}
          />
          <input
            className="col-span-2 border border-line rounded-md px-3 py-2 text-sm"
            placeholder="Subject"
            value={form.subject}
            onChange={(e) => setForm({ ...form, subject: e.target.value })}
          />
          <input
            type="datetime-local"
            className="border border-line rounded-md px-3 py-2 text-sm"
            value={form.timestamp}
            onChange={(e) => setForm({ ...form, timestamp: e.target.value })}
          />
          <div />
          <textarea
            className="col-span-2 border border-line rounded-md px-3 py-2 text-sm font-mono"
            placeholder="Body (optional)"
            rows={4}
            value={form.body}
            onChange={(e) => setForm({ ...form, body: e.target.value })}
          />
          <button
            disabled={saving}
            className="col-span-2 px-4 py-2 bg-accent text-white text-sm rounded-md disabled:opacity-50"
          >
            {saving ? "Saving…" : "Save email"}
          </button>
        </form>
      )}

      {emails.length === 0 ? (
        <div className="p-8 text-center border border-dashed border-line rounded-lg text-muted">
          No emails yet.
        </div>
      ) : (
        <div className="bg-white border border-line rounded-lg overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-stone-50 text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th className="px-4 py-2 w-10">#</th>
                <th className="px-4 py-2">From</th>
                <th className="px-4 py-2">To</th>
                <th className="px-4 py-2">Subject</th>
                <th className="px-4 py-2">Timestamp</th>
                <th className="px-4 py-2">Attachments</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {emails.map((e, i) => (
                <tr
                  key={e.id}
                  onClick={() => setActive(e)}
                  className="hover:bg-stone-50 align-top cursor-pointer"
                >
                  <td className="px-4 py-2 text-muted">{i + 1}</td>
                  <td className="px-4 py-2">{e.from_addr || "—"}</td>
                  <td className="px-4 py-2 text-muted">{e.to_addrs || "—"}</td>
                  <td className="px-4 py-2 font-medium hover:underline">
                    {e.subject || "(no subject)"}
                  </td>
                  <td className="px-4 py-2 text-muted whitespace-nowrap">
                    {formatDateTime(e.timestamp)}
                  </td>
                  <td className="px-4 py-2" onClick={(ev) => ev.stopPropagation()}>
                    {e.attachments.length === 0 ? (
                      <span className="text-muted">—</span>
                    ) : (
                      <div className="flex flex-wrap gap-1">
                        {e.attachments.map((a) => (
                          <Link
                            key={a.id}
                            to={`/cases/${caseId}/documents/${a.id}`}
                            className="text-xs bg-stone-100 hover:bg-stone-200 px-2 py-0.5 rounded"
                          >
                            📎 {a.title}
                          </Link>
                        ))}
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {active && (
        <EmailModal
          email={active}
          caseId={caseId}
          onClose={() => setActive(null)}
          onChanged={onChanged}
        />
      )}
    </div>
  );
}

function CaseContextTab({
  caseId,
  memories,
  onChanged,
}: {
  caseId: string;
  memories: Memory[];
  onChanged: () => void;
}) {
  return (
    <div>
      <div className="mb-5 p-4 rounded-lg border border-sky-200 bg-sky-50">
        <div className="font-medium">🧠 Case Context Memo</div>
        <div className="text-xs text-muted mt-1">
          Briefing for the AI — written after you've reviewed the documents.
          Fields below are injected as named placeholders into every downstream
          prompt (redaction, memo, Q&amp;A challenges, opposing counsel review).
        </div>
      </div>
      <div className="space-y-4">
        {MEMORY_KINDS.map((kind) => (
          <MemoryEditor
            key={kind.kind}
            caseId={caseId}
            kind={kind.kind}
            label={kind.label}
            hint={kind.hint}
            entries={memories.filter((m) => m.kind === kind.kind)}
            onChanged={onChanged}
          />
        ))}
        <RubricEditor caseId={caseId} onSaved={onChanged} />
      </div>
    </div>
  );
}

function ConsolidatedTab({ caseId }: { caseId: string }) {
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [stage, setStage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [brief, setBrief] = useState<string | null>(null);
  const [agg, setAgg] = useState<ConsolidatedAggregate | null>(null);
  const [model, setModel] = useState<string | null>(null);

  useEffect(() => {
    (async () => {
      try {
        const existing = await api.getConsolidated(caseId);
        if (existing) {
          setBrief(existing.brief);
          setAgg(existing.aggregate);
          setModel(existing.model);
        }
      } finally {
        setLoading(false);
      }
    })();
  }, [caseId]);

  const run = async () => {
    setRunning(true);
    setError(null);
    setStage("starting");
    try {
      for await (const ev of api.streamConsolidated(caseId)) {
        if (ev.type === "stage") setStage(ev.stage);
        else if (ev.type === "aggregate") setAgg(ev.aggregate);
        else if (ev.type === "brief") {
          setBrief(ev.content);
          setModel(ev.model ?? null);
        } else if (ev.type === "error") setError(ev.message);
      }
    } catch (e: unknown) {
      setError(errorMessage(e, "Brief generation failed"));
    } finally {
      setRunning(false);
      setStage(null);
    }
  };

  const c = agg?.counts;

  return (
    <div>
      <div className="mb-5 p-4 rounded-lg border border-violet-200 bg-violet-50 flex items-start justify-between gap-4">
        <div>
          <div className="font-medium">📑 Consolidated Case Brief</div>
          <div className="text-xs text-muted mt-1 max-w-2xl">
            The finalised package: our accepted redactions as a privilege log
            with Q&amp;A rehearsal status, strengths/weaknesses on our own
            documents, and challenges plus gap analysis against opposing
            counsel's production — synthesised into a strategic brief.
          </div>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <a
            href={api.consolidatedPdfUrl(caseId)}
            className={cn(
              "px-3 py-1.5 text-xs border border-line rounded-md bg-white",
              brief ? "hover:bg-stone-50" : "pointer-events-none opacity-40",
            )}
          >
            ⇣ Export PDF
          </a>
          <button
            onClick={run}
            disabled={running}
            className="px-4 py-1.5 text-xs bg-ink text-white rounded-md disabled:opacity-50"
          >
            {running ? "Synthesising…" : brief ? "Regenerate" : "Generate brief"}
          </button>
        </div>
      </div>

      {running && (
        <div className="mb-4 text-xs text-muted">
          {stage === "aggregating"
            ? "Rolling up redactions, Q&A status, and opposing review…"
            : stage === "synthesising"
            ? "Synthesising strategic brief (this can take ~20s)…"
            : "Starting…"}
        </div>
      )}

      {error && (
        <div className="mb-4 p-3 text-xs rounded-md border border-rose-200 bg-rose-50 text-rose-700">
          {error}
        </div>
      )}

      {c && (
        <div className="grid grid-cols-3 sm:grid-cols-6 gap-3 mb-6">
          {[
            { k: "Own docs", v: c.own_documents },
            { k: "Accepted redactions", v: c.accepted_redactions },
            { k: "Unprepared (Q&A)", v: c.redactions_unprepared, warn: c.redactions_unprepared > 0 },
            { k: "Opposing docs", v: c.opposing_documents },
            { k: "Challenges", v: c.opposing_challenges },
            { k: "Gaps", v: c.opposing_gaps },
          ].map((s) => (
            <div
              key={s.k}
              className={cn(
                "rounded-lg border p-3 text-center",
                s.warn ? "border-amber-300 bg-amber-50" : "border-line bg-white",
              )}
            >
              <div className="text-xl font-semibold">{s.v}</div>
              <div className="text-[10px] uppercase tracking-wide text-muted">
                {s.k}
              </div>
            </div>
          ))}
        </div>
      )}

      {loading ? (
        <Loader label="Loading brief…" />
      ) : !brief && !running ? (
        <div className="p-10 text-center border border-dashed border-line rounded-lg text-muted">
          <div className="text-3xl mb-2">📑</div>
          <div className="text-sm">No brief generated yet.</div>
          <div className="text-xs mt-2 max-w-md mx-auto">
            Accept redactions, rehearse them in Q&amp;A, and review opposing
            counsel's production — then generate the consolidated brief.
          </div>
        </div>
      ) : (
        <>
          {brief && (
            <div
              data-color-mode="light"
              className="bg-white border border-line rounded-lg p-6"
            >
              <MDEditor.Markdown source={brief} />
              {model && (
                <div className="text-[10px] text-muted mt-4 pt-3 border-t border-line">
                  Synthesised by {model}
                </div>
              )}
            </div>
          )}

          {agg && agg.privilege_log.length > 0 && (
            <div className="mt-6">
              <div className="text-sm font-semibold mb-2">
                Privilege Log ({agg.privilege_log.length})
              </div>
              <div className="bg-white border border-line rounded-lg overflow-hidden">
                <table className="w-full text-xs">
                  <thead className="bg-stone-50 text-left uppercase tracking-wide text-muted">
                    <tr>
                      <th className="px-3 py-2 w-8">#</th>
                      <th className="px-3 py-2">Document</th>
                      <th className="px-3 py-2">Span</th>
                      <th className="px-3 py-2">Basis</th>
                      <th className="px-3 py-2">Conf.</th>
                      <th className="px-3 py-2">Q&amp;A status</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {agg.privilege_log.map((p, i) => {
                      const weak =
                        p.qa_status == null ||
                        ["pending", "needs_work", "will_revise"].includes(
                          p.qa_status,
                        );
                      return (
                        <tr key={i} className="align-top">
                          <td className="px-3 py-2 text-muted">{i + 1}</td>
                          <td className="px-3 py-2">{p.document}</td>
                          <td className="px-3 py-2 text-muted max-w-xs truncate">
                            {p.span}
                          </td>
                          <td className="px-3 py-2">{p.basis}</td>
                          <td className="px-3 py-2 text-muted">
                            {p.confidence != null
                              ? p.confidence.toFixed(2)
                              : "—"}
                          </td>
                          <td className="px-3 py-2">
                            <span
                              className={cn(
                                "px-2 py-0.5 rounded text-[10px] font-semibold",
                                weak
                                  ? "bg-amber-100 text-amber-800"
                                  : "bg-emerald-100 text-emerald-800",
                              )}
                            >
                              {p.qa_status ?? "not rehearsed"}
                            </span>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}

function MemoryEditor({
  caseId,
  kind,
  label,
  hint,
  entries,
  onChanged,
}: {
  caseId: string;
  kind: string;
  label: string;
  hint: string;
  entries: Memory[];
  onChanged: () => void;
}) {
  const existing = entries[0];
  const [content, setContent] = useState(existing?.content ?? "");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setContent(existing?.content ?? "");
  }, [existing?.id]);

  const save = async () => {
    setSaving(true);
    try {
      if (existing) {
        await api.updateMemory(caseId, existing.id, kind, content);
      } else if (content.trim()) {
        await api.createMemory(caseId, kind, content);
      }
      await onChanged();
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="bg-white border border-line rounded-lg p-4">
      <div className="flex items-start justify-between mb-2">
        <div>
          <div className="text-sm font-semibold">{label}</div>
          <div className="text-xs text-muted">{hint}</div>
        </div>
        <button
          onClick={save}
          disabled={saving}
          className="px-3 py-1.5 text-xs bg-ink text-white rounded-md disabled:opacity-50"
        >
          {saving ? "Saving…" : existing ? "Update" : "Save"}
        </button>
      </div>
      <div data-color-mode="light">
        <MDEditor
          value={content}
          onChange={(v) => setContent(v ?? "")}
          height={160}
          preview="edit"
        />
      </div>
    </div>
  );
}
