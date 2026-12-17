import io
import re
import sys
from collections import OrderedDict
from zoneinfo import ZoneInfo

import click
import yaml
from kubernetes.client.exceptions import ApiException
from rich.console import Console
from rich.syntax import Syntax
from yaml.resolver import BaseResolver

import fetcher
import migrator
import resolver
from converter import convert, override_catalog_registry
from converter.release_chart import (
    cluster_chart_name,
    INSTALLATION_VALUES_CONFIGMAP,
    cluster_chart_provider,
    has_installation_values,
    localize_installation_values,
    protect_from_deletion,
    release_chart_name,
    release_cr_name,
    substitute_release_chart,
)
from converter.wrapped_source import wrap_source
from fetcher import FetchError
from migrator.cleanup import delete_app_and_chart, flux_cleanup_message, verify_migration, verify_wrapped_source
from migrator.release_values import (
    RELEASE_VERSION_VALUE,
    find_release_version_in_helm_release,
    find_release_version_sources,
    get_helm_release,
    remove_release_version,
)
from migrator.resume import resume_app_and_chart
from preflight import PreflightError, check_flux_operator_crds, check_wrappable, run_preflight


_SERVER_METADATA_FIELDS = frozenset({
    "creationTimestamp",
    "generation",
    "managedFields",
    "resourceVersion",
    "selfLink",
    "uid",
})

_SERVER_ANNOTATIONS = frozenset({
    "kubectl.kubernetes.io/last-applied-configuration",
})


def _strip_server_fields(doc: dict) -> dict:
    if "metadata" not in doc:
        return doc
    stripped = {k: v for k, v in doc["metadata"].items() if k not in _SERVER_METADATA_FIELDS}
    if "annotations" in stripped:
        annotations = {k: v for k, v in stripped["annotations"].items()
                       if k not in _SERVER_ANNOTATIONS}
        if annotations:
            stripped["annotations"] = annotations
        else:
            del stripped["annotations"]
    return {**doc, "metadata": stripped}


def _to_yaml_str(docs) -> str:
    def ordered_dict_representer(dumper, data):
        return dumper.represent_mapping(BaseResolver.DEFAULT_MAPPING_TAG, data.items())

    yaml.add_representer(OrderedDict, ordered_dict_representer)
    buf = io.StringIO()
    yaml.dump_all(docs, buf, sort_keys=False, default_flow_style=False)
    return "---\n" + buf.getvalue()


def _dump_highlighted(yaml_str: str):
    Console(file=sys.stdout, highlight=False).print(
        Syntax(yaml_str, "yaml", theme="monokai", word_wrap=True)
    )


@click.group()
def cli():
    pass


def _section(title: str) -> None:
    con = Console(file=sys.stdout, highlight=False)
    con.print()
    con.rule(f"[bold cyan]▌ {title}[/bold cyan]", align="left")


def _resolve_chart_api(api, app: dict):
    kube = (app.get("spec") or {}).get("kubeConfig") or {}
    if kube.get("inCluster") is False:
        secret = kube.get("secret") or {}
        secret_name = secret.get("name", "")
        secret_ns = secret.get("namespace") or app["metadata"]["namespace"]
        return migrator.load_wc_client(migrator.core_client(), secret_name, secret_ns)
    return api


def _load_client_or_exit(context: str | None):
    try:
        return migrator.load_client(context)
    except migrator.MigratorError as e:
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)


def _resolve_chart_api_or_exit(api, app: dict):
    try:
        return _resolve_chart_api(api, app)
    except migrator.MigratorError as e:
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)


def _report_step_result(step) -> None:
    if step.skipped:
        click.echo(f"ℹ️  {step.skip_message}")
    elif step.revert_note is not None:
        click.echo(f"ℹ️  {step.description} — already set, nothing to do.")
    else:
        click.echo(f"✅ {step.description}")


