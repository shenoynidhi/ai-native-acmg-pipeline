"""
src/pipeline/nodes/append_annotations.py

Node that appends parquet-based annotations to VEP TSV output.

Reads partial VEP TSV (without ClinVar/dbNSFP/SpliceAI plugins),
looks up annotations from parquet files, and writes complete TSV.
"""

import logging
import pandas as pd
from pathlib import Path
from typing import Set

from src.pipeline.state import VariantState
from src.pipeline.nodes.parquet_annotator import ParquetAnnotator
from src.pipeline.nodes.annotation_filters import EXCLUDED_CONSEQUENCES

logger = logging.getLogger(__name__)


def extract_chromosomes_from_tsv(tsv_path: Path) -> Set[str]:
    """
    Fast scan of VEP TSV to extract unique chromosomes.

    Reads only the Location column.
    """

    logger.info(f"Extracting chromosomes from {tsv_path.name}")

    chromosomes = set()

    with open(tsv_path, "r") as f:

        header = None

        # Skip metadata lines (##), stop at actual header (#Uploaded_variation...)
        for line in f:

            if line.startswith("##"):
                continue

            if line.startswith("#"):
                header = line.lstrip("#").rstrip("\n").split("\t")
                break

            break

        if header is None:
            logger.error("VEP TSV header not found")
            return set()

        try:
            location_idx = header.index("Location")
        except ValueError:
            logger.error(f"Location column not found. Header = {header}")
            return set()

        for line in f:

            cols = line.rstrip("\n").split("\t")

            if len(cols) <= location_idx:
                continue

            location = cols[location_idx]

            chrom = location.split(":")[0].removeprefix("chr")

            chromosomes.add(chrom)

    logger.info(f"Found {len(chromosomes)} chromosomes: {sorted(chromosomes)}")

    return chromosomes


def _read_vep_tsv(tsv_path: Path):
    """
    Read a VEP TSV into (header_comment_lines, dataframe).

    VEP TSVs look like:
        ## metadata line 1
        ## metadata line 2
        #Uploaded_variation\tLocation\tAllele\t...
        var1\t1:12345\tA\t...

    IMPORTANT: We do NOT use pd.read_csv(..., comment="#") here.
    pandas' `comment` param strips *every* line starting with the
    comment char - including the single-'#' column header line.
    When that happens pandas silently promotes the first DATA row
    to be the header, every column name becomes garbage (the values
    of row 0), and row.get("Location", "") / row.get("Allele", "")
    return "" for every subsequent row. That's a totally silent
    failure - no exception, no empty dataframe, just wrong column
    names - which is exactly what was happening here: the loop ran
    (idx 0..4 printed) but nothing downstream of the Location check
    ever executed, so annotate_variant() was never called once.

    Instead: manually find where the metadata lines end and the
    real header line is, skip exactly that many lines, and pass
    the parsed header in via `names=`.
    """
    header_comment_lines = []
    n_lines_to_skip = 0
    data_header = None

    with open(tsv_path, "r") as f:
        for line in f:
            if line.startswith("##"):
                header_comment_lines.append(line)
                n_lines_to_skip += 1
                continue

            if line.startswith("#"):
                data_header = line.lstrip("#").rstrip("\n").split("\t")
                n_lines_to_skip += 1

            break

    if data_header is None:
        raise ValueError(
            f"Could not find VEP TSV column header (line starting with a "
            f"single '#') in {tsv_path}"
        )

    df = pd.read_csv(
        tsv_path,
        sep="\t",
        skiprows=n_lines_to_skip,
        names=data_header,
        low_memory=False,
    )

    return header_comment_lines, df


def _parse_variant_fields(df: pd.DataFrame) -> pd.DataFrame:
    """
    Parse chrom/pos/ref/alt from Uploaded_variation and ALLELE_NUM once.

    The parsed columns are retained temporarily so variant keys can be
    collected before the parquet annotator is initialized.
    """
    chroms, poss, refs, alts, ok = [], [], [], [], []

    for uploaded, allele_num_raw in zip(
        df["Uploaded_variation"].astype(str),
        df["ALLELE_NUM"],
    ):
        parts = uploaded.split("_", 2)
        if len(parts) != 3 or "/" not in parts[2]:
            chroms.append(None)
            poss.append(None)
            refs.append(None)
            alts.append(None)
            ok.append(False)
            continue

        chrom_part, pos_part, ref_alt_part = parts
        chrom = chrom_part.removeprefix("chr")
        try:
            pos = int(pos_part)
        except ValueError:
            chroms.append(None)
            poss.append(None)
            refs.append(None)
            alts.append(None)
            ok.append(False)
            continue

        alleles = ref_alt_part.split("/")
        ref = alleles[0]
        try:
            allele_num = int(allele_num_raw)
        except (ValueError, TypeError):
            chroms.append(None)
            poss.append(None)
            refs.append(None)
            alts.append(None)
            ok.append(False)
            continue

        if allele_num < 1 or allele_num >= len(alleles):
            chroms.append(None)
            poss.append(None)
            refs.append(None)
            alts.append(None)
            ok.append(False)
            continue

        chroms.append(chrom)
        poss.append(pos)
        refs.append(ref)
        alts.append(alleles[allele_num])
        ok.append(True)

    df["_chrom"], df["_pos"], df["_ref"], df["_alt"], df["_parse_ok"] = (
        chroms,
        poss,
        refs,
        alts,
        ok,
    )
    return df


