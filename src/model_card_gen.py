from datetime import datetime, timezone
from typing import Any


def prettify_key(raw: str | None) -> str:
    if not raw:
        return "Not Specified"
    cleaned = str(raw).replace("_", " ").replace("-", " ").strip()
    return " ".join(word.upper() if word.lower() in {"id", "ai", "pii", "sla", "eu", "gdpr", "idd", "dora"} else word.capitalize() for word in cleaned.split())


def generate_model_card(
    release: dict[str, Any],
    evaluation: dict[str, Any],
    selected_controls: list[str],
    effective_gate_status: str,
    rationale: str = "",
) -> str:
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    risk_tier = release.get("risk_tier", "unknown")

    metric_rows = []
    for item in evaluation.get("rows", []):
        metric_label = prettify_key(item.get("metric_key") or item.get("metric"))
        actual_val = item.get("actual")
        thresh_val = item.get("threshold")
        delta_val = item.get("delta")
        outcome = item.get("status", "N/A")
        framework = item.get("framework", "N/A")

        actual_str = f"{float(actual_val):.2f}%" if isinstance(actual_val, (int, float)) else str(actual_val)
        thresh_str = f"{float(thresh_val):.2f}%" if isinstance(thresh_val, (int, float)) else str(thresh_val)
        delta_str = f"{float(delta_val):+.2f}" if isinstance(delta_val, (int, float)) else str(delta_val)
        metric_rows.append(
            f"| {metric_label} | {actual_str} | {thresh_str} | {delta_str} | {outcome} | {framework} |"
        )

    controls_section = (
        "\n".join(f"- {ctrl}" for ctrl in selected_controls)
        if selected_controls
        else "- None selected"
    )

    owner_label = release.get("owner_team") or release.get("owner") or "Unassigned"
    architecture_label = release.get("model_architecture") or "Not specified"
    training_summary = release.get("training_data_summary") or "Not specified"
    known_limitations = release.get("known_limitations") or "Not specified"
    rationale_text = (rationale or "").strip() or "No rationale provided yet."

    return f"""# Model Card: {release.get('model_name', 'Unnamed Model')}

- **Release ID:** `{release.get('release_id', 'N/A')}`
- **Owner Team:** {owner_label}
- **Risk Tier:** {evaluation.get('tier_label', prettify_key(risk_tier))}
- **Risk Score:** {evaluation.get('risk_score', 'N/A')} / 100
- **Governance Status:** **{effective_gate_status}**
- **Generated:** {generated_at}

## Model and Data Summary
- **Architecture:** {architecture_label}
- **Training Data Summary:** {training_summary}
- **Tier Scope:** {evaluation.get('tier_description', 'Not specified')}

## Evaluation and Regulatory Mapping
| Metric | Actual | Threshold | Delta | Status | Mapped Framework |
| :--- | :---: | :---: | :---: | :---: | :--- |
{chr(10).join(metric_rows) if metric_rows else "| No metrics | - | - | - | - | - |"}

## Compensating Controls
{controls_section}

## Audit Rationale
{rationale_text}

## Known Limitations
{known_limitations}
"""