def _run_steps_or_exit(runner: migrator.MigrationRunner, steps: list, assume_yes: bool) -> None:
    for step in steps:
        try:
            runner.run(step)
        except migrator.MigratorError as e:
            click.echo(f"❌ {e}", err=True)
            if assume_yes or click.confirm("Revert changes?", default=True):
                click.echo("Reverting...", err=True)
                try:
                    runner.revert_all()
                except migrator.MigratorError as revert_err:
                    click.echo(f"❌ revert failed: {revert_err}", err=True)
                    click.echo("Some changes may need to be reverted manually.", err=True)
            else:
                click.echo("Skipping revert. Manual steps required to undo changes.", err=True)
            for note in runner.revert_notes:
                click.echo(note, err=True)
            raise SystemExit(1)
        _report_step_result(step)


def _get_app_or_exit(api, namespace: str, name: str, not_found_message: str) -> dict:
    try:
        return api.get_namespaced_custom_object(
            group=migrator._GROUP, version=migrator._VERSION,
            namespace=namespace, plural=migrator._PLURAL, name=name,
        )
    except ApiException as e:
        if e.status == 404:
            click.echo(f"ℹ️  {not_found_message}")
            raise SystemExit(0)
        click.echo(
            f"❌ failed to fetch App {namespace}/{name}: {migrator._api_message(e)}", err=True
        )
        raise SystemExit(1)


def _delete_and_report(api, chart_api, app: dict) -> None:
    try:
        notes = delete_app_and_chart(api, chart_api, app)
    except migrator.MigratorError as e:
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)
    for note in notes:
        click.echo(f"ℹ️  {note}")
    if notes:
        click.echo("✅ App CR deleted.")
    else:
        click.echo("✅ App CR and Chart CR deleted.")


def _release_version_leftovers_or_exit(helm_release: dict) -> list:
    try:
        return find_release_version_sources(migrator.core_client(), helm_release)
    except migrator.MigratorError as e:
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)


def _announce_release_version_removal(leftovers) -> None:
    for source in leftovers:
        click.echo(
            f"Will remove {RELEASE_VERSION_VALUE} from {source} — the Release chart carries it. "
            f"The YAML under that key is rewritten; comments are not preserved."
        )


def _delete_prompt(leftovers) -> str:
    if leftovers:
        return f"Remove {RELEASE_VERSION_VALUE} and delete App CR and Chart CR?"
    return "Delete App CR and Chart CR?"


def _remove_release_version_and_report(leftovers) -> None:
    core_api = migrator.core_client()
    for source in leftovers:
        try:
            remove_release_version(core_api, source)
        except migrator.MigratorError as e:
            click.echo(f"❌ {e}", err=True)
            raise SystemExit(1)
        click.echo(f"✅ Removed {RELEASE_VERSION_VALUE} from {source}.")


def _resume_and_report(api, chart_api, app: dict) -> None:
    try:
        notes = resume_app_and_chart(api, chart_api, app)
    except migrator.MigratorError as e:
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)
    for note in notes:
        click.echo(f"ℹ️  {note}")
    if notes:
        click.echo("✅ App CR unpaused.")
    else:
        click.echo("✅ App CR and Chart CR unpaused.")


def _host_only(value: str) -> str:
    return value.rpartition("://")[2]


def _validate_registry_override(ctx, param, value):
    if value is None:
        return None
    value = value.removesuffix("/")
    host = _host_only(value)
    if not host or any(c in host for c in "/?#"):
        raise click.BadParameter(
            f'"{value}" is not a registry host; pass a host like gsociprivate.azurecr.io '
            "or registry.local:5000, optionally with a scheme, but without a path, query, or fragment",
            param_hint="--override-registry-url",
        )
    return value


_GO_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")
_GO_DURATION_SECONDS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}
# flux-operator refuses a non-zero window shorter than twice the RSIP reconcile timeout (2m by default).
_MIN_WINDOW_SECONDS = 240


def _go_duration_seconds(value: str) -> float | None:
    if not re.fullmatch(f"(?:{_GO_DURATION_PART.pattern})+", value):
        return None
    return sum(float(n) * _GO_DURATION_SECONDS[unit] for n, unit in _GO_DURATION_PART.findall(value))


