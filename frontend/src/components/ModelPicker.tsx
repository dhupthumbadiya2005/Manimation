import type { ModelOption } from "../types";

const PROVIDERS: { id: ModelOption["provider"]; name: string; note: string }[] = [
  { id: "anthropic", name: "Claude (Anthropic)", note: "Billed by Anthropic" },
  { id: "azure", name: "GPT on Azure AI Foundry", note: "Billed by Azure" },
];

const price = (m: ModelOption) => `$${m.input_usd.toFixed(2)} in · $${m.output_usd.toFixed(2)} out`;

/** Model cards grouped by provider; models that are not configured are shown but disabled. */
export default function ModelPicker(props: { models: ModelOption[]; value: string; onChange: (id: string) => void }) {
  return (
    <div className="model-groups">
      {PROVIDERS.map((p) => {
        const group = props.models.filter((m) => m.provider === p.id);
        if (!group.length) return null;
        // One shared setup message instead of the same reason on every card.
        const reasons = new Set(group.filter((m) => !m.available).map((m) => m.unavailable_reason));
        const shared = reasons.size === 1 && group.every((m) => !m.available) ? [...reasons][0] : null;
        return (
          <div key={p.id} className="model-group">
            <div className="model-group-head">
              <strong>{p.name}</strong> <span className="muted small">{p.note} · per million tokens</span>
              {shared && <div className="model-setup">Not set up yet: {shared}.</div>}
            </div>
            <div className="model-grid" role="radiogroup" aria-label={p.name}>
              {group.map((m) => (
                <button
                  key={m.id}
                  type="button"
                  role="radio"
                  aria-checked={props.value === m.id}
                  disabled={!m.available}
                  title={m.unavailable_reason ?? m.id}
                  className={`model-card ${props.value === m.id ? "selected" : ""}`}
                  onClick={() => props.onChange(m.id)}
                >
                  <span className="model-name">{m.label}</span>
                  <span className="model-price">{price(m)}</span>
                  <span className="model-note">{m.available || shared ? m.note : m.unavailable_reason}</span>
                </button>
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}

/** Compact select for switching models, e.g. when resuming after a provider ran out of credits. */
export function ModelSelect(props: { models: ModelOption[]; value: string; onChange: (id: string) => void }) {
  return (
    <select value={props.value} onChange={(e) => props.onChange(e.target.value)}>
      {props.models.map((m) => (
        <option key={m.id} value={m.id} disabled={!m.available}>
          {m.label} ({m.provider === "azure" ? "Azure" : "Anthropic"}){m.available ? "" : " · not configured"}
        </option>
      ))}
    </select>
  );
}
