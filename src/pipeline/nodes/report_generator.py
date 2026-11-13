"""
src/pipeline/nodes/report_generator.py

Report Generator — called ONCE by the runner loop after all variants are processed.
NOT a LangGraph node — this is a standalone function that receives the full list of
completed VariantState dicts and produces output files.

Usage (in your runner loop):
    from src.pipeline.nodes.report_generator import generate_reports

    completed_states = []
    for variant in variants:
        state = build_initial_state(...)
        result = VARIANT_GRAPH.invoke(state)
        completed_states.append(result)

    paths = generate_reports(
        states=completed_states,
        session_id=session_id,
        output_dir=Path(work_dir) / "reports",
        formats=config.output_formats,          # ["xlsx", "tsv", "html"] or subset
        report_config=REPORT_CONFIG,            # from config.py
    )
    # paths = {"xlsx": Path(...), "tsv": Path(...), "html": Path(...)}

Design decisions vs the guide:
  - Runner-loop accumulation: generator receives ALL states at once, not one at a time.
    Avoids shared-file race conditions; enables summary cards and cross-variant sorting.
  - Jinja2 HTML template (not df.to_html): supports letterhead, conditional blocks,
    expandable rows, and print CSS.
  - TSV is always written (zero dependencies), xlsx and html are opt-in via `formats`.
  - All paths are returned so the FastAPI layer can serve them directly.
"""

import logging
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime
from typing import Optional

import pandas as pd
import openpyxl
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from jinja2 import Environment, FileSystemLoader, select_autoescape

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ACMG classification ordering and colours
# ---------------------------------------------------------------------------

CLASSIFICATION_ORDER = {
    "Pathogenic":        1,
    "Likely_Pathogenic": 2,
    "VUS":               3,
    "Likely_Benign":     4,
    "Benign":            5,
    "Pipeline_Exception": 0,
}

# xlsx fill colours (ARGB hex, no alpha prefix needed for openpyxl)
XLSX_FILL_COLORS = {
    "Pathogenic":        "FFCDD2",   # soft red
    "Likely_Pathogenic": "FFE0B2",   # soft orange
    "VUS":               "FFF9C4",   # soft yellow
    "Likely_Benign":     "DCEDC8",   # soft lime
    "Benign":            "C8E6C9",   # soft green
    "Pipeline_Exception": "E0E0E0",
}

XLSX_FONT_COLORS = {
    "Pathogenic":        "B71C1C",
    "Likely_Pathogenic": "E65100",
    "VUS":               "F57F17",
    "Likely_Benign":     "558B2F",
    "Benign":            "1B5E20",
    "Pipeline_Exception": "424242",
}


# ---------------------------------------------------------------------------
# Report configuration — pass in from config.py or override per-session
# ---------------------------------------------------------------------------

@dataclass
class ReportConfig:
    """
    Controls branding and optional content in HTML reports.
    Populate from your PipelineConfig / environment variables.
    """
    lab_name:         str = "Genomics Laboratory"
    lab_subtitle:     str = ""                            # e.g. department name
    lab_contact:      str = ""                            # e.g. email / phone
    logo_path:        Optional[str] = None                # absolute path to PNG/SVG
    pipeline_version: str = "2.0"
    genome_build:     str = "GRCh38"
    disclaimer:       str = (
        "This report is intended for clinical research use only. "
        "Variant classifications should be interpreted by a qualified clinical "
        "geneticist in the context of the patient's full clinical presentation."
    )
    # Classification tiers to include in report (set to subset to filter output)
    include_classes:  list = field(default_factory=lambda: [
        "Pathogenic", "Likely_Pathogenic", "VUS", "Likely_Benign", "Benign",
        "Pipeline_Exception",
    ])


# Default instance — import and override as needed
DEFAULT_REPORT_CONFIG = ReportConfig()


# ---------------------------------------------------------------------------
# Column definitions — single source of truth for both xlsx and tsv
# ---------------------------------------------------------------------------

