# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from contextlib import suppress
from datetime import UTC
from logging import getLogger
from urllib.parse import urlsplit

from dateutil.parser import isoparse
from django.conf import settings
from django.core.management import BaseCommand
from django.db.utils import IntegrityError
from google.cloud import bigquery
from google.oauth2 import service_account

from reportmanager.models import ReportEntry
from reportmanager.utils import transform_ml_label
from webcompat.models import Report

LOG = getLogger("reportmanager.import")


class Command(BaseCommand):
    help = "Import reports from BigQuery"

    def handle(self, *args, **options):
        created = 0
        params = {
            "project": settings.BIGQUERY_PROJECT,
        }
        if svc_acct := getattr(settings, "BIGQUERY_SERVICE_ACCOUNT", None):
            params["credentials"] = (
                service_account.Credentials.from_service_account_info(svc_acct)
            )

        client = bigquery.Client(**params)

        # For importing, we ignore reports that have a NULL URL or comment.
        # These shouldn't even exist, but we have quite a few rows like that
        # anyway. Since they're most likely just broken reports, we don't care.
        result = client.query(
            f"""SELECT
                    r.*, t.language_code, t.translated_text,
                    c.label as ml_label, c.probability as ml_probability,
                    -- Via JSON so the query still runs on a table with no category.
                    JSON_VALUE(TO_JSON(c), '$.category') AS ml_category,
                FROM `{settings.BIGQUERY_TABLE}` as r
                LEFT JOIN `{settings.BIGQUERY_TRANSLATIONS_TABLE}` t
                    ON r.uuid = t.report_uuid
                LEFT JOIN `{settings.BIGQUERY_CLASSIFICATION_TABLE}` c
                    ON r.uuid = c.report_uuid
                WHERE r.url IS NOT NULL
                    AND r.comments IS NOT NULL
                    AND r.reported_at >= @since;""",
            job_config=bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("since", "DATETIME", options["since"])
                ]
            ),
        )

        since = options["since"]
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)

        existing = {
            str(uuid)
            for uuid in ReportEntry.objects.filter(reported_at__gte=since).values_list(
                "uuid", flat=True
            )
        }

        for row in result:
            if row.uuid in existing:
                continue
            existing.add(row.uuid)
            ml_valid_probability = transform_ml_label(row.ml_label, row.ml_probability)

            report_obj = Report(
                app_name=row.app_name,
                app_channel=row.app_channel,
                app_version=row.app_version,
                breakage_category=row.breakage_category,
                comments=row.comments,
                comments_translated=row.translated_text,
                comments_original_language=row.language_code,
                country=row.country,
                details=row.details,
                reported_at=row.reported_at.replace(tzinfo=UTC),
                url=urlsplit(row.url),
                os=row.os,
                uuid=row.uuid,
                ml_valid_probability=ml_valid_probability,
                ml_category=row.ml_category,
            )
            with suppress(IntegrityError):
                ReportEntry.objects.create_from_report(report_obj)
                created += 1
        LOG.info("imported %d report entries", created)

    def add_arguments(self, parser):
        parser.add_argument(
            "--since",
            help="date/time in ISO 8601 format",
            type=isoparse,
            required=True,
        )
