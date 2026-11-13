import logging, os, shlex, shutil, subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def _tool(name: str, cfg_attr: str) -> str:
    try:
        from src import config
        p = getattr(config, cfg_attr, None)
        if p and Path(p).exists():
            return str(p)
    except Exception:
        pass
    found = shutil.which(name)
    if found:
        return found
    raise RuntimeError(f"{name} not found (set {cfg_attr})")


def _fasta_contigs(ref: Path, samtools: str) -> set:
    fai = Path(str(ref) + ".fai")
    if not fai.exists():
        subprocess.run([samtools, "faidx", str(ref)], check=True, capture_output=True, text=True)
    with open(fai) as fh:
        return {line.split("\t", 1)[0] for line in fh if line.strip()}


def _candidates(contig: str):
    bare = contig[3:] if contig.startswith("chr") else contig
    yield contig
    yield bare
    yield "chr" + bare
    if bare in ("M", "MT"):
        yield from ("M", "MT", "chrM", "chrMT")


def normalize_vcf(in_vcf, out_vcf, reference_fasta, threads: int = 8) -> dict:
    """
    Left-align/trim indels and split multiallelics against reference_fasta.
    Handles chr-prefix / MT-vs-chrM naming differences between VCF and FASTA by renaming
    contigs only for the duration of the normalisation; output keeps the VCF's own names.
    Records on contigs that don't exist in the FASTA (e.g. HLA-*, chrEBV) are dropped and logged.
    Raises on failure (no silent fallback to un-normalised data).
    """
    in_vcf, out_vcf, ref = Path(in_vcf), Path(out_vcf), Path(reference_fasta)
    if not ref.exists():
        raise FileNotFoundError(f"Reference FASTA not found: {ref}")
    bcftools = _tool("bcftools", "BCFTOOLS_BINARY")
    samtools = _tool("samtools", "SAMTOOLS_BINARY")

    if not (Path(str(in_vcf) + ".tbi").exists() or Path(str(in_vcf) + ".csi").exists()):
        subprocess.run([bcftools, "index", "-t", "-f", str(in_vcf)],
                       check=True, capture_output=True, text=True)

    fasta_contigs = _fasta_contigs(ref, samtools)
    idx = subprocess.run([bcftools, "index", "-s", str(in_vcf)],
                         check=True, capture_output=True, text=True).stdout
    vcf_contigs = [ln.split("\t") for ln in idx.splitlines() if ln.strip()]
    vcf_contigs = [(c[0], c[2] if len(c) > 2 else ".") for c in vcf_contigs]

    mapping, skipped = {}, []
    for contig, n in vcf_contigs:
        if n == "0":
            continue
        target = next((c for c in _candidates(contig) if c in fasta_contigs), None)
        if target is None:
            skipped.append((contig, n))
        else:
            mapping[contig] = target
    if not mapping:
        raise RuntimeError(
            f"No VCF contigs match the reference FASTA {ref.name}. "
            f"VCF: {[c for c, _ in vcf_contigs][:5]}  FASTA: {sorted(fasta_contigs)[:5]}")
    if skipped:
        logger.warning("[norm] %s: dropping records on contigs absent from reference: %s",
                       in_vcf.name, skipped[:10])

    renamed = {k: v for k, v in mapping.items() if k != v}
    tmpdir = out_vcf.parent
    q = shlex.quote
    stages = [f"{q(bcftools)} view -r {q(','.join(mapping))} -Ou {q(str(in_vcf))}"]
    if renamed:
        fwd, rev = tmpdir / f"{out_vcf.name}.rename_fwd.txt", tmpdir / f"{out_vcf.name}.rename_rev.txt"
        fwd.write_text("".join(f"{k}\t{v}\n" for k, v in renamed.items()))
        rev.write_text("".join(f"{v}\t{k}\n" for k, v in renamed.items()))
        stages.append(f"{q(bcftools)} annotate --rename-chrs {q(str(fwd))} -Ou")
    stages.append(f"{q(bcftools)} norm -f {q(str(ref))} -m -any -c w -Ou")
    if renamed:
        stages.append(f"{q(bcftools)} annotate --rename-chrs {q(str(rev))} --threads {threads} "
                      f"-Oz -o {q(str(out_vcf))}")
    else:
        stages[-1] += f" --threads {threads}"
        stages[-1] = stages[-1].replace("-Ou", f"-Oz -o {q(str(out_vcf))}")

    proc = subprocess.run(["bash", "-o", "pipefail", "-c", " | ".join(stages)],
                          capture_output=True, text=True, timeout=7200)
    if renamed:
        for f in (fwd, rev):
            f.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"bcftools norm failed for {in_vcf.name}: {proc.stderr[-1500:]}")

    subprocess.run([bcftools, "index", "-t", "-f", str(out_vcf)],
                   check=True, capture_output=True, text=True)
    summary = " | ".join(l.strip() for l in proc.stderr.splitlines() if l.startswith("Lines"))
    mismatches = proc.stderr.count("REF_MISMATCH")
    logger.info("[norm] %s: %s (contigs renamed for norm: %d)", in_vcf.name, summary, len(renamed))
    if mismatches:
        logger.warning("[norm] %s: %d REF mismatches vs reference (wrong build?)",
                       in_vcf.name, mismatches)
    return {"summary": summary, "ref_mismatches": mismatches, "skipped_contigs": skipped}