# Primary columns shown in the main report table
PRIMARY_COLUMNS = [
    ("Rank",                "rank"),
    ("Variant",             "variant_id"),
    ("Gene",                "gene"),
    ("HGVSc",               "hgvsc"),
    ("HGVSp",               "hgvsp"),
    ("Consequence",         "consequence"),
    ("Classification",      "final_classification"),
    ("Review Tier",         "report_tier"),
    ("Decision Path",       "decision_path"),
    ("Rule-based (Prelim.)", "preliminary_rule"),
    ("Criteria",            "criteria_applied"),
    ("Classification Confidence", "confidence"),
    ("Phenotype Score",     "phenotype_score"),
    ("Matched HPO Terms",   "matched_hpo_terms_str"),
    ("gnomAD AF",           "max_gnomad_af"),
    ("gnomAD genome AF",    "gnomad_genome_af"),
    ("gnomAD exome AF",     "gnomad_exome_af"),
    ("gnomAD SAS genome AF", "gnomad_sas_genome_af"),
    ("gnomAD SAS exome AF", "gnomad_sas_exome_af"),
    ("gnomAD AF status",    "gnomad_af_status"),
    ("gnomAD AF source",    "gnomad_af_source"),
    ("ClinVar Classification", "clinvar_classification"),
    ("ClinVar Diseases",       "clinvar_diseases"),
    ("ClinVar Review Stars",   "clinvar_review_stars"),
]

# Detail columns shown in expandable rows (HTML) / extra sheet (xlsx)
DETAIL_COLUMNS = [
    ("Evidence Summary",        "evidence_summary"),
    ("REVEL",                   "revel_score"),
    ("SpliceAI",                "max_spliceai"),
    ("CADD PHRED",              "cadd_phred"),
    ("LoF Status",              "lof_status"),
    ("LoF Filter",              "lof_filter"),
    ("LoF Flags",               "lof_flags"),
    ("Zygosity",                "zygosity"),
    ("Phase Status",            "phase_status"),
    ("Zygosity Filter",         "zygosity_filter_status"),
    ("Matched Disease",         "matched_orphanet_disease"),
    ("Orphanet ID",             "orphanet_id"),
    ("Debate Notes",            "debate_notes"),
    ("Unevaluated Criteria",    "unevaluated_str"),
    ("Recommended Followup",    "recommended_followup"),
    ("Reclassification If",     "reclassification_conditions"),
    ("Phase Confidence",        "phase_confidence"),
    ("Warnings",                "warnings_str"),
    ("Citations",               "citations_str"),
    ("Advocate Agreement",      "advocate_agreement"),
    ("Degraded Flags",          "degraded_flags_str"),
    ("LLM-Derived Evidence",    "llm_evidence_used"),
]


# ---------------------------------------------------------------------------
# ClinVar disease cleaning helper
# ---------------------------------------------------------------------------

_CLNDN_NOISE_TERMS = {
    "not_specified", "not_provided", "see_cases", ".", "-", "_",
    "unknown", "variant_of_unknown_significance",
}


def _clean_clinvar_diseases(raw_clndn: str, max_diseases: int = 7) -> str:
    """
    Clean the pipe-separated ClinVar_CLNDN string (already extracted into
    state["clinvar_disease"] by post_process.py) for display.

    "Disease_1|not_specified|Disease_2|not_provided" -> "Disease 1, Disease 2"
    """
    if not raw_clndn or raw_clndn.strip() in ("—", ".", ""):
        return "—"

    cleaned = []
    seen = set()
    for disease in raw_clndn.split("|"):
        disease = disease.strip()
        if not disease or disease.lower() in _CLNDN_NOISE_TERMS:
            continue
        disease = disease.replace("_", " ")
        key = disease.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(disease)

    if not cleaned:
        return "—"

    if len(cleaned) > max_diseases:
        shown = cleaned[:max_diseases]
        shown.append(f"... +{len(cleaned) - max_diseases} more")
        return ", ".join(shown)

    return ", ".join(cleaned)


def _format_af(value) -> str:
    """Format an optional allele frequency for report output."""
    return f"{value:.6f}" if value is not None else "—"


# ---------------------------------------------------------------------------
# State → flat row conversion
# ---------------------------------------------------------------------------