_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
_DAYS = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"]
# (low, high, names) per field, as the standard cron parser of flux-operator reads them.
_CRON_FIELDS = [(0, 59, []), (0, 23, []), (1, 31, []), (1, 12, _MONTHS), (0, 6, _DAYS)]


def _cron_value(token: str, low: int, names: list) -> int | None:
    if token.upper() in names:
        return names.index(token.upper()) + low
    return int(token) if token.isdigit() else None


def _cron_field_ok(field: str, low: int, high: int, names: list) -> bool:
    for part in field.split(","):
        span, slash, step = part.partition("/")
        if slash and not (step.isdigit() and int(step) > 0):
            return False
        if span in ("*", "?"):
            continue
        first, dash, last = span.partition("-")
        start, end = _cron_value(first, low, names), _cron_value(last if dash else first, low, names)
        if start is None or end is None or not low <= start <= end <= high:
            return False
    return True


def _schedule_problem(cron: str, window: str, time_zone: str) -> str | None:
    fields = cron.split()
    if len(fields) != 5:
        return "the cron expression needs 5 fields"
    if not all(_cron_field_ok(f, *spec) for f, spec in zip(fields, _CRON_FIELDS)):
        return "a cron field has a value out of range, e.g. minute 0-59, hour 0-23, day of week 0-6"
    seconds = _go_duration_seconds(window)
    if seconds is None or seconds < _MIN_WINDOW_SECONDS:
        return "the window must be a Go duration of at least 4m, e.g. 8h"
    try:
        ZoneInfo(time_zone)
    except (ValueError, KeyError):
        return "the time zone must be an IANA name, e.g. Europe/Berlin"
    return None


def _parse_schedules(ctx, param, entries) -> list[dict]:
    schedules = []
    for entry in entries:
        parts = entry.split(";")
        if len(parts) not in (2, 3):
            problem = "use CRON;WINDOW or CRON;WINDOW;TZ"
        else:
            cron, window, time_zone = (*parts, "UTC")[:3]
            problem = _schedule_problem(cron, window, time_zone)
        if problem:
            raise click.BadParameter(f'"{entry}": {problem}', param_hint="--schedule")
        schedules.append({"cron": cron, "window": window, "timeZone": time_zone})
    return schedules


def _parse_values_keys(entries) -> dict[tuple[str, str], str]:
    overrides = {}
    for entry in entries:
        left, sep, key = entry.partition("=")
        kind, slash, cfg_name = left.partition("/")
        if not sep or not slash or not kind or not cfg_name or not key:
            raise click.BadParameter(
                f'"{entry}" is not in KIND/NAME=KEY form, e.g. ConfigMap/my-cm=values.yaml',
                param_hint="--values-key",
            )
        overrides[(kind, cfg_name)] = key
    return overrides


