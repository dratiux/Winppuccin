#!/usr/bin/env python3
"""Winppuccin provenance registry validator and inventory generator.

Commands:
  validate    Validate provenance/registry.json and inventory.json.
  generate    (Re)generate provenance/inventory.json from the frozen baseline
              Git tree.  --check compares byte-for-byte instead of writing.
  self-test   Run the embedded R1-R5 fixture/control suite in memory.

Exit codes: 0 pass; 1 parse/schema/validation/drift/self-test failure;
2 usage/IO/git failures and generate-time failures that prevent generation.
Standard library only; no network; Git is invoked with argv arrays only
(never a shell).  Diagnostics are one per line, sorted, deterministic.
"""
import argparse
import collections
import contextlib
import io
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

SCHEMA_VERSION = 1
METHOD = "git-ls-tree-v1"
PYTHON_FLOOR = (3, 12)

HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
RECORD_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
URL_RE = re.compile(r"^https://[^\s]+$")

EVIDENCE_KINDS = {
    "owner-decision", "authorship-attestation", "licence-text",
    "permission-evidence", "attribution-text", "upstream-source",
    "file-inspection",
}
OBSERVATION_KINDS = {
    "no-licence-identified", "observed-copyright-holder",
    "observed-licence-string", "byte-identical-to", "authorship-indicator",
}
# Observation kinds that may legitimately identify origin (R4/R5).
ORIGIN_OBSERVATION_KINDS = OBSERVATION_KINDS - {"no-licence-identified"}
RETENTIONS = {"retain", "remove", "none-deferred"}
BUNDLINGS = {"bundle", "link", "hold", "credits-only", "none-deferred"}
PERMISSIONS = {"verified", "restricted", "unknown"}
COMPLIANCES = {"satisfied", "open", "not-applicable", "unknown"}
EQUIVALENCES = {"equivalent", "unmatched", "unknown", "not-applicable"}
LAYER_STATUSES = {"complete", "incomplete"}
OPERATION_KINDS = {
    "bundle-distribution", "link-publication", "credits-display",
    "retain-in-tree", "remove-from-tree",
}
IA_STATES = {"approved", "deferred", "not-approved"}
PIN_KINDS = {
    "commit-pinned-source", "version-pinned-release",
    "exact-artefact-url", "mutable-canonical-url",
}
RELATIONSHIP_TYPES = {
    "port-of", "recoloured-from", "palette-of", "depicts", "evidence-for",
}
AGGREGATING_KINDS = {"bundled-component", "embedded-component", "container-member"}
DERIVED_KEYS = {"aggPermission", "aggCompliance", "eligibility", "reasonCode", "computedPresence"}

EVIDENCE_KEYS = {"refId", "evidenceKind", "locator", "pinnedCommit", "holderString", "scopedArtefact", "observation"}
OBSERVATION_KEYS = {"kind", "value", "artefact"}
COMPONENT_BASE_KEYS = {
    "componentId", "layerKind", "pathPattern", "containerPathPattern", "memberLabel",
    "originState", "originRefId", "licenceRefId", "licenceInspectionRefId", "permissionRefId",
}
COMPONENT_AGGREGATE_KEYS = {"equivalenceState", "permissionState", "complianceState"}
COMPONENT_ALL_KEYS = COMPONENT_BASE_KEYS | COMPONENT_AGGREGATE_KEYS | {"presenceState"}
OPERATION_KEYS = {
    "operationKind", "authorizationState", "artefactHashOrPin",
    "approver", "date", "refId", "implementationState",
}
FAMILY_KEYS = {
    "recordId", "recordKind", "scope", "paths", "presenceState",
    "retentionDecision", "retentionRefId", "bundlingDecision", "bundlingRefId",
    "intendedUse", "layerInventoryStatus", "components", "operations",
    "attribution", "evidenceRefs", "promotionHistory", "testOnly",
}
CANDIDATE_KEYS = {
    "recordId", "recordKind", "scope", "canonicalUrl", "pinKind", "pinValue",
    "layerInventoryStatus", "components", "attribution", "evidenceRefs", "testOnly",
}
RECORD_ALL_KEYS = FAMILY_KEYS | CANDIDATE_KEYS
RELATIONSHIP_KEYS = {"relationshipId", "type", "fromRecordId", "toRecordId", "refId"}
REGISTRY_KEYS = {"schemaVersion", "baselineCommit", "exclusions", "evidence", "families", "candidates", "relationships"}
INVENTORY_KEYS = {"baselineCommit", "method", "exclusions", "files"}
INVENTORY_ENTRY_KEYS = {"path", "blobId", "size", "contentSha256", "familyId", "duplicateGroup"}


class UsageError(Exception):
    """Raised for IO/git failures that map to exit code 2."""


def add_diag(diags, code, path, field, message):
    diags.append((code, path, field, message))


def sorted_diag_lines(diags):
    return [f"{code} {path} {field} {msg}" for code, path, field, msg in sorted(set(diags))]


def is_nonempty_str(value):
    return isinstance(value, str) and value != ""


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def enum_ok(value, allowed):
    return isinstance(value, str) and value in allowed


def is_hex40(value):
    return isinstance(value, str) and bool(HEX40.match(value))


# --- path patterns -----------------------------------------------------------

def pattern_syntax_ok(pattern):
    if not is_nonempty_str(pattern) or "\\" in pattern:
        return False
    if any(ch in pattern for ch in "*?["):
        return False
    body = pattern[:-1] if pattern.endswith("/") else pattern
    if not body or body.startswith("/") or "//" in pattern:
        return False
    return all(seg not in ("", ".", "..") for seg in body.split("/"))


def pattern_is_dir(pattern):
    return pattern.endswith("/")


def pattern_matches(pattern, path):
    if pattern_is_dir(pattern):
        return path.startswith(pattern)
    return path == pattern


def patterns_overlap(first, second):
    if first == second:
        return True
    if pattern_is_dir(first) and pattern_matches(first, second.rstrip("/")):
        return True
    if pattern_is_dir(second) and pattern_matches(second, first.rstrip("/")):
        return True
    return False


def pattern_within_family(pattern, family_patterns):
    """True iff every path `pattern` could match lies under a family pattern."""
    if pattern_is_dir(pattern):
        return any(
            pattern_is_dir(fam) and (pattern == fam or pattern.startswith(fam))
            for fam in family_patterns
        )
    return any(pattern_matches(fam, pattern) for fam in family_patterns)


def classify_path(path, families):
    """Return (family_id_or_None, diag_code_or_None) for one path."""
    hits = [fid for fid, pats in families if any(pattern_matches(p, path) for p in pats)]
    if not hits:
        return None, "COV-UNMATCHED"
    if len(hits) > 1:
        return None, "COV-AMBIGUOUS"
    return hits[0], None


def coverage_diags(head_paths, covered_paths, exclusions):
    diags = []
    covered = set(covered_paths) | set(exclusions)
    for path in head_paths:
        if path not in covered:
            add_diag(diags, "COV-UNCOVERED-HEAD-FILE", path, "path", "HEAD file not in baseline inventory or exact exclusions")
    return diags


# --- canonical JSON / strict parsing -----------------------------------------

def canonical_bytes(obj):
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def inventory_matches(generated, raw_bytes):
    return canonical_bytes(generated) == raw_bytes


def _no_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key: {key}")
        obj[key] = value
    return obj


def parse_strict_json(raw_bytes, label):
    text = raw_bytes.decode("utf-8")  # raises UnicodeDecodeError on bad bytes
    if text.startswith("\ufeff"):
        raise ValueError("BOM not allowed")
    return json.loads(text, object_pairs_hook=_no_duplicate_keys)


# --- evidence validation -------------------------------------------------------

def validate_observation(obs, ev_kind, path, diags):
    if ev_kind != "file-inspection":
        if obs is not None:
            add_diag(diags, "VAL-OBSERVATION-KIND-MISMATCH", path, "observation", "observation only on file-inspection")
        return
    if not isinstance(obs, dict):
        add_diag(diags, "VAL-OBSERVATION-INVALID", path, "observation", "file-inspection requires observation object")
        return
    if set(obs) != OBSERVATION_KEYS:
        add_diag(diags, "VAL-OBSERVATION-INVALID", path, "observation", "observation keys must be exactly kind/value/artefact")
        return
    kind, value, artefact = obs["kind"], obs["value"], obs["artefact"]
    if kind not in OBSERVATION_KINDS:
        add_diag(diags, "VAL-OBSERVATION-INVALID", path, "observation.kind", "unknown observation kind")
        return
    if kind == "no-licence-identified":
        if value is not None:
            add_diag(diags, "VAL-OBSERVATION-INVALID", path, "observation.value", "no-licence-identified requires value null")
    elif not is_nonempty_str(value):
        add_diag(diags, "VAL-OBSERVATION-INVALID", path, "observation.value", "observation value required non-empty")
    if not is_nonempty_str(artefact):
        add_diag(diags, "VAL-OBSERVATION-INVALID", path, "observation.artefact", "observation artefact required non-empty")


def validate_evidence_record(ev, path, diags):
    if not isinstance(ev, dict):
        add_diag(diags, "SCHEMA-TYPE", path, "", "evidence record must be object")
        return
    unknown = set(ev) - EVIDENCE_KEYS
    for key in sorted(unknown):
        add_diag(diags, "SCHEMA-UNKNOWN-KEY", path, key, "unknown evidence key")
    for key in sorted(EVIDENCE_KEYS - set(ev)):
        add_diag(diags, "SCHEMA-MISSING-FIELD", path, key, "required evidence key absent")
    if unknown or EVIDENCE_KEYS - set(ev):
        return
    if not is_nonempty_str(ev["refId"]):
        add_diag(diags, "SCHEMA-TYPE", path, "refId", "refId must be non-empty string")
    if ev["evidenceKind"] not in EVIDENCE_KINDS:
        add_diag(diags, "SCHEMA-ENUM", path, "evidenceKind", "unknown evidence kind")
        return
    if not is_nonempty_str(ev["locator"]):
        add_diag(diags, "SCHEMA-TYPE", path, "locator", "locator must be non-empty string")
    kind = ev["evidenceKind"]
    if ev["pinnedCommit"] is not None:
        if kind in {"owner-decision", "authorship-attestation", "attribution-text", "file-inspection"} or not is_hex40(ev["pinnedCommit"]):
            add_diag(diags, "VAL-EVIDENCE-FIELD-MISMATCH", path, "pinnedCommit", "pinnedCommit not permitted here")
    if ev["holderString"] is not None:
        if kind not in {"licence-text", "attribution-text"} or not is_nonempty_str(ev["holderString"]):
            add_diag(diags, "VAL-EVIDENCE-FIELD-MISMATCH", path, "holderString", "holderString only on licence-text/attribution-text")
    if kind == "permission-evidence":
        if not is_nonempty_str(ev["scopedArtefact"]):
            add_diag(diags, "VAL-EVIDENCE-FIELD-MISMATCH", path, "scopedArtefact", "permission-evidence requires scopedArtefact")
    elif ev["scopedArtefact"] is not None:
        add_diag(diags, "VAL-EVIDENCE-FIELD-MISMATCH", path, "scopedArtefact", "scopedArtefact only on permission-evidence")
    validate_observation(ev["observation"], kind, path, diags)


def observation_contradiction_diags(evidence_records):
    diags = []
    holders = {}
    kinds_by_artefact = {}
    for ev in evidence_records:
        if not isinstance(ev, dict) or ev.get("evidenceKind") != "file-inspection":
            continue
        obs = ev.get("observation")
        if not isinstance(obs, dict):
            continue
        artefact, kind = obs.get("artefact"), obs.get("kind")
        if not isinstance(artefact, str) or not isinstance(kind, str):
            continue
        kinds_by_artefact.setdefault(artefact, set()).add(kind)
        if kind == "observed-copyright-holder" and isinstance(obs.get("value"), str):
            holders.setdefault(artefact, set()).add(obs.get("value"))
    for artefact, values in holders.items():
        if len(values) > 1:
            add_diag(diags, "VAL-OBSERVATION-CONTRADICTION", str(artefact), "observation", "conflicting observed copyright holders")
    for artefact, kinds in kinds_by_artefact.items():
        if "no-licence-identified" in kinds and "observed-licence-string" in kinds:
            add_diag(diags, "VAL-OBSERVATION-CONTRADICTION", str(artefact), "observation", "licence both absent and observed")
    return diags


def validate_evidence_set(evidence_records):
    diags = []
    seen = set()
    for index, ev in enumerate(evidence_records):
        path = f"evidence[{index}]"
        try:
            validate_evidence_record(ev, path, diags)
        except (KeyError, TypeError, AttributeError, IndexError, ValueError, RecursionError) as exc:
            add_diag(diags, "SCHEMA-TYPE", path, "", f"malformed evidence structure ({type(exc).__name__})")
        ref = ev.get("refId") if isinstance(ev, dict) else None
        if is_nonempty_str(ref):
            if ref in seen:
                add_diag(diags, "VAL-DUPLICATE-ID", path, "refId", "duplicate evidence refId")
            seen.add(ref)
    diags.extend(observation_contradiction_diags(evidence_records))
    return diags


# --- component validation ------------------------------------------------------

def inspected_artefact(comp):
    if comp.get("layerKind") == "container-member":
        return comp.get("containerPathPattern")
    return comp.get("pathPattern")


