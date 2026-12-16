#!/usr/bin/env python
"""
Extract FHIR resources produced by dbt from Postgres, validate them, and hand
them off to the configured consumers (currently: a Dewrangle JSON manifest).

All resources live in a single table, uniquely keyed by (id, resource_type),
which is expected to provide at minimum:
    id             -- a row identifier (not unique on its own)
    resource_type  -- the FHIR resourceType, e.g. 'Patient'
    resource       -- the rendered FHIR resource as JSON/JSONB

This mirrors the shape dbt currently produces -- see tests/data/dbt_fhir.json
for an example export.
"""

import argparse
import json
import logging
import sys
from importlib.metadata import version
from typing import Callable, Iterable, Iterator

from car_utils import setup_logging
from sqlalchemy import create_engine, text

from .config import AppConfig, DbConfig, load_config
from .exceptions import FhirValidationError, PayloadDecodeError
from .fhir_consumers import (
    DewrangleJSON,
    ResourceConsumer,
    ResourceSummary,
    ValidateResourceBasic,
)
from .report import (
    FailureReporter,
    default_console,
    render_decode_error,
    render_failure,
)


def stream_table(
    engine,
    db_config: DbConfig,
    schema: str,
    ids: list[str] | None = None,
    resource_types: list[str] | None = None,
    chunksize: int = 1000,
) -> Iterator[tuple]:
    """Yield (id, resource_type, resource) rows from the fhir_resources table.

    With no filters, every row is streamed. `ids` and `resource_types`, when
    given, are combined with AND -- e.g. passing both narrows to just those
    ids that are also one of those resource types.
    """
    clauses = []
    params: dict = {}
    if ids:
        clauses.append(f"{db_config.id_column} = ANY(:ids)")
        params["ids"] = list(ids)
    if resource_types:
        clauses.append(f"{db_config.resource_type_column} = ANY(:resource_types)")
        params["resource_types"] = list(resource_types)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

    query = text(
        f"SELECT {db_config.id_column}, {db_config.resource_type_column}, "
        f"{db_config.resource_column} FROM {schema}.{db_config.table}{where}"
    )
    with engine.connect() as conn:
        result = conn.execution_options(stream_results=True).execute(query, params)
        for partition in result.partitions(chunksize):
            for row in partition:
                yield row


def coerce_payload(table: str, row_id, resource) -> dict:
    """psycopg returns JSONB columns already decoded to dict; tolerate a raw
    JSON string too, in case the column is plain text/varchar."""
    if isinstance(resource, dict):
        return resource
    try:
        return json.loads(resource)
    except (TypeError, json.JSONDecodeError) as e:
        raise PayloadDecodeError(
            table=table, row_id=row_id, raw=resource, cause=e
        ) from e


def process_rows(
    rows: Iterable[tuple],
    consumers: list[ResourceConsumer],
    table: str,
    on_invalid: Callable[[FhirValidationError], None] | None = None,
) -> tuple[int, int]:
    """Feed (id, resource_type, resource) rows through the consumers in order.

    A consumer that rejects a resource raises FhirValidationError; the
    consumers after it (e.g. the Dewrangle manifest) don't see that resource.
    With `on_invalid`, the error is handed to it and the run goes on;
    without, it propagates. Returns (valid, invalid) counts.
    """
    valid = invalid = 0
    for row_id, resource_type, resource in rows:
        payload = coerce_payload(table, row_id, resource)
        raw = json.dumps(payload)
        try:
            for consumer in consumers:
                consumer(template_name=resource_type, resource=raw, payload=payload)
        except FhirValidationError as err:
            if err.row_id is None:
                err.row_id = row_id
            if err.resource is None:
                err.resource = payload
            if on_invalid is None:
                raise
            on_invalid(err)
            invalid += 1
            continue
        valid += 1
    return valid, invalid


