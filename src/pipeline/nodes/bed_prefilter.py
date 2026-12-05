"""
Restrict the VCF to canonical protein-coding exons (+padding) before VEP.

The filter fails open: if the BED is missing, unusable, or retains no
variants, downstream processing uses the unfiltered VCF. Disable it with
USE_BED_PREFILTER=0.
"""

import json
import logging
import os
import subprocess
from pathlib import Path

from src.config import OUTPUT_DIR, get_database_paths
from src.pipeline.state import VariantState
from src.utils.logging_config import working_log
from src.utils.vcf_norm import (
    _bcftools,
    _contig_name_candidates,
    count_vcf_records,
)

logger = logging.getLogger(__name__)


def _enabled() -> bool:
    return os.getenv("USE_BED_PREFILTER", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _vcf_contigs(bcftools: str, vcf: Path) -> set:
    result = subprocess.run(
        [bcftools, "index", "-s", str(vcf)],
        check=True,
        capture_output=True,
        text=True,
    )
    contigs = set()
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if fields and fields[0] and (len(fields) < 3 or fields[2] != "0"):
            contigs.add(fields[0])
    return contigs


def _bed_contigs(bed: Path) -> set:
    import gzip

    opener = gzip.open if str(bed).endswith(".gz") else open
    seen = set()
    with opener(bed, "rt") as bed_file:
        for line in bed_file:
            if line.strip() and not line.startswith(("#", "track", "browser")):
                seen.add(line.split("\t", 1)[0])
    return seen


def _targets_for_vcf(bed: Path, vcf_contigs: set, out_bed: Path):
    """Return the BED to use and the number of unmatched BED contigs."""
    bed_contigs = _bed_contigs(bed)
    mapping = {
        contig: next(
            (candidate for candidate in _contig_name_candidates(contig)
             if candidate in vcf_contigs),
            None,
        )
        for contig in bed_contigs
    }
    unmatched = sum(target is None for target in mapping.values())

    if all(target == contig for contig, target in mapping.items() if target is not None):
        return bed, unmatched

    import gzip

    opener = gzip.open if str(bed).endswith(".gz") else open
    with opener(bed, "rt") as source, open(out_bed, "w", encoding="utf-8") as target_file:
        for line in source:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            chrom, rest = line.rstrip("\n").split("\t", 1)
            target = mapping.get(chrom)
            if target:
                target_file.write(f"{target}\t{rest}\n")

    logger.info("BED contig names rewritten to match VCF: %s", out_bed.name)
    return out_bed, unmatched


def _run_view(bcftools: str, bed: Path, in_vcf: Path, out_vcf: Path, with_overlap: bool):
    command = [bcftools, "view"]
    if with_overlap:
        command += ["--targets-overlap", "1"]
    command += ["-T", str(bed), "-Oz", "-o", str(out_vcf), str(in_vcf)]
    return subprocess.run(command, capture_output=True, text=True, timeout=None)


def bed_prefilter_node(state: VariantState) -> dict:
    session_id = state["session_id"]
    warnings = list(state.get("warnings", []))
    genome_build = state.get("genome_build", "GRCh38")
    in_vcf = Path(state.get("cleaned_vcf") or state["proband_vcf_path"])

    def passthrough(reason: str) -> dict:
        logger.warning("[%s] BED prefilter skipped: %s", session_id, reason)
        warnings.append(f"BED_PREFILTER_SKIPPED: {reason}")
        working_log(
            "bed_prefilter_skipped",
            reason,
            session_id=session_id,
            level=logging.WARNING,
        )
        return {
            "bed_filtered_vcf": None,
            "bed_filter_stats": {"applied": False, "reason": reason},
            "warnings": warnings,
        }

    if not _enabled():
        return passthrough("disabled via USE_BED_PREFILTER")

    bed = Path(get_database_paths(genome_build).get("canonical_exon_bed", ""))
    if not bed.is_file():
        return passthrough(f"BED not found for {genome_build}: {bed}")

    session_dir = OUTPUT_DIR / session_id
    work_dir = session_dir / "intermediates"
    work_dir.mkdir(parents=True, exist_ok=True)
    out_vcf = work_dir / f"{session_id}_bed.vcf.gz"

    bcftools = _bcftools()

    try:
        n_in = count_vcf_records(in_vcf, bcftools)
        if not _bed_contigs(bed):
            return passthrough("BED contains no intervals")
        targets, unmatched = _targets_for_vcf(
            bed,
            _vcf_contigs(bcftools, in_vcf),
            work_dir / f"{session_id}_targets.bed",
        )
        process = _run_view(bcftools, targets, in_vcf, out_vcf, with_overlap=True)
        if process.returncode != 0 and "targets-overlap" in process.stderr.lower():
            process = _run_view(bcftools, targets, in_vcf, out_vcf, with_overlap=False)
        if process.returncode != 0:
            return passthrough(f"bcftools view -T failed: {process.stderr[-300:]}")
        subprocess.run(
            [bcftools, "index", "-t", "-f", str(out_vcf)],
            check=True,
            capture_output=True,
            text=True,
        )
        n_out = count_vcf_records(out_vcf, bcftools)
    except Exception as exc:
        return passthrough(f"BED filtering error: {exc}")

    if n_in > 0 and n_out == 0:
        return passthrough(
            "BED produced 0 variants (contig/build mismatch?) — using unfiltered VCF"
        )

    stats = {
        "applied": True,
        "bed": str(bed),
        "variants_in": n_in,
        "variants_out": n_out,
        "retained_fraction": round(n_out / n_in, 4) if n_in else None,
        "bed_contigs_unmatched_in_vcf": unmatched,
    }
    (session_dir / "bed_filter_stats.json").write_text(
        json.dumps(stats, indent=2),
        encoding="utf-8",
    )
    logger.info("[%s] BED prefilter: %s -> %s variants", session_id, f"{n_in:,}", f"{n_out:,}")
    working_log(
        "bed_prefilter_completed",
        "BED prefilter completed",
        session_id=session_id,
        variants_in=n_in,
        variants_out=n_out,
    )

    return {
        "cleaned_vcf": str(out_vcf),
        "bed_filtered_vcf": str(out_vcf),
        "bed_filter_stats": stats,
        "warnings": warnings,
    }