def _state_to_row(state: dict, rank: int) -> dict:
    """
    Convert a completed VariantState dict to a flat report row.
    All list/dict fields are serialised to strings here.
    """
    unevaluated = state.get("unevaluated_criteria_report") or []
    warnings    = state.get("warnings") or []
    citations   = state.get("all_citations") or []
    hpo_genes   = state.get("hpo_matched_genes") or []

    # Criteria: use final_criteria_applied (post-debate definitive list)
    criteria = state.get("final_criteria_applied") or []

    phenotype_score = state.get("phenotype_score")
    gnomad_af       = state.get("max_gnomad_af", 0.0)

    # Normalise citations: list for HTML, string for xlsx/tsv
    citations_list = _normalise_citations("; ".join(citations) if citations else "")

    matched_hpo = state.get("matched_hpo_terms") or []
    matched_hpo_str = "; ".join(
        f"{h.get('label', '')} ({h.get('hpo_id', '')}) [{h.get('confidence', 'MEDIUM')}]"
        for h in matched_hpo
    ) if matched_hpo else "—"

    # Clean ClinVar diseases for display
    clinvar_diseases = _clean_clinvar_diseases(state.get("clinvar_disease") or "")

    return {
        # --- primary ---
        "rank":                 rank,
        "variant_id":           state.get("variant_id", ""),
        "gene":                 state.get("gene", ""),
        "hgvsc":                state.get("hgvsc") or "",
        "hgvsp":                state.get("hgvsp") or "",
        "consequence":          state.get("consequence", ""),
        "final_classification": state.get("final_classification") or "VUS",
        "report_tier":          state.get("report_tier") or "RULE_DETERMINED",
        "decision_path":        state.get("decision_path") or "",
        "preliminary_rule":     (
            state.get("preliminary_classification_report")
            or state.get("preliminary_classification")
            or ""
        ),
        "advocate_agreement":   {True: "Agree", False: "Disagree", None: "—"}[
            state.get("advocate_agreement")
        ],
        "degraded_flags_str":   ", ".join(state.get("degraded_flags") or []) or "—",
        "llm_evidence_used":    "Yes" if state.get("llm_evidence_used") else "No",
        "criteria_applied":     ", ".join(criteria) if criteria else "—",
        "confidence":           (
            "Excluded by pipeline error"
            if state.get("final_classification") == "Pipeline_Exception"
            else (state.get("confidence") or "LOW")
        ),
        "phenotype_score":      f"{phenotype_score:.3f}" if phenotype_score is not None else "—",
        "phenotype_score_raw":  phenotype_score if phenotype_score is not None else 0.0,
        "matched_hpo_terms_str":  matched_hpo_str,   # TSV/XLSX
        "matched_hpo_terms_list": matched_hpo,       # HTML detail panel
        "max_gnomad_af":        f"{gnomad_af:.6f}" if gnomad_af else "0.000000",
        "gnomad_genome_af":     _format_af(state.get("gnomad_genome_af")),
        "gnomad_exome_af":      _format_af(state.get("gnomad_exome_af")),
        "gnomad_sas_genome_af": _format_af(state.get("gnomad_sas_genome_af")),
        "gnomad_sas_exome_af":  _format_af(state.get("gnomad_sas_exome_af")),
        "gnomad_af_status":     state.get("gnomad_af_status") or "UNKNOWN",
        "gnomad_af_source":     state.get("gnomad_af_source") or "—",
        "clinvar_classification": state.get("clinvar_classification") or "—",
        "clinvar_diseases":       clinvar_diseases,
        "clinvar_review_stars":   state.get("clinvar_review_stars", 0),

        # --- detail ---
        "evidence_summary":           state.get("evidence_summary") or "",
        "revel_score":                state.get("revel_score"),
        "max_spliceai":               state.get("max_spliceai"),
        "cadd_phred":                 state.get("cadd_phred"),
        "lof_status":                 state.get("lof_status") or "Not predicted LoF",
        "lof_filter":                 state.get("lof_filter") or "—",
        "lof_flags":                  state.get("lof_flags") or "—",
        "zygosity":                   state.get("zygosity") or "",
        "phase_status":               state.get("phase_status") or "",
        "phase_confidence":           state.get("phase_confidence") or "",
        "zygosity_filter_status":     state.get("zygosity_filter_status") or "",
        "matched_orphanet_disease":   state.get("matched_orphanet_disease") or "",
        "orphanet_id":                state.get("orphanet_id") or "",
        "actionability_result":       state.get("actionability_result"),
        "hpo_matched_genes_str":      ", ".join(hpo_genes) if hpo_genes else "—",
        "debate_notes":               state.get("debate_notes") or "",
        "unevaluated_str":            ", ".join(unevaluated) if unevaluated else "None",
        "recommended_followup":       state.get("recommended_followup") or "",
        "reclassification_conditions":state.get("reclassification_conditions") or "",
        "warnings_str":               "; ".join(warnings) if warnings else "",
        "citations_str":              "; ".join(citations_list),       # string → xlsx/tsv
        "citations_normalised":       citations_list,                   # list   → HTML template

        # raw state reference (for HTML template logic)
        "_has_unevaluated": bool(unevaluated),
        "_has_warnings":    bool(warnings),
        "_classification":  state.get("final_classification") or "VUS",
        "_session_id":      state.get("session_id", ""),
        "_report_tier":     state.get("report_tier") or "RULE_DETERMINED",

        #Additions
        "tavtigian_points":         state.get("tavtigian_points"),
        "tavtigian_classification": state.get("tavtigian_classification") or "",
        "clinical_notes":           state.get("clinical_notes") or "",  # For phenotype message logic
    }


