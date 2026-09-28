# AI-Native ACMG Variant Classification Pipeline

An AI-assisted, multi-agent pipeline for classifying genomic variants using ACMG/AMP evidence. The system accepts VCF/VCF.GZ inputs, annotates variants with Ensembl VEP and supporting databases, evaluates evidence with specialist agents, incorporates phenotype and inheritance context, and produces ranked HTML, Excel, and TSV reports.

> **Clinical-use notice:** This project is intended for research and development. It does not replace review by a qualified clinical geneticist and should not be used as the sole basis for clinical decisions.

## What It Provides

- ACMG evidence evaluation for population frequency, consequence, in-silico prediction, de novo status, gene context, functional evidence, segregation, and phenotype matching.
- Support for GRCh38 and GRCh37 analyses.
- Solo and trio workflows, with optional parental VCFs and BAM files for segregation and phasing evidence.
- VEP annotation with offline cache support, LOFTEE, SpliceAI, dbNSFP, gnomAD, and ClinVar data.
- Parallel specialist-agent execution and a debate/arbiter stage for conflicting evidence.
- HPO extraction and phenotype-to-disease matching.
- API-key authentication, asynchronous analysis jobs, progress updates, history, QC validation, and report downloads.
- MemPalace semantic memory and a variant/gene knowledge graph for analysis history.
- React/Vite web application with chat, analysis upload, dashboard, report details, and QC views.

## Architecture

```text
React/Vite frontend
        |
        v
FastAPI API  --->  PostgreSQL + pgvector
        |
        v
Redis broker/result backend ---> Celery worker
                                      |
                                      v
                         LangGraph ACMG pipeline
                                      |
              +-----------------------+----------------------+
              |                      |                      |
          VEP sidecar       reference databases       LLM endpoint
              |
              v
       HTML / XLSX / TSV reports
```

The pipeline runs in two passes: VEP and preprocessing run once for the complete VCF; parsed variants are then processed independently through the agents, evidence aggregation, debate, HPO, and final classification stages.

## Repository Layout

```text
src/
  agents/             Specialist ACMG evidence agents
  api/                FastAPI application, auth, database, Celery worker, routers
  mempalace/          Semantic memory and knowledge graph integration
  parsers/            Input and annotation parsers
  pipeline/           LangGraph state, nodes, runner, and report generation
  qc/                 Quality-control validation
  report_templates/   Jinja2 report templates
  config.py           Environment-driven paths and pipeline thresholds
frontend/              React + TypeScript + Vite client
docker/                API, pipeline, and VEP container definitions
data/                  Local sample inputs and runtime data mount point
tests/                 Python tests and fixtures
documentation/         Setup, API, deployment, and implementation guides
```

## Requirements

- Python 3.11 recommended, with Conda/Mamba for local environments.
- Docker and Docker Compose for the containerized stack.
- Node.js and npm for the frontend.
- PostgreSQL with the `pgvector` extension.
- Redis 7 or compatible Redis service.
- `bcftools`, `samtools`, `tabix`, and WhatsHap.
- Ensembl VEP with the cache and plugin data for the selected genome build.
- HPO, ClinGen, HGNC, gnomAD, ClinVar, reference FASTA, and related database files.
- An OpenAI-compatible LLM endpoint, or the configured Bedrock integration.

The repository includes environment specifications and verification helpers:

```powershell
conda env create -f documentation/acmg_minimal.yml
conda activate acmg
python documentation/verify_environment.py
```

For GPU-enabled environments, use `documentation/acmg_aws_gpu.yml`. The `clinphen` package may need to be installed separately because it is referenced as a local package in `requirements.txt`.

## Configuration

Copy the example environment file:

```powershell
Copy-Item .env.example .env
```

Important settings include:

| Variable | Purpose | Example |
| --- | --- | --- |
| `DATABASE_URL` | PostgreSQL connection string | `postgresql://postgres@localhost/acmg_pipeline` |
| `REDIS_URL` | Redis broker and cache | `redis://localhost:6379/0` |
| `LLM_BASE_URL` | OpenAI-compatible model endpoint | `http://localhost:8000/v1` |
| `LLM_MODEL` | Model name sent to the LLM service | `qwen2.5-14b` |
| `LLM_API_KEY` | LLM credential, when required | `...` |
| `API_SECRET_KEY` | API/application secret | Change for deployment |
| `MAX_VCF_SIZE_MB` | Upload size limit | `500` |
| `VEP_DATA_DIR` | VEP cache and plugin root | `/data/vep` |
| `DATABASE_DIR` | HPO, ClinGen, HGNC, and other references | `/data/databases` |
| `CHROMADB_DIR` | ChromaDB/RAG storage | `/data/chromadb` |
| `OUTPUT_DIR` | Session outputs and uploads | `/data/output` |
| `REFERENCE_DIR` | Reference FASTA and indexes | `/data/reference` |

`src/config.py` contains the complete set of path, threshold, LLM, genome-build, and report defaults. Environment variables take precedence over `.env` values and code defaults.

## Quick Start with Docker Compose

