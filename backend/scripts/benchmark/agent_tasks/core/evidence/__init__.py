"""Declared evidence: requirements, providers, observation records and their manifest.

The four interfaces the S3 hand-off names:

- resolve requirements: ``resolve_evidence`` gives an ``EvidencePlan`` or
  raises ``EvidenceResolutionError`` before any arm is assembled;
- collect receipts: ``runtime.collector.ObservationCollector`` writes
  ``ObservationRecord`` lines and the manifest in the trial worker;
- build the seal manifest: ``restamp_manifest`` after redaction, and
  ``MANIFEST_PATH`` among the sealed files; ``verify_manifest`` checks members;
- read offline: ``open_evidence`` gives an ``EvidenceReader`` whose views say
  whether evidence is available, unobserved or not requested.

The package imports neither the Gateway nor the harness nor a model SDK.
"""

from .compaction import (
    SUMMARY_RESULT,
    SUMMARY_TEXT,
    CompactionPass,
    CompactionReconciliation,
    CompactionSources,
    compaction_sources,
    event_ownership_problems,
    reconcile_compactions,
)
from .contract import (
    EVIDENCE_NOUNS,
    NATIVE_EVIDENCE,
    OBSERVED_EVIDENCE,
    EvidenceRequirement,
    ProviderDescriptor,
    canonical_sha256,
    evidence_noun,
    native_providers,
    parse_evidence_id,
)
from .manifest import MANIFEST_PATH, OBSERVATIONS_DIR, ManifestEntry, ObservationManifest, read_manifest, restamp_manifest, verify_manifest
from .reader import EvidenceAccessError, EvidenceIntegrityError, EvidenceReader, EvidenceView, open_evidence
from .records import CallIdentity, CompactionFacts, ContextBudgetFacts, EventIdentity, ModelRequestFacts, ObservationRecord, TrialIdentity, identity_kind, model_request_facts, system_digest
from .resolve import (
    EvidencePlan,
    EvidenceResolutionError,
    LoadedObserver,
    ResolutionProblem,
    ResolvedEvidence,
    check_loaded_observers,
    evidence_plan_from,
    resolve_evidence,
)

__all__ = [
    "EVIDENCE_NOUNS",
    "MANIFEST_PATH",
    "NATIVE_EVIDENCE",
    "OBSERVATIONS_DIR",
    "OBSERVED_EVIDENCE",
    "SUMMARY_RESULT",
    "SUMMARY_TEXT",
    "CallIdentity",
    "CompactionFacts",
    "CompactionPass",
    "CompactionReconciliation",
    "CompactionSources",
    "ContextBudgetFacts",
    "EvidenceAccessError",
    "EvidenceIntegrityError",
    "EventIdentity",
    "EvidencePlan",
    "EvidenceReader",
    "EvidenceRequirement",
    "EvidenceResolutionError",
    "EvidenceView",
    "LoadedObserver",
    "ManifestEntry",
    "ModelRequestFacts",
    "ObservationManifest",
    "ObservationRecord",
    "ProviderDescriptor",
    "ResolutionProblem",
    "ResolvedEvidence",
    "TrialIdentity",
    "canonical_sha256",
    "check_loaded_observers",
    "compaction_sources",
    "event_ownership_problems",
    "evidence_noun",
    "evidence_plan_from",
    "identity_kind",
    "model_request_facts",
    "native_providers",
    "open_evidence",
    "parse_evidence_id",
    "read_manifest",
    "reconcile_compactions",
    "resolve_evidence",
    "restamp_manifest",
    "system_digest",
    "verify_manifest",
]