def _build_rows(states: list, include_classes: list) -> list:
    """
    Convert all states to rows, sort, and assign ranks. No rows are dropped.

    Ordering:
      1. Classification tier (Pipeline_Exception first, then P, LP, VUS, LB, B).
      2. Within VUS: tavtigian_points (the same weighted-criteria score the
         classifier produces) descending, phenotype_score as tie-break.
      3. Within other tiers: phenotype_score descending (unchanged behavior).
    """
    rows = []
    for state in states:
        cls = state.get("final_classification") or "VUS"
        if cls not in include_classes:
            continue
        rows.append(state)

    def sort_key(s):
        cls   = s.get("final_classification") or "VUS"
        tier  = CLASSIFICATION_ORDER.get(cls, 99)
        score = s.get("phenotype_score") or 0.0

        if cls == "VUS":
            points = s.get("tavtigian_points")
            points = points if points is not None else 0
            return (tier, 0 if s.get("report_tier") == "REVIEW_REQUIRED" else 1, -points, -score)
        return (tier, 0 if s.get("report_tier") == "REVIEW_REQUIRED" else 1, -score, 0.0)

    rows.sort(key=sort_key)

    return [_state_to_row(s, i + 1) for i, s in enumerate(rows)]


def _classification_counts(rows: list) -> dict:
    """Summary counts for HTML header cards."""
    counts = {k: 0 for k in CLASSIFICATION_ORDER}
    for row in rows:
        cls = row.get("_classification", "VUS")
        if cls in counts:
            counts[cls] += 1
    counts["total"] = len(rows)
    counts["tiers"] = {
        tier: sum(1 for row in rows if row.get("_report_tier") == tier)
        for tier in ("RULE_DETERMINED", "DEBATE_ADJUDICATED", "REVIEW_REQUIRED")
    }
    return counts


# ---------------------------------------------------------------------------
# TSV writer
# ---------------------------------------------------------------------------

def _write_tsv(rows: list, path: Path):
    all_cols = [c[1] for c in PRIMARY_COLUMNS] + [c[1] for c in DETAIL_COLUMNS]
    # remove internal keys
    all_cols = [c for c in all_cols if not c.startswith("_")]
    df = pd.DataFrame(rows)[all_cols]
    df.to_csv(str(path), sep="\t", index=False)
    logger.info(f"TSV written: {path}")


# ---------------------------------------------------------------------------
# XLSX writer
# ---------------------------------------------------------------------------

