import logging
import shlex
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def _bcftools() -> str:
    return _tool("bcftools", "BCFTOOLS_BINARY")


def _tool(name: str, config_attribute: str) -> str:
    from src import config

    configured = getattr(config, config_attribute, None)
    if configured and Path(configured).exists():
        return str(configured)
    found = shutil.which(name)
    if found:
        return found
    raise RuntimeError(f"{name} not found (set {config_attribute})")


def _fasta_contigs(reference_fasta: Path, samtools: str) -> set:
    fai = Path(str(reference_fasta) + ".fai")
    if not fai.exists():
        subprocess.run(
            [samtools, "faidx", str(reference_fasta)],
            check=True, capture_output=True, text=True,
        )
    with open(fai, "r", encoding="utf-8") as fh:
        return {line.split("\t", 1)[0] for line in fh if line.strip()}


def _contig_name_candidates(contig: str):
    bare = contig[3:] if contig.startswith("chr") else contig
    yield contig
    yield bare
    yield "chr" + bare
    if bare in ("M", "MT"):
        yield from ("M", "MT", "chrM", "chrMT")


def count_vcf_records(vcf_path, bcftools: str = None) -> int:
    """Count records without loading the VCF body into memory."""
    bcftools = bcftools or _bcftools()
    try:
        p = subprocess.run(
            [bcftools, "index", "-n", str(vcf_path)],
            capture_output=True, text=True, timeout=120,
        )
        if p.returncode == 0 and p.stdout.strip().isdigit():
            return int(p.stdout.strip())
    except Exception:
        pass
    n = 0
    with subprocess.Popen(
        [bcftools, "view", "-H", str(vcf_path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        for _ in proc.stdout:
            n += 1
    return n


def normalize_vcf(in_vcf, out_vcf, reference_fasta, threads: int = 8) -> dict:
    """Normalize VCF variants while reconciling VCF and FASTA contig names."""
    in_vcf, out_vcf, ref = Path(in_vcf), Path(out_vcf), Path(reference_fasta)
    if not ref.exists():
        raise FileNotFoundError(f"Reference FASTA not found: {ref}")
    bcftools = _bcftools()
    samtools = _tool("samtools", "SAMTOOLS_BINARY")

    if not (
        Path(str(in_vcf) + ".tbi").exists()
        or Path(str(in_vcf) + ".csi").exists()
    ):
        subprocess.run(
            [bcftools, "index", "-t", "-f", str(in_vcf)],
            check=True, capture_output=True, text=True,
        )

    fasta_contigs = _fasta_contigs(ref, samtools)
    index = subprocess.run(
        [bcftools, "index", "-s", str(in_vcf)],
        check=True, capture_output=True, text=True,
    )
    vcf_contigs = []
    for line in index.stdout.splitlines():
        if line.strip():
            fields = line.split("\t")
            vcf_contigs.append((fields[0], fields[2] if len(fields) > 2 else "."))

    mapping = {}
    skipped = []
    for contig, record_count in vcf_contigs:
        if record_count == "0":
            continue
        target = next(
            (candidate for candidate in _contig_name_candidates(contig)
             if candidate in fasta_contigs),
            None,
        )
        if target is None:
            skipped.append((contig, record_count))
        else:
            mapping[contig] = target

    if not mapping:
        raise RuntimeError(
            f"No VCF contigs match the reference FASTA {ref.name}. "
            f"VCF: {[contig for contig, _ in vcf_contigs][:5]} "
            f"FASTA: {sorted(fasta_contigs)[:5]}"
        )
    if skipped:
        logger.warning(
            "[norm] %s: dropping records on contigs absent from reference: %s",
            in_vcf.name, skipped[:10],
        )

    renamed = {source: target for source, target in mapping.items() if source != target}
    mapping_files = []
    quote = shlex.quote
    stages = [
        f"{quote(bcftools)} view -r {quote(','.join(mapping))} "
        f"-Ou {quote(str(in_vcf))}"
    ]
    if renamed:
        forward_map = out_vcf.parent / f"{out_vcf.name}.rename_fwd.txt"
        reverse_map = out_vcf.parent / f"{out_vcf.name}.rename_rev.txt"
        mapping_files.extend((forward_map, reverse_map))
        forward_map.write_text(
            "".join(f"{source}\t{target}\n" for source, target in renamed.items()),
            encoding="utf-8",
        )
        reverse_map.write_text(
            "".join(f"{target}\t{source}\n" for source, target in renamed.items()),
            encoding="utf-8",
        )
        stages.append(
            f"{quote(bcftools)} annotate --rename-chrs {quote(str(forward_map))} -Ou"
        )
    stages.append(
        f"{quote(bcftools)} norm -f {quote(str(ref))} -m -any -c w "
        f"--threads {threads} -Ou"
    )
    if renamed:
        stages.append(
            f"{quote(bcftools)} annotate --rename-chrs {quote(str(reverse_map))} "
            f"--threads {threads} -Oz -o {quote(str(out_vcf))}"
        )
    else:
        stages[-1] = stages[-1].replace(
            "-Ou", f"-Oz -o {quote(str(out_vcf))}"
        )

    try:
        proc = subprocess.run(
            ["bash", "-o", "pipefail", "-c", " | ".join(stages)],
            capture_output=True, text=True, timeout=None,
        )
    finally:
        for mapping_file in mapping_files:
            if mapping_file.exists():
                mapping_file.unlink()

    if proc.returncode != 0:
        raise RuntimeError(
            f"bcftools norm failed for {in_vcf.name}: {proc.stderr[-1500:]}"
        )

    subprocess.run(
        [bcftools, "index", "-t", "-f", str(out_vcf)],
        check=True,
        capture_output=True,
        text=True,
    )
    summary = " | ".join(
        line.strip() for line in proc.stderr.splitlines() if line.startswith("Lines")
    )
    mismatches = proc.stderr.count("REF_MISMATCH")
    logger.info("[norm] %s: %s", in_vcf.name, summary)
    if mismatches:
        logger.warning(
            "[norm] %s: %d REF mismatches vs reference (wrong build?)",
            in_vcf.name,
            mismatches,
        )
    logger.info(
        "[norm] %s: contigs renamed for normalization: %d",
        in_vcf.name, len(renamed),
    )
    return {
        "summary": summary,
        "ref_mismatches": mismatches,
        "skipped_contigs": skipped,
    }