@cli.command()
@click.option("--name", required=True)
@click.option("--namespace", required=True)
@click.option("--context", "context", default=None)
@click.option("--dry-run", is_flag=True, default=False)
@click.option("--output", "output_file", type=click.Path(writable=True, dir_okay=False), default=None)
@click.option(
    "--assume-yes", "-y", "assume_yes", is_flag=True, default=False,
    help="Auto-confirm the proceed and revert-on-failure prompts (never the destructive "
         "delete of App/Chart CRs — that's this command's own prompt; the sibling "
         "`cleanup` command's -y does skip its delete prompt). Combine with --values-key "
         "for a fully non-interactive run.",
)
@click.option(
    "--values-key", "values_key", multiple=True, metavar="KIND/NAME=KEY",
    help="Pre-answer the valuesKey prompt for a multi-key ConfigMap/Secret, "
         "e.g. --values-key ConfigMap/my-cm=values.yaml. Repeatable.",
)
@click.option(
    "--pull-secret", "pull_secret", default=None, metavar="NAME",
    help="Name of an existing Secret holding catalog credentials. Emitted as spec.secretRef "
         "on the generated OCIRepository or HelmRepository. Must be in the App CR's namespace "
         "— Flux does not resolve it across namespaces.",
)
@click.option(
    "--override-registry-url", "registry_override", default=None, metavar="HOST",
    callback=_validate_registry_override,
    help="Replace the registry host of the catalog URL, e.g. gsociprivate.azurecr.io. "
         "Host and optional port only — the chart path from the Catalog CR is kept. "
         "Use it when the installation pulls charts from a mirror of the catalog's registry.",
)
@click.option(
    "--ignore-app-status", "ignore_app_status", is_flag=True, default=False,
    help="Migrate even when the App CR is not deployed (release status other than deployed, or "
         "status.version differing from spec.version). Skips only that check.",
)
@click.option(
    "--schedule", "schedules", multiple=True, metavar="CRON;WINDOW[;TZ]", callback=_parse_schedules,
    help="Wrap the OCIRepository in a Flux Operator ResourceSet whose input provider applies version "
         "changes only in this window, e.g. '0 8 * * 1-5;8h;Europe/Berlin'. Repeatable.",
)
def migrate_cmd(name, namespace, context, dry_run, output_file, assume_yes, values_key, pull_secret,
                registry_override, ignore_app_status, schedules):
    _section("Fetch")
    click.echo(f'Fetching "{name}" from namespace "{namespace}"...')
    try:
        result = fetcher.fetch(name, namespace, context, pull_secret, flux_operator_crds=bool(schedules))
    except FetchError as e:
        click.echo("", err=True)
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)
    app, catalog = result.app, result.catalog
    _dump_highlighted(_to_yaml_str([_strip_server_fields(app)]))

    release_chart = result.release_chart
    localized = bool(release_chart) and has_installation_values(app)
    source_app = localize_installation_values(app) if localized else app

    _section("Preflight checks")
    issues = run_preflight(
        source_app, catalog, result.referenced_configs, result.dependency_helm_releases,
        pull_secret_name=pull_secret, pull_secret=result.pull_secret,
        registry_override=registry_override,
        ignore_app_status=ignore_app_status,
        release_chart=result.release_chart,
        schedules=schedules,
        flux_operator_crds=result.flux_operator_crds,
    )
    warnings = [i for i in issues if not isinstance(i, PreflightError)]
    errors = [i for i in issues if isinstance(i, PreflightError)]
    for issue in warnings + errors:
        click.echo(issue.display(), err=True)
    if errors:
        raise SystemExit(1)
    if result.dependency_helm_releases:
        ns = app.get("metadata", {}).get("namespace", "")
        checked = ", ".join(f"{ns}/{name}" for name in result.dependency_helm_releases)
        click.echo(
            f"ℹ️  Dependency check passed for HelmRelease `{checked}` based on `app-operator.giantswarm.io/depends-on` annotation of App CR. Verifies existence only — readiness is enforced by Flux at runtime.",
            err=True,
        )
    if localized:
        click.echo(
            f"ℹ️  {INSTALLATION_VALUES_CONFIGMAP} read from its copy in {namespace} (synced there by "
            f"Kyverno) instead of giantswarm — Flux can only read values from the HelmRelease's namespace.",
            err=True,
        )
    if release_chart:
        provider, release_version = release_chart.provider, release_chart.release_version
        click.echo(
            f"ℹ️  Release chart substitution: {cluster_chart_name(provider)}@{app['spec']['version']} → "
            f"{release_chart_name(provider)}@{release_version} "
            f"(Release CR {release_cr_name(provider, release_version)})",
            err=True,
        )
    if not issues:
        click.echo("No issues found")
    else:
        click.echo(f"{len(warnings)} warning(s), 0 errors")

    _section("Resolve")
    try:
        resolution = resolver.resolve(
            source_app,
            result.referenced_configs,
            overrides=_parse_values_keys(values_key),
            assume_yes=assume_yes,
        )
    except resolver.ResolverError as e:
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)

    _section("Generated Flux resources")
    if registry_override:
        catalog = override_catalog_registry(catalog, registry_override)
        click.echo(f"ℹ️  Registry host overridden to {_host_only(registry_override)}.")
    if release_chart:
        source_app = substitute_release_chart(source_app, release_chart.provider, release_chart.release_version)
        source_app = protect_from_deletion(source_app)
    docs = convert(source_app, catalog, resolution, pull_secret)
    gitops_docs = docs
    wrap = bool(schedules) or bool(release_chart)
    if wrap:
        gitops_docs = wrap_source(docs[0], docs[1]["spec"].get("serviceAccountName"), schedules) + docs[1:]
    yaml_str = _to_yaml_str(gitops_docs)
    _dump_highlighted(yaml_str)

    if output_file:
        with open(output_file, "w") as f:
            f.write(yaml_str)
        click.echo(f"\n✅ Conversion result saved to {output_file}!")

    if dry_run:
        click.echo("\n✅ Dry run complete — halting before live migration.")
        raise SystemExit(0)

    _section("Confirm")
    if assume_yes:
        click.echo("Proceeding with live migration (--assume-yes).")
    elif not click.confirm("Proceed with live migration?"):
        raise SystemExit(0)

    _section(f"Suspend {namespace}/{name}")
    api = _load_client_or_exit(context)

    runner = migrator.MigrationRunner()
    console = Console(file=sys.stdout, highlight=False)
    chart_api = _resolve_chart_api_or_exit(api, app)
    steps = [
        migrator.DisableFluxReconcileApp(api, app),
        migrator.SuspendApp(api, app),
        migrator.SuspendChart(chart_api, app),
        migrator.ApplyFluxResources(api, docs),
        migrator.MonitorHelmRelease(api, docs[1], console=console),
    ]
    if wrap:
        wrapped = gitops_docs[:2]
        steps += [
            migrator.ApplyWrappedSource(api, wrapped, docs[0]["spec"]["ref"]["tag"]),
            migrator.MonitorWrappedSource(api, wrapped, docs[0], [docs[1]], docs[0]["spec"]["ref"]["tag"]),
        ]

    _run_steps_or_exit(runner, steps, assume_yes)

    _section("Clean-up")
    if migrator.is_flux_managed(app):
        click.echo(flux_cleanup_message(app, context))
    else:
        leftovers = _release_version_leftovers_or_exit(docs[1]) if release_chart else []
        _announce_release_version_removal(leftovers)
        if click.confirm(_delete_prompt(leftovers), default=False):
            _remove_release_version_and_report(leftovers)
            _delete_and_report(api, chart_api, app)


