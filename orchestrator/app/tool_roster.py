"""Builds the master agent's tool roster from TOOL_BINDING rows
(docs/06-data-model.md) rather than hardcoding one tool per agent
function -- this is what "growing the roster" (docs/10-build-plan.md
Phase 3+) actually means in code: add a builder here and a TOOL_BINDING
row in the DB, nothing else changes.

Adding a new tool source means adding an entry to TOOL_BUILDERS (and, for
external MCP servers rather than in-process SDK tools, an McpServerConfig
instead of a create_sdk_mcp_server() call) -- the Runner and webhook
handler don't change.

Credentialed tool sources (ToolSource.requires_credential=True, e.g.
huggingface, drugbank once it's real) use a builder that takes an
api_key argument instead of none -- build_tool_roster looks up that
org's Credential row (app/vault.py's BYO-credential vault, Section 8)
and decrypts it before calling the builder. No credential configured
yet means the tool source stays bound but inert, same mechanism that
already makes drugbank's placeholder harmless: this is a product
decision, not a hack -- any org can bring their own key through the
vault, nothing here is hardcoded to one person's token.
"""
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Agent, Credential, ToolBinding, ToolSource
from app.tools.ablang_restore import build_ablang_restore_mcp_server
from app.tools.alphafold import build_alphafold_mcp_server
from app.tools.admixture_ancestry import build_admixture_ancestry_mcp_server
from app.tools.amrfinder_resistance import build_amrfinder_resistance_mcp_server
from app.tools.anarci_numbering import build_anarci_mcp_server
from app.tools.astral_pro_tree import build_astral_pro_tree_mcp_server
from app.tools.auto3d_conformers import build_auto3d_conformers_mcp_server
from app.tools.bakta_annotate import build_bakta_annotate_mcp_server
from app.tools.barrnap_rrna import build_barrnap_rrna_mcp_server
from app.tools.biotransformer_metabolism import build_biotransformer_metabolism_mcp_server
from app.tools.biopandas_structure import build_biopandas_structure_mcp_server
from app.tools.blast_search import build_blast_search_mcp_server
from app.tools.cbioportal_mutations import build_cbioportal_mutations_mcp_server
from app.tools.checkm2_quality import build_checkm2_quality_mcp_server
from app.tools.checkv_quality import build_checkv_quality_mcp_server
from app.tools.cluster_profiler_enrichment import build_cluster_profiler_enrichment_mcp_server
from app.tools.clustalo_align import build_clustalo_align_mcp_server
from app.tools.diamond_search import build_diamond_search_mcp_server
from app.tools.emboss_water import build_emboss_water_mcp_server
from app.tools.mummer_align import build_mummer_align_mcp_server
from app.tools.prodigal_genes import build_prodigal_genes_mcp_server
from app.tools.chembl import build_chembl_mcp_server
from app.tools.clinicaltrials import build_clinicaltrials_mcp_server
from app.tools.clinpgx_annotations import build_clinpgx_annotations_mcp_server
from app.tools.clinvar import build_clinvar_mcp_server
from app.tools.cobra_fba import build_cobra_fba_mcp_server
from app.tools.correlationplus_dynamics import build_correlationplus_dynamics_mcp_server
from app.tools.dailymed import build_dailymed_mcp_server
from app.tools.dnachisel_optimize import build_dnachisel_optimize_mcp_server
from app.tools.dssp_secondary_structure import build_dssp_secondary_structure_mcp_server
from app.tools.egglib_popgen import build_egglib_popgen_mcp_server
from app.tools.eigensoft_pca import build_eigensoft_pca_mcp_server
from app.tools.foldmason_align import build_foldmason_align_mcp_server
from app.tools.foldseek_search import build_foldseek_search_mcp_server
from app.tools.fpocket_detection import build_fpocket_detection_mcp_server
from app.tools.ensembl import build_ensembl_mcp_server
from app.tools.ensembl_vep import build_ensembl_vep_mcp_server
from app.tools.epitopepredict import build_epitopepredict_mcp_server
from app.tools.equilibrator_thermo import build_equilibrator_thermo_mcp_server
from app.tools.europepmc import build_europepmc_mcp_server
from app.tools.fastani_similarity import build_fastani_similarity_mcp_server
from app.tools.fasttree_tree import build_fasttree_tree_mcp_server
from app.tools.gene_set_enrichment import build_gene_set_enrichment_mcp_server
from app.tools.gibson_assembly import build_gibson_assembly_mcp_server
from app.tools.gnomad import build_gnomad_mcp_server
from app.tools.gwas_catalog import build_gwas_catalog_mcp_server
from app.tools.gprofiler_enrichment import build_gprofiler_enrichment_mcp_server
from app.tools.hpo import build_hpo_mcp_server
from app.tools.ldsc_genetic_correlation import build_ldsc_genetic_correlation_mcp_server
from app.tools.huggingface import build_huggingface_mcp_server
from app.tools.hunflair_ner import build_hunflair_ner_mcp_server
from app.tools.kaiju_classify import build_kaiju_classify_mcp_server
from app.tools.kegg import build_kegg_mcp_server
from app.tools.kinetic_simulation import build_kinetic_simulation_mcp_server
from app.tools.kraken2_classify import build_kraken2_classify_mcp_server
from app.tools.lightdock_docking import build_lightdock_docking_mcp_server
from app.tools.literature_discovery import build_literature_discovery_mcp_server
from app.tools.scihub_discovery import build_scihub_discovery_mcp_server
from app.tools.literature_acquisition import build_literature_acquisition_mcp_server
from app.tools.mhcflurry_binding import build_mhcflurry_binding_mcp_server
from app.tools.memory_recall import build_memory_recall_mcp_server
from app.tools.md_simulation import MD_ALLOWED_TOOLS, build_md_mcp_server
from app.tools.web_services import WEB_ALLOWED_TOOLS, build_web_mcp_server
from app.tools.minimap2_align import build_minimap2_mcp_server
from app.tools.mokapot_rescoring import build_mokapot_rescoring_mcp_server
from app.tools.msa import build_msa_mcp_server
from app.tools.msprime import build_msprime_mcp_server
from app.tools.nrpcalc_design import build_nrpcalc_design_mcp_server
from app.tools.omnipath_interactions import build_omnipath_interactions_mcp_server
from app.tools.ontologies import build_ontologies_mcp_server
from app.tools.open_targets import build_open_targets_mcp_server
from app.tools.openfda import build_openfda_mcp_server
from app.tools.orthofinder_groups import build_orthofinder_groups_mcp_server
from app.tools.paml_yn00 import build_paml_yn00_mcp_server
from app.tools.pdb import build_pdb_mcp_server
from app.tools.phylogenetics import build_phylogenetics_mcp_server
from app.tools.pixy_diversity import build_pixy_diversity_mcp_server
from app.tools.plip_interactions import build_plip_interactions_mcp_server
from app.tools.poolfstat_fst import build_poolfstat_fst_mcp_server
from app.tools.primer3 import build_primer3_mcp_server
from app.tools.prokka_annotate import build_prokka_annotate_mcp_server
from app.tools.proteinmpnn_design import build_proteinmpnn_design_mcp_server
from app.tools.protgpt2_generate import build_protgpt2_generate_mcp_server
from app.tools.pyir_annotate import build_pyir_annotate_mcp_server
from app.tools.pubchem import build_pubchem_mcp_server
from app.tools.pubmed import build_pubmed_mcp_server
from app.tools.pycombat_correction import build_pycombat_correction_mcp_server
from app.tools.pyhmmer_search import build_pyhmmer_search_mcp_server
from app.tools.pyteomics_mass import build_pyteomics_mass_mcp_server
from app.tools.reactome import build_reactome_mcp_server
from app.tools.recount3_search import build_recount3_search_mcp_server
from app.tools.retraction_watch import build_retraction_watch_mcp_server
from app.tools.tcga_clinical import build_tcga_clinical_mcp_server
from app.tools.wgcna_modules import build_wgcna_modules_mcp_server
from app.tools.scanpy_clustering import build_scanpy_clustering_mcp_server
from app.tools.scikit_bio import build_scikit_bio_mcp_server
from app.tools.selscan_nsl import build_selscan_nsl_mcp_server
from app.tools.soltrannet_solubility import build_soltrannet_solubility_mcp_server
from app.tools.sourmash_compare import build_sourmash_compare_mcp_server
from app.tools.spyrmsd_pose import build_spyrmsd_pose_mcp_server
from app.tools.straindesign_intervention import build_straindesign_intervention_mcp_server
from app.tools.string_db import build_string_mcp_server
from app.tools.toxinpred2_toxicity import build_toxinpred2_toxicity_mcp_server
from app.tools.tcrdist_repertoire import build_tcrdist_repertoire_mcp_server
from app.tools.treemix_population_tree import build_treemix_population_tree_mcp_server
from app.tools.uniprot import build_uniprot_mcp_server
from app.tools.usalign_tmscore import build_usalign_tmscore_mcp_server
from app.tools.vina_docking import build_vina_docking_mcp_server
from app.tools.virtual_screening import build_virtual_screening_mcp_server
from app.tools.xtb_quantum import build_xtb_quantum_mcp_server
from app.tools.experiment_uploads import build_experiment_uploads_mcp_server
from app.tools.dada2_denoise import build_dada2_denoise_mcp_server
from app.tools.seurat_analyze import build_seurat_analyze_mcp_server
from app.tools.soupx_correct import build_soupx_correct_mcp_server
from app.tools.monocle_pseudotime import build_monocle_pseudotime_mcp_server
from app.tools.infercnv_analyze import build_infercnv_analyze_mcp_server
from app.tools.giotto_spatial import build_giotto_spatial_mcp_server
from app.tools.tximport_summarize import build_tximport_summarize_mcp_server
from app.tools.sleuth_diffexp import build_sleuth_diffexp_mcp_server
from app.vault import decrypt

