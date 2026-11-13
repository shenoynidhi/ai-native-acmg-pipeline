"""
src/pipeline/nodes/parquet_annotator.py

Parquet-based annotation lookup for ClinVar, dbNSFP, and SpliceAI.
Replaces VEP plugin-based annotation with fast parquet lookups.

Memory-optimized: Only loads chromosomes present in the VCF.
"""

import json
import logging
import pandas as pd
from pathlib import Path
from typing import Dict, List, Set, Optional

logger = logging.getLogger(__name__)

# Base path for parquet databases
PARQUET_BASE = Path("/mnt/ebs-databases/vep_databases")
SPLICEAI_MAP_DIR = PARQUET_BASE / "spliceai_chunk_maps"

# Chromosome to chunk mapping (SpliceAI is organized by chromosome)
# chunk_000 = chr1, chunk_001 = chr2, ..., chunk_021 = chr22, chunk_022 = chrX, chunk_023 = chrY, chunk_024 = chrM
SPLICEAI_CHUNK_MAP = {
    "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6, "8": 7, "9": 8, "10": 9,
    "11": 10, "12": 11, "13": 12, "14": 13, "15": 14, "16": 15, "17": 16, "18": 17, "19": 18, "20": 19,
    "21": 20, "22": 21, "X": 22, "Y": 23, "MT": 24, "M": 24
}

GNOMAD_REGION_SIZE = 25_000_000
_GNOMAD_KEY = ["CHROM", "POS", "REF", "ALT"]


def load_gnomad_for_keys(
    genome_build: str, variant_keys: pd.DataFrame
) -> pd.DataFrame:
    """Load gnomAD rows for variant keys from position-partitioned parquet files."""
    import time
    import duckdb

    if variant_keys is None or variant_keys.empty:
        return pd.DataFrame()
    suffix = "37" if genome_build.upper() == "GRCH37" else "38"
    gdir = PARQUET_BASE / "gnomad" / "parquets" / f"grch{suffix}"
    if not gdir.exists():
        raise FileNotFoundError(f"gnomAD parquet directory not found: {gdir}")

    keys = variant_keys[_GNOMAD_KEY].copy()
    keys["POS"] = keys["POS"].astype("int64")
    keys = keys.drop_duplicates()

    frames, t0 = [], time.time()
    con = duckdb.connect(":memory:")
    con.execute("SET threads TO 8")
    try:
        for chrom, ck in keys.groupby("CHROM"):
            parts = sorted(
                {(int(pos) - 1) // GNOMAD_REGION_SIZE for pos in ck["POS"].unique()}
            )
            files = [
                str(gdir / f"gnomad_{chrom}_{part:03d}.parquet")
                for part in parts
            ]
            files = [path for path in files if Path(path).exists()]
            if not files:
                continue
            file_list = "[" + ", ".join(
                "'" + path.replace("'", "''") + "'" for path in files
            ) + "]"
            con.register("gkeys", ck)
            try:
                frames.append(
                    con.execute(
                        f"""SELECT g.* FROM read_parquet({file_list}) g
                            JOIN gkeys k ON g.CHROM = k.CHROM AND g.POS = k.POS
                                        AND g.REF = k.REF AND g.ALT = k.ALT
                            WHERE g.POS BETWEEN ? AND ?""",
                        [int(ck["POS"].min()), int(ck["POS"].max())],
                    ).fetchdf()
                )
            finally:
                con.unregister("gkeys")
    finally:
        con.close()

    if not frames:
        logger.warning("[gnomAD] no keys matched")
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True).drop_duplicates(_GNOMAD_KEY)
    out = out.rename(
        columns={
            column: f"gnomAD_{column}"
            for column in out.columns
            if column not in _GNOMAD_KEY
        }
    )
    logger.info(
        "[gnomAD] %d/%d keys matched in %.1fs",
        len(out),
        len(keys),
        time.time() - t0,
    )
    return out


