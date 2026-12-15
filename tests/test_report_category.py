# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from django.core.management import call_command

from reportmanager.models import ReportEntry
from webcompat.models import Report

REPORTED_AT = datetime(2026, 12, 14, 12, 0)


def bq_client(rows):
    client = MagicMock()
    client.query.return_value = rows
    return client


@pytest.mark.django_db
def test_import_stores_category():
    row = SimpleNamespace(
        uuid=str(uuid4()),
        app_name="Firefox",
        app_channel="release",
        app_version="146.0",
        breakage_category="site_slow",
        comments="page does not load",
        translated_text="page does not load",
        language_code="en",
        country="DE",
        details={},
        reported_at=REPORTED_AT,
        url="https://example.com/",
        os="Linux",
        ml_label="valid",
        ml_probability=0.56,
        ml_category="valid_vague",
    )
    with patch(
        "reportmanager.management.commands.import_reports_from_bigquery.bigquery.Client",
        return_value=bq_client([row]),
    ):
        call_command("import_reports_from_bigquery", since=datetime(2026, 12, 14))

    entry = ReportEntry.objects.get(uuid=row.uuid)
    assert entry.ml_category == "valid_vague"
    assert entry.ml_valid_probability == 0.56


@pytest.mark.django_db
def test_backfill_stores_category_with_missing_score():
    entry = ReportEntry.objects.create_from_report(
        Report(
            app_name="Firefox",
            app_version="146.0",
            comments="pop-ups everywhere",
            details={},
            os="Linux",
            reported_at=REPORTED_AT.replace(tzinfo=UTC),
            uuid=str(uuid4()),
            url=urlsplit("https://example.com/"),
        )
    )
    row = SimpleNamespace(
        uuid=str(entry.uuid),
        ml_label="invalid",
        ml_probability=0.98,
        ml_category="invalid_harmful_site",
        language_code=None,
        translated_text=None,
        country="DE",
    )
    with patch(
        "reportmanager.management.commands.backfill_missing_report_data.bigquery.Client",
        return_value=bq_client([row]),
    ):
        call_command("backfill_missing_report_data")

    entry.refresh_from_db()
    assert entry.ml_category == "invalid_harmful_site"
    assert entry.ml_valid_probability == pytest.approx(0.02)
