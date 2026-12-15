import re
from collections import OrderedDict
from typing import Any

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
    merged = OrderedDict(source_meta.get("annotations") or {}, **annotations)
    if merged:
        meta["annotations"] = merged
    return meta


def _pinned_tag_filter(tag: str) -> OrderedDict:
    """includeTag locks the tag; a wider regex in git later allows upgrades.

    semver selects nothing here: it makes flux-operator sort by version, not
    alphabetically, so a wider includeTag exports the highest version.
    A range without a pre-release part never matches a pre-release tag.
    """
    return OrderedDict(
        [
            ("semver", ">=0.0.0-0" if "-" in tag.split("+", 1)[0] else ">=0.0.0"),
            ("includeTag", "^" + re.sub(r"[^0-9A-Za-z_-]", lambda m: "\\" + m.group(), tag) + "$"),
        ]
    )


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
    else:
        version_filter = _pinned_tag_filter(ref["tag"])
    version_filter["limit"] = 1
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
            ("metadata", _metadata(meta)),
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