def validate_component_shape(comp, path, diags):
    if not isinstance(comp, dict):
        add_diag(diags, "SCHEMA-TYPE", path, "", "component must be object")
        return
    for key in sorted(set(comp) & DERIVED_KEYS):
        add_diag(diags, "VAL-STORED-DERIVED", path, key, "derived field must not be stored")
    for key in sorted(set(comp) - COMPONENT_ALL_KEYS - DERIVED_KEYS):
        add_diag(diags, "SCHEMA-UNKNOWN-KEY", path, key, "unknown component key")
    kind = comp.get("layerKind")
    if not enum_ok(kind, AGGREGATING_KINDS | {"palette-colour"}):
        add_diag(diags, "SCHEMA-ENUM", path, "layerKind", "unknown layerKind")
        return
    required = set(COMPONENT_BASE_KEYS)
    forbidden = set()
    if kind in AGGREGATING_KINDS:
        required |= COMPONENT_AGGREGATE_KEYS
        if kind == "container-member":
            required.add("presenceState")
        else:
            forbidden.add("presenceState")
    else:
        forbidden |= COMPONENT_AGGREGATE_KEYS | {"presenceState"}
    for key in sorted(required - set(comp)):
        add_diag(diags, "SCHEMA-MISSING-FIELD", path, key, "required component key absent")
    for key in sorted(forbidden & set(comp)):
        add_diag(diags, "SCHEMA-FORBIDDEN-FIELD", path, key, "field forbidden for this layerKind")
    if required - set(comp) or (set(comp) - COMPONENT_ALL_KEYS):
        return
    if not is_nonempty_str(comp["componentId"]):
        add_diag(diags, "SCHEMA-TYPE", path, "componentId", "componentId must be non-empty string")
    # path / container / member shape
    if kind == "container-member":
        if comp["pathPattern"] is not None:
            add_diag(diags, "VAL-COMPONENT-SHAPE", path, "pathPattern", "container-member pathPattern must be null")
        if not is_nonempty_str(comp["containerPathPattern"]) or pattern_is_dir(str(comp["containerPathPattern"])) or not pattern_syntax_ok(str(comp["containerPathPattern"])):
            add_diag(diags, "VAL-COMPONENT-SHAPE", path, "containerPathPattern", "containerPathPattern must be exact path")
        if not is_nonempty_str(comp["memberLabel"]):
            add_diag(diags, "VAL-COMPONENT-SHAPE", path, "memberLabel", "memberLabel required non-empty")
    else:
        if not is_nonempty_str(comp["pathPattern"]) or not pattern_syntax_ok(str(comp["pathPattern"])):
            add_diag(diags, "VAL-COMPONENT-SHAPE", path, "pathPattern", "pathPattern must be valid pattern")
        if comp["containerPathPattern"] is not None:
            add_diag(diags, "VAL-COMPONENT-SHAPE", path, "containerPathPattern", "non-container-member containerPathPattern must be null")
        if comp["memberLabel"] is not None:
            add_diag(diags, "VAL-COMPONENT-SHAPE", path, "memberLabel", "non-container-member memberLabel must be null")
    validate_component_ref_fields(comp, path, diags)


def validate_component_ref_fields(comp, path, diags):
    if not enum_ok(comp.get("originState"), {"established", "unknown"}):
        add_diag(diags, "SCHEMA-ENUM", path, "originState", "originState must be established/unknown")
    else:
        established = comp["originState"] == "established"
        ref = comp["originRefId"]
        if established and not is_nonempty_str(ref):
            add_diag(diags, "SCHEMA-MISSING-FIELD", path, "originRefId", "established origin requires originRefId")
        if not established and ref is not None:
            add_diag(diags, "VAL-ORIGIN-STATE-MISMATCH", path, "originRefId", "unknown origin requires originRefId null")
    for slot in ("originRefId", "licenceRefId", "licenceInspectionRefId", "permissionRefId"):
        if comp[slot] is not None and not is_nonempty_str(comp[slot]):
            add_diag(diags, "SCHEMA-TYPE", path, slot, "reference must be string or null")
    if comp["layerKind"] in AGGREGATING_KINDS:
        for field, allowed in (("equivalenceState", EQUIVALENCES), ("permissionState", PERMISSIONS), ("complianceState", COMPLIANCES)):
            if not enum_ok(comp[field], allowed):
                add_diag(diags, "SCHEMA-ENUM", path, field, "value outside closed enum")
        if comp["layerKind"] == "container-member" and not enum_ok(comp["presenceState"], {"present", "absent", "unknown"}):
            add_diag(diags, "SCHEMA-ENUM", path, "presenceState", "value outside closed enum")
        apply_licence_permission_rules(comp, path, diags)


def apply_licence_permission_rules(comp, path, diags):
    permission = comp["permissionState"]
    licence, inspection, permission_ref = comp["licenceRefId"], comp["licenceInspectionRefId"], comp["permissionRefId"]
    if permission in {"verified", "restricted"}:
        if not is_nonempty_str(licence):
            add_diag(diags, "VAL-LICENCE-REF-REQUIRED", path, "licenceRefId", "verified/restricted requires licenceRefId")
        if not is_nonempty_str(permission_ref):
            add_diag(diags, "VAL-PERMISSION-REF-REQUIRED", path, "permissionRefId", "verified/restricted requires permissionRefId")
    elif permission == "unknown" and permission_ref is not None:
        add_diag(diags, "VAL-PERMISSION-REF-FORBIDDEN", path, "permissionRefId", "unknown permission requires permissionRefId null")
    if licence is None:
        if not is_nonempty_str(inspection):
            add_diag(diags, "VAL-LICENCE-INSPECTION-REQUIRED", path, "licenceInspectionRefId", "licence null requires licenceInspectionRefId")
    elif inspection is not None:
        add_diag(diags, "VAL-LICENCE-INSPECTION-FORBIDDEN", path, "licenceInspectionRefId", "licenceInspectionRefId must be null when licenceRefId non-null")


def validate_palette_ref_fields(comp, path, diags):
    if not is_nonempty_str(comp["licenceRefId"]):
        add_diag(diags, "VAL-LICENCE-REF-REQUIRED", path, "licenceRefId", "palette-colour requires licenceRefId")
    if comp["permissionRefId"] is not None:
        add_diag(diags, "VAL-PERMISSION-REF-FORBIDDEN", path, "permissionRefId", "palette-colour permissionRefId must be null")
    if comp["licenceInspectionRefId"] is not None:
        add_diag(diags, "VAL-LICENCE-INSPECTION-FORBIDDEN", path, "licenceInspectionRefId", "palette-colour licenceInspectionRefId must be null")


def check_slot_ref(comp, slot, allowed_kinds, evidence_by_ref, path, diags, record_artefact):
    ref = comp.get(slot)
    if not is_nonempty_str(ref):
        return
    ev = evidence_by_ref.get(ref)
    if ev is None:
        add_diag(diags, "REF-DANGLING", path, slot, "unresolved reference")
        return
    if ev.get("evidenceKind") not in allowed_kinds:
        add_diag(diags, "REF-TYPE-MISMATCH", path, slot, "evidence kind not permitted in this slot")
        return
    if slot == "originRefId" and ev["evidenceKind"] == "file-inspection":
        obs_raw = ev.get("observation")
        obs = obs_raw if isinstance(obs_raw, dict) else {}
        if obs.get("kind") not in ORIGIN_OBSERVATION_KINDS:
            add_diag(diags, "VAL-ORIGIN-EVIDENCE-INAPPROPRIATE", path, slot, "no-licence observation cannot establish origin")
    if slot == "permissionRefId" and ev.get("scopedArtefact") != record_artefact:
        add_diag(diags, "VAL-PERMISSION-SCOPE", path, slot, "permission evidence scoped to a different artefact")
    if slot == "licenceInspectionRefId":
        obs_raw = ev.get("observation")
        obs = obs_raw if isinstance(obs_raw, dict) else {}
        if obs.get("kind") != "no-licence-identified":
            add_diag(diags, "VAL-LICENCE-INSPECTION-KIND", path, slot, "licence inspection must be no-licence-identified")
        elif obs.get("artefact") != inspected_artefact(comp):
            add_diag(diags, "VAL-LICENCE-INSPECTION-ARTEFACT", path, slot, "inspection artefact mismatch")


def validate_component_refs(comp, evidence_by_ref, path, diags, record_artefact):
    check_slot_ref(comp, "originRefId", {"authorship-attestation", "upstream-source", "file-inspection"}, evidence_by_ref, path, diags, record_artefact)
    check_slot_ref(comp, "licenceRefId", {"licence-text"}, evidence_by_ref, path, diags, record_artefact)
    check_slot_ref(comp, "permissionRefId", {"permission-evidence"}, evidence_by_ref, path, diags, record_artefact)
    check_slot_ref(comp, "licenceInspectionRefId", {"file-inspection"}, evidence_by_ref, path, diags, record_artefact)


# --- operations ------------------------------------------------------------------

def mandatory_operations(record):
    mandatory = []
    bundling = record.get("bundlingDecision")
    if bundling == "bundle":
        mandatory.append("bundle-distribution")
    elif bundling == "link":
        mandatory.append("link-publication")
    elif bundling == "credits-only":
        mandatory.append("credits-display")
    retention = record.get("retentionDecision")
    if retention == "retain":
        mandatory.append("retain-in-tree")
    elif retention == "remove":
        mandatory.append("remove-from-tree")
    return mandatory


def operation_state(record, kind):
    for op in record.get("operations", []) if isinstance(record.get("operations"), list) else []:
        if isinstance(op, dict) and op.get("operationKind") == kind:
            return op.get("authorizationState")
    return None


def operational_report(record):
    report = {}
    for kind in mandatory_operations(record):
        state = operation_state(record, kind)
        report[kind] = {"approved": "authorized", "deferred": "blocked-pending", "not-approved": "denied"}.get(state, "missing")
    return report


def validate_operations(record, path, diags, record_artefact, evidence_by_ref):
    ops = record.get("operations")
    if not isinstance(ops, list):
        add_diag(diags, "SCHEMA-TYPE", path, "operations", "operations must be a list")
        return
    seen_keys = set()
    for index, op in enumerate(ops):
        op_path = f"{path}.operations[{index}]"
        if not isinstance(op, dict):
            add_diag(diags, "SCHEMA-TYPE", op_path, "", "operation must be object")
            continue
        if set(op) != OPERATION_KEYS:
            for key in sorted(set(op) - OPERATION_KEYS):
                add_diag(diags, "SCHEMA-UNKNOWN-KEY", op_path, key, "unknown operation key")
            for key in sorted(OPERATION_KEYS - set(op)):
                add_diag(diags, "SCHEMA-MISSING-FIELD", op_path, key, "required operation key absent")
            continue
        kind = op["operationKind"]
        if not enum_ok(kind, OPERATION_KINDS):
            add_diag(diags, "SCHEMA-ENUM", op_path, "operationKind", "unknown operation kind")
            continue
        if not enum_ok(op["authorizationState"], IA_STATES):
            add_diag(diags, "SCHEMA-ENUM", op_path, "authorizationState", "unknown authorization state")
        if not enum_ok(op["implementationState"], {"not-implemented", "implemented"}):
            add_diag(diags, "SCHEMA-ENUM", op_path, "implementationState", "unknown implementation state")
        artefact_value = op["artefactHashOrPin"]
        if not is_nonempty_str(artefact_value):
            add_diag(diags, "SCHEMA-TYPE", op_path, "artefactHashOrPin", "artefactHashOrPin required")
        else:
            key = (kind, artefact_value)
            if key in seen_keys:
                add_diag(diags, "VAL-DUPLICATE-IA", op_path, "operationKind", "duplicate operation authorization")
            seen_keys.add(key)
            if not is_nonempty_str(record_artefact):
                add_diag(diags, "VAL-IA-SCOPE", op_path, "artefactHashOrPin", "required artefact identity absent")
            elif artefact_value != record_artefact:
                add_diag(diags, "VAL-IA-SCOPE", op_path, "artefactHashOrPin", "operation scoped to a different artefact")
        validate_ia_fields(op, op_path, diags)
        validate_decision_ref(op.get("refId"), evidence_by_ref, op_path, "refId", diags)
    present = {op.get("operationKind") for op in ops if isinstance(op, dict)}
    for kind in mandatory_operations(record):
        if kind not in present:
            add_diag(diags, "VAL-IA-MISSING", path, "operations", f"mandatory operation absent: {kind}")
    for kind in sorted(str(k) for k in present if k not in mandatory_operations(record)):
        add_diag(diags, "VAL-IA-UNEXPECTED", path, "operations", f"unexpected operation record: {kind}")


def validate_ia_fields(op, path, diags):
    approved = op["authorizationState"] == "approved"
    approver, date_value = op["approver"], op["date"]
    if approved:
        valid_date = isinstance(date_value, str) and bool(DATE_RE.match(date_value))
        if valid_date:
            try:
                date.fromisoformat(date_value)
            except ValueError:
                valid_date = False
        if not is_nonempty_str(approver) or not valid_date:
            add_diag(diags, "VAL-IA-FIELD", path, "approver/date", "approved requires approver and ISO date")
    elif approver is not None or date_value is not None:
        add_diag(diags, "VAL-IA-FIELD", path, "approver/date", "approver/date only when approved")


def validate_decision_ref(ref, evidence_by_ref, path, field, diags):
    if not is_nonempty_str(ref):
        add_diag(diags, "SCHEMA-MISSING-FIELD", path, field, "decision reference required")
        return
    ev = evidence_by_ref.get(ref)
    if ev is None:
        add_diag(diags, "REF-DANGLING", path, field, "unresolved reference")
    elif ev.get("evidenceKind") != "owner-decision":
        add_diag(diags, "REF-TYPE-MISMATCH", path, field, "decision slot requires owner-decision evidence")


# --- record validation -----------------------------------------------------------

def validate_attribution(attribution, path, diags, evidence_by_ref):
    if not isinstance(attribution, dict) or set(attribution) != {"statementRefId"}:
        add_diag(diags, "SCHEMA-TYPE", path, "attribution", "attribution must be {statementRefId}")
        return
    ref = attribution["statementRefId"]
    if ref is None:
        return
    if not is_nonempty_str(ref):
        add_diag(diags, "SCHEMA-TYPE", path, "statementRefId", "statementRefId must be string or null")
        return
    ev = evidence_by_ref.get(ref)
    if ev is None:
        add_diag(diags, "REF-DANGLING", path, "statementRefId", "unresolved reference")
    elif ev.get("evidenceKind") != "attribution-text":
        add_diag(diags, "REF-TYPE-MISMATCH", path, "statementRefId", "attribution slot requires attribution-text")


def validate_ref_pair(decision, ref, path, field_ref, allowed, diags, evidence_by_ref):
    if decision == "none-deferred":
        if ref is not None:
            add_diag(diags, "SCHEMA-FORBIDDEN-FIELD", path, field_ref, "none-deferred ref must be null")
    elif decision in allowed:
        if not is_nonempty_str(ref):
            add_diag(diags, "SCHEMA-MISSING-FIELD", path, field_ref, "decision requires reference")
        else:
            validate_decision_ref(ref, evidence_by_ref, path, field_ref, diags)