cli.add_command(migrate_cmd, name="migrate")


@cli.command()
@click.option("--name", required=True)
@click.option("--namespace", required=True)
@click.option("--context", "context", default=None)
@click.option("--dry-run", is_flag=True, default=False)
@click.option(
    "--assume-yes", "-y", "assume_yes", is_flag=True, default=False,
    help="Auto-confirm the delete prompt. Skips no safety check.",
)
def cleanup_cmd(name, namespace, context, dry_run, assume_yes):
    _section("Fetch")
    api = _load_client_or_exit(context)

    app = _get_app_or_exit(
        api, namespace, name, f"App {namespace}/{name} not found — nothing to clean up."
    )

    _section("Verify")
    failures = verify_migration(api, app)
    leftovers = []
    if not failures and cluster_chart_provider(app):
        try:
            helm_release = get_helm_release(api, app)
            leftovers = find_release_version_sources(migrator.core_client(), helm_release)
        except migrator.MigratorError as e:
            failures.append(str(e))
        else:
            failures += [
                f"{finding} — remove it from the HelmRelease (in your gitops repository if Flux manages "
                f"it), then re-run"
                for finding in find_release_version_in_helm_release(helm_release)
            ]
        if leftovers and migrator.is_flux_managed(app):
            failures += [
                f"{source} still sets {RELEASE_VERSION_VALUE} — remove it from your gitops repository, "
                f"let Flux reconcile, then re-run"
                for source in leftovers
            ]
    if failures:
        for failure in failures:
            click.echo(f"❌ {failure}", err=True)
        raise SystemExit(1)
    click.echo("✅ Migration verified — HelmRelease is ready and adopted.")

    _section("Delete")
    chart_api = _resolve_chart_api_or_exit(api, app)

    chart_name = migrator.chart_cr_name(app)
    click.echo(
        f"Will delete Chart {migrator._CHART_NAMESPACE}/{chart_name} and App {namespace}/{name}."
    )
    if migrator.is_flux_managed(app):
        click.echo(
            "⚠️  This does not verify the App CR was removed from your gitops repo. "
            "If it is still there, Flux will re-apply it."
        )
    _announce_release_version_removal(leftovers)

    if dry_run:
        click.echo("\n✅ Dry run complete — halting before deletion.")
        raise SystemExit(0)

    if not (assume_yes or click.confirm(_delete_prompt(leftovers), default=False)):
        raise SystemExit(0)

    _remove_release_version_and_report(leftovers)
    _delete_and_report(api, chart_api, app)


