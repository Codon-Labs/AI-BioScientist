# White-Space Research Prompt Library

A staged set of ready-to-paste `@orchestrator` prompts for finding and validating real research
gaps across three biology lenses (drug/target, peptide/immunoinformatics, gene/population-genetics),
plus a full pipeline for finding gaps in AI-for-biology benchmarks that this platform's own output
can fill. Companion to `docs/19-research-publication-readiness.md` — that doc's core finding is
**"the platform is the instrument, not the finding"**: nothing here is a result until a real stage-2/3
run produces a grounded, measured one. This library is how you generate that experiment, not a
substitute for it.

**Design note (revised from v1 of this doc):** each stage below is a single message that chains
several tool clusters together and asks the agent to keep going through all of them in one turn —
the same shape as the CCR8/TMEM175 run that actually worked end to end in this project's history,
not a narrow one-tool-at-a-time ask. Stages build on each other **within the same experiment
thread**: stage 2 explicitly references "the top candidate from stage 1," relying on the
orchestrator's own conversation memory for that experiment (it already does this correctly — see
the "Reviewing what's already established across this thread's landscape scans" pattern in
`CHANGELOG.md`). Don't split a stage across multiple messages; that's what the old v1 phases did
and it produced thin, disconnected results.

**How to use this:** `/experiment start "<name>"` once per lens (naming convention below), then
paste each stage's prompt in order into that same experiment, waiting for the previous stage to
finish before sending the next. Each prompt is long on purpose — brevity here just produces a
single tool call and a shallow answer, which is the exact failure mode this revision fixes.