def validate_promotion_history(entries, path, diags, evidence_by_ref):
    if not isinstance(entries, list):
        add_diag(diags, "SCHEMA-TYPE", path, "promotionHistory", "must be list")
        return
    wanted = {"fromBundlingDecision", "toBundlingDecision", "date", "refId"}
    for index, entry in enumerate(entries):
        epath = f"{path}.promotionHistory[{index}]"
        if not isinstance(entry, dict) or set(entry) != wanted:
            add_diag(diags, "SCHEMA-TYPE", epath, "", "promotion entry keys invalid")
            continue
        for field in ("fromBundlingDecision", "toBundlingDecision"):
            if entry[field] not in BUNDLINGS:
                add_diag(diags, "SCHEMA-ENUM", epath, field, "unknown bundling decision")
        date_ok = isinstance(entry["date"], str) and bool(DATE_RE.match(entry["date"]))
        if date_ok:
            try:
                date.fromisoformat(entry["date"])
            except ValueError:
                date_ok = False
        if not date_ok:
            add_diag(diags, "SCHEMA-TYPE", epath, "date", "date must be a valid YYYY-MM-DD date")
        validate_decision_ref(entry["refId"], evidence_by_ref, epath, "refId", diags)


def validate_pin_fields(record, path, diags):
    if not (isinstance(record["canonicalUrl"], str) and URL_RE.match(record["canonicalUrl"])):
        add_diag(diags, "VAL-PIN-FORMAT", path, "canonicalUrl", "canonicalUrl must be https URL")
    kind, value = record["pinKind"], record["pinValue"]
    if kind not in PIN_KINDS:
        add_diag(diags, "SCHEMA-ENUM", path, "pinKind", "unknown pin kind")
        return
    ok = {
        "commit-pinned-source": is_hex40(value),
        "version-pinned-release": is_nonempty_str(value) and not value.startswith("http") and not any(c.isspace() for c in value),
        "exact-artefact-url": isinstance(value, str) and bool(URL_RE.match(value)),
        "mutable-canonical-url": value == record["canonicalUrl"],
    }[kind]
    if not ok:
        add_diag(diags, "VAL-PIN-FORMAT", path, "pinValue", "pinValue format invalid for pinKind")


def validate_components(record, path, diags, evidence_by_ref, record_artefact):
    comps = record.get("components")
    if not isinstance(comps, list):
        add_diag(diags, "SCHEMA-TYPE", path, "components", "components must be list")
        return
    seen = set()
    for index, comp in enumerate(comps):
        cpath = f"{path}.components[{index}]"
        validate_component_shape(comp, cpath, diags)
        if not isinstance(comp, dict):
            continue
        cid = comp.get("componentId")
        if is_nonempty_str(cid):
            if cid in seen:
                add_diag(diags, "VAL-DUPLICATE-ID", cpath, "componentId", "duplicate componentId")
            seen.add(cid)
        if comp.get("layerKind") == "palette-colour" and COMPONENT_BASE_KEYS <= set(comp) and "presenceState" not in comp:
            validate_palette_ref_fields(comp, cpath, diags)
        validate_component_refs(comp, evidence_by_ref, cpath, diags, record_artefact)
        if record.get("recordKind") == "family" and isinstance(comp.get("pathPattern"), str):
            pats = record.get("paths") if isinstance(record.get("paths"), list) else []
            if not pattern_within_family(comp["pathPattern"], [p for p in pats if isinstance(p, str)]):
                add_diag(diags, "VAL-COMPONENT-SHAPE", cpath, "pathPattern", "component pattern outside family paths")
    if record.get("recordKind") == "candidate" and record.get("pinKind") == "mutable-canonical-url":
        for index, comp in enumerate(comps):
            if isinstance(comp, dict) and comp.get("permissionState") == "verified":
                add_diag(diags, "VAL-PIN-PERMISSION", f"{path}.components[{index}]", "permissionState", "verified permission requires pinned artefact identity")


def record_artefact(record, ctx):
    if record.get("recordKind") == "candidate":
        return record.get("pinValue") if is_nonempty_str(record.get("pinValue")) else None
    return ctx.get("family_hash") if ctx else None


def _validate_record_inner(record, ctx, evidence_by_ref, expected_kind=None):
    """Validate one record; return (diags, derived_or_None)."""
    diags = []
    path = record.get("recordId") if isinstance(record, dict) and is_nonempty_str(record.get("recordId")) else "<record>"
    if not isinstance(record, dict):
        add_diag(diags, "SCHEMA-TYPE", path, "", "record must be object")
        return diags, None
    for key in sorted(set(record) & DERIVED_KEYS):
        add_diag(diags, "VAL-STORED-DERIVED", path, key, "derived field must not be stored")
    kind = record.get("recordKind")
    if not enum_ok(kind, {"family", "candidate"}):
        add_diag(diags, "SCHEMA-ENUM", path, "recordKind", "recordKind must be family/candidate")
        return diags, None
    if expected_kind is not None and kind != expected_kind:
        add_diag(diags, "SCHEMA-ENUM", path, "recordKind", f"record kind {kind} does not belong in {expected_kind}s collection")
    allowed = FAMILY_KEYS if kind == "family" else CANDIDATE_KEYS
    for key in sorted(set(record) - allowed - DERIVED_KEYS):
        code = "SCHEMA-FORBIDDEN-FIELD" if key in RECORD_ALL_KEYS else "SCHEMA-UNKNOWN-KEY"
        add_diag(diags, code, path, key, "field not permitted for this record kind")
    for key in sorted(allowed - set(record)):
        add_diag(diags, "SCHEMA-MISSING-FIELD", path, key, "required record key absent")
    if allowed - set(record):
        return diags, None
    if not is_nonempty_str(record["recordId"]) or not RECORD_ID.match(record["recordId"]):
        add_diag(diags, "SCHEMA-TYPE", path, "recordId", "recordId must be a string matching the id format")
    if not is_nonempty_str(record["scope"]):
        add_diag(diags, "SCHEMA-TYPE", path, "scope", "scope must be non-empty string")
    if not isinstance(record["testOnly"], bool):
        add_diag(diags, "SCHEMA-TYPE", path, "testOnly", "testOnly must be bool")
    if record["layerInventoryStatus"] not in LAYER_STATUSES:
        add_diag(diags, "SCHEMA-ENUM", path, "layerInventoryStatus", "unknown layer inventory status")
    validate_attribution(record["attribution"], path, diags, evidence_by_ref)
    validate_evidence_refs(record["evidenceRefs"], path, diags, evidence_by_ref)
    artefact = record_artefact(record, ctx)
    validate_components(record, path, diags, evidence_by_ref, artefact)
    if kind == "family":
        validate_family_fields(record, path, diags, ctx, evidence_by_ref, artefact)
    else:
        validate_pin_fields(record, path, diags)
    validate_empty_components_rule(record, path, diags)
    if diags:
        return diags, None
    return diags, derive_record(record, ctx)


def validate_record(record, ctx, evidence_by_ref, expected_kind=None):
    """Public validation boundary: malformed structures become diagnostics, never tracebacks."""
    try:
        return _validate_record_inner(record, ctx, evidence_by_ref, expected_kind)
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, RecursionError) as exc:
        diags = []
        add_diag(diags, "SCHEMA-TYPE", "<record>", "", f"malformed record structure ({type(exc).__name__})")
        return diags, None


def validate_evidence_refs(refs, path, diags, evidence_by_ref):
    if not isinstance(refs, list) or not all(is_nonempty_str(r) for r in refs):
        add_diag(diags, "SCHEMA-TYPE", path, "evidenceRefs", "evidenceRefs must be list of strings")
        return
    if len(set(refs)) != len(refs):
        add_diag(diags, "VAL-DUPLICATE-ID", path, "evidenceRefs", "duplicate evidence reference")
    for ref in refs:
        if ref not in evidence_by_ref:
            add_diag(diags, "REF-DANGLING", path, "evidenceRefs", f"unresolved reference: {ref}")


def validate_family_fields(record, path, diags, ctx, evidence_by_ref, artefact):
    paths = record["paths"]
    if not isinstance(paths, list) or not paths or not all(is_nonempty_str(p) for p in paths):
        add_diag(diags, "SCHEMA-TYPE", path, "paths", "paths must be non-empty string list")
    else:
        if len(set(paths)) != len(paths):
            add_diag(diags, "VAL-DUPLICATE-ID", path, "paths", "duplicate path pattern")
        for pattern in paths:
            if not pattern_syntax_ok(pattern):
                add_diag(diags, "PATTERN-SYNTAX", path, "paths", f"invalid pattern: {pattern}")
    if record["presenceState"] not in {"present", "absent", "unknown"}:
        add_diag(diags, "SCHEMA-ENUM", path, "presenceState", "unknown presence state")
    elif ctx and ctx.get("enforce_presence") and ctx.get("computed_presence") is not None:
        if record["presenceState"] != ctx["computed_presence"]:
            add_diag(diags, "INV-PRESENCE-MISMATCH", path, "presenceState", "presence claim differs from inventory")
    if record["retentionDecision"] not in RETENTIONS:
        add_diag(diags, "SCHEMA-ENUM", path, "retentionDecision", "unknown retention decision")
    if record["bundlingDecision"] not in BUNDLINGS:
        add_diag(diags, "SCHEMA-ENUM", path, "bundlingDecision", "unknown bundling decision")
    validate_ref_pair(record["retentionDecision"], record["retentionRefId"], path, "retentionRefId", RETENTIONS, diags, evidence_by_ref)
    validate_ref_pair(record["bundlingDecision"], record["bundlingRefId"], path, "bundlingRefId", BUNDLINGS, diags, evidence_by_ref)
    if record["bundlingDecision"] == "bundle" and record["retentionDecision"] != "retain" and record["retentionDecision"] in RETENTIONS:
        add_diag(diags, "VAL-BUNDLE-RETENTION", path, "retentionDecision", "bundle requires retention retain")
    bundle_none = record["bundlingDecision"] == "none-deferred"
    retention_none = record["retentionDecision"] == "none-deferred"
    if bundle_none != retention_none and record["bundlingDecision"] in BUNDLINGS and record["retentionDecision"] in RETENTIONS:
        add_diag(diags, "VAL-NONE-DEFERRED-NONUNIFORM", path, "bundlingDecision", "none-deferred must be uniform")
    if not is_nonempty_str(record["intendedUse"]):
        add_diag(diags, "SCHEMA-TYPE", path, "intendedUse", "intendedUse must be non-empty string")
    validate_promotion_history(record["promotionHistory"], path, diags, evidence_by_ref)
    validate_operations(record, path, diags, artefact, evidence_by_ref)


def effective_components(record):
    comps = record.get("components") if isinstance(record.get("components"), list) else []
    return [
        c for c in comps
        if isinstance(c, dict) and c.get("layerKind") in AGGREGATING_KINDS and c.get("presenceState") != "absent"
    ]


def validate_empty_components_rule(record, path, diags):
    if record.get("layerInventoryStatus") == "complete" and not effective_components(record):
        add_diag(diags, "VAL-EMPTY-COMPONENTS", path, "components", "empty aggregating components valid only when incomplete")


def aggregate_record(record):
    comps = effective_components(record)
    restricted_ids = sorted(c["componentId"] for c in comps if c.get("permissionState") == "restricted" and is_nonempty_str(c.get("componentId")))
    if record.get("layerInventoryStatus") == "incomplete":
        return "unknown", "unknown", restricted_ids
    if not comps:
        return "unknown", "unknown", []
    permissions = [c.get("permissionState") for c in comps]
    compliances = [c.get("complianceState") for c in comps]
    agg_permission = "unknown" if "unknown" in permissions else "restricted" if "restricted" in permissions else "verified"
    if "unknown" in compliances:
        agg_compliance = "unknown"
    elif "open" in compliances:
        agg_compliance = "open"
    elif "satisfied" in compliances:
        agg_compliance = "satisfied"
    else:
        agg_compliance = "not-applicable"
    return agg_permission, agg_compliance, restricted_ids


def derive_record(record, ctx):
    agg_permission, agg_compliance, restricted_ids = aggregate_record(record)
    derived = {
        "aggPermission": agg_permission,
        "aggCompliance": agg_compliance,
        "restrictedComponentIds": restricted_ids,
        "eligibility": None,
        "reasonCode": None,
        "operational": operational_report(record) if record.get("recordKind") == "family" else {},
    }
    if record["recordKind"] == "candidate":
        derived.update(eligibility="excluded", reasonCode="E1")
        return derived
    bundling = record["bundlingDecision"]
    bundle_ia = operation_state(record, "bundle-distribution")
    if record["retentionDecision"] == "remove" and operation_state(record, "remove-from-tree") == "approved":
        code, eligibility = "E2", "excluded"
    elif record["presenceState"] == "absent":
        code, eligibility = "E3", "excluded"
    elif bundling in {"hold", "link", "credits-only"}:
        code, eligibility = "E4", "excluded"
    elif bundling == "none-deferred":
        code, eligibility = "E5", "excluded"
    elif agg_permission == "restricted":
        code, eligibility = "E6", "excluded"
    elif bundling == "bundle" and bundle_ia == "not-approved":
        code, eligibility = "E7", "excluded"
    elif record["presenceState"] == "unknown":
        code, eligibility = "E8", "unknown"
    elif bundling == "bundle" and (agg_permission == "unknown" or agg_compliance == "unknown"):
        code, eligibility = "E9", "unknown"
    elif bundling == "bundle" and agg_permission == "verified" and agg_compliance == "open":
        code, eligibility = "E10", "conditional"
    elif bundling == "bundle" and agg_permission == "verified" and agg_compliance in {"satisfied", "not-applicable"} and bundle_ia == "deferred":
        code, eligibility = "E11", "conditional"
    elif bundling == "bundle" and agg_permission == "verified" and agg_compliance in {"satisfied", "not-applicable"} and bundle_ia == "approved":
        code, eligibility = "E12", "eligible"
    else:
        # Unreachable for validated records (missing IA is invalid upstream);
        # fail closed rather than masking the state as E9.
        code, eligibility = "INVALID", None
    derived.update(eligibility=eligibility, reasonCode=code)
    return derived


# --- relationships ---------------------------------------------------------------