cli.add_command(cleanup_cmd, name="cleanup")


@cli.command()
@click.option("--name", required=True)
@click.option("--namespace", required=True)
@click.option("--context", "context", default=None)
def suspend_cmd(name, namespace, context):
    _section("Fetch")
    api = _load_client_or_exit(context)

    app = _get_app_or_exit(
        api, namespace, name,
        f"App {namespace}/{name} not found — nothing to suspend "
        f"(can't look up the Chart CR without it).",
    )

    _section("Suspend")
    chart_api = _resolve_chart_api_or_exit(api, app)

    for step in (
        migrator.SuspendApp(api, app),
        migrator.SuspendChart(chart_api, app, tolerate_missing=True),
    ):
        try:
            step.apply()
        except migrator.MigratorError as e:
            click.echo(f"❌ {e}", err=True)
            raise SystemExit(1)
        _report_step_result(step)


cli.add_command(suspend_cmd, name="suspend")


@cli.command()
@click.option("--name", required=True)
@click.option("--namespace", required=True)
@click.option("--context", "context", default=None)
def resume_cmd(name, namespace, context):
    _section("Fetch")
    api = _load_client_or_exit(context)

    app = _get_app_or_exit(
        api, namespace, name,
        f"App {namespace}/{name} not found — nothing to resume "
        f"(can't look up the Chart CR without it).",
    )

    _section("Resume")
    chart_api = _resolve_chart_api_or_exit(api, app)

    _resume_and_report(api, chart_api, app)


cli.add_command(resume_cmd, name="resume")


_OCI_GVP = {"group": "source.toolkit.fluxcd.io", "version": "v1", "plural": "ocirepositories"}
_GITOPS_KEY_PREFIXES = ("kustomize.toolkit.fluxcd.io/", "reconcile.fluxcd.io/")


def _wrap_input(oci_repository: dict) -> dict:
    """The live OCIRepository as git would hold it: no server fields, no status, no Flux bookkeeping."""
    doc = _strip_server_fields({k: v for k, v in oci_repository.items() if k != "status"})
    meta = dict(doc["metadata"])
    for key in ("labels", "annotations"):
        kept = {k: v for k, v in (meta.get(key) or {}).items() if not k.startswith(_GITOPS_KEY_PREFIXES)}
        if kept:
            meta[key] = kept
        else:
            meta.pop(key, None)
    return {**doc, "metadata": meta}


def _chart_referrers(api: migrator.client.CustomObjectsApi, namespace: str, name: str) -> list:
    try:
        items = api.list_namespaced_custom_object(
            group=migrator._HR_GROUP, version=migrator._HR_VERSION, namespace=namespace,
            plural=migrator._HR_PLURAL,
        ).get("items") or []
    except ApiException as e:
        click.echo(f"❌ failed to list HelmReleases in {namespace}: {migrator._api_message(e)}", err=True)
        raise SystemExit(1)
    return [
        hr for hr in items
        if ((ref := (hr.get("spec") or {}).get("chartRef") or {}).get("kind") == "OCIRepository"
            and ref.get("name") == name and ref.get("namespace", namespace) == namespace)
    ]