def append_annotations_node(state: VariantState) -> dict:
    """
    Append parquet-based annotations to partial VEP TSV.

    Reads:
        - state["annotated_tsv"]: Partial VEP TSV (without ClinVar/dbNSFP/SpliceAI)
        - state["genome_build"]: GRCh37 or GRCh38

    Writes:
        - Complete VEP TSV with all annotations

    Returns:
        - {"annotated_tsv": path_to_complete_tsv}
    """
    session_id = state["session_id"]
    partial_tsv_path = Path(state["annotated_tsv"])
    genome_build = state.get("genome_build", "GRCh38")
    # filtered_vcf is no longer needed here - we used to bcftools-query it
    # to build a REF lookup keyed off VEP's Location+Allele, which silently
    # dropped indels (see docstring in the annotation loop below). Now we
    # parse chrom/pos/ref/alt straight from Uploaded_variation instead.

    logger.info(f"[{session_id}] Appending parquet annotations to {partial_tsv_path.name}")

    # Step 1: Extract chromosomes from TSV (fast scan)
    chromosomes_needed = extract_chromosomes_from_tsv(partial_tsv_path)

    if not chromosomes_needed:
        logger.warning(f"[{session_id}] No chromosomes found in TSV - skipping annotation")
        return {}

    # Step 2: Read VEP TSV (see _read_vep_tsv docstring for why this isn't
    # a plain pd.read_csv(..., comment="#") call)
    logger.info(f"[{session_id}] Reading VEP TSV...")

    header_lines, df = _read_vep_tsv(partial_tsv_path)

    original_row_count = len(df)
    logger.info(f"[{session_id}] Loaded {original_row_count:,} rows")

    # Sanity check: fail loudly instead of silently producing 0 annotations
    # if the columns we depend on aren't present.
    required_columns = [
        "Uploaded_variation", "ALLELE_NUM", "Feature", "VARIANT_CLASS",
        "SYMBOL", "CANONICAL", "BIOTYPE", "Consequence",
    ]
    missing_required = [c for c in required_columns if c not in df.columns]
    if missing_required:
        logger.error(
            f"[{session_id}] VEP TSV is missing required columns: "
            f"{missing_required}. Actual columns: {df.columns.tolist()}"
        )
        raise ValueError(
            f"VEP TSV missing required columns {missing_required} - "
            f"cannot annotate. Got columns: {df.columns.tolist()}"
        )

    logger.info(f"[{session_id}] [DEBUG] Columns: {df.columns.tolist()}")
    if not df.empty:
        logger.info(f"[{session_id}] [DEBUG] First row:\n{df.iloc[0]}")

    # Parse once before constructing the annotator so its parquet loads can
    # be scoped to the exact variant keys present in this VEP output.
    df = _parse_variant_fields(df)
    first_csq = df["Consequence"].astype(str).str.split(",").str[0].str.strip()
    annotate_mask = (
        df["_parse_ok"]
        & (df["CANONICAL"].astype(str).str.upper() == "YES")
        & (df["BIOTYPE"].astype(str).str.lower() == "protein_coding")
        & ~first_csq.isin(EXCLUDED_CONSEQUENCES)
    )
    sub = df.loc[annotate_mask]
    logger.info(
        "[%s] annotating %d/%d rows after canonical/coding filter",
        session_id, len(sub), len(df),
    )

    keys_df = (
        sub[["_chrom", "_pos", "_ref", "_alt"]].drop_duplicates()
        .rename(
            columns={
                "_chrom": "CHROM",
                "_pos": "POS",
                "_ref": "REF",
                "_alt": "ALT",
            }
        )
    )
    logger.info(
        f"[{session_id}] {len(keys_df):,} unique variant keys extracted "
        f"from {original_row_count:,} rows"
    )

    # Step 3: Initialize annotator using key-scoped parquet loads.
    try:
        annotator = ParquetAnnotator(
            genome_build,
            chromosomes_needed,
            variant_keys=keys_df,
        )
    except Exception as e:
        logger.error(
            f"[{session_id}] Failed to initialize ParquetAnnotator: {e}",
            exc_info=True,
        )
        # Degrade gracefully - return partial TSV unchanged
        return {}

    # Step 4: Add annotation columns (initialize empty)
    annotation_columns = [
        # ClinVar
        "ClinVar_CLNSIG", "ClinVar_CLNREVSTAT", "ClinVar_CLNDN",
        "ClinVar_CLNACC",
        # dbNSFP
        "REVEL_score", "CADD_phred", "Polyphen2_HDIV_score", "SIFT_score",
        "phyloP100way_vertebrate", "GERP++_RS", "MutationTaster_pred", "MetaSVM_score",
        "Ensembl_transcriptid",  # Already in VEP output, but keep for consistency
        # SpliceAI
        "SpliceAI_pred",
    ]

    for col in annotation_columns:
        if col not in df.columns:
            df[col] = ""

    # Step 5: Annotate each row
    logger.info(f"[{session_id}] Annotating {len(sub):,} rows...")

    # NOTE: We used to build a (chrom,pos,alt) -> ref lookup from the
    # filtered VCF via bcftools, keyed off VEP's Location+Allele columns.
    # That silently dropped indels: VEP's Location/Allele are normalized
    # (deletions get position-shifted and ALT rendered as "-"), so the
    # lookup key built from Location/Allele didn't match the raw VCF key
    # built from bcftools for any indel. Confirmed empirically - e.g. a
    # deletion at chr1:923311 (TG>T) showed up in VEP's own output as
    # Location=923312, Allele="-".
    #
    # Fix: vep_runner.py now blanks the VCF ID column before running VEP,
    # which forces VEP's Uploaded_variation column to be a literal,
    # unshifted echo of "chrom_pos_ref/alt" from the input line (VEP only
    # uses a real ID column there when one is present; ours are blanked).
    # We parse chrom/pos/ref/alt straight from that instead - no VCF
    # re-lookup needed at all, and no indel mismatch.

    # NOTE: Uploaded_variation is NOT unique per ALT allele for multiallelic
    # VCF records - both alleles of "1 1035169 TGG T,TG" share the identical
    # string "1_1035169_TGG/T/TG". VEP's Allele column disambiguates *which
    # transcript consequence* a row belongs to, but it's VEP's normalized
    # form ("-", "G") and does NOT map back to the literal VCF ALT ("T", "TG")
    # by string equality. ALLELE_NUM (from --allele_number in vep_runner.py)
    # is a 1-based index into the ALT list in VCF order - confirmed correct
    # against 5 real multiallelic test variants covering SNV/insertion/
    # deletion/multi-base indels. alleles[0] is REF, alleles[ALLELE_NUM] is
    # the correct literal ALT for this row.

    import time
    records, t0 = [], time.time()
    for i, (chrom, pos, ref, alt, transcript_id, variant_class, gene_symbol) in enumerate(
        zip(
            sub["_chrom"], sub["_pos"], sub["_ref"], sub["_alt"],
            sub["Feature"].astype(str), sub["VARIANT_CLASS"].astype(str),
            sub["SYMBOL"].astype(str),
        )
    ):
        records.append(
            annotator.annotate_variant(
                chrom, pos, ref, alt, transcript_id, variant_class, gene_symbol
            )
        )
        if i and i % 100_000 == 0:
            logger.info(
                "[%s] annotated %d/%d (%.0f rows/s)",
                session_id, i, len(sub), i / (time.time() - t0),
            )

    ann = pd.DataFrame.from_records(records, index=sub.index).fillna("")
    for col in ann.columns:
        df.loc[ann.index, col] = ann[col]
    annotated_count = len(records)
    missing_uploaded_variation = int((~df["_parse_ok"]).sum())

    logger.info(f"[{session_id}] Annotated {annotated_count}/{len(sub)} rows")

    logger.info(
        f"[{session_id}] Unparseable Uploaded_variation for {missing_uploaded_variation:,} rows"
    )
    logger.info(
        f"[{session_id}] Rows excluded by canonical/coding/consequence filter: "
        f"{original_row_count - len(sub) - missing_uploaded_variation:,}"
    )

    df = df.drop(
        columns=["_chrom", "_pos", "_ref", "_alt", "_parse_ok"]
    )

    # Step 6: Write complete TSV
    complete_tsv_path = partial_tsv_path.parent / f"{session_id}_vep_complete.tsv"

    logger.info(f"[{session_id}] Writing complete TSV to {complete_tsv_path.name}")

    with open(complete_tsv_path, "w") as f:
        f.writelines(header_lines)
        f.write("#" + "\t".join(df.columns) + "\n")
        df.to_csv(f, sep="\t", index=False, header=False)

    logger.info(f"[{session_id}] ✓ Complete TSV written: {complete_tsv_path}")

    return {
        "annotated_tsv": str(complete_tsv_path),
    }

