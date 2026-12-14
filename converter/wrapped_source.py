from collections import OrderedDict
from typing import Any

_API_VERSION = "fluxcd.controlplane.io/v1"
_RSIP_KIND = "ResourceSetInputProvider"
# An empty export renders nothing, and the ResourceSet then garbage-collects the source.
_EXPORT_NOT_EMPTY = "has(status.exportedInputs) && size(status.exportedInputs) > 0"
# The same token in requestedAt and forceAt runs the first export also outside a schedule window.
_DAY_0_TOKEN = "appcr-to-helmrelease-converter"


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


def wrap_source(
    oci_repository: dict,
    service_account: str | None = None,
    schedules: list | None = None,
) -> list:
    meta = oci_repository["metadata"]
    spec = oci_repository["spec"]
    name, namespace = meta["name"], meta["namespace"]
    ref = spec["ref"]
    # A pinned tag becomes an exact range; a semver source keeps its range and tag filter.
    version_filter = OrderedDict([("semver", ref.get("semver", ref.get("tag")))])
    if "semverFilter" in ref:
        version_filter["includeTag"] = ref["semverFilter"]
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
                    **{
                        "fluxcd.controlplane.io/reconcileEvery": spec["interval"],
                        "reconcile.fluxcd.io/requestedAt": _DAY_0_TOKEN,
                        "reconcile.fluxcd.io/forceAt": _DAY_0_TOKEN,
                    },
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