# Tool source names whose builder takes an api_key positional arg instead
# of none -- build_tool_roster branches on membership here, not on
# ToolSource.requires_credential directly, since a future credentialed
# tool might need a different construction shape (e.g. a base URL too).
CREDENTIALED_BUILDERS = {"huggingface"}

# tool_source.name -> (mcp_server_name, builder_fn, list of allowed tool names)
TOOL_BUILDERS = {
    "pubmed": ("pubmed", build_pubmed_mcp_server, ["mcp__pubmed__search_articles"]),
    "chembl": (
        "chembl", build_chembl_mcp_server,
        ["mcp__chembl__compound_search", "mcp__chembl__get_bioactivity", "mcp__chembl__get_target_compounds"],
    ),
    "auto3d_conformers": (
        "auto3d_conformers", build_auto3d_conformers_mcp_server,
        ["mcp__auto3d_conformers__generate_3d_conformer"],
    ),
    "biotransformer_metabolism": (
        "biotransformer_metabolism", build_biotransformer_metabolism_mcp_server,
        ["mcp__biotransformer_metabolism__predict_metabolites"],
    ),
    "xtb_quantum": (
        "xtb_quantum", build_xtb_quantum_mcp_server,
        ["mcp__xtb_quantum__compute_quantum_properties"],
    ),
    "toxinpred2_toxicity": (
        "toxinpred2_toxicity", build_toxinpred2_toxicity_mcp_server,
        ["mcp__toxinpred2_toxicity__predict_peptide_toxicity"],
    ),
    "proteinmpnn_design": (
        "proteinmpnn_design", build_proteinmpnn_design_mcp_server,
        ["mcp__proteinmpnn_design__design_sequence_from_structure"],
    ),
    "protgpt2_generate": (
        "protgpt2_generate", build_protgpt2_generate_mcp_server,
        ["mcp__protgpt2_generate__generate_protein_sequence"],
    ),
    "pubchem": ("pubchem", build_pubchem_mcp_server, ["mcp__pubchem__search_compound"]),
    "cbioportal_mutations": (
        "cbioportal_mutations", build_cbioportal_mutations_mcp_server,
        ["mcp__cbioportal_mutations__get_gene_mutations_in_study"],
    ),
    "europepmc": ("europepmc", build_europepmc_mcp_server, ["mcp__europepmc__search_europepmc"]),
    "open_targets": (
        "open_targets", build_open_targets_mcp_server,
        [
            "mcp__open_targets__search_entities", "mcp__open_targets__get_target_disease_associations",
            "mcp__open_targets__search_diseases", "mcp__open_targets__get_disease_target_associations",
        ],
    ),
    "literature_discovery": (
        "literature_discovery", build_literature_discovery_mcp_server,
        [
            "mcp__literature_discovery__discover_papers",
            "mcp__literature_discovery__check_scihub_availability",
            # download_paper/read_paper were registered on this MCP server
            # (build_literature_discovery_mcp_server) but never listed here
            # -- the live agent could never actually call them via chat,
            # only through standalone/test invocations. Found and fixed
            # while wiring read_paper (Experiments plan Phase 2).
            "mcp__literature_discovery__download_paper",
            "mcp__literature_discovery__read_paper",
        ],
    ),
    "scihub_discovery": (
        "scihub_discovery", build_scihub_discovery_mcp_server,
        [
            "mcp__scihub_discovery__discover_papers_via_serp",
            "mcp__scihub_discovery__scrape_scihub_paper",
            "mcp__scihub_discovery__discover_papers_openalex",
        ],
    ),
    "literature_acquisition": (
        "literature_acquisition", build_literature_acquisition_mcp_server,
        [
            "mcp__literature_acquisition__discover_exhaustive",
            "mcp__literature_acquisition__acquire_papers",
            "mcp__literature_acquisition__extract_knowledge",
        ],
    ),
    "ensembl": ("ensembl", build_ensembl_mcp_server, ["mcp__ensembl__search_gene"]),
    "ensembl_vep": ("ensembl_vep", build_ensembl_vep_mcp_server, ["mcp__ensembl_vep__predict_variant_effect"]),
    "uniprot": (
        "uniprot", build_uniprot_mcp_server,
        ["mcp__uniprot__search_protein", "mcp__uniprot__get_sequence"],
    ),
    "clinvar": ("clinvar", build_clinvar_mcp_server, ["mcp__clinvar__search_variants"]),
    "clinpgx_annotations": (
        "clinpgx_annotations", build_clinpgx_annotations_mcp_server,
        ["mcp__clinpgx_annotations__get_gene_drug_annotations"],
    ),
    "gnomad": ("gnomad", build_gnomad_mcp_server, ["mcp__gnomad__get_variant_frequency"]),
    "ontologies": ("ontologies", build_ontologies_mcp_server, ["mcp__ontologies__search_ontology_term"]),
    "hpo": ("hpo", build_hpo_mcp_server, ["mcp__hpo__get_phenotype_diseases"]),
    "kegg": ("kegg", build_kegg_mcp_server, ["mcp__kegg__get_gene_pathways"]),
    "reactome": ("reactome", build_reactome_mcp_server, ["mcp__reactome__search_pathways"]),
    "retraction_watch": (
        "retraction_watch", build_retraction_watch_mcp_server,
        ["mcp__retraction_watch__check_retraction_status"],
    ),
    "kinetic_simulation": (
        "kinetic_simulation", build_kinetic_simulation_mcp_server,
        ["mcp__kinetic_simulation__simulate_kinetic_model"],
    ),
    "egglib_popgen": (
        "egglib_popgen", build_egglib_popgen_mcp_server,
        ["mcp__egglib_popgen__compute_diversity_statistics"],
    ),
    "eigensoft_pca": (
        "eigensoft_pca", build_eigensoft_pca_mcp_server,
        ["mcp__eigensoft_pca__compute_population_pca"],
    ),
    "admixture_ancestry": (
        "admixture_ancestry", build_admixture_ancestry_mcp_server,
        ["mcp__admixture_ancestry__infer_ancestry"],
    ),
    "treemix_population_tree": (
        "treemix_population_tree", build_treemix_population_tree_mcp_server,
        ["mcp__treemix_population_tree__build_population_tree"],
    ),
    "selscan_nsl": (
        "selscan_nsl", build_selscan_nsl_mcp_server,
        ["mcp__selscan_nsl__scan_selection_nsl"],
    ),
    "ldsc_genetic_correlation": (
        "ldsc_genetic_correlation", build_ldsc_genetic_correlation_mcp_server,
        ["mcp__ldsc_genetic_correlation__estimate_genetic_correlation"],
    ),
    "pixy_diversity": (
        "pixy_diversity", build_pixy_diversity_mcp_server,
        ["mcp__pixy_diversity__compute_nucleotide_diversity"],
    ),
    "poolfstat_fst": (
        "poolfstat_fst", build_poolfstat_fst_mcp_server,
        ["mcp__poolfstat_fst__compute_pool_fst"],
    ),
    "kraken2_classify": (
        "kraken2_classify", build_kraken2_classify_mcp_server,
        ["mcp__kraken2_classify__classify_sequence_kraken2"],
    ),
    "kaiju_classify": (
        "kaiju_classify", build_kaiju_classify_mcp_server,
        ["mcp__kaiju_classify__classify_sequence_kaiju"],
    ),
    "prokka_annotate": (
        "prokka_annotate", build_prokka_annotate_mcp_server,
        ["mcp__prokka_annotate__annotate_genome_prokka"],
    ),
    "bakta_annotate": (
        "bakta_annotate", build_bakta_annotate_mcp_server,
        ["mcp__bakta_annotate__annotate_genome_bakta"],
    ),
    "amrfinder_resistance": (
        "amrfinder_resistance", build_amrfinder_resistance_mcp_server,
        ["mcp__amrfinder_resistance__detect_resistance_genes"],
    ),
    "checkm2_quality": (
        "checkm2_quality", build_checkm2_quality_mcp_server,
        ["mcp__checkm2_quality__assess_genome_quality"],
    ),
    "checkv_quality": (
        "checkv_quality", build_checkv_quality_mcp_server,
        ["mcp__checkv_quality__assess_viral_genome_quality"],
    ),
    "fastani_similarity": (
        "fastani_similarity", build_fastani_similarity_mcp_server,
        ["mcp__fastani_similarity__compute_genome_ani"],
    ),
    "barrnap_rrna": (
        "barrnap_rrna", build_barrnap_rrna_mcp_server,
        ["mcp__barrnap_rrna__predict_rrna_genes"],
    ),
    "pyir_annotate": (
        "pyir_annotate", build_pyir_annotate_mcp_server,
        ["mcp__pyir_annotate__assign_vdj_genes"],
    ),
    "minimap2_align": ("minimap2_align", build_minimap2_mcp_server, ["mcp__minimap2_align__align_to_reference"]),
    "blast_search": ("blast_search", build_blast_search_mcp_server, ["mcp__blast_search__blast_search"]),
    "diamond_search": ("diamond_search", build_diamond_search_mcp_server, ["mcp__diamond_search__diamond_search"]),
    "clustalo_align": (
        "clustalo_align", build_clustalo_align_mcp_server,
        ["mcp__clustalo_align__align_sequences_clustalo"],
    ),
    "emboss_water": (
        "emboss_water", build_emboss_water_mcp_server,
        ["mcp__emboss_water__water_local_alignment"],
    ),
    "prodigal_genes": ("prodigal_genes", build_prodigal_genes_mcp_server, ["mcp__prodigal_genes__predict_genes"]),
    "mummer_align": ("mummer_align", build_mummer_align_mcp_server, ["mcp__mummer_align__mummer_align"]),
    "string": ("string", build_string_mcp_server, ["mcp__string__get_interaction_partners"]),
    "omnipath_interactions": (
        "omnipath_interactions", build_omnipath_interactions_mcp_server,
        ["mcp__omnipath_interactions__get_signaling_interactions"],
    ),
    "clinicaltrials": ("clinicaltrials", build_clinicaltrials_mcp_server, ["mcp__clinicaltrials__search_trials"]),
    "dailymed": ("dailymed", build_dailymed_mcp_server, ["mcp__dailymed__search_drug_labels"]),
    "openfda": ("openfda", build_openfda_mcp_server, ["mcp__openfda__search_adverse_events"]),
    "pdb": ("pdb", build_pdb_mcp_server, ["mcp__pdb__search_structures"]),
    "alphafold": ("alphafold", build_alphafold_mcp_server, ["mcp__alphafold__get_predicted_structure"]),
    "epitopepredict": (
        "epitopepredict", build_epitopepredict_mcp_server,
        ["mcp__epitopepredict__predict_mhc_ii_epitopes"],
    ),
    "anarci_numbering": (
        "anarci_numbering", build_anarci_mcp_server,
        ["mcp__anarci_numbering__number_antibody_sequence"],
    ),
    "tcrdist_repertoire": (
        "tcrdist_repertoire", build_tcrdist_repertoire_mcp_server,
        ["mcp__tcrdist_repertoire__compute_tcr_distances"],
    ),
    "ablang_restore": (
        "ablang_restore", build_ablang_restore_mcp_server,
        ["mcp__ablang_restore__restore_antibody_sequence"],
    ),
    "gwas_catalog": (
        "gwas_catalog", build_gwas_catalog_mcp_server,
        ["mcp__gwas_catalog__get_gwas_studies_for_variant"],
    ),
    "gibson_assembly": (
        "gibson_assembly", build_gibson_assembly_mcp_server,
        ["mcp__gibson_assembly__simulate_gibson_assembly"],
    ),
    "dnachisel_optimize": (
        "dnachisel_optimize", build_dnachisel_optimize_mcp_server,
        ["mcp__dnachisel_optimize__optimize_codon_usage"],
    ),
    "huggingface": ("huggingface", build_huggingface_mcp_server, ["mcp__huggingface__predict_masked_residue"]),
    "scikit_bio": ("scikit_bio", build_scikit_bio_mcp_server, ["mcp__scikit_bio__compute_diversity_metrics"]),
    "biopandas_structure": (
        "biopandas_structure", build_biopandas_structure_mcp_server,
        ["mcp__biopandas_structure__get_structure_composition"],
    ),
    "cobra_fba": (
        "cobra_fba", build_cobra_fba_mcp_server,
        ["mcp__cobra_fba__search_metabolic_models", "mcp__cobra_fba__run_flux_balance_analysis"],
    ),
    "vina_docking": ("vina_docking", build_vina_docking_mcp_server, ["mcp__vina_docking__dock_ligand"]),
    "lightdock_docking": (
        "lightdock_docking", build_lightdock_docking_mcp_server,
        ["mcp__lightdock_docking__dock_protein_protein"],
    ),
    "spyrmsd_pose": ("spyrmsd_pose", build_spyrmsd_pose_mcp_server, ["mcp__spyrmsd_pose__compute_pose_rmsd"]),
    "correlationplus_dynamics": (
        "correlationplus_dynamics", build_correlationplus_dynamics_mcp_server,
        ["mcp__correlationplus_dynamics__compute_residue_correlations"],
    ),
    "dssp_secondary_structure": (
        "dssp_secondary_structure", build_dssp_secondary_structure_mcp_server,
        ["mcp__dssp_secondary_structure__assign_secondary_structure"],
    ),
    "foldseek_search": ("foldseek_search", build_foldseek_search_mcp_server, ["mcp__foldseek_search__foldseek_search"]),
    "usalign_tmscore": ("usalign_tmscore", build_usalign_tmscore_mcp_server, ["mcp__usalign_tmscore__usalign_tmscore"]),
    "foldmason_align": ("foldmason_align", build_foldmason_align_mcp_server, ["mcp__foldmason_align__foldmason_align"]),
    "fpocket_detection": (
        "fpocket_detection", build_fpocket_detection_mcp_server,
        ["mcp__fpocket_detection__detect_binding_pockets"],
    ),
    "equilibrator_thermo": (
        "equilibrator_thermo", build_equilibrator_thermo_mcp_server,
        ["mcp__equilibrator_thermo__estimate_reaction_gibbs_energy"],
    ),
    "gene_set_enrichment": (
        "gene_set_enrichment", build_gene_set_enrichment_mcp_server,
        ["mcp__gene_set_enrichment__enrich_gene_set"],
    ),
    "pycombat_correction": (
        "pycombat_correction", build_pycombat_correction_mcp_server,
        ["mcp__pycombat_correction__correct_batch_effect"],
    ),
    "scanpy_clustering": (
        "scanpy_clustering", build_scanpy_clustering_mcp_server,
        ["mcp__scanpy_clustering__cluster_expression_matrix"],
    ),
    "hunflair_ner": (
        "hunflair_ner", build_hunflair_ner_mcp_server,
        ["mcp__hunflair_ner__extract_biomedical_entities"],
    ),
    "gprofiler_enrichment": (
        "gprofiler_enrichment", build_gprofiler_enrichment_mcp_server,
        ["mcp__gprofiler_enrichment__profile_gene_list"],
    ),
    "cluster_profiler_enrichment": (
        "cluster_profiler_enrichment", build_cluster_profiler_enrichment_mcp_server,
        ["mcp__cluster_profiler_enrichment__enrich_gene_ontology_clusterprofiler"],
    ),
    "tcga_clinical": (
        "tcga_clinical", build_tcga_clinical_mcp_server,
        ["mcp__tcga_clinical__get_tcga_clinical_data"],
    ),
    "recount3_search": (
        "recount3_search", build_recount3_search_mcp_server,
        ["mcp__recount3_search__search_recount3_studies"],
    ),
    "wgcna_modules": (
        "wgcna_modules", build_wgcna_modules_mcp_server,
        ["mcp__wgcna_modules__detect_coexpression_modules"],
    ),
    "mhcflurry_binding": (
        "mhcflurry_binding", build_mhcflurry_binding_mcp_server,
        ["mcp__mhcflurry_binding__predict_mhc_binding"],
    ),
    "msa": ("msa", build_msa_mcp_server, ["mcp__msa__align_sequences"]),
    "msprime": ("msprime", build_msprime_mcp_server, ["mcp__msprime__simulate_coalescent_diversity"]),
    "nrpcalc_design": (
        "nrpcalc_design", build_nrpcalc_design_mcp_server,
        ["mcp__nrpcalc_design__design_nonrepetitive_parts"],
    ),
    "phylogenetics": (
        "phylogenetics", build_phylogenetics_mcp_server,
        [
            "mcp__phylogenetics__build_phylogenetic_tree",
            "mcp__phylogenetics__analyze_tree",
            "mcp__phylogenetics__compute_tree_statistics",
        ],
    ),
    "fasttree_tree": ("fasttree_tree", build_fasttree_tree_mcp_server, ["mcp__fasttree_tree__build_fasttree"]),
    "orthofinder_groups": (
        "orthofinder_groups", build_orthofinder_groups_mcp_server,
        ["mcp__orthofinder_groups__find_orthogroups"],
    ),
    "paml_yn00": ("paml_yn00", build_paml_yn00_mcp_server, ["mcp__paml_yn00__estimate_dnds"]),
    "astral_pro_tree": (
        "astral_pro_tree", build_astral_pro_tree_mcp_server,
        ["mcp__astral_pro_tree__build_species_tree"],
    ),
    "plip_interactions": (
        "plip_interactions", build_plip_interactions_mcp_server,
        ["mcp__plip_interactions__profile_ligand_interactions"],
    ),
    "primer3": ("primer3", build_primer3_mcp_server, ["mcp__primer3__design_pcr_primers"]),
    "pyhmmer_search": ("pyhmmer_search", build_pyhmmer_search_mcp_server, ["mcp__pyhmmer_search__search_pfam_domain"]),
    "pyteomics_mass": (
        "pyteomics_mass", build_pyteomics_mass_mcp_server,
        ["mcp__pyteomics_mass__calculate_peptide_mass"],
    ),
    "mokapot_rescoring": ("mokapot_rescoring", build_mokapot_rescoring_mcp_server, ["mcp__mokapot_rescoring__rescore_psms"]),
    "soltrannet_solubility": (
        "soltrannet_solubility", build_soltrannet_solubility_mcp_server,
        ["mcp__soltrannet_solubility__predict_aqueous_solubility"],
    ),
    "sourmash_compare": (
        "sourmash_compare", build_sourmash_compare_mcp_server,
        ["mcp__sourmash_compare__compare_sequence_similarity"],
    ),
    "straindesign_intervention": (
        "straindesign_intervention", build_straindesign_intervention_mcp_server,
        ["mcp__straindesign_intervention__design_strain_intervention"],
    ),
    "virtual_screening": (
        "virtual_screening", build_virtual_screening_mcp_server,
        ["mcp__virtual_screening__batch_dock_ligands"],
    ),
    "experiment_uploads": (
        "experiment_uploads", build_experiment_uploads_mcp_server,
        [
            "mcp__experiment_uploads__list_uploaded_files",
            # Multi-stage research pipeline plan, ingestion stage: makes
            # ingested file/link content genuinely readable, not just listed.
            "mcp__experiment_uploads__read_ingested_content",
        ],
    ),
    "dada2_denoise": (
        "dada2_denoise", build_dada2_denoise_mcp_server,
        ["mcp__dada2_denoise__dada2_denoise_amplicons"],
    ),
    "seurat_analyze": (
        "seurat_analyze", build_seurat_analyze_mcp_server,
        ["mcp__seurat_analyze__seurat_analyze_scrna"],
    ),
    "soupx_correct": (
        "soupx_correct", build_soupx_correct_mcp_server,
        ["mcp__soupx_correct__soupx_correct_ambient_rna"],
    ),
    "monocle_pseudotime": (
        "monocle_pseudotime", build_monocle_pseudotime_mcp_server,
        ["mcp__monocle_pseudotime__monocle_pseudotime_trajectory"],
    ),
    "infercnv_analyze": (
        "infercnv_analyze", build_infercnv_analyze_mcp_server,
        ["mcp__infercnv_analyze__infercnv_detect_cnv"],
    ),
    "giotto_spatial": (
        "giotto_spatial", build_giotto_spatial_mcp_server,
        ["mcp__giotto_spatial__giotto_analyze_spatial"],
    ),
    "tximport_summarize": (
        "tximport_summarize", build_tximport_summarize_mcp_server,
        ["mcp__tximport_summarize__tximport_summarize_quants"],
    ),
    "sleuth_diffexp": (
        "sleuth_diffexp", build_sleuth_diffexp_mcp_server,
        ["mcp__sleuth_diffexp__sleuth_differential_expression"],
    ),
    # Multi-stage research pipeline plan section 3.5 -- the cross-experiment
    # Memory layer's read path. build_landscape_scan_roster (below) always
    # includes it regardless of ToolBinding, structurally; it can also be
    # bound to the main agent like any other tool source if seeded, which is
    # harmless -- recalling a prior finding is itself a grounded tool call.
    "memory_recall": (
        "memory_recall", build_memory_recall_mcp_server,
        ["mcp__memory_recall__recall_prior_findings"],
    ),
    # Web search (OpenSERP) + scraping (FireCrawl) -- replaced the Camofox browser.
    # app/web_services.py, docs/23-claude-code-obsidian.md.
    "web": ("web", build_web_mcp_server, WEB_ALLOWED_TOOLS),
    # GPU molecular dynamics on the LOQ (md_service/, app/md_client.py).
    "md": ("md", build_md_mcp_server, MD_ALLOWED_TOOLS),
}