**Discovery-only mode (current default — no heavy experiments):** if the goal right now is just
finding white spaces, not committing compute to them, **run only the Stage 1 prompt for each lens**
(and Part 2's Stage 1). Stage 1 is deliberately scoped to lookups and fast checks — Open Targets/
PDB/epitopepredict/mhcflurry_binding/population-genetics queries, a pocket-detection pass,
literature and retraction checks — nothing in Stage 1 docks a ligand, generates a sequence, or runs
a design pipeline. **Stage 2 onward (marked "execution" below) is the heavy-compute step and is
opt-in** —
don't run it until you've decided a specific candidate is worth the compute. Stage 3's prompts
have been written to work from Stage 1 alone, so you can go straight from discovery to a formal
problem statement without ever running Stage 2.

## Naming convention

`/experiment start "[Lens]-[Stage] — YYYY-MM-DD"`, e.g. `"Drug-S1 — 2026-09-27"`. Keeps
`data/Experiments/<uuid>/` and the Mattermost channel history sortable across parallel lenses.

---

# Part 1 — Biology lenses

Each lens is three chained stages: **Stage 1 (discovery — run this)** finds and immediately
stress-tests candidates in one pass (discovery + structural/mechanistic feasibility + "why hasn't
this been done" all together), using only lookups and fast checks, no docking/generation/design;
**Stage 2 (execution — opt-in, skip for now)** runs the real compute-heavy experiment against the
stage-1 survivor; **Stage 3 (synthesis — run this)** turns Stage 1's findings into a formal problem
statement on their own, and separately notes what Stage 2 *would* need to add if you later decide
to commit compute to it.

## 1. Drug/target lens

### Stage 1 — Discovery + immediate feasibility stress-test (run this)

> @orchestrator Run a comprehensive white-space sweep for drug targets, and don't stop at the
> candidate list — stress-test all three before you report back. Step 1: use Open Targets to find 3
> gene/disease targets with high genetic association evidence (overall score), spanning at least 2
> different disease areas so this isn't 3 variants of the same finding. Exclude CCR8, GPR75, and
> TMEM175 — already covered in prior experiments. IMPORTANT tool-capability note: neither this
> platform's ChEMBL tool (compound_search is name-based, get_bioactivity is compound→target, neither
> is target→compound) nor its PubChem tool (name-based only) can directly answer "how many compounds
> are known against gene X" — don't call compound_search with a gene symbol and report a "zero
> hits" count as if it confirmed target coverage, since that would return zero for almost any gene
> regardless of real chemistry against it. Instead, use pubmed/literature_discovery to search for
> "[gene] inhibitor", "[gene] small molecule", and "[gene] antagonist" directly, and report the
> actual result count as an indirect proxy for chemical-probe coverage — explicitly label it as
> indirect (absence of such papers suggests, doesn't prove, absence of known chemistry). Report
> gene, disease link, Open Targets score, and this literature-proxy result for all 3. Step 2: for
> EACH of the 3 (not just the top one),
> fetch its best PDB or AlphaFold structure and run fpocket_detection to confirm a real druggable
> pocket (report druggability score, volume, alpha-sphere count) — report which candidates pass and
> which don't, not just the first one checked. Step 3: for whichever candidate has the strongest
> combined evidence (genetic score + confirmed pocket), pull STRING + Reactome/KEGG
> pathway context, check ClinicalTrials.gov and DailyMed for any prior attempt at drugging it, and
> run retraction_watch on every paper you've cited so far. If a prior attempt exists, report why it
> likely failed or stalled based on what the tools actually return, not speculation. Do all three
> steps in this one turn and report each step's real tool output separately — don't collapse it into
> a summary.

### Stage 2 — Full experiment execution (opt-in, skip for a discovery-only pass)

> @orchestrator Using the top candidate and confirmed pocket from stage 1 of this experiment:
> Step 1: select or generate 3 candidate ligands (pubchem search for known chemotypes in the same
> class, or protgpt2_generate/proteinmpnn_design if the target is better addressed as a biologic).
> Step 2: dock each of the 3 against the confirmed pocket with vina_docking, reporting every real
> binding-affinity score, not just the best one. Step 3: run toxinpred2_toxicity and
> biotransformer_metabolism on whichever candidate scored best. Step 4: cross-check that candidate's
> docking result against any real ChEMBL/PubChem bioactivity it already has recorded against
> unrelated targets, and say whether the docking score is consistent with its known potency class or
> surprising. If docking fails for any ligand, report the exact tool error and do not substitute an
> estimated score — a failed docking run is a valid, reportable result.

### Stage 3 — Problem statement from discovery alone (run this)

> @orchestrator Using only what was established in stage 1 of this experiment — no docking or
> generation has been run, this is a discovery-only pass — write a formal research problem
> statement structured as: (1) the gap, stated as a factual claim with the tool-grounded evidence
> behind it (Open Targets association score, the literature chemical-probe proxy and its indirect
> caveat, pocket-detection result); (2) why
> it matters, citing disease burden or mechanistic significance rather than asserting it; (3) why
> it's genuinely unexplored, not just unpublished, referencing the stage-1 prior-attempt check;
> (4) what specific experiment (ligand generation + docking, per Stage 2 of this lens) would be
> needed to produce a real measured result, and what a positive vs. negative outcome of that
> experiment would each mean; (5) your honest assessment of how strong this candidate is purely on
> discovery evidence, before any experiment has confirmed or refuted it. Don't claim this is more
> than a well-evidenced hypothesis yet — Stage 2 is what would make it a measured result.

## 2. Peptide/immunoinformatics lens

### Stage 1 — Discovery + immediate feasibility stress-test (run this)

> @orchestrator Run a comprehensive white-space sweep for peptide/antibody targets, and stress-test
> the top candidate immediately. Step 1: find 3 antigens or pathogen proteins with confirmed disease
> relevance (via ClinVar or Open Targets) that have zero epitope predictions and no antibody-bound
> structure in PDB. Report protein, disease link, evidence source, and what a PDB search actually
> returned for each. Step 2: for the strongest candidate, run BOTH epitopepredict (MHC class II,
> HLA-DRB1 alleles) and mhcflurry_binding (MHC class I) now, not just a coverage check — these cover
> different halves of the epitope landscape (T-helper vs. cytotoxic T-cell response), and a map
> using only one is not "full." Report the actual predicted epitopes with their scores from both
> tools, labeled by which class each came from. Step 3:
> search pubmed/literature_discovery specifically for prior epitope-mapping attempts on this exact
> protein (not just vaccine/antibody programs — a computational epitope study could exist with no
> downstream clinical program), and separately check ClinicalTrials.gov for any prior vaccine/
> antibody program. Run retraction_watch on every paper cited so far. If either a prior mapping
> study or program exists, report its status and why it may have stalled rather than treating this
> as unexplained. Do all steps in this one turn.

### Stage 2 — Full experiment execution (opt-in, skip for a discovery-only pass)

> @orchestrator Using the epitope map from stage 1 of this experiment: Step 1: propose a candidate
> antibody or binder sequence targeting the strongest predicted epitope, and run anarci_numbering
> and ablang_restore on it, reporting real tool output for each. Step 2: run pyir_annotate and
> tcrdist_repertoire if a TCR/immune-repertoire angle applies to this target. Step 3: run
> toxinpred2_toxicity on the final candidate sequence. Flag explicitly anywhere you had to use your
> own reasoning instead of a tool (e.g. no tool exists to score binder-epitope compatibility
> directly) — don't let that step read as equally grounded as the tool-backed ones.

### Stage 3 — Problem statement from discovery alone (run this)

> @orchestrator Using only what was established in stage 1 of this experiment — no binder/antibody
> design has been run, this is a discovery-only pass — write a formal research problem statement in
> the same five-part structure as the drug/target lens: the gap (protein, disease link, confirmed
> absence of epitope/structural coverage), why it matters, why it's genuinely unexplored (the stage-1
> prior-program check), what specific experiment (epitope-targeted binder design, per Stage 2 of
> this lens) would produce a measured result, and your honest assessment of candidate strength on
> discovery evidence alone. Don't claim this is validated — that's what Stage 2 would do.

## 3. Gene/population-genetics lens

### Stage 1 — Discovery + immediate feasibility stress-test (run this)

> @orchestrator Run a comprehensive white-space sweep for under-characterized genes, and deepen on
> the top hit immediately. Step 1: find 3 genes with a real selection signal (selscan_nsl or
> pixy_diversity) that also have a real GWAS Catalog trait association, but no mechanistic
> follow-up literature (check pubmed and literature_discovery for the gene+trait combination and
> show the actual query and result count, not just "nothing found"). State explicitly which
> population or reference panel each selection statistic was computed against — a selection signal
> is meaningless without naming the population it's relative to. Step 2: for the strongest candidate,
> pull its full Ensembl/UniProt annotation, gnomAD population frequency, and ClinVar record (even if
> you expect none — a gene with known pathogenic variants already has some clinical characterization,
> which changes whether "no mechanistic follow-up" is really true). Step 3: search for functional
> data on its closest paralogs via pubmed/literature_discovery — a paralog with known function is a
> starting hypothesis for this gene's mechanism, not a fact about this gene, so label it as
> inference, not evidence. Do all three steps in this one turn.

### Stage 2 — Full experiment execution (opt-in, skip for a discovery-only pass)

> @orchestrator Using the candidate gene from stage 1 of this experiment: run the full
> selection/diversity/association tool set at higher resolution — selscan_nsl and pixy_diversity
> across the surrounding region (not just the single reported value), and gwas_catalog for every
> trait association on record, not just the first one found. Report the complete real output,
> labeled by which tool produced which value. If any tool returns no data for part of the region,
> report that as a real result, not a gap to fill with inference.

### Stage 3 — Problem statement from discovery alone (run this)

> @orchestrator Using only what was established in stage 1 of this experiment — the deeper
> multi-region tool sweep in Stage 2 of this lens hasn't been run, this is a discovery-only pass —
> write a formal research problem statement in the same five-part structure as the other lenses:
> the gap (selection signal + GWAS association with no mechanistic follow-up), why it matters, why
> it's genuinely unexplored, what the deeper Stage 2 sweep would need to confirm, and your honest
> assessment of candidate strength on this single-region evidence alone.

---

# Part 2 — AI models in biology: white-space → benchmark pipeline

This track has its own five stages because the earlier version of this doc gave it only a single
shallow discovery prompt. **For a discovery-only pass, Stage 1 is the whole deliverable** — it's a
pure literature/dataset-card survey, no tool execution beyond search. **Stages 2-5 are opt-in**,
building toward a benchmark this platform could actually construct (Stage 4 runs a real, if cheap,
baseline inference call; skip it along with 2/3/5 for now) — honestly scoped to what a 12-core
CPU / RTX 3050 6GB GPU can do (see `docs/16-production-operations.md`) whenever that becomes the
goal.

### Stage 1 — Comprehensive landscape survey across ALL task categories (run this)

Unlike v1, this doesn't ask about one task area at a time — it sweeps the full taxonomy of
task types this platform's own tool clusters could generate labels for, in one pass, so gaps
surface by comparison across categories rather than one at a time. The 14 categories below map
directly to `orchestrator/app/tool_roster.py`'s clusters, so every gap found is automatically
tool-feasible to fill, not just theoretically interesting. (Revised from 12 to 14 — proteomics and
metagenomics were real tool clusters this platform has but were missing from the original sweep.)
Categories 1-6 have an established named-benchmark culture (ProteinGym/TDC/FLIP/PEER/CASP-CAMEO);
categories 7-14 mostly don't, so the prompt asks for a category-appropriate check instead of
forcing every category through the same protein-ML benchmark names.

> @orchestrator I want a real coverage map of existing AI-for-biology benchmarks, swept across
> every task category below, not just one. For categories 1-6, check by name whether it's already
> covered by ProteinGym, the Therapeutics Data Commons (TDC), FLIP, PEER, or CASP/CAMEO-style
> structure benchmarks. For categories 7-14, don't force a match to those protein-ML benchmark
> names — instead search for whatever named benchmark culture actually exists in that sub-field
> (e.g. population genetics has its own simulation/selection-scan benchmark literature, metabolic
> modeling has BiGG-model-based flux-prediction comparisons) and say plainly if no equivalent
> benchmark culture exists at all for that category, which is itself a useful finding. For every
> category, search literature_discovery/pubmed/europepmc for the category plus whatever benchmark
> names you find, not a generic search, and check for recent (last 12 months) bioRxiv/arXiv
> preprints proposing something similar that isn't yet a formal benchmark. (Note: this platform's
> huggingface tool only runs masked-residue inference, not dataset/model search — it can't check
> Hugging Face Hub coverage directly, so rely on the literature search above for that; flag Hub
> coverage as a genuine blind spot in this sweep, not something silently skipped.) The 14
> categories: (1) sequence/structure → binding affinity without an experimental co-structure;
> (2) structure → druggable pocket identification quality; (3) de novo protein sequence generation →
> designability/stability; (4) variant → clinical or functional effect prediction; (5) sequence →
> toxicity/ADMET prediction; (6) antigen/protein → epitope or immunogenicity prediction;
> (7) population-genetics signal (selection/diversity) → functional or trait relevance; (8) gene/
> protein → pathway or interaction-network prediction; (9) sequence → phylogenetic placement or
> orthology assignment; (10) expression data → cell-state, pseudotime, or clustering prediction;
> (11) reaction/pathway → metabolic flux prediction; (12) a tool-grounded claim → correct grounded/
> synthesis/unverifiable labeling (a meta-task specific to this platform's own grounding mechanism,
> not standard bio ML); (13) mass-spec spectrum/peptide → identification or quantification
> confidence prediction (proteomics); (14) sequence/genome → taxonomic classification or genome-
> quality assessment (metagenomics). For each of the 14, report: existing resource (or "none
> found"), what it covers, what it doesn't, and whether this is a real currently-unfilled gap or
> something that needs a harder search to be sure. End with one ranked table of all 14 by gap
> strength (how confirmed-absent the coverage is) so the strongest candidates for stage 2 are
> obvious at a glance.

### Stage 2 — Gap deepening + feasibility mapping (opt-in, skip for a discovery-only pass)

> @orchestrator For the strongest gap identified in stage 1 of this experiment: Step 1: search
> specifically for whether a private/commercial effort already covers it non-publicly (e.g. work
> from Recursion, Insitro, Isomorphic Labs, or similar — check what they've published even if the
> underlying data isn't public) so we don't mistake "not public" for "doesn't exist." Step 2: map
> this gap concretely to this platform's own tools — which specific OpenBioLab tool(s) would
> generate the label/output side of a labeled pair for this task (e.g. vina_docking scores,
> toxinpred2_toxicity classes, epitopepredict scores), and which tool would generate the input side
> (sequence/structure retrieval). Step 3: give a realistic sample-count estimate for how many
> labeled pairs this platform could generate per day, accounting for API rate limits on the input
> side and the ~10-30s-per-docking-run compute cost on this hardware if the label side needs Vina.
> Be honest if the realistic scale is too small to be a meaningful benchmark, not just a case study.

### Stage 3 — Dataset schema + generation plan (opt-in, skip for a discovery-only pass)

> @orchestrator Using the feasibility mapping from stage 2 of this experiment, draft a concrete
> dataset schema: exact input representation (sequence string, structure file, SMILES, etc.), exact
> label definition and units, the specific tool call and parameters that generate each label, the
> target/candidate list size needed for a train/val/test split that isn't trivially small, and what
> a held-out test split should look like given the likely sample count from stage 2. Also specify
> the evaluation metric this task should be scored on (e.g. Spearman correlation for a regression
> target, AUROC for a classification one) and why that metric fits this specific label distribution.

### Stage 4 — Baseline model survey + zero-shot baseline (opt-in, skip for a discovery-only pass)

> @orchestrator Using the schema from stage 3 of this experiment: Step 1: search literature_discovery/
> pubmed/europepmc for pretrained biology models realistic to fine-tune on a 6GB GPU with
> parameter-efficient methods only — specifically check ESM2 variants at the 8M/35M/150M parameter
> sizes, and any smaller domain-specific model relevant to [task area] (this platform's huggingface
> tool can't search model listings directly, only run inference, so model discovery has to go
> through literature/paper references to model names). Step 2: for whichever model looks most
> promising, check whether it's reachable via the huggingface tool's masked-residue-prediction
> inference (this only works if the task reduces to a masked-residue-style question) to run a
> genuine zero-shot baseline against a handful of real examples from stage 2's tool output — report
> the actual result if this is runnable, or state plainly that zero-shot baselining needs to happen
> outside this platform's tool surface if the task doesn't fit that shape. This baseline number is
> required before any fine-tuning claim means anything.

### Stage 5 — Benchmark packaging + honest self-critique (opt-in, skip for a discovery-only pass)

> @orchestrator Using everything from stages 1 through 4 of this experiment, write this up as a
> benchmark contribution: the task, why no existing benchmark covers it (from stage 1), the dataset
> (from stage 3), the baseline (from stage 4), and what a fine-tuned model would need to beat to
> count as a real result. Then, held to the same bar as `docs/19-research-publication-readiness.md`,
> self-critique plainly: is this dataset large and clean enough to be a genuine benchmark
> contribution, or is it still a small demonstration that would need more scale before it's
> publishable? Don't soften this answer to make the pipeline look more finished than it is.

---

## What this library deliberately doesn't do

It doesn't replace `docs/21-benchmark-v1-questions.md` (that's an eval of the *platform's own*
answer quality, a different thing from Part 2's AI-benchmark-for-biology track) or
`docs/20-phd-application-strategy.md`. It also doesn't decide which lens or benchmark gap is worth
pursuing to a real publishable result — that's a judgment call for whoever reads the stage-3/5
outputs, not something to automate away.