def run_extract(
    config: AppConfig,
    consumers: Iterable[ResourceConsumer],
    schema: str,
    ids: list[str] | None = None,
    resource_types: list[str] | None = None,
    on_invalid: Callable[[FhirValidationError], None] | None = None,
) -> ResourceSummary:
    """Stream the configured table through each consumer in turn.

    Without `on_invalid`, raises FhirValidationError on the first bad
    resource; with it, reports each bad resource there and carries on (bad
    resources never reach later consumers). PayloadDecodeError always
    propagates: a row that isn't JSON means the table itself is wrong.
    """
    engine = create_engine(config.db.uri)
    summary = ResourceSummary()
    all_consumers = [*consumers, summary]
    table = config.db.table

    try:
        logging.info(
            f"Extracting '{schema}.{table}'"
            + (f" ids={ids}" if ids else "")
            + (f" resource_types={resource_types}" if resource_types else "")
        )
        rows = stream_table(
            engine, config.db, schema=schema, ids=ids, resource_types=resource_types
        )
        valid, invalid = process_rows(rows, all_consumers, table, on_invalid=on_invalid)
        logging.info(
            f"{valid + invalid} resource(s) extracted"
            + (f", {invalid} invalid" if invalid else "")
        )
        summary.reset(f"'{table}' complete")
    finally:
        engine.dispose()

    return summary


def _full_reports(value: str) -> int | None:
    if value == "all":
        return None
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0 or 'all'")
    return n


def run():
    parser = argparse.ArgumentParser(
        description="Extract FHIR resources from Postgres, validate, and load to Dewrangle"
    )
    parser.add_argument("config", help="Path to the YAML configuration file")
    parser.add_argument(
        "--id",
        dest="ids",
        nargs="+",
        help="Only extract these resource ids (default: all)",
    )
    parser.add_argument(
        "--resource-type",
        dest="resource_types",
        nargs="+",
        help="Only extract these FHIR resource types (default: all)",
    )
    parser.add_argument(
        "-l",
        "--log-level",
        default="INFO",
        choices=["NOTSET", "DEBUG", "INFO", "WARN", "ERROR", "CRITICAL"],
        help="Log level",
    )
    parser.add_argument(
        "--schema", default="dev_include_access", help="Schema data can be found inside"
    )
    parser.add_argument(
        "-d",
        "--dewrangle-output",
        default=None,
        help="Path to the dewrangle output .json file",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop at the first invalid resource (default: report them all)",
    )
    parser.add_argument(
        "--full-reports",
        type=_full_reports,
        default=5,
        metavar="N",
        help="Show the first N invalid resources of each type in full, the rest "
        "as one line each; 'all' for no limit (default: 5)",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('spit-fhir')}"
    )
    args = parser.parse_args()
    setup_logging(args.log_level)

    config = load_config(args.config)

    dewrangle = DewrangleJSON(
        filename=args.dewrangle_output or config.dewrangle.output_file,
        buffersize=config.dewrangle.buffer_size,
    )
    consumers = [ValidateResourceBasic(), dewrangle]

    console = default_console()
    reporter = FailureReporter(console, full_reports=args.full_reports)

    try:
        summary = run_extract(
            config,
            consumers,
            ids=args.ids,
            resource_types=args.resource_types,
            schema=args.schema,
            on_invalid=None if args.fail_fast else reporter,
        )
    except FhirValidationError as err:
        console.print(render_failure(err))
        logging.error("Stopped at the first invalid resource (--fail-fast)")
        sys.exit(1)
    except PayloadDecodeError as err:
        console.print(render_decode_error(err))
        logging.error("Extract run aborted")
        sys.exit(1)
    finally:
        dewrangle.close()

    summary.report_totals("Valid resources extracted")
    if reporter.total:
        reporter.print_summary()
        logging.error(
            f"{reporter.total} resource(s) failed validation and were left out "
            f"of '{dewrangle.filename}'"
        )
        sys.exit(1)

if __name__ == "__main__":
    run()
