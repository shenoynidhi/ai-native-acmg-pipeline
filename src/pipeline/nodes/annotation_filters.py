"""Shared filters used before and after VEP annotation."""

import pandas as pd

EXCLUDED_CONSEQUENCES = {
    "upstream_gene_variant",
    "downstream_gene_variant",
    "intergenic_variant",
    "intron_variant",
    "non_coding_transcript_exon_variant",
    "non_coding_transcript_variant",
}

GNOMAD_AF_COLUMNS = [
    "gnomAD_AF",
    "gnomAD_AF_afr",
    "gnomAD_AF_ami",
    "gnomAD_AF_amr",
    "gnomAD_AF_asj",
    "gnomAD_AF_eas",
    "gnomAD_AF_fin",
    "gnomAD_AF_mid",
    "gnomAD_AF_nfe",
    "gnomAD_AF_remaining",
    "gnomAD_AF_oth",
    "gnomAD_AF_sas",
]

GNOMAD_OTHER_COLUMNS = ["gnomAD_nhomalt"]

GNOMAD_GLOBAL_AF_COLUMNS = ["gnomAD_AF", "gnomADe_AF"]
GNOMAD_SELECTED_AF_COLUMNS = GNOMAD_GLOBAL_AF_COLUMNS + [
    "gnomAD_AF_sas",
    "gnomADe_SAS_AF",
]


def get_maf_threshold() -> float:
    from src.config import PipelineConfig

    return PipelineConfig().maf_threshold


def common_variant_index(
    df: pd.DataFrame, mask: pd.Series, threshold: float
) -> pd.Index:
    """Index of masked rows whose selected gnomAD AF exceeds threshold."""
    cols = [
        column for column in GNOMAD_SELECTED_AF_COLUMNS if column in df.columns
    ]
    if not cols:
        return df.index[:0]
    af = (
        df.loc[mask, cols]
        .apply(pd.to_numeric, errors="coerce")
        .max(axis=1, skipna=True)
    )
    return af.index[af.fillna(0) > threshold]

