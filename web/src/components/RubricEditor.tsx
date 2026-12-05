import { useEffect, useState } from "react";
import { api, type Rubric, type RubricVersion } from "../lib/api";
import { cn, errorMessage } from "../lib/utils";

// List fields are edited as comma-separated text and split only on save, so
// typing "a, " doesn't lose the trailing separator mid-keystroke.
type IssueForm = { id: string; title: string; description: string; terms: string };
type PersonForm = { name: string; identifiers: string; role: string };
type RubricForm = {
  issues: IssueForm[];
  people: PersonForm[];
  dateFrom: string;
  dateTo: string;
  terms: string;
  notRelevant: string;
};

const splitList = (s: string) =>
  s
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);

const toForm = (r: Rubric): RubricForm => ({
  issues: r.issues.map((i) => ({
    id: i.id,
    title: i.title,
    description: i.description,
    terms: i.key_terms.join(", "),
  })),
  people: r.key_people.map((p) => ({
    name: p.name,
    identifiers: p.identifiers.join(", "),
    role: p.role ?? "",
  })),
  dateFrom: r.date_from ?? "",
  dateTo: r.date_to ?? "",
  terms: r.key_terms.join(", "),
  notRelevant: r.not_relevant.join("\n"),
});

const fromForm = (f: RubricForm): Rubric => ({
  issues: f.issues.map((i) => ({
    id: i.id,
    title: i.title.trim(),
    description: i.description.trim(),
    key_terms: splitList(i.terms),
  })),
  key_people: f.people
    .filter((p) => p.name.trim())
    .map((p) => ({
      name: p.name.trim(),
      identifiers: splitList(p.identifiers),
      role: p.role.trim() || null,
    })),
  date_from: f.dateFrom || null,
  date_to: f.dateTo || null,
  key_terms: splitList(f.terms),
  not_relevant: f.notRelevant
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean),
});

const emptyForm = (): RubricForm => ({
  issues: [{ id: "I1", title: "", description: "", terms: "" }],
  people: [],
  dateFrom: "",
  dateTo: "",
  terms: "",
  notRelevant: "",
});

// Ids used by any saved version are never reissued, so "I3" keeps meaning
// the same issue in every decision that names it.
function nextIssueId(ids: string[]): string {
  const used = ids.map((id) => Number(/^I(\d+)$/.exec(id)?.[1] ?? 0));
  return `I${Math.max(0, ...used) + 1}`;
}

function validate(f: RubricForm): string | null {
  if (f.issues.length === 0) return "Add at least one issue.";
  if (f.issues.some((i) => !i.title.trim())) return "Every issue needs a title.";
  if (f.dateFrom && f.dateTo && f.dateFrom > f.dateTo) return "The start date is after the end date.";
  return null;
}

const input = "w-full border border-line rounded-md px-2 py-1.5 text-sm";

/**
 * Edit the case's relevance rubric: the issues (claims and defenses) every
 * document is judged against, plus key people, the date range, case terms
 * and what is not relevant. "Draft from memo" asks the AI for a starting
 * point; saving creates a new version.
 */
