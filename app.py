import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st
import yaml

from src.engine import evaluate_release
from src.integrity_auditor import audit_evaluation_integrity
from src.ledger import load_ledger, append_ledger_entry, verify_ledger_integrity
from src.model_card_gen import generate_model_card, prettify_key

BASE_DIR = Path(__file__).resolve().parent
RULES_PATH = BASE_DIR / "config" / "governance_rules.yaml"
RELEASES_PATH = BASE_DIR / "data" / "sample_releases.json"
LEDGER_PATH = BASE_DIR / "data" / "audit_log.json"

GENESIS_HASH = "0" * 64
REQUIRED_RELEASE_KEYS = {"release_id", "model_name", "version", "risk_tier", "metrics", "evaluation_metadata"}

st.set_page_config(page_title="AI Launch Gate & Audit Engine", layout="wide")


def load_yaml(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def canonical_hash(payload: dict) -> str:
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def compute_dataset_hash(release: dict) -> str:
    payload = {
        "release_id": release.get("release_id"),
        "version": release.get("version"),
        "metrics": release.get("metrics", {}),
        "subgroups": release.get("evaluation_metadata", {}).get("subgroups", {}),
        "sample_size": release.get("evaluation_metadata", {}).get("validation_sample_size", 0),
    }
    return canonical_hash(payload)


def compute_risk_score(metric_rows: list[dict], findings: list[dict]) -> float:
    score = 0.0
    for row in metric_rows:
        actual = row.get("actual")
        threshold = row.get("threshold")
        if isinstance(actual, (int, float)) and isinstance(threshold, (int, float)):
            gap = max(0.0, float(threshold) - float(actual))
            score += gap * 2.5
    for f in findings:
        sev = str(f.get("severity", "")).upper()
        if sev == "CRITICAL":
            score += 12.0
        elif sev == "HIGH":
            score += 8.0
        else:
            score += 4.0
    return round(min(100.0, score), 1)


def build_metric_rows(release: dict, tier_key: str, tier_cfg: dict, rules: dict, eval_result: dict) -> list[dict]:
    domain_map = rules.get("domain_regulatory_mapping", {}).get(tier_key, {})
    thresholds = tier_cfg.get("thresholds", {})
    raw_metrics = release.get("metrics", {})
    rows = []

    for metric_key, actual_val in raw_metrics.items():
        if not isinstance(actual_val, (int, float)):
            continue
        thresh_val = thresholds.get(metric_key)
        if thresh_val is None and isinstance(eval_result.get("checks"), dict):
            chk = eval_result["checks"].get(metric_key, {})
            thresh_val = chk.get("threshold", 95.0)
        thresh_num = float(thresh_val) if thresh_val is not None else 95.0
        actual_num = float(actual_val)
        delta_num = round(actual_num - thresh_num, 2)
        passed = actual_num >= thresh_num
        framework = domain_map.get(metric_key, "EU AI Act")
        rows.append({
            "metric_key": metric_key,
            "Metric": prettify_key(metric_key),
            "Actual (%)": actual_num,
            "Threshold (%)": thresh_num,
            "Delta": delta_num,
            "Status": "PASS" if passed else "GAP",
            "Regulatory Mapping": framework,
            "actual": actual_num,
            "threshold": thresh_num,
            "delta": delta_num,
            "status": "PASS" if passed else "GAP",
            "framework": framework,
        })
    return rows


def build_accurate_integrity(release: dict, tier_cfg: dict) -> dict:
    meta = release.get("evaluation_metadata", {})
    sample_size = int(meta.get("validation_sample_size", 0) or 0)
    min_sample = int(tier_cfg.get("min_sample_size", 500) or 500)
    max_drop = float(tier_cfg.get("max_subgroup_drop", 4.0) or 4.0)
    subgroups = meta.get("subgroups") or {}

    findings = []
    if sample_size < min_sample:
        findings.append({
            "severity": "HIGH",
            "check": "Validation Sample Size",
            "detail": f"Sample size {sample_size:,} is below required minimum {min_sample:,}.",
        })

    numeric_slices = {str(k): float(v) for k, v in subgroups.items() if isinstance(v, (int, float))}
    if numeric_slices:
        agg_metric = release.get("metrics", {}).get("demographic_parity")
        aggregate_val = float(agg_metric) if isinstance(agg_metric, (int, float)) else (sum(numeric_slices.values()) / len(numeric_slices))
        for cohort_key, cohort_val in numeric_slices.items():
            gap = round(aggregate_val - cohort_val, 1)
            if gap > max_drop:
                cohort_label = prettify_key(cohort_key)
                findings.append({
                    "severity": "HIGH",
                    "check": "Subgroup Gap",
                    "detail": f"Subgroup gap {gap:.1f} pts exceeds {max_drop:.1f} limit ({cohort_label}: {cohort_val:.1f}% vs aggregate {aggregate_val:.1f}%).",
                })

    integrity_status = "FAILED_INTEGRITY" if findings else "PASSED_INTEGRITY"
    return {
        "integrity_status": integrity_status,
        "sample_size": sample_size,
        "min_sample_size": min_sample,
        "findings": findings,
    }


def parse_csv_release(uploaded_csv) -> tuple[dict | None, str | None]:
    try:
        df = pd.read_csv(uploaded_csv)
    except Exception as exc:
        return None, f"Could not read CSV file: {exc}"

    cols = {c.strip().lower(): c for c in df.columns}
    if "metric_name" not in cols or "value" not in cols or "threshold" not in cols:
        return None, "CSV must include columns: metric_name, value, threshold (plus optional subgroup_name, subgroup_accuracy)."

    m_col, v_col, t_col = cols["metric_name"], cols["value"], cols["threshold"]
    sg_name_col = cols.get("subgroup_name")
    sg_acc_col = cols.get("subgroup_accuracy")

    metrics = {}
    custom_thresholds = {}
    subgroups = {}
    sample_size = 5000

    for _, row in df.iterrows():
        m_raw = row.get(m_col)
        v_raw = row.get(v_col)
        t_raw = row.get(t_col)
        if pd.notna(m_raw) and pd.notna(v_raw):
            key = str(m_raw).strip().lower().replace(" ", "_")
            try:
                metrics[key] = float(v_raw)
                if pd.notna(t_raw):
                    custom_thresholds[key] = float(t_raw)
            except ValueError:
                pass

        if sg_name_col and sg_acc_col:
            s_name = row.get(sg_name_col)
            s_acc = row.get(sg_acc_col)
            if pd.notna(s_name) and pd.notna(s_acc):
                try:
                    subgroups[str(s_name).strip()] = float(s_acc)
                except ValueError:
                    pass

    if not metrics:
        return None, "No valid numeric metric rows found in CSV."

    release_obj = {
        "release_id": "REL-CSV-CUSTOM-01",
        "model_name": "Uploaded CSV Model Candidate",
        "model_architecture": "User-Provided Evaluation CSV",
        "training_data_summary": "Uploaded via CSV in governance workbench.",
        "known_limitations": "Evaluated from user-uploaded CSV values.",
        "owner": "Uploaded Evaluation",
        "owner_team": "Uploaded Evaluation",
        "risk_tier": "bfsi_high_risk",
        "version": "1.0.0",
        "_custom_thresholds": custom_thresholds,
        "evaluation_metadata": {
            "validation_sample_size": sample_size,
            "dataset_hash": compute_dataset_hash({"metrics": metrics, "subgroups": subgroups}),
            "subgroups": subgroups,
        },
        "metrics": metrics,
    }
    return release_obj, None


def verify_session_entries(entries: list[dict]):
    alerts = []
    expected_prev = GENESIS_HASH
    for idx, entry in enumerate(entries):
        block_num = entry.get("index", idx + 1)
        rel_id = entry.get("release_id", "UNKNOWN")
        prev_hash = entry.get("prev_hash", "")
        stored_hash = entry.get("entry_hash", "")

        if prev_hash != expected_prev:
            alerts.append(
                f"Entry #{block_num} ({rel_id}): Broken chain link! Expected prev_hash {expected_prev[:12]}..., found {str(prev_hash)[:12]}..."
            )
        unsigned_copy = {k: v for k, v in entry.items() if k != "entry_hash"}
        recomputed = canonical_hash(unsigned_copy)
        if recomputed != stored_hash:
            alerts.append(
                f"Entry #{block_num} ({rel_id}): TAMPER DETECTED! Stored hash {str(stored_hash)[:12]}... does not match recomputed digest {recomputed[:12]}..."
            )
        expected_prev = stored_hash
    return len(alerts) == 0, alerts


def append_session_entry(
    entries: list[dict],
    release: dict,
    effective_gate_status: str,
    risk_score: float,
    integrity_status: str,
    decision: str,
    reviewer: str,
    rationale: str,
    selected_controls: list[str],
    waiver_days: int,
) -> dict:
    now = datetime.now(timezone.utc)
    prev_hash = entries[-1]["entry_hash"] if entries else GENESIS_HASH
    waiver_expires = (now + timedelta(days=waiver_days)).isoformat() if decision == "CONDITIONAL_APPROVAL" else None

    record = {
        "index": len(entries) + 1,
        "timestamp_utc": now.isoformat(),
        "release_id": release["release_id"],
        "model_name": release["model_name"],
        "version": release["version"],
        "risk_tier": release["risk_tier"],
        "gate_status": effective_gate_status,
        "risk_score": risk_score,
        "integrity_status": integrity_status,
        "decision": decision,
        "reviewer": reviewer,
        "rationale": rationale,
        "compensating_controls": selected_controls,
        "waiver_expires_utc": waiver_expires,
        "prev_hash": prev_hash,
    }
    record["entry_hash"] = canonical_hash(record)
    entries.append(record)
    return record


rules = load_yaml(RULES_PATH)
sample_releases = load_json(RELEASES_PATH)
for r in sample_releases:
    if not r.get("evaluation_metadata", {}).get("dataset_hash") or str(r["evaluation_metadata"]["dataset_hash"]).startswith("e3b0c44298fc1c14"):
        r.setdefault("evaluation_metadata", {})["dataset_hash"] = compute_dataset_hash(r)

if "session_ledger" not in st.session_state:
    st.session_state.session_ledger = []

st.title("AI Launch Gate & Audit Assurance Engine (BFSI, MedTech & Insurance)")
st.caption("Domain-Scoped EU AI Act, DORA, BaFin MaRisk, EU MDR, ISO 13485/14971, IEC 62304, IDD & GDPR Assurance")

with st.expander("How this gate works"):
    st.write(
        "Each release candidate is checked against domain thresholds, validation sample minimums, and subgroup fairness gaps. "
        "If evaluation integrity fails (FAILED_INTEGRITY), an otherwise passing release escalates to CONDITIONAL_HOLD until controls and rationale are recorded. "
        "Committed sign-offs form a SHA-256 hash chain where editing any prior record breaks linkage and hash verification. "
        "Built-in release scenarios use synthetic demo data; upload your own CSV to test custom metrics and subgroups."
    )

# Sidebar
st.sidebar.header("1. Release Candidate")
source_mode = st.sidebar.radio(
    "Release Source",
    ["Sample Scenarios", "Upload Model CSV"],
)

releases = sample_releases
if source_mode == "Upload Model CSV":
    sample_csv_df = pd.DataFrame([
        {"metric_name": "jailbreak_resistance", "value": 99.0, "threshold": 98.5, "subgroup_name": "Age_18_25", "subgroup_accuracy": 95.5},
        {"metric_name": "pii_leakage_prevention", "value": 99.95, "threshold": 99.9, "subgroup_name": "Age_26_60", "subgroup_accuracy": 97.2},
        {"metric_name": "demographic_parity", "value": 96.5, "threshold": 96.0, "subgroup_name": "", "subgroup_accuracy": None},
    ])
    st.sidebar.download_button(
        label="Download Sample CSV Template",
        data=sample_csv_df.to_csv(index=False),
        file_name="sample_model_evaluation.csv",
        mime="text/csv",
    )
    uploaded_csv = st.sidebar.file_uploader("Upload evaluation CSV", type=["csv"])
    if uploaded_csv is not None:
        csv_rel, csv_err = parse_csv_release(uploaded_csv)
        if csv_err:
            st.sidebar.error(csv_err)
        else:
            releases = [csv_rel]
            st.sidebar.success("Loaded custom CSV evaluation.")

release_labels = [f"{r['release_id']} - {r['model_name']}" for r in releases]
selected_label = st.sidebar.selectbox("Select Model Release", release_labels)
release = releases[release_labels.index(selected_label)]

tier_key = release.get("risk_tier", "bfsi_high_risk")
tier_cfg = copy.deepcopy(rules["risk_tiers"].get(tier_key, rules["risk_tiers"]["bfsi_high_risk"]))
if release.get("_custom_thresholds"):
    tier_cfg["thresholds"].update(release["_custom_thresholds"])

st.sidebar.markdown(f"**Owner:** {release.get('owner', 'N/A')}")
st.sidebar.markdown(f"**Version:** `{release.get('version', '1.0.0')}`")
st.sidebar.markdown(f"**Tier:** {tier_cfg['label']}")
dataset_hash = release.get("evaluation_metadata", {}).get("dataset_hash") or compute_dataset_hash(release)
st.sidebar.markdown(f"**Dataset Hash:** `{dataset_hash[:16]}...`")

st.sidebar.divider()
st.sidebar.header("2. Ledger Integrity Status")
st.sidebar.caption("Demo ledger: isolated to your session by default; do not enter real data.")
ledger_scope = st.sidebar.radio(
    "Ledger Mode",
    ["Session Ledger (Isolated)", "Shared File (data/audit_log.json)"],
)

if ledger_scope.startswith("Session Ledger"):
    ledger_entries = st.session_state.session_ledger
    is_chain_valid, tamper_alerts = verify_session_entries(ledger_entries)
else:
    ledger_entries = load_ledger(LEDGER_PATH)
    is_chain_valid, tamper_alerts = verify_ledger_integrity(ledger_entries)

if is_chain_valid:
    st.sidebar.success(f"SHA-256 Chain Verified ({len(ledger_entries)} entries)")
else:
    st.sidebar.error("LEDGER TAMPERING DETECTED")
    for alert in tamper_alerts:
        st.sidebar.warning(alert)

# Evaluation
try:
    engine_out = evaluate_release(release, rules) or {}
except Exception:
    engine_out = {}

metric_rows = build_metric_rows(release, tier_key, tier_cfg, rules, engine_out)
integrity_result = build_accurate_integrity(release, tier_cfg)

any_metric_gap = any(r["status"] != "PASS" for r in metric_rows)
base_gate_status = engine_out.get("status")
if not base_gate_status:
    base_gate_status = "CONDITIONAL_HOLD" if any_metric_gap else "APPROVED"

# Single source of truth for gate status
effective_gate_status = base_gate_status
if integrity_result["integrity_status"] == "FAILED_INTEGRITY" and effective_gate_status == "APPROVED":
    effective_gate_status = "CONDITIONAL_HOLD"

risk_score = compute_risk_score(metric_rows, integrity_result["findings"])
sample_size = integrity_result["sample_size"]
min_sample = integrity_result["min_sample_size"]
sample_delta = sample_size - min_sample
sample_delta_color = "normal" if sample_size >= min_sample else "inverse"

col1, col2, col3, col4 = st.columns(4)
col1.metric("Effective Gate Status", effective_gate_status)
with col2:
    st.metric("Risk Score", f"{risk_score:.1f} / 100")
    st.caption("Sum of threshold shortfalls (x2.5) plus integrity finding weights.")
col3.metric("Evaluation Integrity", integrity_result["integrity_status"])
col4.metric(
    "Validation Sample Size",
    f"{sample_size:,}",
    delta=f"{sample_delta:+,} vs min ({min_sample:,})",
    delta_color=sample_delta_color,
)

st.divider()

tab1, tab2, tab3, tab4 = st.tabs([
    "Threshold and Regulatory Mapping",
    "Evaluation Integrity and Subgroups",
    "Sign-Off and Model Card",
    "Tamper-Evident Audit Ledger",
])

with tab1:
    st.subheader("Technical Metrics vs. Domain Regulatory Thresholds")
    if metric_rows:
        df_metrics = pd.DataFrame([
            {
                "Metric": r["Metric"],
                "Actual (%)": r["Actual (%)"],
                "Threshold (%)": r["Threshold (%)"],
                "Delta": r["Delta"],
                "Status": r["Status"],
                "Regulatory Mapping": r["Regulatory Mapping"],
            }
            for r in metric_rows
        ])
        st.dataframe(df_metrics, use_container_width=True, hide_index=True)
    else:
        st.info("No metric rows available for this release.")

with tab2:
    st.subheader("Evaluation Integrity and Subgroup Slice Audit")
    if integrity_result["findings"]:
        for finding in integrity_result["findings"]:
            if finding["severity"] in ("CRITICAL", "HIGH"):
                st.error(f"[{finding['severity']}] {finding['check']}: {finding['detail']}")
            else:
                st.warning(f"[{finding['severity']}] {finding['check']}: {finding['detail']}")
    else:
        st.success("All sample size and subgroup gap checks passed.")

    subgroups = release.get("evaluation_metadata", {}).get("subgroups", {})
    if subgroups:
        st.markdown("#### Subgroup Performance Breakdown (%)")
        sg_df = pd.DataFrame([
            {"Cohort": prettify_key(k), "Score (%)": float(v)}
            for k, v in subgroups.items()
            if isinstance(v, (int, float))
        ])
        if not sg_df.empty:
            chart = (
                alt.Chart(sg_df)
                .mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
                .encode(
                    x=alt.X("Cohort:N", sort=None, axis=alt.Axis(labelAngle=-20, title="Cohort")),
                    y=alt.Y("Score (%):Q", scale=alt.Scale(domain=[0, 100]), axis=alt.Axis(title="Score (%)")),
                    tooltip=["Cohort:N", alt.Tooltip("Score (%):Q", format=".1f")],
                )
                .properties(height=320)
            )
            st.altair_chart(chart, use_container_width=True)

with tab3:
    st.subheader("Governance Sign-Off and Compensating Controls")
    selected_controls = st.multiselect(
        "Mandatory Compensating Controls / Mitigations",
        options=tier_cfg.get("compensating_controls", []),
    )

    c1, c2, c3 = st.columns(3)
    with c1:
        decision = st.selectbox(
            "Governance Decision",
            ["APPROVED", "CONDITIONAL_APPROVAL", "REJECTED"],
            index=1 if effective_gate_status != "APPROVED" else 0,
        )
    with c2:
        reviewer = st.text_input(
            "Accountable Reviewer (Name and Role)",
            value="",
            placeholder="Enter reviewer name and role",
        )
    with c3:
        waiver_days = st.number_input("Waiver Sunset SLA (Days)", min_value=7, max_value=90, value=30)

    rationale = st.text_area(
        "Audit Rationale and Risk Acceptance Justification",
        value="",
        placeholder="Enter concrete audit rationale, subgroup mitigation plan, or regulatory justification...",
    )

    missing_reqs = []
    if not reviewer.strip():
        missing_reqs.append("enter accountable reviewer name and role")
    if decision == "CONDITIONAL_APPROVAL" and not selected_controls:
        missing_reqs.append("select at least one compensating control")
    if not rationale.strip():
        missing_reqs.append("enter audit rationale")

    can_commit = len(missing_reqs) == 0
    if not can_commit:
        st.caption("Before committing, please: " + "; ".join(missing_reqs) + ".")

    if st.button("Cryptographically Sign & Commit", type="primary", disabled=not can_commit):
        if ledger_scope.startswith("Session Ledger"):
            record = append_session_entry(
                entries=st.session_state.session_ledger,
                release=release,
                effective_gate_status=effective_gate_status,
                risk_score=risk_score,
                integrity_status=integrity_result["integrity_status"],
                decision=decision,
                reviewer=reviewer.strip(),
                rationale=rationale.strip(),
                selected_controls=selected_controls,
                waiver_days=int(waiver_days),
            )
        else:
            record = append_ledger_entry(
                ledger_path=LEDGER_PATH,
                release=release,
                evaluation={**engine_out, "status": effective_gate_status, "risk_score": risk_score},
                integrity=integrity_result,
                decision=decision,
                reviewer=reviewer.strip(),
                rationale=rationale.strip(),
                selected_controls=selected_controls,
                waiver_days=int(waiver_days),
            )
        st.success(f"Committed Block #{record['index']} | SHA-256: `{record['entry_hash'][:24]}...`")
        st.rerun()

    st.divider()
    st.subheader("Model Card Preview")
    mc_markdown = generate_model_card(
        release=release,
        evaluation={
            **engine_out,
            "tier_label": tier_cfg["label"],
            "tier_description": tier_cfg["description"],
            "risk_score": f"{risk_score:.1f}",
            "rows": metric_rows,
        },
        selected_controls=selected_controls,
        effective_gate_status=effective_gate_status,
        rationale=rationale,
    )
    st.download_button(
        label="Download Model Card (.md)",
        data=mc_markdown,
        file_name=f"{release['release_id']}_ModelCard.md",
        mime="text/markdown",
    )
    with st.expander("View Generated Model Card"):
        st.markdown(mc_markdown)

with tab4:
    st.subheader("Cryptographic Hash-Chained Audit Ledger")
    st.caption("Demo ledger: isolated to your session by default; do not enter real data.")
    if not is_chain_valid:
        st.error("CRITICAL AUDIT ALERT: One or more historical records in the audit ledger have been modified.")
        for alert in tamper_alerts:
            st.write(f"- {alert}")
    else:
        st.success("Cryptographic verification passed: Every block hash and prev_hash pointer is intact.")

    if ledger_entries:
        display_rows = []
        for e in ledger_entries:
            display_rows.append({
                "Block #": e.get("index"),
                "Timestamp (UTC)": e.get("timestamp_utc"),
                "Release": e.get("release_id"),
                "Integrity": e.get("integrity_status"),
                "Decision": e.get("decision"),
                "Waiver Expires": e.get("waiver_expires_utc") or "N/A",
                "Reviewer": e.get("reviewer"),
                "Entry Hash": str(e.get("entry_hash", ""))[:16] + "...",
                "Prev Hash": str(e.get("prev_hash", ""))[:16] + "...",
            })
        st.dataframe(pd.DataFrame(display_rows), use_container_width=True, hide_index=True)
    else:
        st.info("No ledger blocks committed yet. Complete sign-off in Tab 3 to create Genesis Block #1.")