"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { modelLabel } from "@/lib/format";
import type { Model, Reviewers } from "@/lib/types";
import { SaveBar, useUnsavedWarning } from "@/components/SaveBar";

const ROWS: { key: keyof Reviewers; label: string; help: string }[] = [
  {
    key: "reviewer_model",
    label: "Preferred reviewer",
    help: "QC reviews every pull request on this model, unless it wrote the change or is of the same family as the model that did (two Qwen models, say), since models of one family tend to miss the same mistakes.",
  },
  {
    key: "reviewer_backup_model",
    label: "Backup reviewer",
    help: "Used when the preferred reviewer can't be: pick one of a different family from it, so one of the two always fits.",
  },
];

const AUTO: Reviewers = { reviewer_model: null, reviewer_backup_model: null };

/** Which models QC reviews on. */
export default function ReviewSettingsPage() {
  const [models, setModels] = useState<Model[] | null>(null);
  const [values, setValues] = useState<Reviewers | null>(null);
  const [drafts, setDrafts] = useState<Reviewers>(AUTO);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    Promise.all([api.listModels(), api.getReviewers()])
      .then(([list, reviewers]) => {
        setModels(list);
        setValues(reviewers);
        setDrafts(reviewers);
      })
      .catch((err) => setError((err as Error).message));
  }, []);

  async function save() {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const stored = await api.setReviewers(drafts);
      setValues(stored);
      setDrafts(stored);
      setSaved(true);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const dirty = values !== null && ROWS.some((row) => drafts[row.key] !== values[row.key]);
  useUnsavedWarning(dirty);

  const usable = (models ?? []).filter((m) => m.usable);
  const atDefaults = ROWS.every((row) => drafts[row.key] === null);
  const saveBar = values && (
    <SaveBar dirty={dirty} busy={busy} saved={saved} onSave={save} onDiscard={() => setDrafts(values)}>
      <button type="button" className="btn-ghost" disabled={busy || atDefaults} onClick={() => setDrafts(AUTO)}>
        Reset to defaults
      </button>
    </SaveBar>
  );
  return (
    <div className="settings-page">
      <p className="skill-hint">
        Which model QC, Bertha&apos;s quality control, reviews pull requests on. On Auto, QC picks
        the strongest model of a different family from the one that wrote the change, and only
        falls back to a light model, or one of the same family, when nothing else is enabled.
        Each review session says which model it ran on and why. Changes apply to the next review.
      </p>
      {saveBar}
      {error && <div className="wiki-error">{error}</div>}
      {!values && !error && <div className="empty-state">Loading…</div>}
      {values && (
        <div className="settings-list">
          {ROWS.map((row) => {
            const current = drafts[row.key];
            // A chosen model that has since been disabled still shows, so the select stays honest.
            const stale = current && !usable.some((m) => m.key === current);
            return (
              <div key={row.key} className="settings-row">
                <div className="settings-main">
                  <span className="settings-label">{row.label}</span>
                  <span className="settings-help">{row.help}</span>
                </div>
                <select
                  value={current ?? ""}
                  onChange={(e) => setDrafts({ ...drafts, [row.key]: e.target.value || null })}
                >
                  <option value="">Auto</option>
                  {usable.map((m) => (
                    <option key={m.key} value={m.key}>
                      {modelLabel(m)}
                    </option>
                  ))}
                  {stale && <option value={current}>{current} (not enabled)</option>}
                </select>
              </div>
            );
          })}
        </div>
      )}
      {saveBar}
    </div>
  );
}