1. Prepare `.env` and the mounted reference data directories.
2. Ensure PostgreSQL with `pgvector` is running and set `DATABASE_URL`. PostgreSQL is not defined as a Compose service in the current file.
3. Build and start the stack:

```powershell
docker compose up --build
```

The services are:

| Service | Role |
| --- | --- |
| `api` | FastAPI at `http://localhost:8080` |
| `pipeline` | Celery worker for analysis jobs |
| `redis` | Broker and result backend |
| `vep` | VEP annotation sidecar |
| `flower` | Optional monitoring UI at `http://localhost:5555` |

Start Flower with:

```powershell
docker compose --profile monitoring up
```

The Compose setup expects these local data mounts to be populated for real analyses:

```text
data/vep/
data/databases/
data/chromadb/
data/reference/
data/output/
```

Initialize the PostgreSQL schema using the project database initialization path, then apply `migrate_database.sql` when upgrading an existing database.

## Run the Backend Locally

```powershell
pip install -r requirements.txt
python -m uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload
```

In another terminal, start Redis and a Celery worker:

```powershell
celery -A src.api.worker worker --loglevel=info --queues=acmg_jobs
```

Interactive API documentation is available at `/docs` and `/redoc`.

## Run the Frontend

```powershell
cd frontend
npm install
npm run dev
```

Set `VITE_API_BASE_URL` when the API is not available through the frontend's default `/api` base path. Production checks:

```powershell
npm run build
npm run lint
```

Main routes include `/login`, `/register`, `/chat`, `/analyze`, `/dashboard`, `/analysis/:sessionId`, `/qc/:sessionId`, and `/settings`.

## API Workflow

Register and save the API key; it is returned only during registration:

```powershell
curl.exe -X POST http://localhost:8000/register `
  -H "Content-Type: application/json" `
  -d '{"email":"researcher@example.org","name":"Researcher","organisation":"Genomics Lab"}'
```

Submit a VCF:

```powershell
curl.exe -X POST http://localhost:8000/analyze `
  -H "X-API-Key: YOUR_API_KEY" `
  -F "vcf_file=@path/to/sample.vcf.gz" `
  -F "genome_build=GRCh38" `
  -F "clinical_notes=Patient presents with seizures and developmental delay." `
  -F "proband_sex=unknown"
```

The analysis endpoint queues a session. Use the returned `session_id` to query status, subscribe to progress, and download reports. See [`documentation/API_DOCUMENTATION.md`](documentation/API_DOCUMENTATION.md) for the complete endpoint reference, request models, SSE events, and integration examples.

Optional inputs include HPO IDs, parental VCFs, proband/parental BAMs, patient identifiers, sex, and a case-database CSV for PS4 evaluation. BAM files must be indexed; missing VCF indexes may be created automatically when `tabix` is available.

## Reports and Runtime Data

Each session writes to `OUTPUT_DIR/<session_id>/`. Depending on configuration, reports include:

- TSV: portable tabular output and the always-written baseline report.
- XLSX: formatted workbook with primary and detail data.
- HTML: interactive, printable report rendered from the Jinja2 ACMG template.

Reports are ranked by classification tier and phenotype score. Classifications are `Pathogenic`, `Likely_Pathogenic`, `VUS`, `Likely_Benign`, or `Benign`.

Large reference files and generated outputs should remain outside source control. The Compose setup mounts VEP, reference, database, ChromaDB, and output data under `data/`.

## Testing

```powershell
pytest tests/ -v
python -m compileall src
docker compose config
```

Frontend checks:

```powershell
cd frontend
npm run lint
npm run build
```

Diagnostic utilities are under `diagnostic_logs/`; environment verification is under `documentation/verify_environment.py`.

## Documentation Guide

- [`documentation/QUICK_START.md`](documentation/QUICK_START.md): Conda setup and environment verification.
- [`documentation/API_DOCUMENTATION.md`](documentation/API_DOCUMENTATION.md): REST API, authentication, SSE, and examples.
- [`documentation/STEP6_COMPLETE_GUIDE.md`](documentation/STEP6_COMPLETE_GUIDE.md): Architecture, deployment, database, MemPalace, and troubleshooting.
- [`documentation/DEPLOYMENT_STEPS.md`](documentation/DEPLOYMENT_STEPS.md): Deployment procedures.
- [`documentation/BAM_FILE_ANALYSIS.md`](documentation/BAM_FILE_ANALYSIS.md): BAM and phasing workflow.
- [`documentation/FEATURES_QUICK_REF.md`](documentation/FEATURES_QUICK_REF.md): Feature summary.

## Operational Notes

- Restrict CORS origins before production; the current API configuration allows all origins.
- Replace development secrets before deployment.
- Protect API keys, clinical notes, VCFs, BAMs, and generated reports as sensitive data.
- Keep VEP cache/plugin versions and genome builds aligned with input data.
- Validate classifications against current laboratory procedures, evidence sources, and qualified clinical review.
- The root batch files support an existing DGX workflow and contain hard-coded host/path values; review them before reuse.

## License

No license file is currently included. Confirm the intended license and usage terms with the project owner before redistribution.
