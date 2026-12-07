import { useEffect, useState } from "react";
import { api } from "../api";
import type { ModelOption, ProjectView } from "../types";
import { ModelSelect } from "./ModelPicker";

/** Explains why a run paused or failed and offers the way forward (including another model). */
export default function StatusBanner({ view, onResume }: {
  view: ProjectView;
  onResume: (budget: number | null, model: string | null) => void;
}) {
  const [budget, setBudget] = useState(() => Math.round((view.budget.limit_usd + 0.5) * 100) / 100);
  const [models, setModels] = useState<ModelOption[]>([]);
  const [model, setModel] = useState(view.model);
  const stopped = !view.busy && !!view.error && (view.phase === "stopped" || view.phase === "failed");
  useEffect(() => {
    if (stopped) api.models().then(setModels, () => {});
  }, [stopped]);
  if (!stopped || !view.error) return null;

  const { code, message } = view.error;
  const isAzure = models.find((m) => m.id === view.model)?.provider === "azure";
  const titles: Record<string, string> = {
    credits_exhausted: isAzure ? "Azure declined the request (billing or quota)" : "Your Anthropic credits ran out",
    budget_exceeded: "This video reached its budget",
    interrupted: "The server restarted during generation",
    llm_config: "The model's API settings need attention",
  };
  const needsBudget = code === "budget_exceeded";

  return (
    <section className={`banner ${code === "credits_exhausted" ? "credits" : "error"}`}>
      <strong>{titles[code] ?? "Generation stopped"}</strong>
      <p className="pre">{message}</p>
      <p className="small">Everything finished so far is saved; resuming does not pay for it again.</p>
      <div className="banner-actions">
        {needsBudget && (
          <label className="field compact inline">
            <span>New budget (USD)</span>
            <input type="number" min={0.05} max={20} step={0.05} value={budget} onChange={(e) => setBudget(Number(e.target.value))} />
          </label>
        )}
        {models.length > 0 && (
          <label className="field compact inline">
            <span>Model</span>
            <ModelSelect models={models} value={model} onChange={setModel} />
          </label>
        )}
        <button className="primary-btn" onClick={() => onResume(needsBudget ? budget : null, model !== view.model ? model : null)}>
          {model !== view.model ? "Switch model — resume" : code === "credits_exhausted" ? "I added credits — resume" : "Resume"}
        </button>
        {code === "credits_exhausted" && (
          <a className="secondary-btn" href={isAzure ? "https://ai.azure.com" : "https://console.anthropic.com/settings/billing"} target="_blank" rel="noreferrer">
            Open billing
          </a>
        )}
      </div>
    </section>
  );
}
