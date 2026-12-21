import re
from collections import OrderedDict
from typing import Any

from converter.release_chart import PREVENT_DELETION_LABEL
from converter.resources import LAST_APPLIED_ANNOTATION

_API_VERSION = "fluxcd.controlplane.io/v1"
_RSIP_KIND = "ResourceSetInputProvider"
# An empty export renders nothing, and the ResourceSet then garbage-collects the source.
_EXPORT_NOT_EMPTY = "has(status.exportedInputs) && size(status.exportedInputs) > 0"


def _metadata(source_meta: dict, **annotations: str) -> OrderedDict:
    meta = OrderedDict(
        [("name", source_meta["name"]), ("namespace", source_meta["namespace"])]
    )
    if source_meta.get("labels"):
        meta["labels"] = OrderedDict(source_meta["labels"])
    copied = (source_meta.get("annotations") or {}).items()
    merged = OrderedDict(((k, v) for k, v in copied if k != LAST_APPLIED_ANNOTATION), **annotations)
    if merged:
        meta["annotations"] = merged
    return meta


def _output_metadata(source_meta: dict) -> OrderedDict:
    """The rendered source is only an output: deletion protection stays on the RSIP and
    ResourceSet, so deleting them garbage-collects the source."""
    meta = _metadata(source_meta)
    labels = meta.get("labels", {})
    labels.pop(PREVENT_DELETION_LABEL, None)
    if not labels:
        meta.pop("labels", None)
    return meta


# The version parser of flux-operator: 3 dot-separated parts and the semver regex of
# Masterminds/semver v3 (fluxcd/pkg/version.ParseVersion).
_NUM = r"(?:0|[1-9]\d*)"
_PRE = r"(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
_SEMVER = re.compile(
    rf"v?{_NUM}\.{_NUM}\.{_NUM}(?:-{_PRE}(?:\.{_PRE})*)?(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?"
)


def pinned_tag_filter(tag: str) -> OrderedDict:
    """includeTag locks the tag; a wider regex in git later allows upgrades.

    semver selects nothing here: it makes flux-operator sort by version, not
    alphabetically, so a wider includeTag exports the highest version.
    A range without a pre-release part never matches a pre-release tag.
    flux-operator drops a tag that is not a version when a range is set: such a tag gets no range.
    """
    version_filter = OrderedDict()
    if _SEMVER.fullmatch(tag):
        version_filter["semver"] = ">=0.0.0-0" if "-" in tag.split("+", 1)[0] else ">=0.0.0"
    version_filter["includeTag"] = "^" + re.sub(r"[^0-9A-Za-z_-]", lambda m: "\\" + m.group(), tag) + "$"
    version_filter["limit"] = 1
    return version_filter


def wrap_source(
    oci_repository: dict,
    service_account: str | None = None,
    schedules: list | None = None,
) -> list:
    meta = oci_repository["metadata"]
    spec = oci_repository["spec"]
    name, namespace = meta["name"], meta["namespace"]
    ref = spec["ref"]
    if "semver" in ref:
        # A semver source keeps its range and tag filter.
        version_filter = OrderedDict([("semver", ref["semver"])])
        if "semverFilter" in ref:
            version_filter["includeTag"] = ref["semverFilter"]
        version_filter["limit"] = 1
    else:
        version_filter = pinned_tag_filter(ref["tag"])
    rsip_spec = OrderedDict(
        [
            ("type", "OCIArtifactTag"),
            ("url", spec["url"]),
            ("filter", version_filter),
        ]
    )
    if "secretRef" in spec:
        rsip_spec["secretRef"] = spec["secretRef"]
    if schedules:
        rsip_spec["schedule"] = schedules
    rsip = OrderedDict(
        [
            ("apiVersion", _API_VERSION),
            ("kind", _RSIP_KIND),
            (
                "metadata",
                _metadata(
                    meta,
                    **{"fluxcd.controlplane.io/reconcileEvery": spec["interval"]},
                ),
            ),
            ("spec", rsip_spec),
        ]
    )
    rendered = OrderedDict(
        [
            ("apiVersion", oci_repository["apiVersion"]),
            ("kind", "OCIRepository"),
            ("metadata", _output_metadata(meta)),
            (
                "spec",
                OrderedDict(spec, ref=OrderedDict(tag="<< inputs.tag | quote >>")),
            ),
        ]
    )
    rset: OrderedDict[str, Any] = OrderedDict(
        [
            ("apiVersion", _API_VERSION),
            ("kind", "ResourceSet"),
            ("metadata", _metadata(meta)),
            (
                "spec",
                OrderedDict(
                    [
                        (
                            "inputsFrom",
                            [
                                OrderedDict(
                                    [
                                        ("apiVersion", _API_VERSION),
                                        ("kind", _RSIP_KIND),
                                        ("name", name),
                                    ]
                                )
                            ],
                        ),
                        (
                            "dependsOn",
                            [
                                OrderedDict(
                                    [
                                        ("apiVersion", _API_VERSION),
                                        ("kind", _RSIP_KIND),
                                        ("name", name),
                                        ("namespace", namespace),
                                        ("ready", True),
                                        ("readyExpr", _EXPORT_NOT_EMPTY),
                                    ]
                                )
                            ],
                        ),
                        ("resources", [rendered]),
                    ]
                ),
            ),
        ]
    )
    if service_account:
        rset["spec"]["serviceAccountName"] = service_account
    return [rsip, rset]
