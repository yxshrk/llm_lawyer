import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  api,
  type ProportionEstimate,
  type RelevanceMetrics,
  type RelevanceSample,
} from "../lib/api";
import { cn, errorMessage } from "../lib/utils";

const pct = (v: number | null | undefined) => (v == null ? "—" : `${Math.round(v * 100)}%`);

function Estimate({ name, p, hint }: { name: string; p: ProportionEstimate | null; hint: string }) {
  return (
    <div className="rounded-lg border border-line bg-white p-3" title={hint}>
      <div className="text-[10px] uppercase tracking-wide text-muted">{name}</div>
      {p && p.n > 0 ? (
        <>
          <div className="text-xl font-semibold">{pct(p.value)}</div>
          <div className="text-[10px] text-muted">
            95% CI {pct(p.low)}–{pct(p.high)} · {p.k}/{p.n} checked of {p.sample_size}
          </div>
        </>
      ) : (
        <div className="text-xs text-muted mt-1">
          {p ? "No sampled document checked yet" : "No sample drawn"}
        </div>
      )}
    </div>
  );
}

/**
 * Review quality: random samples of the AI's two piles, checked by a lawyer,
 * estimate precision, elusion (relevant documents the AI would have left out)
 * and recall.
 */
export function RelevanceQc({
  caseId,
  onChanged,
  refreshKey,
}: {
  caseId: string;
  onChanged: () => void;
  /** Bumped when the case's data is reloaded (e.g. after a review run). */
  refreshKey: number;
}) {
  const [m, setM] = useState<RelevanceMetrics | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);

  useEffect(() => {
    let cancelled = false;
    api
      .relevanceMetrics(caseId)
      .then((r) => !cancelled && setM(r))
      .catch((e: unknown) => !cancelled && setError(errorMessage(e)));
    return () => {
      cancelled = true;
    };
  }, [caseId, version, refreshKey]);

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      setVersion((v) => v + 1);
      onChanged();
    } catch (e: unknown) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  if (!m) return null;
  const c = m.counts;
  if (c.ai_relevant + c.ai_uncertain + c.ai_irrelevant === 0) return null;

  return (
    <div className="mb-4 p-4 rounded-lg border border-line bg-stone-50">
      <div className="flex items-start justify-between gap-4 mb-3">
        <div>
          <div className="text-sm font-semibold">📏 Review quality</div>
          <div className="text-xs text-muted max-w-2xl">
            Check a random sample of each AI pile. Lawyer decisions on the sampled documents estimate
            precision, elusion (relevant documents in the "not relevant" pile) and recall.
          </div>
        </div>
        <div className="flex gap-2 shrink-0">
          <button
            disabled={busy || c.ai_relevant === 0}
            onClick={() => act(() => api.drawRelevanceSample(caseId, "relevant"))}
            className="px-3 py-1.5 text-xs border border-line rounded-md bg-white disabled:opacity-50"
          >
            Sample 20 · relevant pile
          </button>
          <button
            disabled={busy || c.ai_irrelevant === 0}
            onClick={() => act(() => api.drawRelevanceSample(caseId, "irrelevant"))}
            className="px-3 py-1.5 text-xs border border-line rounded-md bg-white disabled:opacity-50"
          >
            Sample 20 · not-relevant pile
          </button>
        </div>
      </div>

      <div className="text-xs text-muted mb-3">
        AI (current rubric): {c.ai_relevant} relevant · {c.ai_uncertain} need review ·{" "}
        {c.ai_irrelevant} not relevant · lawyer decided {c.lawyer_decided} ({m.agreement.agreed}/
        {m.agreement.decided} agreed with the AI)
        {(c.needs_lawyer > 0 || c.awaiting_ai > 0) && (
          <span className="text-amber-700">
            {" "}· not produced yet: {c.needs_lawyer} awaiting a lawyer, {c.awaiting_ai} awaiting the AI
          </span>
        )}
      </div>

      <div className="grid grid-cols-3 gap-3 mb-3">
        <Estimate name="Precision" p={m.precision} hint="Share of the AI's relevant pile a lawyer confirms" />
        <Estimate
          name="Elusion"
          p={m.elusion}
          hint="Share of the AI's not-relevant pile a lawyer finds relevant"
        />
        <div className="rounded-lg border border-line bg-white p-3" title="found / (found + missed)">
          <div className="text-[10px] uppercase tracking-wide text-muted">Estimated recall</div>
          {m.recall ? (
            <>
              <div className="text-xl font-semibold">{pct(m.recall.value)}</div>
              <div className="text-[10px] text-muted">
                range {pct(m.recall.low)}–{pct(m.recall.high)} · ~{Math.round(m.recall.estimated_missed)} missed
              </div>
            </>
          ) : (
            <div className="text-xs text-muted mt-1">{m.recall_note}</div>
          )}
        </div>
      </div>

      {error && <div className="mb-2 text-xs text-rose-700">{error}</div>}

      {m.samples.map((s) => (
        <SampleList key={s.id} caseId={caseId} sample={s} busy={busy} act={act} />
      ))}
    </div>
  );
}

function SampleList({
  caseId,
  sample,
  busy,
  act,
}: {
  caseId: string;
  sample: RelevanceSample;
  busy: boolean;
  act: (fn: () => Promise<unknown>) => void;
}) {
  const checked = sample.documents.filter((d) => d.in_pile && d.source === "lawyer").length;
  return (
    <details className="mt-2 bg-white border border-line rounded-md">
      <summary className="px-3 py-2 text-xs cursor-pointer">
        {sample.stratum === "relevant" ? "Relevant" : "Not-relevant"} pile sample:{" "}
        {sample.documents.length} of {sample.population} · {checked}/{sample.documents.length} checked
        {sample.stale && (
          <span className="ml-2 text-amber-700">
            · drawn under an older rubric, not used; draw a new one
          </span>
        )}
      </summary>
      <ul className="divide-y divide-line">
        {sample.documents.map((d) => (
          <li key={d.id} className="px-3 py-1.5 flex items-center gap-2 text-xs">
            <Link to={`/cases/${caseId}/documents/${d.id}`} className="flex-1 truncate hover:underline">
              {d.title}
            </Link>
            {d.source === "lawyer" ? (
              <span
                className={cn(
                  "font-semibold",
                  d.label === sample.stratum ? "text-emerald-700" : "text-rose-700",
                )}
              >
                ✓ {d.label === "relevant" ? "relevant" : "not relevant"}
              </span>
            ) : (
              <>
                <button
                  disabled={busy}
                  onClick={() => act(() => api.decideRelevance(d.id, { label: "relevant" }))}
                  className="px-2 py-0.5 border border-line rounded disabled:opacity-50"
                >
                  Relevant
                </button>
                <button
                  disabled={busy}
                  onClick={() => act(() => api.decideRelevance(d.id, { label: "irrelevant" }))}
                  className="px-2 py-0.5 border border-line rounded disabled:opacity-50"
                >
                  Not relevant
                </button>
              </>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}