def _write_xlsx(rows: list, path: Path, session_id: str, report_config: ReportConfig):
    """
    Two-sheet Excel workbook:
      Sheet 1 — Summary (primary columns, colour-coded classification)
      Sheet 2 — Full Detail (all columns, one row per variant)
    """
    wb = openpyxl.Workbook()

    # ── Sheet 1: Summary ────────────────────────────────────────────────────
    ws1 = wb.active
    ws1.title = "ACMG Summary"

    # Title rows
    ws1.merge_cells("A1:R1")
    title_cell = ws1["A1"]
    title_cell.value = f"{report_config.lab_name} — ACMG Variant Classification Report"
    title_cell.font = Font(bold=True, size=13, color="1A237E")
    title_cell.alignment = Alignment(horizontal="center")

    ws1.merge_cells("A2:R2")
    meta_cell = ws1["A2"]
    meta_cell.value = (
        f"Session: {session_id}  |  "
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}  |  "
        f"Build: {report_config.genome_build}  |  "
        f"Pipeline v{report_config.pipeline_version}  |  "
        f"Variants: {len(rows)}"
    )
    meta_cell.font = Font(italic=True, size=9, color="555555")
    meta_cell.alignment = Alignment(horizontal="center")

    # Header row
    header_row = 4
    header_labels = [c[0] for c in PRIMARY_COLUMNS]
    thin = Side(border_style="thin", color="CCCCCC")
    header_border = Border(bottom=thin)

    for col_idx, label in enumerate(header_labels, start=1):
        cell = ws1.cell(row=header_row, column=col_idx, value=label)
        cell.font = Font(bold=True, size=10, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1A237E")
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
        cell.border = header_border

    # Data rows
    primary_keys = [c[1] for c in PRIMARY_COLUMNS]
    for row_idx, row in enumerate(rows, start=header_row + 1):
        cls = row.get("_classification", "VUS")
        fill_color = XLSX_FILL_COLORS.get(cls, "FFFFFF")
        font_color = XLSX_FONT_COLORS.get(cls, "000000")

        for col_idx, key in enumerate(primary_keys, start=1):
            cell = ws1.cell(row=row_idx, column=col_idx, value=row.get(key, ""))
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(
                bottom=Side(border_style="thin", color="E0E0E0"),
                right=Side(border_style="thin",  color="E0E0E0"),
            )
            # Colour only the classification column
            if key == "final_classification":
                cell.fill = PatternFill("solid", fgColor=fill_color)
                cell.font = Font(bold=True, color=font_color)
            elif key == "report_tier":
                tier_colors = {
                    "REVIEW_REQUIRED": "FFCDD2",
                    "DEBATE_ADJUDICATED": "FFE0B2",
                    "RULE_DETERMINED": "C8E6C9",
                }
                tier_color = tier_colors.get(row.get("report_tier"))
                if tier_color:
                    cell.fill = PatternFill("solid", fgColor=tier_color)

        # Unevaluated criteria warning marker in Criteria column
        if row.get("_has_unevaluated"):
            crit_col = primary_keys.index("criteria_applied") + 1
            existing = ws1.cell(row=row_idx, column=crit_col).value or ""
            ws1.cell(row=row_idx, column=crit_col).value = existing + "  ⚠ PP4/BP5 not evaluated"
            ws1.cell(row=row_idx, column=crit_col).font = Font(color="E65100")

    # Column widths for Sheet 1
    col_widths = [6, 22, 10, 24, 20, 20, 18, 16, 18, 14, 30, 10, 14, 28, 12, 16, 30, 8]
    for i, w in enumerate(col_widths, start=1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    ws1.row_dimensions[1].height = 20
    ws1.freeze_panes = ws1.cell(row=header_row + 1, column=1)

    # ── Sheet 2: Full Detail ─────────────────────────────────────────────────
    ws2 = wb.create_sheet("Full Detail")
    all_col_defs = PRIMARY_COLUMNS + DETAIL_COLUMNS
    all_col_defs = [c for c in all_col_defs if not c[1].startswith("_")]
    all_keys = [c[1] for c in all_col_defs]

    for col_idx, (label, _) in enumerate(all_col_defs, start=1):
        cell = ws2.cell(row=1, column=col_idx, value=label)
        cell.font = Font(bold=True, size=10, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="37474F")
        cell.alignment = Alignment(wrap_text=True)

    for row_idx, row in enumerate(rows, start=2):
        for col_idx, key in enumerate(all_keys, start=1):
            cell = ws2.cell(row=row_idx, column=col_idx, value=row.get(key, ""))
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(bottom=Side(border_style="thin", color="EEEEEE"))

    for i in range(1, len(all_col_defs) + 1):
        ws2.column_dimensions[get_column_letter(i)].width = 22
    ws2.freeze_panes = ws2["A2"]

    wb.save(str(path))
    logger.info(f"XLSX written: {path}")

def _normalise_citations(citations_str: str) -> list:
    """
    Takes the raw semicolon-joined citations string and returns a
    cleaned, deduplicated list with consistent formatting.
    PMIDs are converted to a standard format.
    Duplicates removed case-insensitively.
    """
    if not citations_str:
        return []

    seen = set()
    result = []

    for raw in citations_str.split(';'):
        cite = raw.strip()
        if not cite:
            continue

        # Normalise bare PMIDs → "PubMed PMID: XXXXXXXX"
        import re
        pmid_match = re.match(r'^PMID\s*:?\s*(\d+)$', cite, re.IGNORECASE)
        if pmid_match:
            cite = f"PubMed PMID: {pmid_match.group(1)}"

        # Deduplicate case-insensitively
        key = cite.lower()
        if key not in seen:
            seen.add(key)
            result.append(cite)

    return result
# ---------------------------------------------------------------------------
# HTML writer — Jinja2 template
# ---------------------------------------------------------------------------

def _logo_to_base64(logo_path: Optional[str]) -> Optional[str]:
    """Inline logo as base64 data URI so HTML is self-contained."""
    if not logo_path:
        return None
    try:
        import base64
        p = Path(logo_path)
        ext = p.suffix.lower().lstrip(".")
        mime = {"png": "image/png", "svg": "image/svg+xml", "jpg": "image/jpeg"}.get(ext, "image/png")
        data = base64.b64encode(p.read_bytes()).decode("utf-8")
        return f"data:{mime};base64,{data}"
    except Exception as e:
        logger.warning(f"Could not inline logo {logo_path}: {e}")
        return None


def _write_html(rows: list, path: Path, session_id: str, report_config: ReportConfig):
    """Render the Jinja2 HTML template."""
    template_dir = Path(__file__).parent.parent.parent / "report_templates"
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("acmg_report.html.j2")

    counts = _classification_counts(rows)
    logo_uri = _logo_to_base64(report_config.logo_path)

    html = template.render(
        session_id       = session_id,
        generated_at     = datetime.now().strftime("%Y-%m-%d %H:%M"),
        lab_name         = report_config.lab_name,
        lab_subtitle     = report_config.lab_subtitle,
        lab_contact      = report_config.lab_contact,
        logo_uri         = logo_uri,
        pipeline_version = report_config.pipeline_version,
        genome_build     = report_config.genome_build,
        disclaimer       = report_config.disclaimer,
        counts           = counts,
        rows             = rows,
        primary_columns  = PRIMARY_COLUMNS,
        detail_columns   = DETAIL_COLUMNS,
    )

    path.write_text(html, encoding="utf-8")
    logger.info(f"HTML written: {path}")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def generate_reports(
    states:        list,
    session_id:    str,
    output_dir:    Path,
    formats:       list = None,
    report_config: ReportConfig = None,
) -> dict:
    """
    Generate output reports from a list of completed VariantState dicts.

    Args:
        states:        All completed VariantState dicts from the runner loop.
        session_id:    Session identifier (used in filenames and report header).
        output_dir:    Directory to write output files into (created if absent).
        formats:       List of formats to produce. Subset of ["xlsx", "tsv", "html"].
                       Default: all three.
        report_config: Branding/content configuration. Defaults to DEFAULT_REPORT_CONFIG.

    Returns:
        Dict mapping format name to output Path, e.g.:
        {"xlsx": Path("/output/abc123_acmg.xlsx"), "tsv": ..., "html": ...}
    """
    if formats is None:
        formats = ["xlsx", "tsv", "html"]
    if report_config is None:
        report_config = DEFAULT_REPORT_CONFIG

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not states:
        logger.warning("generate_reports called with empty states list — no output produced.")
        return {}

    logger.info(f"Generating reports for {len(states)} variants | formats={formats}")

    rows = _build_rows(states, include_classes=report_config.include_classes)

    if not rows:
        logger.warning("No variants passed the include_classes filter.")
        return {}

    outputs = {}
    base = output_dir / f"{session_id}_acmg_report"

    if "tsv" in formats:
        tsv_path = base.with_suffix(".tsv")
        _write_tsv(rows, tsv_path)
        outputs["tsv"] = tsv_path

    if "xlsx" in formats:
        xlsx_path = base.with_suffix(".xlsx")
        _write_xlsx(rows, xlsx_path, session_id, report_config)
        outputs["xlsx"] = xlsx_path

    if "html" in formats:
        html_path = base.with_suffix(".html")
        _write_html(rows, html_path, session_id, report_config)
        outputs["html"] = html_path

    logger.info(f"Reports complete: {list(outputs.keys())}")
    return outputs