@dataclass
class ToolRoster:
    mcp_servers: dict
    allowed_tools: list[str]
    tool_source_by_mcp_name: dict[str, "ToolSource"]  # mcp server name -> ToolSource row


async def build_tool_roster(db: AsyncSession, agent: Agent) -> ToolRoster:
    result = await db.execute(
        select(ToolSource)
        .join(ToolBinding, ToolBinding.tool_source_id == ToolSource.id)
        .where(ToolBinding.agent_id == agent.id)
    )
    tool_sources = result.scalars().all()

    mcp_servers: dict = {}
    allowed_tools: list[str] = []
    tool_source_by_mcp_name: dict[str, ToolSource] = {}

    for ts in tool_sources:
        entry = TOOL_BUILDERS.get(ts.name)
        if entry is None:
            continue  # tool_source exists but has no in-process builder yet -- skip, don't crash
        mcp_name, builder, tools = entry

        if ts.name in CREDENTIALED_BUILDERS:
            cred_result = await db.execute(
                select(Credential).where(
                    Credential.org_id == agent.org_id, Credential.tool_source_id == ts.id
                )
            )
            credential = cred_result.scalar_one_or_none()
            if credential is None:
                continue  # bound but no BYO credential configured yet -- inert, not broken
            mcp_servers[mcp_name] = builder(decrypt(credential.encrypted_value))
        else:
            mcp_servers[mcp_name] = builder()

        allowed_tools.extend(tools)
        tool_source_by_mcp_name[mcp_name] = ts

    return ToolRoster(
        mcp_servers=mcp_servers,
        allowed_tools=allowed_tools,
        tool_source_by_mcp_name=tool_source_by_mcp_name,
    )