class ParquetAnnotator:
    """
    Fast parquet-based annotation lookup.

    Memory-optimized: Only loads data for chromosomes present in the VCF.
    """

    def __init__(
        self,
        genome_build: str,
        chromosomes_needed: Set[str],
        variant_keys: Optional[pd.DataFrame] = None,
    ):
        """
        Initialize annotator and load parquet data for needed chromosomes only.

        Args:
            genome_build: "GRCh37" or "GRCh38"
            chromosomes_needed: Set of chromosome names present in VCF (e.g. {"1", "17", "X"})
            variant_keys: Optional DataFrame with CHROM, POS, REF, and ALT columns.
        """
        self.genome_build = genome_build
        self.build_suffix = "37" if genome_build.upper() == "GRCH37" else "38"
        self.chromosomes_needed = chromosomes_needed
        self.variant_keys = variant_keys
        self.clinvar_path = (
            PARQUET_BASE / "clinvar_parquet" / f"grch{self.build_suffix}"
            / f"clinvar{self.build_suffix}.parquet"
        )
        self.dbnsfp_path = (
            PARQUET_BASE / "dbnsfp_parquet" / f"grch{self.build_suffix}"
            / f"dbnsfp{self.build_suffix}.parquet"
        )

        logger.info(
            f"[ParquetAnnotator] Loading annotations for {genome_build}, "
            f"chromosomes: {sorted(chromosomes_needed)}"
        )

        # Load databases (chromosome-filtered)
        self.clinvar_df = self._load_clinvar()
        self.dbnsfp_df = self._load_dbnsfp()

        # Build O(1) hash indexes so per-variant lookup doesn't mean
        # re-scanning the whole multi-million-row frame every call.
        # This is the actual bottleneck once the header bug was fixed:
        # a boolean mask over 8.7M object-dtype rows costs ~0.5-0.7s,
        # and that was happening once per VEP row (83k+ times) -> ~17hrs.
        # Indexing trades that for one O(n) pass at load time and O(1)
        # dict lookups after that.
        logger.info("[ParquetAnnotator] Building ClinVar hash index...")
        self._clinvar_index, self._clinvar_col_idx = self._build_index(
            self.clinvar_df, ["CHROM", "POS", "REF", "ALT"], multi=False
        )
        logger.info(
            f"[ParquetAnnotator] ClinVar index: {len(self._clinvar_index):,} unique keys"
        )

        logger.info("[ParquetAnnotator] Building dbNSFP hash index...")
        self._dbnsfp_index, self._dbnsfp_col_idx = self._build_index(
            self.dbnsfp_df, ["chr", "pos", "ref", "alt"], multi=True
        )
        logger.info(
            f"[ParquetAnnotator] dbNSFP index: {len(self._dbnsfp_index):,} unique keys"
        )

        self.spliceai_snv_path = self._get_spliceai_path("snv")
        self.spliceai_indel_path = self._get_spliceai_path("indel")
        self._spliceai_index = {}
        for variant_type in ("snv", "indel"):
            self._spliceai_index.update(self._load_spliceai_batched(variant_type))
        logger.info(
            "[ParquetAnnotator] SpliceAI index: %d variant keys",
            len(self._spliceai_index),
        )

        logger.info("[ParquetAnnotator] All databases loaded successfully")


    def _batched_key_lookup(self, parquet_path: Path, source_label: str) -> pd.DataFrame:
        """
        Load only rows matching the patient's variant keys using a DuckDB join.
        """
        import duckdb

        if self.variant_keys is None or self.variant_keys.empty:
            raise ValueError("no variant_keys provided")

        if not self.chromosomes_needed:
            return pd.DataFrame()

        source_columns = (
            ("CHROM", "POS", "REF", "ALT")
            if source_label == "ClinVar"
            else ("chr", "pos", "ref", "alt")
        )
        chrom_column, pos_column, ref_column, alt_column = source_columns
        chrom_list = ", ".join(
            "'" + str(chrom).replace("'", "''") + "'"
            for chrom in self.chromosomes_needed
        )

        con = duckdb.connect(":memory:")
        con.register("variant_keys", self.variant_keys)
        try:
            query = f"""
                WITH src AS (
                    SELECT *
                    FROM read_parquet('{parquet_path}')
                    WHERE "{chrom_column}" IN ({chrom_list})
                )
                SELECT src.*
                FROM src
                JOIN variant_keys k
                  ON src."{chrom_column}" = k.CHROM
                 AND src."{pos_column}" = k.POS
                 AND src."{ref_column}" = k.REF
                 AND src."{alt_column}" = k.ALT
            """
            result = con.execute(query).fetchdf()
        finally:
            con.close()

        logger.info(
            "[ParquetAnnotator] %s batched join: %s matched rows",
            source_label,
            f"{len(result):,}",
        )
        return result


    def _load_clinvar(self) -> pd.DataFrame:
        """Load ClinVar parquet with a key or chromosome filter."""
        path = self.clinvar_path

        if not path.exists():
            logger.warning(f"ClinVar parquet not found: {path}")
            return pd.DataFrame()

        logger.info(f"Loading ClinVar from {path}")

        if self.variant_keys is not None and not self.variant_keys.empty:
            try:
                df = self._batched_key_lookup(path, "ClinVar")
            except Exception as e:
                logger.warning(
                    "Batched ClinVar lookup failed (%s) - "
                    "falling back to chromosome-filtered load",
                    e,
                )
                df = pd.read_parquet(
                    path,
                    filters=[("CHROM", "in", list(self.chromosomes_needed))],
                )
        else:
            df = pd.read_parquet(
                path,
                filters=[("CHROM", "in", list(self.chromosomes_needed))],
            )

        logger.info(f"✓ ClinVar loaded: {len(df):,} rows")
        logger.info(
            f"[DEBUG] ClinVar dtypes:\n"
            f"{df[['CHROM','POS','REF','ALT']].dtypes}"
        )
        logger.info(
            "[DEBUG] ClinVar first row:\n"
            f"{df[['CHROM','POS','REF','ALT']].head(1)}"
        )
        logger.info(
            "[DEBUG] ClinVar chromosome values (sample): %s",
            sorted(df["CHROM"].drop_duplicates().tolist())[:30]
        )

        if not df.empty:
            logger.info(
                "[DEBUG] ClinVar first row repr: "
                "CHROM=%r POS=%r REF=%r ALT=%r",
                df.iloc[0]["CHROM"],
                df.iloc[0]["POS"],
                df.iloc[0]["REF"],
                df.iloc[0]["ALT"],
            )
        else:
            logger.info("[DEBUG] ClinVar result empty for this patient's variant keys")
        return df


    def _load_dbnsfp(self) -> pd.DataFrame:
        """Load dbNSFP parquet with a key or chromosome filter."""
        path = self.dbnsfp_path

        if not path.exists():
            logger.warning(f"dbNSFP parquet not found: {path}")
            return pd.DataFrame()

        logger.info(f"Loading dbNSFP from {path}")

        if self.variant_keys is not None and not self.variant_keys.empty:
            try:
                df = self._batched_key_lookup(path, "dbNSFP")
            except Exception as e:
                logger.warning(
                    "Batched dbNSFP lookup failed (%s) - "
                    "falling back to chromosome-filtered load",
                    e,
                )
                df = pd.read_parquet(
                    path,
                    filters=[("chr", "in", list(self.chromosomes_needed))],
                )
        else:
            df = pd.read_parquet(
                path,
                filters=[("chr", "in", list(self.chromosomes_needed))],
            )

        logger.info(f"✓ dbNSFP loaded: {len(df):,} rows")
        logger.info(
            f"[DEBUG] dbNSFP dtypes:\n"
            f"{df[['chr','pos','ref','alt']].dtypes}"
        )
        logger.info(
            "[DEBUG] dbNSFP first row:\n"
            f"{df[['chr','pos','ref','alt']].head(1)}"
        )
        return df


    @staticmethod
    def _build_index(df: pd.DataFrame, key_cols: List[str], multi: bool):
        """
        Build a hash index over `df` keyed by `key_cols`, plus a
        column-name -> tuple-position map for retrieving other fields.

        We deliberately use plain tuples (itertuples(name=None)) rather
        than namedtuples here. namedtuples derive attribute names from
        column labels, and dbNSFP has a column called "GERP++_RS" - "+"
        is not a legal identifier character, so pandas silently renames
        that field to a positional name like "_7". getattr(row,
        "GERP++_RS", "") would then always fall through to the default
        and return "" forever, with no error - the same class of silent
        failure as the earlier header-parsing bug, just one layer deeper.
        Plain tuples + an explicit name->index map avoid the identifier
        restriction entirely.

        Args:
            multi: if True, each key maps to a list of rows (dbNSFP can
                   have >1 row per (chr,pos,ref,alt)). If False, each key
                   maps to a single row (first one wins), like ClinVar.

        Returns:
            (index, col_idx) where col_idx maps column name -> position
            in each stored row tuple.
        """
        col_idx = {c: i for i, c in enumerate(df.columns)}

        if df.empty:
            return {}, col_idx

        key_positions = [col_idx[c] for c in key_cols]
        index: Dict[tuple, object] = {}

        for row in df.itertuples(index=False, name=None):
            key = tuple(row[i] for i in key_positions)
            if multi:
                index.setdefault(key, []).append(row)
            else:
                if key not in index:
                    index[key] = row

        return index, col_idx

    def _get_spliceai_path(self, variant_type: str) -> Path:
        """
        Get path to SpliceAI chunks directory.

        Args:
            variant_type: "snv" or "indel"

        Returns:
            Path to chunks directory
        """
        chunks_dir = PARQUET_BASE / "spliceai_parquet" / f"grch{self.build_suffix}" / variant_type / "chunks"

        if not chunks_dir.exists():
            logger.warning(f"SpliceAI {variant_type} chunks not found: {chunks_dir}")
            return None

        return chunks_dir


    def _load_spliceai_chunk_map(self, variant_type: str) -> dict:
        path = (
            SPLICEAI_MAP_DIR
            / f"spliceai_chunk_map_grch{self.build_suffix}_{variant_type}.json"
        )
        if not path.exists():
            logger.warning("SpliceAI chunk map missing: %s - scanning all chunks", path)
            return {}
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read SpliceAI chunk map %s: %s", path, exc)
            return {}


    def _load_spliceai_batched(self, variant_type: str) -> dict:
        """Build a SpliceAI index with one DuckDB join per chromosome."""
        import time
        import duckdb

        chunks_dir = (
            self.spliceai_snv_path
            if variant_type == "snv"
            else self.spliceai_indel_path
        )
        if not chunks_dir or self.variant_keys is None or self.variant_keys.empty:
            return {}

        keys = self.variant_keys
        is_snv = (keys["REF"].str.len() == 1) & (keys["ALT"].str.len() == 1)
        keys = keys[is_snv] if variant_type == "snv" else keys[~is_snv]
        if keys.empty:
            return {}

        files = sorted(str(path) for path in Path(chunks_dir).glob("chunk_*.parquet"))
        if not files:
            return {}

        chunk_map = self._load_spliceai_chunk_map(variant_type)
        index = {}
        connection = duckdb.connect(":memory:")
        connection.execute("SET threads TO 8")
        connection.execute("SET preserve_insertion_order = false")
        start_time = time.time()
        try:
            for chrom, chromosome_keys in keys.groupby("CHROM"):
                chunk_indexes = chunk_map.get(str(chrom))
                if chunk_map and chunk_indexes is None:
                    logger.warning(
                        "[SpliceAI %s] chrom %r not in chunk map - skipping",
                        variant_type, chrom,
                    )
                    continue

                chromosome_files = (
                    [
                        str(Path(chunks_dir) / f"chunk_{idx:03d}.parquet")
                        for idx in chunk_indexes
                    ]
                    if chunk_indexes
                    else files
                )
                chromosome_files = [
                    path for path in chromosome_files if Path(path).exists()
                ]
                if not chromosome_files:
                    continue
                file_list = "[" + ", ".join(
                    "'" + path.replace("'", "''") + "'"
                    for path in chromosome_files
                ) + "]"

                connection.register("spliceai_keys", chromosome_keys)
                try:
                    rows = connection.execute(
                        f"""
                        SELECT s.CHROM, s.POS, s.REF, s.ALT, s.SYMBOL,
                               s.DS_AG, s.DS_AL, s.DS_DG, s.DS_DL,
                               s.DP_AG, s.DP_AL, s.DP_DG, s.DP_DL
                        FROM read_parquet({file_list}) s
                        JOIN spliceai_keys k
                          ON s.CHROM = k.CHROM AND s.POS = k.POS
                         AND s.REF = k.REF AND s.ALT = k.ALT
                        WHERE s.CHROM = ?
                          AND s.POS BETWEEN ? AND ?
                        """,
                        [
                            chrom,
                            int(chromosome_keys["POS"].min()),
                            int(chromosome_keys["POS"].max()),
                        ],
                    ).fetchall()
                finally:
                    connection.unregister("spliceai_keys")

                for (
                    row_chrom, position, ref, alt, symbol,
                    ds_ag, ds_al, ds_dg, ds_dl,
                    dp_ag, dp_al, dp_dg, dp_dl,
                ) in rows:
                    prediction = (
                        f"{symbol}|{ds_ag:.2f}|{ds_al:.2f}|{ds_dg:.2f}|{ds_dl:.2f}|"
                        f"{int(dp_ag)}|{int(dp_al)}|{int(dp_dg)}|{int(dp_dl)}"
                    )
                    index.setdefault(
                        (row_chrom, position, ref, alt), {}
                    )[str(symbol)] = prediction

                logger.info(
                    "[SpliceAI %s] chr%s: %d keys -> %d rows (%.0fs elapsed)",
                    variant_type, chrom, len(chromosome_keys), len(rows),
                    time.time() - start_time,
                )
        finally:
            connection.close()
        return index


    def lookup_clinvar(self, chrom: str, pos: int, ref: str, alt: str) -> Dict[str, str]:
        """
        Lookup ClinVar annotation for a variant.

        Returns dict with keys: CLNSIG, CLNREVSTAT, CLNDN
        """
        if not self._clinvar_index:
            return {}

        if not hasattr(self, "_mask_debug"):
            self._mask_debug = 0

        row = self._clinvar_index.get((chrom, pos, ref, alt))

        if self._mask_debug < 5:
            logger.info(
                "[DEBUG ClinVar] %s:%s %s>%s match=%s",
                chrom, pos, ref, alt, row is not None,
            )
            self._mask_debug += 1

        if row is None:

            if not hasattr(self, "_clinvar_debug"):
                self._clinvar_debug = 0

            if self._clinvar_debug < 5:
                logger.info(
                    "[DEBUG CLINVAR MISS] Looking for %r:%r %r>%r",
                    chrom, pos, ref, alt,
                )
                try:
                    same_pos = pd.read_parquet(
                        self.clinvar_path,
                        filters=[("CHROM", "==", chrom), ("POS", "==", pos)],
                    )
                except Exception as e:
                    logger.info(
                        "[DEBUG CLINVAR MISS] on-demand position scan failed: %s",
                        e,
                    )
                    same_pos = pd.DataFrame()

                logger.info(
                    "[DEBUG CLINVAR MISS] Rows at same position (on-demand): %d",
                    len(same_pos),
                )

                if not same_pos.empty:
                    logger.info(
                        "[DEBUG CLINVAR MISS] Matching position rows:\n%s",
                        same_pos[["CHROM", "POS", "REF", "ALT"]].head(10)
                    )

                self._clinvar_debug += 1

            return {}

        ci = self._clinvar_col_idx
        return {
            "ClinVar_CLNSIG": str(row[ci["CLNSIG"]]) if "CLNSIG" in ci else "",
            "ClinVar_CLNREVSTAT": str(row[ci["CLNREVSTAT"]]) if "CLNREVSTAT" in ci else "",
            "ClinVar_CLNDN": str(row[ci["CLNDN"]]) if "CLNDN" in ci else "",
            "ClinVar_CLNACC": str(row[ci["CLNACC"]]) if "CLNACC" in ci else "",
        }


    def lookup_dbnsfp(self, chrom: str, pos: int, ref: str, alt: str, transcript_id: str) -> Dict[str, str]:
        """
        Lookup dbNSFP scores for a variant.

        Handles multi-transcript rows (semicolon-separated values).
        Matches on (chr, pos, ref, alt, transcript_id).

        Returns dict with score column names as keys.
        """
        if not self._dbnsfp_index:
            return {}

        matches = self._dbnsfp_index.get((chrom, pos, ref, alt), [])

        if not hasattr(self, "_db_mask_debug"):
            self._db_mask_debug = 0

        if self._db_mask_debug < 5:
            logger.info(
                "[DEBUG dbNSFP] %s:%s %s>%s matches=%d",
                chrom, pos, ref, alt, len(matches),
            )
            self._db_mask_debug += 1

        if not matches:

            if not hasattr(self, "_dbnsfp_debug"):
                self._dbnsfp_debug = 0

            if self._dbnsfp_debug < 5:
                logger.info(
                    "[DEBUG DBNSFP MISS] Looking for %r:%r %r>%r",
                    chrom, pos, ref, alt,
                )
                try:
                    same_pos = pd.read_parquet(
                        self.dbnsfp_path,
                        filters=[("chr", "==", chrom), ("pos", "==", pos)],
                    )
                except Exception as e:
                    logger.info(
                        "[DEBUG DBNSFP MISS] on-demand position scan failed: %s",
                        e,
                    )
                    same_pos = pd.DataFrame()

                logger.info(
                    "[DEBUG DBNSFP MISS] Rows at same position (on-demand): %d",
                    len(same_pos),
                )

                if not same_pos.empty:
                    logger.info(
                        "[DEBUG DBNSFP MISS] Matching position rows:\n%s",
                        same_pos[["chr", "pos", "ref", "alt"]].head(10)
                    )

                self._dbnsfp_debug += 1

            return {}

        result = {}
        # dbNSFP fields split into two groups based on empirical evidence
        # from the ground-truth comparison: REVEL/Polyphen2/SIFT/MutationTaster
        # genuinely vary per-transcript (confirmed - values at the correct
        # list-index matched ground truth exactly, e.g. REVEL_score=0.145
        # for ENST00000342066 at index 5 of an 11-transcript list). But
        # CADD_phred/phyloP100way_vertebrate/GERP++_RS/MetaSVM_score are
        # VARIANT-level in dbNSFP - one score regardless of transcript -
        # confirmed by ground truth showing the identical value repeated
        # across all 11 transcript rows for the same variant. Applying
        # transcript-index resolution to these caused `idx < len(scores)`
        # to silently fail for every transcript except the one at index 0,
        # wrongly blanking a correct, real score for ~91% of rows on a
        # variant with 11 overlapping transcripts.
        TRANSCRIPT_SPECIFIC_COLUMNS = [
            "REVEL_score", "Polyphen2_HDIV_score", "SIFT_score", "MutationTaster_pred",
        ]
        VARIANT_LEVEL_COLUMNS = [
            "CADD_phred", "phyloP100way_vertebrate", "GERP++_RS", "MetaSVM_score",
        ]
        di = self._dbnsfp_col_idx

        for row in matches:
            if "Ensembl_transcriptid" not in di:
                continue
            transcript_str = str(row[di["Ensembl_transcriptid"]])
            if not transcript_str or transcript_str == "nan":
                continue

            transcripts = transcript_str.split(";")

            try:
                idx = transcripts.index(transcript_id)

                if not hasattr(self, "_transcript_hit_debug"):
                    self._transcript_hit_debug = 0

                if self._transcript_hit_debug < 5:
                    logger.info(
                        "[DEBUG] Transcript MATCH %s index=%d",
                        transcript_id, idx,
                    )
                    self._transcript_hit_debug += 1

            except ValueError:

                if not hasattr(self, "_transcript_debug"):
                    self._transcript_debug = 0

                if self._transcript_debug < 5:
                    logger.info(
                        f"[DEBUG] Transcript mismatch. "
                        f"Looking for '{transcript_id}' in '{transcript_str}'"
                    )
                    self._transcript_debug += 1

                continue

            for col in TRANSCRIPT_SPECIFIC_COLUMNS:
                score_str = str(row[di[col]]) if col in di else ""
                if not score_str or score_str == "nan":
                    result[col] = ""
                    continue

                scores = score_str.split(";")
                if idx < len(scores):
                    result[col] = scores[idx]
                else:
                    result[col] = ""

            for col in VARIANT_LEVEL_COLUMNS:
                # No transcript-index resolution - this is one value for
                # the whole variant, applies to every transcript row.
                score_str = str(row[di[col]]) if col in di else ""
                result[col] = "" if (not score_str or score_str == "nan") else score_str

            break

        return result


    def _lookup_spliceai_legacy(self, chrom: str, pos: int, ref: str, alt: str,
                         variant_class: str, gene_symbol: str = "") -> Dict[str, str]:
        """
        Lookup SpliceAI scores for a variant using ON-DEMAND parquet read.

        gene_symbol disambiguates when multiple genes overlap the same
        position (SpliceAI reports one row per nearby gene). Confirmed via
        ground-truth comparison: taking iloc[0] unconditionally returned a
        DIFFERENT gene's prediction than VEP's plugin (AL645608.1 instead of
        the correct SAMD11) for a real test variant - not a formatting
        difference, genuinely wrong data. VEP's plugin ties each row's
        SpliceAI prediction to the same gene as the transcript being
        annotated; we need to do the same.
        """
        is_snv = variant_class == "SNV"
        chunks_dir = self.spliceai_snv_path if is_snv else self.spliceai_indel_path

        if not chunks_dir:
            return {}

        chunk_idx = SPLICEAI_CHUNK_MAP.get(chrom)
        if chunk_idx is None:
            return {}

        chunk_file = chunks_dir / f"chunk_{chunk_idx:03d}.parquet"
        if not chunk_file.exists():
            return {}

        try:
            df = pd.read_parquet(
                chunk_file,
                filters=[
                    ("CHROM", "==", chrom),
                    ("POS", "==", pos),
                    ("REF", "==", ref),
                    ("ALT", "==", alt),
                ]
            )
        except Exception as e:
            logger.warning(f"Failed to query SpliceAI chunk {chunk_file.name}: {e}")
            return {}

        if df.empty:
            return {}

        if gene_symbol:
            # Always check gene match when we have a gene context, even
            # with only one candidate row. A single overlapping row is not
            # necessarily the RIGHT row - confirmed via ground truth: a
            # single SAMD11 SpliceAI row existed at a position where the
            # transcript being annotated belonged to a different gene, and
            # the parquet lookup wrongly returned SAMD11's prediction for
            # it because "only one candidate" was being treated as "the
            # correct candidate". VEP's plugin correctly returned nothing
            # in that case; we now match that behavior.
            gene_matches = df[df["SYMBOL"] == gene_symbol]
            if not gene_matches.empty:
                row = gene_matches.iloc[0]
            else:
                if not hasattr(self, "_spliceai_gene_miss_debug"):
                    self._spliceai_gene_miss_debug = 0
                if self._spliceai_gene_miss_debug < 5:
                    logger.warning(
                        "[SpliceAI] %s:%s %s>%s has %d overlapping row(s), "
                        "none match gene_symbol=%r (available: %s) - "
                        "returning no SpliceAI annotation rather than "
                        "guessing which gene is correct",
                        chrom, pos, ref, alt, len(df), gene_symbol,
                        sorted(df["SYMBOL"].unique().tolist()),
                    )
                    self._spliceai_gene_miss_debug += 1
                return {}
        else:
            # No gene context available at all (e.g. intergenic VEP row
            # with no SYMBOL) - nothing to match against, fall back to
            # first row. This is the one remaining case where we can't
            # fully replicate plugin behavior; monitor how often this
            # branch actually fires before trusting it blindly.
            row = df.iloc[0]

        # Confirmed via ground truth: standard VEP SpliceAI plugin format is
        # "SYMBOL|DS_AG|DS_AL|DS_DG|DS_DL|DP_AG|DP_AL|DP_DG|DP_DL" (9 fields,
        # NO leading ALLELE). A prior fix here added an ALLELE prefix based
        # on an unverified assumption about the standard plugin format -
        # that assumption was wrong, confirmed against a real ground-truth
        # VEP+plugin run. Reverted.
        symbol = str(row.get("SYMBOL", ""))
        ds_ag = row.get("DS_AG", 0.0)
        ds_al = row.get("DS_AL", 0.0)
        ds_dg = row.get("DS_DG", 0.0)
        ds_dl = row.get("DS_DL", 0.0)
        dp_ag = int(row.get("DP_AG", 0))
        dp_al = int(row.get("DP_AL", 0))
        dp_dg = int(row.get("DP_DG", 0))
        dp_dl = int(row.get("DP_DL", 0))

        spliceai_pred = (
            f"{symbol}|{ds_ag:.2f}|{ds_al:.2f}|{ds_dg:.2f}|{ds_dl:.2f}|"
            f"{dp_ag}|{dp_al}|{dp_dg}|{dp_dl}"
        )

        return {"SpliceAI_pred": spliceai_pred}


    def lookup_spliceai(self, chrom: str, pos: int, ref: str, alt: str,
                         variant_class: str, gene_symbol: str = "") -> Dict[str, str]:
        """Look up a SpliceAI prediction from the batch-built index."""
        by_gene = self._spliceai_index.get((chrom, pos, ref, alt))
        if not by_gene:
            return {}
        if gene_symbol:
            prediction = by_gene.get(gene_symbol)
            return {"SpliceAI_pred": prediction} if prediction else {}
        return {"SpliceAI_pred": next(iter(by_gene.values()))}


    def annotate_variant(
        self,
        chrom: str,
        pos: int,
        ref: str,
        alt: str,
        transcript_id: str,
        variant_class: str,
        gene_symbol: str = "",
    ) -> Dict[str, str]:
        """
        Lookup all annotations for a single variant.

        gene_symbol is used only by lookup_spliceai(), to disambiguate
        between multiple genes overlapping the same position - see that
        function's docstring for why this matters (it's a correctness fix,
        not cosmetic).

        Returns merged dict with all annotation fields.
        """
        if not hasattr(self, "_annotate_debug"):
            self._annotate_debug = 0

        if self._annotate_debug < 5:
            logger.info(
                "[DEBUG annotate_variant] %s:%s %s>%s transcript=%s class=%s gene=%s",
                chrom, pos, ref, alt, transcript_id, variant_class, gene_symbol,
            )
            self._annotate_debug += 1

        annotations = {}

        annotations.update(self.lookup_clinvar(chrom, pos, ref, alt))
        annotations.update(self.lookup_dbnsfp(chrom, pos, ref, alt, transcript_id))
        annotations.update(self.lookup_spliceai(chrom, pos, ref, alt, variant_class, gene_symbol))

        return annotations

