"""
src/pipeline/nodes/strip_alternate_contigs.py

Strip Alternate Contigs Node — Phase 1b
Removes alternate contigs (ALT loci, patches, fix scaffolds) from input VCF before annotation.

Alternate contigs (NT_*, NW_*, KI*, GL*) are:
  - Alternative representations of complex regions in GRCh38
  - NOT targeted by exome capture kits
  - NOT used in clinical ACMG classification (only chr1-22, X, Y, MT)
  - NOT annotated in gnomAD/ClinVar/HGMD
  - Cause VEP warnings and slow down parsing (zygosity extraction bottleneck)

This node runs BEFORE prefilter to ensure clean VCF throughout the pipeline.

Inputs  (from VariantState):
    proband_vcf_path   — raw input VCF (may contain 500+ alternate contigs)

Outputs (added to VariantState):
    cleaned_vcf        — path to VCF with alternate contigs removed
    warnings           — appended if bcftools fails or no variants remain
"""

import logging
import shutil
import subprocess
from pathlib import Path

from src.config import OUTPUT_DIR, get_database_paths
from src.pipeline.state import VariantState
from src.utils.vcf_norm import normalize_vcf, count_vcf_records
from src.utils.logging_config import working_log

logger = logging.getLogger(__name__)

# Alternate contig prefixes to exclude (GRCh38)
# Based on NCBI/Heng Li recommendations for clinical pipelines
_ALTERNATE_CONTIG_PREFIXES = [
    "NT_",      # RefSeq alternate loci (NT_187361.1, etc.)
    "NW_",      # RefSeq patches/fix scaffolds
    "KI",       # KI270* alternate loci
    "GL",       # GL000* unlocalized/unplaced sequences
    "chrUn",    # Unlocalized sequences (if chr-prefixed)
]

_BCFTOOLS_HARDCODED = Path("/workspace/data/envs/bcftools_env/bin/bcftools")


def _bcftools_path() -> str:
    """Get bcftools binary path (prefer PATH, fallback to hardcoded)."""
    path = shutil.which("bcftools")
    if path:
        # Quick sanity check
        import subprocess as _sp
        test = _sp.run([path, "--version"], capture_output=True)
        if test.returncode == 0:
            return path
    if _BCFTOOLS_HARDCODED.exists():
        return str(_BCFTOOLS_HARDCODED)
    raise RuntimeError(
        f"bcftools not functional in PATH or at {_BCFTOOLS_HARDCODED}"
    )


def strip_alternate_contigs_node(state: VariantState) -> dict:
    """
    Remove alternate contigs from the input VCF and write cleaned output.

    Uses bcftools to exclude chromosomes matching alternate contig patterns.
    Runs before prefilter to ensure VEP and downstream nodes work on clean data.
    """
    session_id = state["session_id"]
    warnings   = list(state.get("warnings", []))
    vcf_path   = Path(state["proband_vcf_path"])

    work_dir = OUTPUT_DIR / session_id / "intermediates"
    work_dir.mkdir(parents=True, exist_ok=True)
    cleaned_vcf = work_dir / f"{session_id}_no_alts.vcf.gz"

    logger.info(f"[{session_id}] Stripping alternate contigs from {vcf_path.name}")

    bcftools = _bcftools_path()

    # Count original variants
    original_count = count_vcf_records(vcf_path, bcftools)
    if original_count > 0:
        logger.info(f"[{session_id}] Original VCF: {original_count} variants")

    # Streaming filter through bcftools; neither VCF body is buffered in memory.
    reader = writer = None
    excluded = tuple(_ALTERNATE_CONTIG_PREFIXES)
    try:
        reader = subprocess.Popen(
            [bcftools, "view", str(vcf_path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1 << 20,
        )
        writer = subprocess.Popen(
            [bcftools, "view", "-O", "z", "-o", str(cleaned_vcf), "-"],
            stdin=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        try:
            for line in reader.stdout:
                if line[0] == "#" or not line.startswith(excluded):
                    writer.stdin.write(line)
        finally:
            writer.stdin.close()
            reader.stdout.close()
        if reader.wait() != 0 or writer.wait() != 0:
            raise RuntimeError("bcftools stream filtering returned non-zero exit")
    except Exception as e:
        for p in (reader, writer):
            if p is not None and p.poll() is None:
                p.kill()
        logger.warning(
            f"[{session_id}] Alternate contig filtering failed: {e}, using original VCF."
        )
        warnings.append(
            f"STRIP_ALTS_WARN: Filtering failed, using original VCF. Reason: {str(e)[:200]}"
        )
        if cleaned_vcf.exists():
            cleaned_vcf.unlink()
        shutil.copy2(vcf_path, cleaned_vcf)

    # Log results if filtering succeeded
    if cleaned_vcf.exists():
        cleaned_count = count_vcf_records(cleaned_vcf, bcftools)
        if cleaned_count == 0:
            warnings.append(
                "STRIP_ALTS_WARN: No variants remain after removing alternate contigs. "
                "Check if input VCF only contains alternate contigs."
            )
            logger.warning(f"[{session_id}] Cleaned VCF has 0 variants!")
            working_log(
                "alternate_contigs_warning",
                "Alternate-contig cleanup produced no variants",
                session_id=session_id,
                level=logging.WARNING,
            )
        elif cleaned_count > 0 and original_count > 0:
            removed = original_count - cleaned_count
            if removed > 0:
                logger.info(
                    f"[{session_id}] Removed {removed} alternate contig variants "
                    f"({cleaned_count} standard chromosome variants retained)"
                )
            else:
                logger.info(f"[{session_id}] No alternate contigs found - all {cleaned_count} variants retained")
        else:
            logger.info(f"[{session_id}] Cleaned VCF ready → {cleaned_vcf.name}")
        working_log(
            "alternate_contigs_completed",
            "Alternate-contig cleanup completed",
            session_id=session_id,
            original=original_count,
            retained=cleaned_count,
        )

    # Index the cleaned VCF for downstream tools
    index_proc = subprocess.run(
        [bcftools, "index", "--tbi", str(cleaned_vcf)],
        capture_output=True, text=True, timeout=120
    )
    if index_proc.returncode != 0:
        warnings.append(
            f"STRIP_ALTS_WARN: Could not index cleaned VCF: {index_proc.stderr[:200]}"
        )

    genome_build = state.get("genome_build", "GRCh38")
    normalized_vcf = work_dir / f"{session_id}_norm.vcf.gz"
    normalize_vcf(
        cleaned_vcf,
        normalized_vcf,
        get_database_paths(genome_build)["reference_fasta"],
    )
    return {"cleaned_vcf": str(normalized_vcf), "warnings": warnings}

