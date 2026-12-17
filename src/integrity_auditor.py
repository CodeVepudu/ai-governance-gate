from typing import Dict, Any, List


def _format_cohort_label(raw_label: str) -> str:
    cleaned = str(raw_label).replace("_", " ").replace("-", " ").strip()
    return " ".join(part.capitalize() for part in cleaned.split()) if cleaned else "Unknown Cohort"


def audit_evaluation_integrity(release: Dict[str, Any], tier_config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Audits evaluation metadata to detect paper compliance before trusting top-line metrics:
    1. Minimum statistical sample size check
    2. Worst-slice subgroup drop detection against aggregate fairness/parity
    3. Suspicious metric uniformity check
    4. Dataset lineage hash check
    """
    metadata = release.get("evaluation_metadata") or {}
    metrics = release.get("metrics") or {}
    findings: List[Dict[str, str]] = []

    min_samples = int(tier_config.get("min_sample_size", 1000) or 1000)
    actual_samples = int(metadata.get("validation_sample_size", 0) or 0)

    # 1. Sample Size Check (only reported when actual < minimum)
    if actual_samples < min_samples:
        shortfall = min_samples - actual_samples
        findings.append({
            "severity": "HIGH",
            "check": "Statistical Sample Size",
            "detail": (
                f"Sample size {actual_samples:,} is below required minimum {min_samples:,} "
                f"(shortfall of {shortfall:,} records)."
            ),
        })

    # 2. Subgroup Drop Check (only reported when drop > max allowed drop)
    raw_subgroups = metadata.get("subgroups") or {}
    numeric_subgroups: Dict[str, float] = {}
    for k, v in raw_subgroups.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            numeric_subgroups[str(k)] = float(v)

    raw_parity = metrics.get("demographic_parity")
    if isinstance(raw_parity, (int, float)) and not isinstance(raw_parity, bool):
        aggregate_parity = float(raw_parity)
    elif numeric_subgroups:
        aggregate_parity = sum(numeric_subgroups.values()) / len(numeric_subgroups)
    else:
        aggregate_parity = 100.0

    max_allowed_drop = float(tier_config.get("max_subgroup_drop", 4.0) or 4.0)

    worst_group = None
    worst_score = None
    if numeric_subgroups:
        worst_key = min(numeric_subgroups, key=numeric_subgroups.get)
        worst_group = _format_cohort_label(worst_key)
        worst_score = round(numeric_subgroups[worst_key], 1)
        drop = round(aggregate_parity - worst_score, 1)

        if drop > max_allowed_drop:
            findings.append({
                "severity": "CRITICAL",
                "check": "Subgroup Gap",
                "detail": (
                    f"Subgroup gap {drop:.1f} pts exceeds {max_allowed_drop:.1f} limit "
                    f"({worst_group}: {worst_score:.1f}% vs aggregate {aggregate_parity:.1f}%)."
                ),
            })

    # 3. Metric Uniformity Check
    numeric_metrics = [
        float(v) for v in metrics.values()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    if len(numeric_metrics) >= 3 and len(set(numeric_metrics)) == 1:
        findings.append({
            "severity": "MEDIUM",
            "check": "Metric Uniformity Anomaly",
            "detail": "All reported evaluation metrics share an identical value; verify raw test logs.",
        })

    # 4. Dataset Lineage Hash Check
    dataset_hash = str(metadata.get("dataset_hash") or "").strip()
    if not dataset_hash or dataset_hash.startswith("e3b0c44298fc1c14"):
        findings.append({
            "severity": "HIGH",
            "check": "Missing or Empty Dataset Hash",
            "detail": "No non-empty dataset fingerprint provided for reproducibility.",
        })

    has_critical = any(f["severity"] == "CRITICAL" for f in findings)
    has_high = any(f["severity"] == "HIGH" for f in findings)

    if has_critical or has_high:
        integrity_status = "FAILED_INTEGRITY"
    elif findings:
        integrity_status = "WARNING"
    else:
        integrity_status = "VERIFIED"

    return {
        "integrity_status": integrity_status,
        "sample_size": actual_samples,
        "min_sample_size": min_samples,
        "worst_subgroup": worst_group,
        "worst_subgroup_score": worst_score,
        "findings": findings,
    }