export function RubricEditor({ caseId, onSaved }: { caseId: string; onSaved?: () => void }) {
  const [saved, setSaved] = useState<RubricVersion | null>(null);
  // Ids used by any saved version (the server also numbers drafts after them).
  const [usedIds, setUsedIds] = useState<string[]>([]);
  const [form, setForm] = useState<RubricForm | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState<"loading" | "drafting" | "saving" | null>("loading");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    api
      .getRubric(caseId)
      .then((r) => {
        if (cancelled) return;
        setSaved(r);
        setUsedIds(r?.used_issue_ids ?? []);
        setForm(r ? toForm(r.rubric) : null);
      })
      .catch((e: unknown) => !cancelled && setError(errorMessage(e)))
      .finally(() => !cancelled && setBusy(null));
    return () => {
      cancelled = true;
    };
  }, [caseId]);

  const edit = (fn: (f: RubricForm) => RubricForm) => {
    setForm((f) => fn(f ?? emptyForm()));
    setDirty(true);
  };

  const draft = async () => {
    setBusy("drafting");
    setError(null);
    try {
      const d = await api.draftRubric(caseId);
      setUsedIds(d.used_issue_ids);
      setForm(toForm(d.rubric));
      setDirty(true);
    } catch (e: unknown) {
      setError(errorMessage(e, "Drafting failed"));
    } finally {
      setBusy(null);
    }
  };

  const save = async () => {
    if (!form) return;
    setBusy("saving");
    setError(null);
    try {
      const v = await api.saveRubric(caseId, fromForm(form));
      setSaved(v);
      setUsedIds(v.used_issue_ids);
      setForm(toForm(v.rubric));
      setDirty(false);
      onSaved?.();
    } catch (e: unknown) {
      setError(errorMessage(e, "Save failed"));
    } finally {
      setBusy(null);
    }
  };

  const discard = () => {
    setForm(saved ? toForm(saved.rubric) : null);
    setDirty(false);
    setError(null);
  };

  const invalid = form ? validate(form) : null;

  return (
    <div className="bg-white border border-line rounded-lg p-4">
      <div className="flex items-start justify-between gap-4 mb-3">
        <div>
          <div className="text-sm font-semibold">🎯 Relevance rubric</div>
          <div className="text-xs text-muted max-w-2xl">
            What "relevant" means for this case: one issue per claim or defense.
            Relevance review checks every document against these issues. Draft it
            from the memo, edit it, then save. Each save is a new version, and each
            relevance decision records the version it was made under.
          </div>
          <div className="text-[11px] mt-1">
            {saved ? (
              <span className="text-emerald-700">
                v{saved.version} saved
                {saved.created_at && ` · ${new Date(saved.created_at).toLocaleString()}`}
              </span>
            ) : (
              <span className="text-amber-700">No rubric saved yet</span>
            )}
            {dirty && <span className="ml-2 text-amber-700">· unsaved changes</span>}
          </div>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {dirty && (
            <button
              onClick={discard}
              disabled={busy !== null}
              className="px-3 py-1.5 text-xs border border-line rounded-md disabled:opacity-50"
            >
              Discard
            </button>
          )}
          <button
            onClick={draft}
            disabled={busy !== null}
            className="px-3 py-1.5 text-xs border border-line rounded-md disabled:opacity-50"
            title="Ask the model to draft issues, people, dates and terms from the Case Context Memo"
          >
            {busy === "drafting" ? "Drafting…" : "✨ Draft from memo"}
          </button>
          <button
            onClick={save}
            disabled={busy !== null || !dirty || !!invalid}
            title={invalid ?? undefined}
            className="px-3 py-1.5 text-xs bg-ink text-white rounded-md disabled:opacity-50"
          >
            {busy === "saving" ? "Saving…" : `Save as v${(saved?.version ?? 0) + 1}`}
          </button>
        </div>
      </div>

      {error && (
        <div className="mb-3 p-2 text-xs rounded-md border border-rose-200 bg-rose-50 text-rose-700">
          {error}
        </div>
      )}

      {busy === "loading" ? (
        <div className="text-xs text-muted">Loading…</div>
      ) : !form ? (
        <button
          onClick={() => edit((f) => f)}
          className="text-xs text-accent hover:underline"
        >
          Or write one by hand
        </button>
      ) : (
        <div className="space-y-5">
          <section>
            <div className="text-xs font-semibold uppercase tracking-wide text-muted mb-2">
              Issues
            </div>
            <div className="space-y-3">
              {form.issues.map((issue, idx) => (
                <div key={issue.id} className="border border-line rounded-md p-3">
                  <div className="flex items-center gap-2 mb-2">
                    <span className="text-[10px] font-mono font-semibold px-1.5 py-0.5 rounded bg-stone-100">
                      {issue.id}
                    </span>
                    <input
                      className={input}
                      placeholder="Claim, defense or disputed fact"
                      value={issue.title}
                      onChange={(e) =>
                        edit((f) => ({
                          ...f,
                          issues: f.issues.map((x, j) => (j === idx ? { ...x, title: e.target.value } : x)),
                        }))
                      }
                    />
                    <button
                      onClick={() => edit((f) => ({ ...f, issues: f.issues.filter((_, j) => j !== idx) }))}
                      className="text-muted hover:text-rose-600 text-sm px-1"
                      title="Remove issue"
                    >
                      ✕
                    </button>
                  </div>
                  <textarea
                    className={cn(input, "mb-2")}
                    rows={2}
                    placeholder="Relevant if the document shows or discusses…"
                    value={issue.description}
                    onChange={(e) =>
                      edit((f) => ({
                        ...f,
                        issues: f.issues.map((x, j) => (j === idx ? { ...x, description: e.target.value } : x)),
                      }))
                    }
                  />
                  <input
                    className={input}
                    placeholder="Signals (comma-separated terms)"
                    value={issue.terms}
                    onChange={(e) =>
                      edit((f) => ({
                        ...f,
                        issues: f.issues.map((x, j) => (j === idx ? { ...x, terms: e.target.value } : x)),
                      }))
                    }
                  />
                </div>
              ))}
            </div>
            <button
              onClick={() =>
                edit((f) => ({
                  ...f,
                  issues: [
                    ...f.issues,
                    {
                      id: nextIssueId([...f.issues.map((i) => i.id), ...usedIds]),
                      title: "",
                      description: "",
                      terms: "",
                    },
                  ],
                }))
              }
              className="mt-2 text-xs text-accent hover:underline"
            >
              + Add issue
            </button>
          </section>

          <section>
            <div className="text-xs font-semibold uppercase tracking-wide text-muted mb-2">
              Key people
            </div>
            {form.people.length > 0 && (
              <div className="space-y-2">
                {form.people.map((p, idx) => (
                  <div key={idx} className="grid grid-cols-[1fr_1.5fr_1fr_auto] gap-2">
                    <input
                      className={input}
                      placeholder="Name"
                      value={p.name}
                      onChange={(e) =>
                        edit((f) => ({
                          ...f,
                          people: f.people.map((x, j) => (j === idx ? { ...x, name: e.target.value } : x)),
                        }))
                      }
                    />
                    <input
                      className={input}
                      placeholder="Emails / usernames (comma-separated)"
                      value={p.identifiers}
                      onChange={(e) =>
                        edit((f) => ({
                          ...f,
                          people: f.people.map((x, j) => (j === idx ? { ...x, identifiers: e.target.value } : x)),
                        }))
                      }
                    />
                    <input
                      className={input}
                      placeholder="Role"
                      value={p.role}
                      onChange={(e) =>
                        edit((f) => ({
                          ...f,
                          people: f.people.map((x, j) => (j === idx ? { ...x, role: e.target.value } : x)),
                        }))
                      }
                    />
                    <button
                      onClick={() => edit((f) => ({ ...f, people: f.people.filter((_, j) => j !== idx) }))}
                      className="text-muted hover:text-rose-600 text-sm px-1"
                      title="Remove person"
                    >
                      ✕
                    </button>
                  </div>
                ))}
              </div>
            )}
            <button
              onClick={() => edit((f) => ({ ...f, people: [...f.people, { name: "", identifiers: "", role: "" }] }))}
              className="mt-2 text-xs text-accent hover:underline"
            >
              + Add person
            </button>
          </section>

          <section className="grid grid-cols-2 gap-4">
            <label className="text-xs">
              <span className="font-semibold uppercase tracking-wide text-muted">Date range</span>
              <div className="flex items-center gap-2 mt-2">
                <input
                  type="date"
                  className={input}
                  value={form.dateFrom}
                  onChange={(e) => edit((f) => ({ ...f, dateFrom: e.target.value }))}
                />
                <span className="text-muted">to</span>
                <input
                  type="date"
                  className={input}
                  value={form.dateTo}
                  onChange={(e) => edit((f) => ({ ...f, dateTo: e.target.value }))}
                />
              </div>
            </label>
            <label className="text-xs">
              <span className="font-semibold uppercase tracking-wide text-muted">Case terms</span>
              <input
                className={cn(input, "mt-2")}
                placeholder="Code names, systems, amounts (comma-separated)"
                value={form.terms}
                onChange={(e) => edit((f) => ({ ...f, terms: e.target.value }))}
              />
            </label>
          </section>

          <label className="block text-xs">
            <span className="font-semibold uppercase tracking-wide text-muted">
              Not relevant (one per line)
            </span>
            <textarea
              className={cn(input, "mt-2")}
              rows={3}
              placeholder="e.g. Personal travel and social plans, even between key people"
              value={form.notRelevant}
              onChange={(e) => edit((f) => ({ ...f, notRelevant: e.target.value }))}
            />
          </label>
          {invalid && <div className="text-xs text-amber-700">{invalid}</div>}
        </div>
      )}
    </div>
  );
}