@cli.command()
@click.option("--name", required=True, help="Name of the OCIRepository to wrap.")
@click.option("--namespace", required=True)
@click.option("--context", "context", default=None)
@click.option("--dry-run", is_flag=True, default=False)
@click.option("--output", "output_file", type=click.Path(writable=True, dir_okay=False), default=None)
@click.option(
    "--assume-yes", "-y", "assume_yes", is_flag=True, default=False,
    help="Auto-confirm the proceed and revert-on-failure prompts.",
)
@click.option(
    "--schedule", "schedules", multiple=True, metavar="CRON;WINDOW[;TZ]", callback=_parse_schedules,
    help="Apply version changes only in this window, e.g. '0 8 * * 1-5;8h;Europe/Berlin'. Repeatable.",
)
@click.option(
    "--check", "check", is_flag=True, default=False,
    help="Change nothing: check that the wrapped source is ready and that git no longer holds the OCIRepository.",
)
def wrap_source_cmd(name, namespace, context, dry_run, output_file, assume_yes, schedules, check):
    """Wrap an existing OCIRepository in a ResourceSetInputProvider and a ResourceSet (ADR 0040)."""
    _section("Fetch")
    api = _load_client_or_exit(context)
    try:
        oci_repository = api.get_namespaced_custom_object(namespace=namespace, name=name, **_OCI_GVP)
    except ApiException as e:
        detail = "not found" if e.status == 404 else f"could not be read: {migrator._api_message(e)}"
        click.echo(f"❌ OCIRepository {namespace}/{name} {detail}", err=True)
        raise SystemExit(1)

    if check:
        _section("Verify")
        failures = verify_wrapped_source(api, oci_repository)
        for failure in failures:
            click.echo(f"❌ {failure}", err=True)
        if failures:
            raise SystemExit(1)
        click.echo("✅ Wrapped source verified — the ResourceSet manages the OCIRepository.")
        return

    referrers = _chart_referrers(api, namespace, name)
    try:
        crds = fetcher._fetch_flux_operator_crds()
    except FetchError as e:
        click.echo(f"❌ {e}", err=True)
        raise SystemExit(1)
    _dump_highlighted(_to_yaml_str([_strip_server_fields(oci_repository)]))

    _section("Preflight checks")
    errors = check_wrappable(oci_repository, referrers) + check_flux_operator_crds(crds)
    for issue in errors:
        click.echo(issue.display(), err=True)
    if errors:
        raise SystemExit(1)
    click.echo("No issues found")
    tag = oci_repository["status"]["artifact"]["revision"].split("@")[0]

    _section("Generated Flux resources")
    source = _wrap_input(oci_repository)
    account = (referrers[0].get("spec") or {}).get("serviceAccountName")
    wrapped = wrap_source(source, account, schedules)
    click.echo(
        f"In your gitops repository, remove OCIRepository {namespace}/{name} and add these objects "
        f"(the ResourceSet now renders the OCIRepository at {tag}):"
    )
    yaml_str = _to_yaml_str(wrapped)
    _dump_highlighted(yaml_str)
    if output_file:
        with open(output_file, "w") as f:
            f.write(yaml_str)
        click.echo(f"\n✅ Wrapped source saved to {output_file}!")

    if dry_run:
        click.echo("\n✅ Dry run complete — halting before the live wrap.")
        raise SystemExit(0)

    _section("Confirm")
    if assume_yes:
        click.echo("Proceeding with the live wrap (--assume-yes).")
    elif not click.confirm("Proceed with the live wrap?"):
        raise SystemExit(0)

    _section(f"Wrap {namespace}/{name}")
    _run_steps_or_exit(migrator.MigrationRunner(), [
        migrator.DisableFluxReconcileSource(api, oci_repository),
        migrator.ApplyWrappedSource(api, wrapped, tag, original_source=oci_repository),
        migrator.MonitorWrappedSource(api, wrapped, source, referrers, tag),
    ], assume_yes)

    if migrator.is_flux_managed(oci_repository):
        verify_cmd = f"python main.py wrap-source --name {name} --namespace {namespace} --check"
        if context:
            verify_cmd += f" --context {context}"
        _section("Next steps")
        click.echo(f"Commit the change above to your gitops repository, let Flux reconcile, then run:\n  {verify_cmd}")


cli.add_command(wrap_source_cmd, name="wrap-source")

if __name__ == "__main__":
    cli()