def validate_relationships(relationships, records_by_id, evidence_by_ref):
    diags = []
    if not isinstance(relationships, list):
        add_diag(diags, "SCHEMA-TYPE", "<registry>", "relationships", "must be list")
        return diags
    wanted = RELATIONSHIP_KEYS
    seen = set()
    for index, rel in enumerate(relationships):
        path = f"relationships[{index}]"
        if not isinstance(rel, dict) or set(rel) != wanted:
            add_diag(diags, "SCHEMA-TYPE", path, "", "relationship keys invalid")
            continue
        if not is_nonempty_str(rel["relationshipId"]):
            add_diag(diags, "SCHEMA-TYPE", path, "relationshipId", "required")
            continue
        if rel["relationshipId"] in seen:
            add_diag(diags, "VAL-DUPLICATE-ID", path, "relationshipId", "duplicate relationshipId")
        seen.add(rel["relationshipId"])
        if not enum_ok(rel["type"], RELATIONSHIP_TYPES):
            add_diag(diags, "SCHEMA-ENUM", path, "type", "unknown relationship type")
            continue
        for field in ("fromRecordId", "toRecordId"):
            if not is_nonempty_str(rel[field]) or rel[field] not in records_by_id:
                add_diag(diags, "REF-DANGLING", path, field, "unresolved record reference")
        if is_nonempty_str(rel["fromRecordId"]) and is_nonempty_str(rel["toRecordId"]) and rel["fromRecordId"] in records_by_id and rel["toRecordId"] in records_by_id:
            source_rec = records_by_id[rel["fromRecordId"]]
            target_rec = records_by_id[rel["toRecordId"]]
            source = source_rec.get("recordKind") if isinstance(source_rec, dict) else None
            target = target_rec.get("recordKind") if isinstance(target_rec, dict) else None
            if rel["type"] in {"port-of", "recoloured-from", "palette-of", "depicts"} and not (source == "family" and target == "candidate"):
                add_diag(diags, "REF-TYPE-MISMATCH", path, "type", "relationship requires family -> candidate")
        ev = evidence_by_ref.get(rel["refId"]) if is_nonempty_str(rel["refId"]) else None
        if ev is None:
            add_diag(diags, "REF-DANGLING", path, "refId", "unresolved reference")
        elif not enum_ok(ev.get("evidenceKind") if isinstance(ev, dict) else None, {"owner-decision", "file-inspection"}):
            add_diag(diags, "REF-TYPE-MISMATCH", path, "refId", "relationship ref kind not permitted")
    return diags


# --- Git access (argv only, never a shell) ----------------------------------------

