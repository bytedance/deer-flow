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

from .contract import (
    NATIVE_EVIDENCE,
    OBSERVED_EVIDENCE,
    EvidenceRequirement,
    ProviderDescriptor,
    canonical_sha256,
    native_providers,
    parse_evidence_id,
)
from .manifest import MANIFEST_PATH, OBSERVATIONS_DIR, ManifestEntry, ObservationManifest, read_manifest, restamp_manifest, verify_manifest
from .reader import EvidenceAccessError, EvidenceIntegrityError, EvidenceReader, EvidenceView, open_evidence
from .records import CallIdentity, ContextBudgetFacts, ModelRequestFacts, ObservationRecord, TrialIdentity, model_request_facts, system_digest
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
    "MANIFEST_PATH",
    "NATIVE_EVIDENCE",
    "OBSERVATIONS_DIR",
    "OBSERVED_EVIDENCE",
    "CallIdentity",
    "ContextBudgetFacts",
    "EvidenceAccessError",
    "EvidenceIntegrityError",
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
    "evidence_plan_from",
    "model_request_facts",
    "native_providers",
    "open_evidence",
    "parse_evidence_id",
    "read_manifest",
    "resolve_evidence",
    "restamp_manifest",
    "system_digest",
    "verify_manifest",
]