# Multi-stage research pipeline plan section 2 -- explicit allowlist for the
# Landscape Scan stage (app/landscape_scan.py): every structured lookup/
# association tool source appropriate for *surveying* current knowledge,
# never a simulation/prediction/compute-on-user-data tool (docking, FBA,
# phylogenetics, MSA, ...) -- those belong to Execute, not to surveying
# what's already known. "string" (not "string_db" -- confirmed against this
# file's own TOOL_BUILDERS key) is STRING-DB's protein-interaction tool.
# literature_discovery is deliberately absent here -- handled separately in
# build_landscape_scan_roster, scoped to discover_papers only, never
# download_paper/check_scihub_availability/read_paper (docs/19-research-
# publication-readiness.md: anything feeding a benchmark/publication path
# stays OA-only).
LANDSCAPE_SCAN_TOOL_NAMES: set[str] = {
    "pubmed", "open_targets", "chembl", "uniprot", "ensembl", "clinvar", "gnomad",
    "ontologies", "hpo", "kegg", "reactome", "string", "omnipath_interactions",
    "clinicaltrials", "dailymed", "pdb", "alphafold", "gwas_catalog", "cbioportal_mutations",
}


async def build_landscape_scan_roster(db: AsyncSession, agent: Agent) -> ToolRoster:
    """Built directly from LANDSCAPE_SCAN_TOOL_NAMES rather than the calling
    agent's own ToolBinding rows -- the restriction (and inclusion) is
    structural, not a database binding someone could accidentally widen or
    narrow. A ToolSource row must still exist for each name (created by
    scripts/seed_dev_data.py) so a real ToolCall row can reference it; a
    name with no matching row or TOOL_BUILDERS entry is silently skipped,
    same "inert, not broken" precedent as build_tool_roster."""
    mcp_servers: dict = {}
    allowed_tools: list[str] = []
    tool_source_by_mcp_name: dict[str, ToolSource] = {}

    result = await db.execute(select(ToolSource).where(ToolSource.name.in_(LANDSCAPE_SCAN_TOOL_NAMES)))
    tool_sources_by_name = {ts.name: ts for ts in result.scalars().all()}

    for name in LANDSCAPE_SCAN_TOOL_NAMES:
        entry = TOOL_BUILDERS.get(name)
        ts = tool_sources_by_name.get(name)
        if entry is None or ts is None:
            continue
        mcp_name, builder, tools = entry
        if name in CREDENTIALED_BUILDERS:
            cred_result = await db.execute(
                select(Credential).where(Credential.org_id == agent.org_id, Credential.tool_source_id == ts.id)
            )
            credential = cred_result.scalar_one_or_none()
            if credential is None:
                continue
            mcp_servers[mcp_name] = builder(decrypt(credential.encrypted_value))
        else:
            mcp_servers[mcp_name] = builder()
        allowed_tools.extend(tools)
        tool_source_by_mcp_name[mcp_name] = ts

    # literature_discovery, scoped to discover_papers only -- never
    # download_paper/check_scihub_availability/read_paper.
    lit_entry = TOOL_BUILDERS.get("literature_discovery")
    lit_ts = (
        await db.execute(select(ToolSource).where(ToolSource.name == "literature_discovery"))
    ).scalar_one_or_none()
    if lit_entry is not None and lit_ts is not None:
        mcp_name, builder, _all_tools = lit_entry
        mcp_servers[mcp_name] = builder()
        allowed_tools.append("mcp__literature_discovery__discover_papers")
        tool_source_by_mcp_name[mcp_name] = lit_ts

    # recall_prior_findings -- the cross-experiment Memory layer's read path.
    memory_entry = TOOL_BUILDERS.get("memory_recall")
    memory_ts = (await db.execute(select(ToolSource).where(ToolSource.name == "memory_recall"))).scalar_one_or_none()
    if memory_entry is not None and memory_ts is not None:
        mcp_name, builder, tools = memory_entry
        mcp_servers[mcp_name] = builder()
        allowed_tools.extend(tools)
        tool_source_by_mcp_name[mcp_name] = memory_ts

    return ToolRoster(
        mcp_servers=mcp_servers, allowed_tools=allowed_tools, tool_source_by_mcp_name=tool_source_by_mcp_name,
    )