def git_output(root, args, input_bytes=None):
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, check=False,
    )
    if proc.returncode != 0:
        raise UsageError(f"git {' '.join(args[:2])} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def repo_root_from(cwd):
    out = git_output(cwd, ["rev-parse", "--show-toplevel"])
    return Path(out.decode("utf-8").strip())


def list_tree_entries(root, commit):
    raw = git_output(root, ["ls-tree", "-r", "-z", commit])
    entries = []
    for chunk in raw.split(b"\0"):
        if not chunk:
            continue
        meta, _, path_bytes = chunk.partition(b"\t")
        parts = meta.decode("ascii").split(" ")
        if len(parts) != 3:
            raise UsageError("unparseable git ls-tree entry")
        try:
            path = path_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UsageError(f"non-UTF-8 path in tree: {exc}") from exc
        entries.append({"mode": parts[0], "type": parts[1], "blobId": parts[2], "path": path})
    return entries


def read_blob(root, blob_id):
    return git_output(root, ["cat-file", "blob", blob_id])


def family_hash_for(files):
    lines = "".join(f"{entry['contentSha256']}  {entry['path']}\n" for entry in sorted(files, key=lambda e: e["path"]))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def family_patterns_from_registry(registry, diags):
    families = []
    raw_families = registry.get("families") if isinstance(registry, dict) else None
    if not isinstance(raw_families, list):
        add_diag(diags, "SCHEMA-TYPE", "<registry>", "families", "families must be a list")
        return families
    for index, fam in enumerate(raw_families):
        path = f"families[{index}]"
        if not isinstance(fam, dict) or not is_nonempty_str(fam.get("recordId")):
            add_diag(diags, "SCHEMA-TYPE", path, "recordId", "family recordId must be non-empty string")
            continue
        if not isinstance(fam.get("paths"), list) or not all(is_nonempty_str(p) for p in fam.get("paths", [])):
            add_diag(diags, "SCHEMA-TYPE", path, "paths", "family paths must be a list of strings")
            continue
        families.append((fam["recordId"], list(fam["paths"])))
    return families


def generate_inventory(root, registry):
    """Return (inventory, diags, family_hashes, computed_presence)."""
    diags = []
    baseline = registry.get("baselineCommit") if isinstance(registry, dict) else None
    exclusions = registry.get("exclusions") if isinstance(registry, dict) else None
    if not is_hex40(baseline) or not isinstance(exclusions, list) or not all(is_nonempty_str(x) for x in exclusions):
        add_diag(diags, "SCHEMA-TYPE", "<registry>", "baselineCommit/exclusions", "baseline and exclusions malformed")
        return {"baselineCommit": baseline, "method": METHOD, "exclusions": [], "files": []}, diags, {}, {}
    exclusions = list(exclusions)
    families = family_patterns_from_registry(registry, diags)
    entries = []
    raw_entries = list_tree_entries(root, baseline)
    for entry in raw_entries:
        if entry["path"] in exclusions:
            continue
        if entry["type"] != "blob" or entry["mode"] != "100644":
            add_diag(diags, "VAL-UNSUPPORTED-MODE", entry["path"], "mode", "only regular blob entries supported")
            continue
        family_id, code = classify_path(entry["path"], families)
        if code:
            add_diag(diags, code, entry["path"], "path", "baseline file classification failed")
            continue
        content = read_blob(root, entry["blobId"])
        expected_oid = hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()
        if expected_oid != entry["blobId"]:
            add_diag(diags, "INV-BLOB-MISMATCH", entry["path"], "blobId", "blob content hash mismatch")
            continue
        entries.append({
            "path": entry["path"],
            "blobId": entry["blobId"],
            "size": len(content),
            "contentSha256": hashlib.sha256(content).hexdigest(),
            "familyId": family_id,
            "duplicateGroup": None,
        })
    counts = collections.Counter(e["contentSha256"] for e in entries)
    for entry in entries:
        if counts[entry["contentSha256"]] >= 2:
            entry["duplicateGroup"] = entry["contentSha256"]
    entries.sort(key=lambda e: e["path"])
    inventory = {"baselineCommit": baseline, "method": METHOD, "exclusions": exclusions, "files": entries}
    hashes = {}
    presence = {}
    for family_id, _ in families:
        fam_files = [e for e in entries if e["familyId"] == family_id]
        hashes[family_id] = family_hash_for(fam_files)
        presence[family_id] = "present" if fam_files else "absent"
    return inventory, diags, hashes, presence


# --- registry-level validation -----------------------------------------------------

def validate_registry_object(registry):
    diags = []
    if not isinstance(registry, dict) or set(registry) != REGISTRY_KEYS:
        add_diag(diags, "SCHEMA-TYPE", "<registry>", "", "top-level keys must be exactly the registry keys")
        return diags
    if not is_int(registry["schemaVersion"]) or registry["schemaVersion"] != SCHEMA_VERSION:
        add_diag(diags, "SCHEMA-VERSION", "<registry>", "schemaVersion", f"schemaVersion must be {SCHEMA_VERSION}")
    if not is_hex40(registry["baselineCommit"]):
        add_diag(diags, "SCHEMA-TYPE", "<registry>", "baselineCommit", "baselineCommit must be 40-hex")
    exclusions = registry["exclusions"]
    if not isinstance(exclusions, list) or not all(is_nonempty_str(x) for x in exclusions):
        add_diag(diags, "SCHEMA-TYPE", "<registry>", "exclusions", "exclusions must be string list")
    else:
        if len(set(exclusions)) != len(exclusions):
            add_diag(diags, "VAL-DUPLICATE-ID", "<registry>", "exclusions", "duplicate exclusion")
        for item in exclusions:
            if item.endswith("/") or not pattern_syntax_ok(item) or pattern_is_dir(item):
                add_diag(diags, "PATTERN-SYNTAX", "<registry>", "exclusions", f"exclusion must be exact path: {item}")
    for field in ("evidence", "families", "candidates", "relationships"):
        if not isinstance(registry[field], list):
            add_diag(diags, "SCHEMA-TYPE", "<registry>", field, "must be list")
    return diags


def check_pattern_disjointness(families):
    diags = []
    if not isinstance(families, list):
        add_diag(diags, "SCHEMA-TYPE", "<registry>", "families", "families must be a list")
        return diags
    flat = []
    for index, fam in enumerate(families):
        fam_path = f"families[{index}]"
        if not isinstance(fam, dict):
            add_diag(diags, "SCHEMA-TYPE", fam_path, "", "family record must be an object")
            continue
        paths = fam.get("paths")
        if not isinstance(paths, list):
            add_diag(diags, "SCHEMA-TYPE", fam_path, "paths", "family paths must be a list")
            continue
        fam_id = fam.get("recordId") if is_nonempty_str(fam.get("recordId")) else fam_path
        for pattern in paths:
            if not isinstance(pattern, str):
                add_diag(diags, "SCHEMA-TYPE", fam_path, "paths", "family path patterns must be strings")
                continue
            flat.append((fam_id, pattern))
    for i, (fam_a, pat_a) in enumerate(flat):
        for fam_b, pat_b in flat[i + 1:]:
            if fam_a != fam_b and patterns_overlap(pat_a, pat_b):
                add_diag(diags, "PATTERN-OVERLAP", fam_a, "paths", f"patterns overlap across families: {pat_a} / {pat_b}")
    return diags


def duplicate_record_ids(registry):
    diags = []
    seen = {}
    for field in ("families", "candidates"):
        for rec in registry.get(field, []) if isinstance(registry.get(field), list) else []:
            if isinstance(rec, dict) and is_nonempty_str(rec.get("recordId")):
                rid = rec["recordId"]
                if rid in seen:
                    add_diag(diags, "VAL-DUPLICATE-ID", rid, "recordId", "duplicate recordId")
                seen[rid] = rec
    return diags, seen


def validate_inventory_object(inventory, registry):
    diags = []
    if not isinstance(inventory, dict) or set(inventory) != INVENTORY_KEYS:
        add_diag(diags, "SCHEMA-TYPE", "<inventory>", "", "inventory top-level keys invalid")
        return diags
    if inventory["baselineCommit"] != registry.get("baselineCommit"):
        add_diag(diags, "INV-BASELINE-MISMATCH", "<inventory>", "baselineCommit", "inventory baseline differs from registry")
    if inventory["method"] != METHOD:
        add_diag(diags, "INV-METHOD", "<inventory>", "method", "unknown inventory method")
    if inventory["exclusions"] != registry.get("exclusions"):
        add_diag(diags, "INV-EXCLUSIONS-MISMATCH", "<inventory>", "exclusions", "inventory exclusions differ from registry")
    files = inventory["files"]
    if not isinstance(files, list):
        add_diag(diags, "SCHEMA-TYPE", "<inventory>", "files", "files must be list")
        return diags
    paths = [f.get("path") if isinstance(f, dict) else None for f in files]
    if not all(isinstance(p, str) for p in paths):
        add_diag(diags, "SCHEMA-TYPE", "<inventory>", "files.path", "inventory entry paths must be strings")
    elif paths != sorted(paths) or len(set(paths)) != len(paths):
        add_diag(diags, "INV-ORDER", "<inventory>", "files", "files must be sorted unique by path")
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != INVENTORY_ENTRY_KEYS:
            add_diag(diags, "SCHEMA-TYPE", "<inventory>", "files", "inventory entry keys invalid")
            continue
        entry_path = entry["path"] if isinstance(entry["path"], str) else "<path>"
        if not is_nonempty_str(entry["path"]):
            add_diag(diags, "INV-FIELD", entry_path, "path", "path must be non-empty string")
        if not is_nonempty_str(entry["familyId"]):
            add_diag(diags, "INV-FIELD", entry_path, "familyId", "familyId must be non-empty string")
        if entry["duplicateGroup"] is not None and not (isinstance(entry["duplicateGroup"], str) and HEX64.match(entry["duplicateGroup"])):
            add_diag(diags, "INV-FIELD", entry_path, "duplicateGroup", "duplicateGroup must be null or content hash")
        if not is_hex40(entry["blobId"]) or not (isinstance(entry["contentSha256"], str) and HEX64.match(entry["contentSha256"])):
            add_diag(diags, "INV-FIELD", entry_path, "hash", "blobId/contentSha256 format invalid")
        if not is_int(entry["size"]) or entry["size"] < 0:
            add_diag(diags, "INV-FIELD", entry_path, "size", "size must be non-negative int")
    return diags


def validate_record_collections(registry, evidence_by_ref, family_hashes=None, computed_presence=None):
    """Shared families/candidates validation for validate and generate.

    Every element is validated in its collection with the caller-supplied
    expected kind; non-object elements get indexed diagnostics here so no
    malformed record can disappear from either public entry point.
    """
    diags = []
    hashes = family_hashes or {}
    presence = computed_presence or {}
    for expected_kind, collection_name in (("family", "families"), ("candidate", "candidates")):
        for index, record in enumerate(registry[collection_name]):
            record_path = f"{collection_name}[{index}]"
            if not isinstance(record, dict):
                add_diag(diags, "SCHEMA-TYPE", record_path, "", "record must be an object")
                continue
            rid = record.get("recordId")
            ctx = {
                "family_hash": hashes.get(rid) if is_nonempty_str(rid) else None,
                "computed_presence": presence.get(rid) if is_nonempty_str(rid) else None,
                "enforce_presence": True,
            }
            record_diags, _ = validate_record(record, ctx, evidence_by_ref, expected_kind)
            diags.extend(record_diags)
    return diags


def run_validate(root):
    registry_path = root / "provenance" / "registry.json"
    inventory_path = root / "provenance" / "inventory.json"
    try:
        registry_raw = registry_path.read_bytes()
        inventory_raw = inventory_path.read_bytes()
    except OSError as exc:
        raise UsageError(f"missing input file: {exc.filename}") from exc
    try:
        registry = parse_strict_json(registry_raw, "registry")
        inventory = parse_strict_json(inventory_raw, "inventory")
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        print(f"PARSE <input>  {exc}")
        return 1
    diags = validate_registry_object(registry)
    if diags:
        print_lines(diags)
        return 1
    diags.extend(validate_evidence_set(registry["evidence"]))
    evidence_by_ref = {ev["refId"]: ev for ev in registry["evidence"] if isinstance(ev, dict) and is_nonempty_str(ev.get("refId"))}
    dup_diags, records_by_id = duplicate_record_ids(registry)
    diags.extend(dup_diags)
    diags.extend(check_pattern_disjointness(registry["families"]))
    baseline_paths = {e["path"] for e in list_tree_entries(root, registry["baselineCommit"])}
    for excluded in registry["exclusions"]:
        if excluded in baseline_paths:
            add_diag(diags, "VAL-EXCLUSION-SHADOWS-BASELINE", excluded, "exclusions", "exclusion matches a baseline file")
    generated, gen_diags, family_hashes, computed_presence = generate_inventory(root, registry)
    diags.extend(gen_diags)
    diags.extend(validate_inventory_object(inventory, registry))
    if not inventory_matches(generated, inventory_raw):
        add_diag(diags, "INV-DRIFT", "provenance/inventory.json", "files", "stored inventory differs from regenerated baseline inventory")
    diags.extend(validate_record_collections(registry, evidence_by_ref, family_hashes, computed_presence))
    diags.extend(validate_relationships(registry["relationships"], records_by_id, evidence_by_ref))
    head_paths = [e["path"] for e in list_tree_entries(root, "HEAD")]
    diags.extend(coverage_diags(head_paths, [f["path"] for f in generated["files"]], registry["exclusions"]))
    if diags:
        print_lines(diags)
        return 1
    print(f"PASS families={len(registry['families'])} candidates={len(registry['candidates'])} files={len(generated['files'])}")
    return 0


def print_lines(diags):
    for line in sorted_diag_lines(diags):
        print(line)


def atomic_write(path, payload_bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".inventory-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run_generate(root, baseline_arg, out_arg, check_only):
    registry_path = root / "provenance" / "registry.json"
    try:
        registry = parse_strict_json(registry_path.read_bytes(), "registry")
    except OSError as exc:
        raise UsageError(f"missing registry: {exc.filename}") from exc
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        print(f"PARSE <registry>  {exc}")
        return 1
    diags = validate_registry_object(registry)
    if diags:
        print_lines(diags)
        return 1
    baseline = baseline_arg or registry["baselineCommit"]
    if baseline != registry["baselineCommit"]:
        print(f"VAL-BASELINE-MISMATCH <registry> baselineCommit --baseline differs from registry baseline")
        return 2
    canonical_out = (root / "provenance" / "inventory.json").resolve()
    raw_out = Path(out_arg) if out_arg else (root / "provenance" / "inventory.json")
    if raw_out.exists() and raw_out.is_symlink():
        print("USAGE <generate> refusing symlink target")
        return 2
    out_path = raw_out if raw_out.is_absolute() else (root / raw_out)
    out_path = out_path.resolve()
    if out_path != canonical_out:
        print("USAGE <generate> --out only permitting provenance/inventory.json")
        return 2
    generated, gen_diags, family_hashes, computed_presence = generate_inventory(root, registry)
    evidence_by_ref = {ev["refId"]: ev for ev in registry["evidence"] if isinstance(ev, dict) and is_nonempty_str(ev.get("refId"))}
    record_diags = validate_evidence_set(registry["evidence"])
    dup_diags, records_by_id = duplicate_record_ids(registry)
    record_diags.extend(dup_diags)
    record_diags.extend(check_pattern_disjointness(registry["families"]))
    record_diags.extend(validate_record_collections(registry, evidence_by_ref, family_hashes, computed_presence))
    record_diags.extend(validate_relationships(registry["relationships"], records_by_id, evidence_by_ref))
    if record_diags:
        print_lines(record_diags + gen_diags)
        return 1
    if gen_diags:
        print_lines(gen_diags)
        return 2
    payload = canonical_bytes(generated)
    if check_only:
        if not out_path.exists():
            print("USAGE <generate> missing inventory for --check")
            return 2
        try:
            stored_bytes = out_path.read_bytes()
        except OSError as exc:
            print(f"USAGE <generate> cannot read inventory: {exc}")
            return 2
        if not inventory_matches(generated, stored_bytes):
            print("INV-DRIFT provenance/inventory.json files stored inventory differs from regenerated baseline inventory")
            return 1
        print(f"PASS files={len(generated['files'])}")
        return 0
    try:
        atomic_write(out_path, payload)
    except OSError as exc:
        print(f"USAGE <generate> cannot write inventory: {exc}")
        return 2
    print(f"PASS files={len(generated['files'])}")
    return 0


# --- self-test fixtures ------------------------------------------------------------

FAM_HASH = "f" * 64
CAND_PIN = "b" * 40
REMOVE = object()


def synthetic_evidence():
    records = [
        {"refId": "EV-DEC", "evidenceKind": "owner-decision", "locator": "D1 synthetic", "pinnedCommit": None, "holderString": None, "scopedArtefact": None, "observation": None},
        {"refId": "EV-AUTH", "evidenceKind": "authorship-attestation", "locator": "owner created synthetic artefact", "pinnedCommit": None, "holderString": None, "scopedArtefact": None, "observation": None},
        {"refId": "EV-AUTH-NOMOD", "evidenceKind": "authorship-attestation", "locator": "owner states no modifications made (not an authorship claim)", "pinnedCommit": None, "holderString": None, "scopedArtefact": None, "observation": None},
        {"refId": "EV-LIC", "evidenceKind": "licence-text", "locator": "synthetic licence text", "pinnedCommit": None, "holderString": "Synthetic Holder", "scopedArtefact": None, "observation": None},
        {"refId": "EV-PERM", "evidenceKind": "permission-evidence", "locator": "synthetic permission analysis", "pinnedCommit": None, "holderString": None, "scopedArtefact": FAM_HASH, "observation": None},
        {"refId": "EV-PERM-CAND", "evidenceKind": "permission-evidence", "locator": "synthetic candidate permission analysis", "pinnedCommit": CAND_PIN, "holderString": None, "scopedArtefact": CAND_PIN, "observation": None},
        {"refId": "EV-UP", "evidenceKind": "upstream-source", "locator": "https://example.invalid/upstream", "pinnedCommit": None, "holderString": None, "scopedArtefact": None, "observation": None},
        {"refId": "EV-ATTR", "evidenceKind": "attribution-text", "locator": "synthetic attribution", "pinnedCommit": None, "holderString": "Synthetic Attribution", "scopedArtefact": None, "observation": None},
    ]
    return {ev["refId"]: ev for ev in records}, records


def inspection_evidence(ref_id, artefact, kind="no-licence-identified", value=None):
    return {
        "refId": ref_id, "evidenceKind": "file-inspection", "locator": f"inspected {artefact}",
        "pinnedCommit": None, "holderString": None, "scopedArtefact": None,
        "observation": {"kind": kind, "value": value, "artefact": artefact},
    }


def add_evidence(store, ev):
    store[0][ev["refId"]] = ev
    store[1].append(ev)


def apply_patch(obj, patch):
    for key, value in (patch or {}).items():
        if value is REMOVE:
            obj.pop(key, None)
        else:
            obj[key] = copy.deepcopy(value)
    return obj


def make_component(patch=None):
    comp = {
        "componentId": "c1", "layerKind": "bundled-component",
        "pathPattern": "assets/example.bin", "containerPathPattern": None, "memberLabel": None,
        "originState": "established", "originRefId": "EV-AUTH",
        "licenceRefId": "EV-LIC", "licenceInspectionRefId": None, "permissionRefId": "EV-PERM",
        "equivalenceState": "equivalent", "permissionState": "verified", "complianceState": "satisfied",
    }
    return apply_patch(comp, patch)


def make_op(kind, state="approved", artefact=FAM_HASH):
    approved = state == "approved"
    return {
        "operationKind": kind, "authorizationState": state, "artefactHashOrPin": artefact,
        "approver": "owner" if approved else None, "date": "2026-01-01" if approved else None,
        "refId": "EV-DEC", "implementationState": "implemented" if approved else "not-implemented",
    }


def expected_mandatory_operations(record):
    # Independent test-side transcription of the R3-3 mandatory-set table.
    # Deliberately does not call production mandatory_operations().
    by_bundling = {"bundle": "bundle-distribution", "link": "link-publication", "credits-only": "credits-display"}
    by_retention = {"retain": "retain-in-tree", "remove": "remove-from-tree"}
    ops = []
    bundling = record.get("bundlingDecision") if isinstance(record, dict) else None
    retention = record.get("retentionDecision") if isinstance(record, dict) else None
    if isinstance(bundling, str) and bundling in by_bundling:
        ops.append(by_bundling[bundling])
    if isinstance(retention, str) and retention in by_retention:
        ops.append(by_retention[retention])
    return ops


def make_family(patch=None, ia_states=None, operations=REMOVE):
    record = {
        "recordId": "fam-test", "recordKind": "family", "scope": "assets/example.bin",
        "paths": ["assets/example.bin"], "presenceState": "present",
        "retentionDecision": "retain", "retentionRefId": "EV-DEC",
        "bundlingDecision": "bundle", "bundlingRefId": "EV-DEC",
        "intendedUse": "distribution", "layerInventoryStatus": "complete",
        "components": [make_component()], "operations": [],
        "attribution": {"statementRefId": None}, "evidenceRefs": [],
        "promotionHistory": [], "testOnly": True,
    }
    apply_patch(record, patch)
    if operations is REMOVE:
        states = ia_states or {}
        record["operations"] = [make_op(k, states.get(k, "approved")) for k in expected_mandatory_operations(record)]
    else:
        record["operations"] = operations
    return record


def make_candidate(patch=None, components=None):
    record = {
        "recordId": "cand-test", "recordKind": "candidate", "scope": "upstream synthetic artefact",
        "canonicalUrl": "https://example.invalid/upstream", "pinKind": "commit-pinned-source",
        "pinValue": CAND_PIN, "layerInventoryStatus": "complete",
        "components": components if components is not None else [],
        "attribution": {"statementRefId": None}, "evidenceRefs": [], "testOnly": True,
    }
    return apply_patch(record, patch)


def candidate_component(patch=None):
    comp = make_component({
        "pathPattern": "upstream.bin", "originRefId": "EV-UP",
        "licenceRefId": "EV-LIC", "permissionRefId": "EV-PERM-CAND",
    })
    return apply_patch(comp, patch)


def run_fixture_record(record, evidence_by_ref, computed_presence=None, enforce_presence=False, family_hash=FAM_HASH, expected_kind=None):
    ctx = {"family_hash": family_hash, "computed_presence": computed_presence, "enforce_presence": enforce_presence}
    diags, derived = validate_record(record, ctx, evidence_by_ref, expected_kind)
    codes = sorted({d[0] for d in diags})
    return diags, derived, codes


def spec_fixtures(store):
    """Return list of (id, [(record, expected_dict)], evidence_map)."""
    ev_map, _ = store
    fixtures = []

    def fam(fid, record, eligibility, reason, agg_permission=None, agg_compliance=None, codes=None, computed=None, enforce=False, restricted=None):
        fixtures.append((fid, [(record, {
            "eligibility": eligibility, "reason": reason, "aggPermission": agg_permission,
            "aggCompliance": agg_compliance, "codes": codes or [], "computed": computed, "enforce": enforce,
            "restricted": restricted or [],
        })]))

    fam("F1", make_family(), "eligible", "E12", "verified", "satisfied")
    fam("F2", make_family(patch={"components": [make_component({"complianceState": "open"})]}), "conditional", "E10", "verified", "open")
    fam("F3", make_family(patch={"components": [
        make_component({"permissionState": "restricted", "componentId": "c-restricted"}),
        make_component({"componentId": "c-verified"}),
    ]}), "excluded", "E6", "restricted", "satisfied", restricted=["c-restricted"])
    fam("F4", make_family(patch={"components": [
        make_component({"permissionState": "unknown", "permissionRefId": None, "componentId": "c-unknown"}),
        make_component({"permissionState": "restricted", "componentId": "c-restricted"}),
    ]}), "unknown", "E9", "unknown", "satisfied", restricted=["c-restricted"])
    fam("F5", make_family(patch={"components": [make_component({"permissionState": "unknown", "permissionRefId": None})]}), "unknown", "E9", "unknown", "satisfied")
    fam("F6", make_family(patch={"components": [make_component({"complianceState": "unknown"})]}), "unknown", "E9", "verified", "unknown")
    fam("F7", make_family(patch={"components": [], "layerInventoryStatus": "incomplete"}), "unknown", "E9", "unknown", "unknown")
    fam("F8", make_family(patch={"paths": ["assets/absent.bin"], "presenceState": "absent", "components": [make_component({"pathPattern": "assets/absent.bin"})]}),
        "excluded", "E3", "verified", "satisfied", computed="absent", enforce=True)
    fam("F9", make_family(patch={"presenceState": "unknown"}), "unknown", "E8", "verified", "satisfied")
    fam("F10", make_family(), None, None, codes=["INV-PRESENCE-MISMATCH"], computed="absent", enforce=True)
    fam("F11", make_family(patch={"presenceState": REMOVE}), None, None, codes=["SCHEMA-MISSING-FIELD"])
    fam("F12", make_family(patch={"presenceState": None}), None, None, codes=["SCHEMA-ENUM"])
    fam("F13", make_family(patch={"retentionDecision": "none-deferred", "retentionRefId": None}), None, None, codes=["VAL-BUNDLE-RETENTION", "VAL-NONE-DEFERRED-NONUNIFORM"])
    fam("F14", make_family(patch={"retentionDecision": "remove"}), None, None, codes=["VAL-BUNDLE-RETENTION"])
    fam("F15", make_family(patch={"bundlingDecision": "none-deferred", "bundlingRefId": None, "retentionDecision": "none-deferred", "retentionRefId": None}),
        "excluded", "E5", "verified", "satisfied")
    fam("F16", make_family(patch={"bundlingDecision": "none-deferred", "bundlingRefId": None}), None, None, codes=["VAL-NONE-DEFERRED-NONUNIFORM"])
    fam("F17", make_family(ia_states={"bundle-distribution": "deferred"}), "conditional", "E11", "verified", "satisfied")
    fam("F18", make_family(ia_states={"bundle-distribution": "not-approved"}), "excluded", "E7", "verified", "satisfied")
    fam("F19", make_family(operations=[make_op("retain-in-tree")]), None, None, codes=["VAL-IA-MISSING"])
    op_no_approver = make_op("bundle-distribution")
    op_no_approver["approver"] = None
    op_no_date = make_op("bundle-distribution")
    op_no_date["date"] = None
    fam("F20", make_family(operations=[op_no_approver, make_op("retain-in-tree")]), None, None, codes=["VAL-IA-FIELD"])
    fam("F20b", make_family(operations=[op_no_date, make_op("retain-in-tree")]), None, None, codes=["VAL-IA-FIELD"])
    op_deferred_named = make_op("bundle-distribution", "deferred")
    op_deferred_named["approver"] = "owner"
    fam("F21", make_family(operations=[op_deferred_named, make_op("retain-in-tree")]), None, None, codes=["VAL-IA-FIELD"])
    fam("F22", make_family(patch={"bundlingDecision": "hold", "retentionDecision": "remove"}), "excluded", "E2", "verified", "satisfied")
    return fixtures, ev_map


def regression_fixtures(store):
    ev_map, _ = store
    fixtures = []

    def entry(fid, pairs):
        fixtures.append((fid, pairs))

    def expect(eligibility, reason, agg_p=None, agg_c=None, codes=None, restricted=None):
        return {"eligibility": eligibility, "reason": reason, "aggPermission": agg_p,
                "aggCompliance": agg_c, "codes": codes or [], "computed": None, "enforce": False, "restricted": restricted or []}

    # F23 banner + palette candidate
    banner_comp = make_component({"pathPattern": "assets/banners/", "componentId": "c-banner"})
    palette_comp = {
        "componentId": "c-palette", "layerKind": "palette-colour", "pathPattern": "assets/banners/",
        "containerPathPattern": None, "memberLabel": None, "originState": "established",
        "originRefId": "EV-UP", "licenceRefId": "EV-LIC", "licenceInspectionRefId": None, "permissionRefId": None,
    }
    banner = make_family(patch={"paths": ["assets/banners/"], "components": [banner_comp, palette_comp], "scope": "assets/banners/ application only"})
    palette_cand = make_candidate(patch={"recordId": "cand-palette", "components": [candidate_component({
        "permissionState": "unknown", "permissionRefId": None, "pathPattern": "assets/palette/macchiato.png"})]})
    entry("F23", [(banner, expect("eligible", "E12", "verified", "satisfied")), (palette_cand, expect("excluded", "E1", "unknown", "satisfied"))])

    # F24 screenshots + depicted candidate
    shots = make_family(patch={"paths": ["assets/screen-shots/"], "components": [make_component({"pathPattern": "assets/screen-shots/"})], "scope": "screenshot captures only"})
    depicted = make_candidate(patch={"recordId": "cand-depicted", "components": [], "layerInventoryStatus": "incomplete"})
    entry("F24", [(shots, expect("eligible", "E12", "verified", "satisfied")), (depicted, expect("excluded", "E1", "unknown", "unknown"))])

    # F25 NIIVU: holder line is origin indicator; licence absence is separate inspection (R4)
    add_evidence(store, inspection_evidence("EV-INSP-HOLDER", "themes/Catppuccin - Mocha.theme", "observed-copyright-holder", "Copyright (c) 2021 Synthetic"))
    add_evidence(store, inspection_evidence("EV-INSP-NIIVU", "themes/Catppuccin - Mocha.theme"))
    niivu_comp = make_component({
        "pathPattern": "themes/Catppuccin - Mocha.theme", "originRefId": "EV-INSP-HOLDER",
        "licenceRefId": None, "licenceInspectionRefId": "EV-INSP-NIIVU",
        "permissionState": "unknown", "permissionRefId": None,
    })
    niivu = make_family(patch={"paths": ["themes/Catppuccin - Mocha.theme"], "components": [niivu_comp]})
    entry("F25", [(niivu, expect("unknown", "E9", "unknown", "satisfied"))])

    # F26 Qogir local unknown + candidate verified own
    qogir_comp = make_component({"permissionState": "unknown", "permissionRefId": None, "originRefId": "EV-UP", "equivalenceState": "equivalent"})
    qogir = make_family(patch={"components": [qogir_comp]})
    qogir_cand = make_candidate(patch={"recordId": "cand-qogir", "components": [candidate_component()]})
    entry("F26", [(qogir, expect("unknown", "E9", "unknown", "satisfied")), (qogir_cand, expect("excluded", "E1", "verified", "satisfied"))])

    # F27 cat link decision
    add_evidence(store, inspection_evidence("EV-INSP-CAT", "wallpapers/cat/", "byte-identical-to", CAND_PIN))
    cat_comp = make_component({
        "pathPattern": "wallpapers/cat/", "originRefId": "EV-INSP-CAT",
        "permissionState": "unknown", "permissionRefId": None,
    })
    cat = make_family(patch={"paths": ["wallpapers/cat/"], "bundlingDecision": "link", "components": [cat_comp]})
    cat_cand = make_candidate(patch={"recordId": "cand-cat", "components": [], "layerInventoryStatus": "incomplete"})
    entry("F27", [(cat, expect("excluded", "E4", "unknown", "satisfied")), (cat_cand, expect("excluded", "E1", "unknown", "unknown"))])

    # F28 logo credits-only
    add_evidence(store, inspection_evidence("EV-INSP-LOGO", "assets/logos/catppuccin.png"))
    logo_comp = make_component({
        "pathPattern": "assets/logos/catppuccin.png", "originRefId": "EV-UP",
        "licenceRefId": None, "licenceInspectionRefId": "EV-INSP-LOGO",
        "permissionState": "unknown", "permissionRefId": None,
    })
    logo = make_family(patch={"paths": ["assets/logos/catppuccin.png"], "bundlingDecision": "credits-only", "components": [logo_comp],
                              "attribution": {"statementRefId": "EV-ATTR"}})
    entry("F28", [(logo, expect("excluded", "E4", "unknown", "satisfied"))])

    # F29 Rainmeter package unknown + embedded restricted
    add_evidence(store, inspection_evidence("EV-INSP-RAIN-PKG", "rainmeter/winppuccin-vis.rmskin"))
    add_evidence(store, inspection_evidence("EV-INSP-RAIN-ORIGIN", "rainmeter/winppuccin-vis.rmskin", "authorship-indicator", "rmskin manifest"))
    pkg_comp = make_component({
        "pathPattern": "rainmeter/winppuccin-vis.rmskin", "componentId": "c-package",
        "originRefId": "EV-INSP-RAIN-ORIGIN", "licenceRefId": None,
        "licenceInspectionRefId": "EV-INSP-RAIN-PKG", "permissionState": "unknown",
        "permissionRefId": None, "complianceState": "unknown",
    })
    emb_comp = make_component({
        "pathPattern": "rainmeter/winppuccin-vis.rmskin", "componentId": "c-embedded",
        "layerKind": "embedded-component", "originRefId": "EV-UP",
        "permissionState": "restricted",
    })
    rain = make_family(patch={"paths": ["rainmeter/winppuccin-vis.rmskin"], "bundlingDecision": "hold",
                              "components": [pkg_comp, emb_comp]})
    entry("F29", [(rain, expect("excluded", "E4", "unknown", "unknown", restricted=["c-embedded"]))])

    # F30 Stylus corrected (R5): origin unknown, attestation informational only
    add_evidence(store, inspection_evidence("EV-INSP-STYLUS", "stylus/import.json"))
    stylus_comp = make_component({
        "pathPattern": "stylus/import.json", "originState": "unknown", "originRefId": None,
        "licenceRefId": None, "licenceInspectionRefId": "EV-INSP-STYLUS",
        "permissionState": "unknown", "permissionRefId": None,
    })
    stylus = make_family(patch={"paths": ["stylus/import.json"], "components": [stylus_comp],
                                "evidenceRefs": ["EV-AUTH-NOMOD"]})
    entry("F30", [(stylus, expect("unknown", "E9", "unknown", "satisfied"))])

    # F31 Capitaine local unknown + base candidate verified own
    cap_comp = make_component({"permissionState": "unknown", "permissionRefId": None, "originRefId": "EV-UP", "equivalenceState": "equivalent"})
    cap = make_family(patch={"components": [cap_comp]})
    cap_cand = make_candidate(patch={"recordId": "cand-capitaine", "components": [candidate_component()]})
    entry("F31", [(cap, expect("unknown", "E9", "unknown", "satisfied")), (cap_cand, expect("excluded", "E1", "verified", "satisfied"))])
    return fixtures


def control_checks(store):
    ev_map, ev_list = store
    checks = []

    def check(name, condition, detail=""):
        checks.append((name, bool(condition), detail))

    def codes_for(record, computed=None, enforce=False):
        _, _, codes = run_fixture_record(record, ev_map, computed, enforce)
        return codes

    # Strip-each-required-field (family): specific diagnostic + invalid result required
    for field in sorted(FAMILY_KEYS):
        rec = make_family()
        rec.pop(field, None)
        _, derived_strip, codes_strip = run_fixture_record(rec, ev_map)
        expected_code = "SCHEMA-ENUM" if field == "recordKind" else "SCHEMA-MISSING-FIELD"
        check(f"strip-{field}", derived_strip is None and expected_code in codes_strip, str(codes_strip))
    # Dangling / duplicate / scope
    check("dangling-ref", "REF-DANGLING" in codes_for(make_family(patch={"retentionRefId": "EV-MISSING"})))
    dup_ops = [make_op("bundle-distribution"), make_op("bundle-distribution"), make_op("retain-in-tree")]
    check("duplicate-ia", "VAL-DUPLICATE-IA" in codes_for(make_family(operations=dup_ops)))
    wrong_scope = [make_op("bundle-distribution", artefact="0" * 64), make_op("retain-in-tree")]
    check("ia-scope", "VAL-IA-SCOPE" in codes_for(make_family(operations=wrong_scope)))
    stored = make_family(patch={"aggPermission": "verified"})
    check("stored-derived", "VAL-STORED-DERIVED" in codes_for(stored))
    check("empty-complete", "VAL-EMPTY-COMPONENTS" in codes_for(make_family(patch={"components": []})))
    rec_inc = make_family(patch={"layerInventoryStatus": "incomplete"})
    _, derived_inc, _ = run_fixture_record(rec_inc, ev_map)
    check("incomplete-cap", derived_inc is not None and derived_inc["aggPermission"] == "unknown" and derived_inc["eligibility"] == "unknown")
    palette_bad = {
        "componentId": "c-palette", "layerKind": "palette-colour", "pathPattern": "assets/example.bin",
        "containerPathPattern": None, "memberLabel": None, "originState": "established",
        "originRefId": "EV-UP", "licenceRefId": "EV-LIC", "licenceInspectionRefId": None,
        "permissionRefId": None, "permissionState": "verified",
    }
    check("palette-permission-forbidden", "SCHEMA-FORBIDDEN-FIELD" in codes_for(make_family(patch={"components": [palette_bad]})))
    check("cross-kind-licence-ref", "REF-TYPE-MISMATCH" in codes_for(make_family(patch={"components": [make_component({"licenceRefId": "EV-UP"})]})))
    legacy = make_family(operations=[dict(make_op("bundle-distribution"), authorizationState="not-required"), make_op("retain-in-tree")])
    check("legacy-not-required", "SCHEMA-ENUM" in codes_for(legacy))
    e6_first = make_family(patch={"components": [make_component({"permissionState": "restricted"})]},
                           ia_states={"bundle-distribution": "not-approved"})
    _, derived_e6, _ = run_fixture_record(e6_first, ev_map)
    check("precedence-E6-before-E7", derived_e6 is not None and derived_e6["reasonCode"] == "E6")
    e8_first = make_family(patch={"presenceState": "unknown", "components": [make_component({"permissionState": "unknown", "permissionRefId": None})]})
    _, derived_e8, _ = run_fixture_record(e8_first, ev_map)
    check("precedence-E8-before-E9", derived_e8 is not None and derived_e8["reasonCode"] == "E8")

    # R3-1 licence/permission conditionals
    check("licence-required", "VAL-LICENCE-REF-REQUIRED" in codes_for(make_family(patch={"components": [make_component({"licenceRefId": None, "licenceInspectionRefId": "EV-INSP-X"})]})))
    check("permission-required", "VAL-PERMISSION-REF-REQUIRED" in codes_for(make_family(patch={"components": [make_component({"permissionRefId": None})]})))
    check("permission-forbidden-unknown", "VAL-PERMISSION-REF-FORBIDDEN" in codes_for(make_family(patch={"components": [make_component({"permissionState": "unknown"})]})))

    # R4 separation controls
    add_evidence(store, inspection_evidence("EV-INSP-OK", "assets/example.bin"))
    origin_only = make_component({"licenceRefId": None, "permissionState": "unknown", "permissionRefId": None,
                                  "originRefId": "EV-INSP-OK", "licenceInspectionRefId": None})
    check("C-O1-origin-not-licence-inspection", "VAL-LICENCE-INSPECTION-REQUIRED" in codes_for(make_family(patch={"components": [origin_only]})))
    both = make_component({"licenceRefId": None, "permissionState": "unknown", "permissionRefId": None,
                           "originRefId": "EV-INSP-OK", "licenceInspectionRefId": "EV-INSP-OK"})
    check("C-O2-origin-inappropriate", "VAL-ORIGIN-EVIDENCE-INAPPROPRIATE" in codes_for(make_family(patch={"components": [both]})))
    no_origin = make_component({"licenceRefId": None, "permissionState": "unknown", "permissionRefId": None,
                                "originRefId": None, "licenceInspectionRefId": "EV-INSP-OK"})
    check("C-L1-inspection-not-origin", "SCHEMA-MISSING-FIELD" in codes_for(make_family(patch={"components": [no_origin]})))
    add_evidence(store, inspection_evidence("EV-INSP-OTHER", "assets/other.bin"))
    wrong_artefact = make_component({"licenceRefId": None, "permissionState": "unknown", "permissionRefId": None,
                                     "licenceInspectionRefId": "EV-INSP-OTHER"})
    check("C-L2-artefact-mismatch", "VAL-LICENCE-INSPECTION-ARTEFACT" in codes_for(make_family(patch={"components": [wrong_artefact]})))
    add_evidence(store, inspection_evidence("EV-INSP-HOLDER2", "assets/example.bin", "observed-copyright-holder", "Holder"))
    wrong_kind = make_component({"licenceRefId": None, "permissionState": "unknown", "permissionRefId": None,
                                 "licenceInspectionRefId": "EV-INSP-HOLDER2"})
    check("C-L3-inspection-kind", "VAL-LICENCE-INSPECTION-KIND" in codes_for(make_family(patch={"components": [wrong_kind]})))
    check("C-L4-inspection-forbidden", "VAL-LICENCE-INSPECTION-FORBIDDEN" in codes_for(make_family(patch={"components": [make_component({"licenceInspectionRefId": "EV-INSP-OK"})]})))
    cp1 = make_component({"licenceRefId": None, "licenceInspectionRefId": "EV-INSP-OK", "permissionRefId": None})
    cp1_codes = codes_for(make_family(patch={"components": [cp1]}))
    check("C-P1-inspection-no-permission", "VAL-LICENCE-REF-REQUIRED" in cp1_codes and "VAL-PERMISSION-REF-REQUIRED" in cp1_codes, str(cp1_codes))

    # R5 origin-state controls
    check("C-N2-established-null-origin", "SCHEMA-MISSING-FIELD" in codes_for(make_family(patch={"components": [make_component({"originRefId": None})]})))
    check("C-N3-unknown-with-origin", "VAL-ORIGIN-STATE-MISMATCH" in codes_for(make_family(patch={"components": [make_component({"originState": "unknown"})]})))

    # R3-3 operation gates
    missing_retain = make_family(operations=[make_op("bundle-distribution")])
    check("missing-retain-ia-invalid", "VAL-IA-MISSING" in codes_for(missing_retain))
    extra_bundle = make_family(patch={"bundlingDecision": "link"},
                               operations=[make_op("bundle-distribution"), make_op("link-publication"), make_op("retain-in-tree")])
    check("unexpected-bundle-ia", "VAL-IA-UNEXPECTED" in codes_for(extra_bundle))
    link_deferred = make_family(patch={"bundlingDecision": "link"}, ia_states={"link-publication": "deferred"})
    _, derived_link, _ = run_fixture_record(link_deferred, ev_map)
    check("link-deferred-blocked", derived_link is not None and derived_link["eligibility"] == "excluded"
          and derived_link["operational"].get("link-publication") == "blocked-pending")

    # R5 remediation controls: independent tables/logic and malformed-shape paths
    mismatches = []
    for bundling in ("bundle", "link", "hold", "credits-only", "none-deferred"):
        for retention in ("retain", "remove", "none-deferred"):
            fake = {"bundlingDecision": bundling, "retentionDecision": retention}
            if mandatory_operations(fake) != expected_mandatory_operations(fake):
                mismatches.append(f"{bundling}/{retention}")
    check("mandatory-ops-independent-table", not mismatches, ",".join(mismatches))
    hash_entries = [{"path": "b.bin", "contentSha256": "b" * 64}, {"path": "a.bin", "contentSha256": "a" * 64}]
    expected_hash = hashlib.sha256((f"{'a' * 64}  a.bin\n{'b' * 64}  b.bin\n").encode()).hexdigest()
    check("family-hash-actual", family_hash_for(hash_entries) == expected_hash)
    _, derived_match, codes_match = run_fixture_record(make_family(), ev_map, "present", True)
    check("presence-match-enforced-valid", derived_match is not None and not codes_match, str(codes_match))
    check("presence-absent-claim-vs-present", "INV-PRESENCE-MISMATCH" in codes_for(make_family(patch={"presenceState": "absent"}), computed="present", enforce=True))
    _, fresh_list = synthetic_evidence()
    check("evidence-set-valid", validate_evidence_set(fresh_list) == [])
    sample_inv = {"baselineCommit": "0" * 40, "method": METHOD, "exclusions": [], "files": []}
    check("inventory-bytes-match", inventory_matches(sample_inv, canonical_bytes(sample_inv))
          and not inventory_matches(sample_inv, canonical_bytes(sample_inv) + b" "))
    _, _, perm_codes = run_fixture_record(make_family(), ev_map, family_hash="0" * 64)
    check("permission-scope-family", "VAL-PERMISSION-SCOPE" in perm_codes, str(perm_codes))
    cand_scope = make_candidate(components=[candidate_component({"permissionRefId": "EV-PERM"})])
    check("permission-scope-candidate", "VAL-PERMISSION-SCOPE" in codes_for(cand_scope))

    def malformed(name, record, expected_code):
        _, derived_m, codes_m = run_fixture_record(record, ev_map)
        check(name, derived_m is None and expected_code in codes_m, str(codes_m))

    rec = make_family(); rec["operations"] = None
    malformed("malformed-ops-none", rec, "SCHEMA-TYPE")
    rec = make_family(); rec["operations"] = "x"
    malformed("malformed-ops-string", rec, "SCHEMA-TYPE")
    rec = make_family()
    rec["operations"] = [dict(o, refId=None) if o["operationKind"] == "bundle-distribution" else o for o in rec["operations"]]
    malformed("malformed-ia-ref-null", rec, "SCHEMA-MISSING-FIELD")
    malformed("malformed-recordid-int", make_family(patch={"recordId": 123}), "SCHEMA-TYPE")
    palette_only = {
        "componentId": "c-palette", "layerKind": "palette-colour", "pathPattern": "assets/example.bin",
        "containerPathPattern": None, "memberLabel": None, "originState": "established",
        "originRefId": "EV-UP", "licenceRefId": "EV-LIC", "licenceInspectionRefId": None, "permissionRefId": None,
    }
    malformed("palette-only-complete-empty", make_family(patch={"components": [palette_only]}), "VAL-EMPTY-COMPONENTS")
    palette_missing = dict(palette_only); del palette_missing["licenceRefId"]
    malformed("palette-missing-licence-key", make_family(patch={"components": [palette_missing]}), "SCHEMA-MISSING-FIELD")
    bad_artefact_ops = [dict(make_op("bundle-distribution"), artefactHashOrPin=[]), make_op("retain-in-tree")]
    malformed("malformed-ia-artefact-list", make_family(operations=bad_artefact_ops), "SCHEMA-TYPE")
    bad_ev = inspection_evidence("EV-BAD-OBSSTR", "assets/example.bin")
    bad_ev["observation"] = "oops"
    bad_ev_codes = {d[0] for d in validate_evidence_set([bad_ev])}
    check("malformed-observation-string", "VAL-OBSERVATION-INVALID" in bad_ev_codes, str(bad_ev_codes))
    pat_diags = []
    pats = family_patterns_from_registry({"families": [{"recordId": "x", "paths": "assets/"}, {"bad": 1}, "nope"]}, pat_diags)
    check("malformed-family-patterns", pats == [] and any(d[0] == "SCHEMA-TYPE" for d in pat_diags), str(pat_diags))
    rec_inc_r = make_family(patch={"layerInventoryStatus": "incomplete",
                                   "components": [make_component({"permissionState": "restricted"})]})
    _, derived_incr, _ = run_fixture_record(rec_inc_r, ev_map)
    check("incomplete-restricted-ids-retained", derived_incr is not None and derived_incr["aggPermission"] == "unknown"
          and derived_incr["restrictedComponentIds"] == ["c1"])

    # R3-4 evidence observations
    bad_obs_ev = inspection_evidence("EV-BAD-OBS", "assets/example.bin")
    bad_obs_ev["observation"] = None
    bad_codes = {d[0] for d in validate_evidence_set([bad_obs_ev])}
    check("observation-null-on-inspection", "VAL-OBSERVATION-INVALID" in bad_codes)
    obs_on_licence = {"refId": "EV-BAD2", "evidenceKind": "licence-text", "locator": "x", "pinnedCommit": None,
                      "holderString": None, "scopedArtefact": None,
                      "observation": {"kind": "observed-copyright-holder", "value": "H", "artefact": "x"}}
    bad_codes2 = {d[0] for d in validate_evidence_set([obs_on_licence])}
    check("observation-on-licence", "VAL-OBSERVATION-KIND-MISMATCH" in bad_codes2)
    contra = [inspection_evidence("EV-C1", "a.bin", "observed-copyright-holder", "Holder A"),
              inspection_evidence("EV-C2", "a.bin", "observed-copyright-holder", "Holder B")]
    contra_codes = {d[0] for d in validate_evidence_set(contra)}
    check("observation-contradiction", "VAL-OBSERVATION-CONTRADICTION" in contra_codes)

    # R5/2.4.7 hardening: placement, decoupled implementationState, literal bytes, evidence branches
    _, derived_place, codes_place = run_fixture_record(make_family(), ev_map, expected_kind="candidate")
    check("placement-family-in-candidates", derived_place is None and "SCHEMA-ENUM" in codes_place, str(codes_place))
    good_cand = make_candidate(patch={"layerInventoryStatus": "incomplete"})
    _, derived_cand_bad, codes_cand_bad = run_fixture_record(good_cand, ev_map, expected_kind="family")
    check("placement-candidate-in-families", derived_cand_bad is None and "SCHEMA-ENUM" in codes_cand_bad, str(codes_cand_bad))
    _, derived_cand_ok, codes_cand_ok = run_fixture_record(make_candidate(patch={"layerInventoryStatus": "incomplete"}), ev_map, expected_kind="candidate")
    check("placement-valid-candidate-E1", derived_cand_ok is not None and derived_cand_ok["reasonCode"] == "E1" and not codes_cand_ok, str(codes_cand_ok))
    _, derived_fam_ok, _ = run_fixture_record(make_family(), ev_map, expected_kind="family")
    check("placement-valid-family", derived_fam_ok is not None and derived_fam_ok["eligibility"] == "eligible")
    rec_missing_kind = make_family(); rec_missing_kind.pop("recordKind", None)
    _, derived_mk, codes_mk = run_fixture_record(rec_missing_kind, ev_map, expected_kind="family")
    check("placement-missing-recordkind", derived_mk is None and "SCHEMA-ENUM" in codes_mk, str(codes_mk))
    dec1 = make_family(operations=[dict(make_op("bundle-distribution"), implementationState="not-implemented"), make_op("retain-in-tree")])
    _, derived_dec1, _ = run_fixture_record(dec1, ev_map)
    check("implstate-approved-notimplemented-still-eligible", derived_dec1 is not None and derived_dec1["eligibility"] == "eligible")
    dec2 = make_family(operations=[dict(make_op("bundle-distribution", "deferred"), implementationState="implemented"), make_op("retain-in-tree")])
    _, derived_dec2, _ = run_fixture_record(dec2, ev_map)
    check("implstate-deferred-implemented-still-blocked", derived_dec2 is not None and derived_dec2["reasonCode"] == "E11"
          and derived_dec2["operational"].get("bundle-distribution") == "blocked-pending")
    literal_bytes = b'{\n  "a": "\xc3\xa9",\n  "b": 1\n}\n'
    check("canonical-literal-bytes", canonical_bytes({"b": 1, "a": "é"}) == literal_bytes)
    literal_inv = b'{\n  "baselineCommit": "' + b"0" * 40 + b'",\n  "exclusions": [],\n  "files": [],\n  "method": "git-ls-tree-v1"\n}\n'
    check("inventory-literal-bytes", inventory_matches(sample_inv, literal_inv))
    _orig_mand = mandatory_operations
    try:
        globals()["mandatory_operations"] = lambda rec: []
        _mand_detected = mandatory_operations({"bundlingDecision": "bundle", "retentionDecision": "retain"}) != expected_mandatory_operations({"bundlingDecision": "bundle", "retentionDecision": "retain"})
    finally:
        globals()["mandatory_operations"] = _orig_mand
    check("sensitivity-mandatory-broken-detected", _mand_detected)
    _orig_canonical = canonical_bytes
    try:
        globals()["canonical_bytes"] = lambda obj: (json.dumps(obj, indent=4, sort_keys=True, ensure_ascii=False) + "\n").encode()
        _canon_detected = canonical_bytes({"b": 1, "a": "é"}) != literal_bytes
    finally:
        globals()["canonical_bytes"] = _orig_canonical
    check("sensitivity-canonical-broken-detected", _canon_detected)
    def ev_codes(records):
        return {d[0] for d in validate_evidence_set(records)}
    base_ev = {"refId": "EV-X1", "evidenceKind": "owner-decision", "locator": "x", "pinnedCommit": "c" * 40,
               "holderString": None, "scopedArtefact": None, "observation": None}
    check("evidence-pinnedcommit-mismatch", "VAL-EVIDENCE-FIELD-MISMATCH" in ev_codes([base_ev]))
    holder_ev = dict(base_ev, refId="EV-X2", evidenceKind="upstream-source", pinnedCommit=None, holderString="Holder")
    check("evidence-holderstring-mismatch", "VAL-EVIDENCE-FIELD-MISMATCH" in ev_codes([holder_ev]))
    scoped_ev = dict(base_ev, refId="EV-X3", evidenceKind="licence-text", pinnedCommit=None, holderString="H", scopedArtefact="z" * 64)
    check("evidence-scopedartefact-mismatch", "VAL-EVIDENCE-FIELD-MISMATCH" in ev_codes([scoped_ev]))
    perm_ev = dict(base_ev, refId="EV-X4", evidenceKind="permission-evidence", pinnedCommit=None)
    check("evidence-permission-scope-required", "VAL-EVIDENCE-FIELD-MISMATCH" in ev_codes([perm_ev]))
    contra_pair = [inspection_evidence("EV-CP1", "a.bin"), inspection_evidence("EV-CP2", "a.bin", "observed-licence-string", "MIT")]
    check("evidence-licence-contradiction-pair", "VAL-OBSERVATION-CONTRADICTION" in ev_codes(contra_pair))
    dup_ev = [dict(base_ev, pinnedCommit=None), dict(base_ev, pinnedCommit=None)]
    check("evidence-duplicate-refid", "VAL-DUPLICATE-ID" in ev_codes(dup_ev))
    check("record-duplicate-evidenceRefs", "VAL-DUPLICATE-ID" in codes_for(make_family(patch={"evidenceRefs": ["EV-LIC", "EV-LIC"]})))
    bad_date_op = dict(make_op("bundle-distribution"), date="2026-02-30")
    check("ia-invalid-calendar-date", "VAL-IA-FIELD" in codes_for(make_family(operations=[bad_date_op, make_op("retain-in-tree")])))
    # Direct public-function controls: relationships / inventory object / disjointness / duplicate ids
    rel_records = {"fam1": {"recordId": "fam1", "recordKind": "family"}, "cand1": {"recordId": "cand1", "recordKind": "candidate"}}
    rel_ok = [{"relationshipId": "r-ok", "type": "palette-of", "fromRecordId": "fam1", "toRecordId": "cand1", "refId": "EV-DEC"}]
    check("relationships-valid", validate_relationships(rel_ok, rel_records, ev_map) == [])
    rel_dangle = [dict(rel_ok[0], toRecordId="missing")]
    check("relationships-dangling", any(d[0] == "REF-DANGLING" for d in validate_relationships(rel_dangle, rel_records, ev_map)))
    rel_wrong_kind = [dict(rel_ok[0], toRecordId="fam1")]
    check("relationships-family-to-family", any(d[0] == "REF-TYPE-MISMATCH" for d in validate_relationships(rel_wrong_kind, rel_records, ev_map)))
    rel_no_kind_records = {"a1": {"recordId": "a1"}, "cand1": {"recordId": "cand1", "recordKind": "candidate"}}
    rel_no_kind = [dict(rel_ok[0], fromRecordId="a1")]
    check("relationships-missing-recordkind-nocrash",
          any(d[0] == "REF-TYPE-MISMATCH" for d in validate_relationships(rel_no_kind, rel_no_kind_records, ev_map)))
    rel_dup = [rel_ok[0], dict(rel_ok[0])]
    check("relationships-duplicate-id", any(d[0] == "VAL-DUPLICATE-ID" for d in validate_relationships(rel_dup, rel_records, ev_map)))
    for bad_kind in ([], {}, 123, None):
        bad_map = dict(ev_map)
        bad_map["EV-BADKIND"] = {"refId": "EV-BADKIND", "evidenceKind": bad_kind}
        rel_badkind = [dict(rel_ok[0], refId="EV-BADKIND")]
        badkind_codes = {d[0] for d in validate_relationships(rel_badkind, rel_records, bad_map)}
        check(f"relationships-evkind-{type(bad_kind).__name__}", badkind_codes == {"REF-TYPE-MISMATCH"}, str(badkind_codes))
    inv_reg = {"baselineCommit": "0" * 40, "exclusions": []}
    check("inventory-object-valid", validate_inventory_object(sample_inv, inv_reg) == [])
    mixed_inv = {"baselineCommit": "0" * 40, "method": METHOD, "exclusions": [], "files": [
        {"path": 123, "blobId": "0" * 40, "size": 1, "contentSha256": "a" * 64, "familyId": "x", "duplicateGroup": None},
        {"path": "a.bin", "blobId": "0" * 40, "size": 1, "contentSha256": "a" * 64, "familyId": "x", "duplicateGroup": None}]}
    check("inventory-object-mixed-paths-nocrash", any(d[0] == "SCHEMA-TYPE" for d in validate_inventory_object(mixed_inv, inv_reg)))
    unsorted_inv = {"baselineCommit": "0" * 40, "method": METHOD, "exclusions": [], "files": [
        {"path": "b.bin", "blobId": "0" * 40, "size": 1, "contentSha256": "a" * 64, "familyId": "x", "duplicateGroup": None},
        {"path": "a.bin", "blobId": "0" * 40, "size": 1, "contentSha256": "a" * 64, "familyId": "x", "duplicateGroup": None}]}
    check("inventory-object-unsorted", any(d[0] == "INV-ORDER" for d in validate_inventory_object(unsorted_inv, inv_reg)))
    check("disjointness-paths-int-nocrash", any(d[0] == "SCHEMA-TYPE" for d in check_pattern_disjointness([{"recordId": "x", "paths": 123}])))
    check("disjointness-paths-string-nocrash", any(d[0] == "SCHEMA-TYPE" for d in check_pattern_disjointness([{"recordId": "x", "paths": "assets/"}])))
    check("disjointness-overlap", any(d[0] == "PATTERN-OVERLAP" for d in check_pattern_disjointness(
        [{"recordId": "a", "paths": ["x/"]}, {"recordId": "b", "paths": ["x/y.bin"]}])) )
    check("disjointness-valid", check_pattern_disjointness([{"recordId": "a", "paths": ["x/"]}, {"recordId": "b", "paths": ["y.bin"]}]) == [])
    dup_reg = {"families": [{"recordId": "x"}, {"recordId": "x"}], "candidates": []}
    dup_diags, _ = duplicate_record_ids(dup_reg)
    check("duplicate-record-ids", any(d[0] == "VAL-DUPLICATE-ID" for d in dup_diags))

    # Public-entry integration: run_validate/run_generate/atomic_write on a temp git repo.
    def _capture(fn, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = fn(*args)
        return code, buf.getvalue()

    with tempfile.TemporaryDirectory() as td:
        iroot = Path(td)
        git_output(iroot, ["init", "-q"])
        (iroot / "a.txt").write_text("hello\n", encoding="utf-8")
        git_output(iroot, ["add", "a.txt"])
        git_output(iroot, ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init"])
        ibaseline = git_output(iroot, ["rev-parse", "HEAD"]).decode().strip()
        ifam = {"recordId": "fam-int", "recordKind": "family", "scope": "a.txt", "paths": ["a.txt"],
                "presenceState": "present", "retentionDecision": "none-deferred", "retentionRefId": None,
                "bundlingDecision": "none-deferred", "bundlingRefId": None, "intendedUse": "reference-only",
                "layerInventoryStatus": "incomplete", "components": [], "operations": [],
                "attribution": {"statementRefId": None}, "evidenceRefs": [], "promotionHistory": [], "testOnly": False}
        icand = {"recordId": "cand-int", "recordKind": "candidate", "scope": "upstream synthetic",
                 "canonicalUrl": "https://example.invalid/up", "pinKind": "commit-pinned-source", "pinValue": "b" * 40,
                 "layerInventoryStatus": "incomplete", "components": [], "attribution": {"statementRefId": None},
                 "evidenceRefs": [], "testOnly": False}

        def iregistry(families, candidates):
            return {"schemaVersion": 1, "baselineCommit": ibaseline,
                    "exclusions": ["provenance/registry.json", "provenance/inventory.json",
                                   "tools/validate_provenance.py", ".github/workflows/validate.yml", "NOTICE.md"],
                    "evidence": [], "families": families, "candidates": candidates, "relationships": []}

        def iwrite(reg):
            pdir = iroot / "provenance"
            pdir.mkdir(exist_ok=True)
            (pdir / "registry.json").write_text(json.dumps(reg), encoding="utf-8")

        iwrite(iregistry([ifam], [icand]))
        gcode, _ = _capture(run_generate, iroot, None, None, False)
        vcode, vout = _capture(run_validate, iroot)
        check("integration-valid-pass", gcode == 0 and vcode == 0, vout)
        ccode, _ = _capture(run_generate, iroot, None, None, True)
        check("integration-generate-check", ccode == 0)
        ipath = iroot / "provenance" / "inventory.json"
        ipath.write_bytes(ipath.read_bytes() + b" ")
        dcode, dout = _capture(run_generate, iroot, None, None, True)
        check("integration-drift-detected", dcode == 1 and "INV-DRIFT" in dout, dout[:200])
        _capture(run_generate, iroot, None, None, False)
        iwrite(iregistry([ifam], ["x"]))
        mcode, mout = _capture(run_validate, iroot)
        check("integration-nondict-candidate", mcode == 1 and "SCHEMA-TYPE" in mout, mout[:200])
        iwrite(iregistry([], [ifam]))
        mcode, mout = _capture(run_validate, iroot)
        check("integration-family-in-candidates", mcode == 1 and "SCHEMA-ENUM" in mout, mout[:200])
        iwrite(iregistry([icand], []))
        mcode, mout = _capture(run_validate, iroot)
        check("integration-candidate-in-families", mcode == 1, mout[:200])
        iwrite(iregistry(["x"], []))
        mcode, mout = _capture(run_validate, iroot)
        check("integration-nondict-family", mcode == 1 and "SCHEMA-TYPE" in mout, mout[:200])
        iwrite(iregistry([ifam], [icand]))
        _capture(run_generate, iroot, None, None, False)
        inv_before = ipath.read_bytes()
        gen_variants = [
            ("nondict-candidate", [ifam], [[]], "SCHEMA-TYPE"),
            ("nondict-family", [None], [icand], "SCHEMA-TYPE"),
            ("family-in-candidates", [], [ifam], "SCHEMA-ENUM"),
            ("candidate-in-families", [icand], [], "SCHEMA-ENUM"),
            ("missing-kind-family", [{k: v for k, v in ifam.items() if k != "recordKind"}], [icand], "SCHEMA-ENUM"),
            ("missing-kind-candidate", [ifam], [{k: v for k, v in icand.items() if k != "recordKind"}], "SCHEMA-ENUM"),
        ]
        for label, vfams, vcands, code_want in gen_variants:
            iwrite(iregistry(vfams, vcands))
            gcode, gout = _capture(run_generate, iroot, None, None, False)
            check(f"integration-generate-{label}", gcode == 1 and code_want in gout and ipath.read_bytes() == inv_before, gout[:200])
        reg99 = iregistry([ifam], [icand])
        reg99["schemaVersion"] = 99
        iwrite(reg99)
        gcode, gout = _capture(run_generate, iroot, None, None, False)
        check("integration-generate-schema-version", gcode == 1 and "SCHEMA-VERSION" in gout and ipath.read_bytes() == inv_before, gout[:200])
        iwrite(iregistry([ifam], [icand]))
        gcode, gout = _capture(run_generate, iroot, None, None, False)
        check("integration-generate-restored-valid", gcode == 0, gout[:200])
        target = iroot / "out.bin"
        atomic_write(target, b"abc\n")
        check("atomic-write-roundtrip", target.read_bytes() == b"abc\n" and oct(target.stat().st_mode)[-3:] == "644")

    # Classification synthetics
    fams = [("t1", ["themes/Catppuccin/Icons/"]), ("t2", ["themes/Catppuccin - Mocha.theme"])]
    fid, code = classify_path("themes/Catppuccin - Mocha.theme", fams)
    check("classify-boundary-theme", fid == "t2" and code is None)
    fid2, code2 = classify_path("themes/Catppuccin/Icons/x.ico", fams)
    check("classify-boundary-dir", fid2 == "t1" and code2 is None)
    _, code3 = classify_path("unknown.bin", fams)
    check("classify-unmatched", code3 == "COV-UNMATCHED")
    _, code4 = classify_path("x/y.bin", [("a", ["x/"]), ("b", ["x/y.bin"])])
    check("classify-ambiguous", code4 == "COV-AMBIGUOUS")
    cov = coverage_diags(["provenance/new.json"], ["README.md"], ["provenance/registry.json"])
    check("coverage-new-file", any(d[0] == "COV-UNCOVERED-HEAD-FILE" for d in cov))
    check("canonical-drift-detected", not inventory_matches(sample_inv, canonical_bytes(sample_inv)[:-1]))
    cand_bad = make_candidate(patch={"pinValue": REMOVE})
    _, cand_derived, cand_codes = run_fixture_record(cand_bad, ev_map)
    check("candidate-malformed-invalid", cand_derived is None and "SCHEMA-MISSING-FIELD" in cand_codes, str(cand_codes))
    cand_paths = make_candidate(patch={"paths": ["x"]})
    check("candidate-paths-forbidden", "SCHEMA-FORBIDDEN-FIELD" in codes_for(cand_paths))
    mutable_verified = make_candidate(patch={"pinKind": "mutable-canonical-url", "pinValue": "https://example.invalid/upstream",
                                              "components": [candidate_component()]})
    check("candidate-mutable-verified", "VAL-PIN-PERMISSION" in codes_for(mutable_verified))
    return checks


def run_self_test():
    store = synthetic_evidence()
    fixtures, _ = spec_fixtures(store)
    fixtures.extend(regression_fixtures(store))
    failures = []
    total = 0
    for fid, pairs in fixtures:
        for record, expected in pairs:
            total += 1
            diags, derived, codes = run_fixture_record(record, store[0], expected["computed"], expected["enforce"])
            problems = []
            if expected["codes"]:
                if codes != expected["codes"]:
                    problems.append(f"codes expected {expected['codes']} got {codes}")
                if derived is not None:
                    problems.append("invalid fixture derived eligibility")
            else:
                if diags:
                    problems.append(f"unexpected diags {sorted_diag_lines(diags)}")
                elif derived is None:
                    problems.append("no derived result")
                else:
                    if derived["eligibility"] != expected["eligibility"]:
                        problems.append(f"eligibility {derived['eligibility']} != {expected['eligibility']}")
                    if derived["reasonCode"] != expected["reason"]:
                        problems.append(f"reason {derived['reasonCode']} != {expected['reason']}")
                    if expected["aggPermission"] is not None and derived["aggPermission"] != expected["aggPermission"]:
                        problems.append(f"aggP {derived['aggPermission']} != {expected['aggPermission']}")
                    if expected["aggCompliance"] is not None and derived["aggCompliance"] != expected["aggCompliance"]:
                        problems.append(f"aggC {derived['aggCompliance']} != {expected['aggCompliance']}")
                    if derived.get("restrictedComponentIds", []) != expected["restricted"]:
                        problems.append(f"restricted {derived.get('restrictedComponentIds')} != {expected['restricted']}")
            label = f"{fid}:{record.get('recordId')}"
            if problems:
                failures.append((label, "; ".join(problems)))
                print(f"FAIL {label} {'; '.join(problems)}")
            else:
                print(f"PASS {label}")
    control_results = control_checks(store)
    for name, ok, detail in control_results:
        total += 1
        if ok:
            print(f"PASS control:{name}")
        else:
            failures.append((f"control:{name}", detail))
            print(f"FAIL control:{name} {detail}")
    print(f"self-test fixtures+records={total} failures={len(failures)}")
    return 1 if failures else 0


# --- CLI ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(prog="validate_provenance.py", description="Winppuccin provenance validator/generator")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="validate registry and inventory")
    gen = sub.add_parser("generate", help="generate inventory from baseline tree")
    gen.add_argument("--baseline", default=None)
    gen.add_argument("--out", default=None)
    gen.add_argument("--check", action="store_true")
    sub.add_parser("self-test", help="run embedded fixtures and controls")
    return parser


def main(argv=None):
    if sys.version_info < PYTHON_FLOOR:
        print(f"USAGE <runtime> python >= {PYTHON_FLOOR[0]}.{PYTHON_FLOOR[1]} required")
        return 2
    args = build_parser().parse_args(argv)
    if args.command == "self-test":
        return run_self_test()
    try:
        root = repo_root_from(Path.cwd())
        if args.command == "validate":
            return run_validate(root)
        return run_generate(root, args.baseline, args.out, args.check)
    except UsageError as exc:
        print(f"USAGE <git/io> {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
