# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from logging import getLogger
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User as DjangoUser
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.functions import Length
from django.db.models.signals import post_delete, post_save
from django.dispatch.dispatcher import receiver
from django.utils import timezone
from django_stubs_ext.db.models import TypedModelMeta

from reportmanager.utils import normalize_domain, preprocess_text
from webcompat.models import Report, Signature
from webcompat.symptoms import URLSymptom, ValueMatcher

LOG = getLogger("reportmanager")


# these enable `{field}__length` filtering in Django
models.CharField.register_lookup(Length)
models.TextField.register_lookup(Length)


class App(models.Model):
    channel: models.CharField = models.CharField(max_length=63, null=True)
    name: models.CharField = models.CharField(max_length=63)
    version: models.CharField = models.CharField(max_length=127)

    class Meta(TypedModelMeta):
        constraints = (
            models.UniqueConstraint(
                fields=("channel", "name", "version"), name="unique_app"
            ),
        )


class BreakageCategory(models.Model):
    value: models.CharField = models.CharField(max_length=63, unique=True)


class Bucket(models.Model):
    class TriageStatus(models.TextChoices):
        WORKS_FOR_ME = "worksforme", "Works For Me"
        CANT_TEST = "cant_test", "Can't Test"
        INCOMPLETE = "incomplete", "Incomplete"
        INVALID = "invalid", "Invalid"
        NON_COMPAT = "non_compat", "Non-Compat"

    id: models.AutoField = models.AutoField(primary_key=True)
    bug: models.ForeignKey = models.ForeignKey(
        "Bug", null=True, on_delete=models.deletion.CASCADE
    )
    color: models.ForeignKey = models.ForeignKey(
        "BucketColor", null=True, on_delete=models.deletion.CASCADE
    )
    description: models.TextField = models.TextField()
    # store the domain outside the signature only if the signature includes
    # a non-regex domain symptom and no other symptoms (for quick exclusion)
    domain: models.CharField = models.CharField(max_length=255, null=True)
    domain_normalized: models.CharField = models.CharField(
        max_length=255, null=True, db_index=True
    )
    triage_status: models.CharField = models.CharField(
        max_length=20, null=True, choices=TriageStatus.choices
    )
    triaged_at: models.DateTimeField = models.DateTimeField(null=True)
    # higher priority = earlier match
    priority: models.IntegerField = models.IntegerField(
        default=0, validators=(MinValueValidator(-2), MaxValueValidator(2))
    )
    # Raw signature JSON (see webcompat.models.Signature)
    signature: models.TextField = models.TextField()
    reassign_in_progress: models.BooleanField = models.BooleanField(default=False)
    cluster: models.ForeignKey = models.ForeignKey(
        "Cluster",
        null=True,
        blank=True,
        on_delete=models.deletion.SET_NULL,
        related_name="buckets",
        db_index=True,
    )

    class Meta(TypedModelMeta):
        constraints = (
            models.CheckConstraint(
                condition=models.Q(priority__gte=-2) & models.Q(priority__lte=2),
                name="priority_range",
            ),
        )

    @property
    def watchers(self):
        ids = User.objects.filter(
            bucketwatch__bucket=self, bucket_hit=True
        ).values_list("user_id", flat=True)
        return DjangoUser.objects.filter(id__in=ids).distinct()

    def get_signature(self):
        return Signature(self.signature)

    def save(self, *args, **kwargs):
        modified = set()

        new_signature = json.dumps(json.loads(self.signature), sort_keys=True)
        if new_signature != self.signature:
            modified.add("signature")
            self.signature = new_signature

            # if signature changes, update domain field
            sig_obj = self.get_signature()
            original_domain = self.domain
            if (
                len(sig_obj.symptoms) == 1
                and isinstance(symptom := sig_obj.symptoms[0], URLSymptom)
                and symptom.part == "hostname"
                and isinstance(symptom.matcher, ValueMatcher)
            ):
                self.domain = symptom.matcher.value
            else:
                self.domain = None
            if original_domain != self.domain:
                modified.add("domain")

        new_normalized = normalize_domain(self.domain) if self.domain else None
        if new_normalized != self.domain_normalized:
            self.domain_normalized = new_normalized
            modified.add("domain_normalized")

        # required in Django 4.2+
        if "update_fields" in kwargs and kwargs["update_fields"] is not None:
            kwargs["update_fields"] = modified.union(kwargs["update_fields"])

        super().save(*args, **kwargs)

    def reassign(self, submit_save, limit=None, offset=None):
        """Assign all issues that match our signature to this bucket from
        lower-priority buckets. Furthermore, remove all non-matching issues
        from our bucket (which will be re-triaged into default buckets).

        We only actually save if "submit_save" is set.
        For previewing, we just count how many issues would be assigned and removed.
        """
        from .serializers import ReportEntryVueSerializer

        in_list, out_list = [], []
        in_list_count, out_list_count = 0, 0

        signature = self.get_signature()
        entries = ReportEntry.objects.filter(
            models.Q(bucket__priority__lt=self.priority) | models.Q(bucket=self)
        ).select_related(
            # these are used by get_report
            "app",
            "breakage_category",
            "os",
        )

        if not submit_save:
            entries = entries.order_by("-id")  # used by the preview list

        # implement limit/offset pagination of reassignment to support
        # batched requests from frontend
        if limit is not None:
            assert limit > 0
            assert offset is None or offset >= 0
        else:
            assert offset is None

        entry_ids = entries.values_list("id", flat=True)
        if offset:
            entry_ids = entry_ids[offset:]

        next_offset = None
        if limit:
            remainder = entry_ids.count()
            if remainder > limit:
                next_offset = (offset or 0) + limit
            entry_ids = entry_ids[:limit]

        # If we are saving, we only care about the id of each entry
        # Otherwise, we save the entire object. Limit to the first 100 entries to avoid
        # OOM.
        MATCH_BATCH_SIZE = 100
        for entry_ids_batch in batched(entry_ids, MATCH_BATCH_SIZE):
            for entry in entries.filter(id__in=entry_ids_batch):
                match = signature.matches(entry.get_report())
                if match and entry.bucket != self:
                    if submit_save:
                        in_list.append(entry.pk)
                    elif len(in_list) < MATCH_BATCH_SIZE:
                        in_list.append(ReportEntryVueSerializer(entry).data)
                    in_list_count += 1
                elif not match and entry.bucket == self:
                    if submit_save:
                        out_list.append(entry.pk)
                    elif len(out_list) < MATCH_BATCH_SIZE:
                        out_list.append(ReportEntryVueSerializer(entry).data)
                    out_list_count += 1

        if submit_save:
            UPDATE_BATCH_SIZE = 500
            for entry_ids_batch in batched(in_list, UPDATE_BATCH_SIZE):
                for report in ReportEntry.objects.filter(pk__in=entry_ids_batch).values(
                    "bucket_id",
                    "reported_at",
                ):
                    if report["bucket_id"] != self.id:
                        if report["bucket_id"] is not None:
                            BucketHit.decrement_count(
                                report["bucket_id"],
                                report["reported_at"],
                            )
                        BucketHit.increment_count(self.id, report["reported_at"])
                ReportEntry.objects.filter(pk__in=entry_ids_batch).update(bucket=self)
            for entry_ids_batch in batched(out_list, UPDATE_BATCH_SIZE):
                for report in ReportEntry.objects.filter(pk__in=entry_ids_batch).values(
                    "bucket_id", "reported_at"
                ):
                    if report["bucket_id"] is not None:
                        BucketHit.decrement_count(
                            report["bucket_id"], report["reported_at"]
                        )
                ReportEntry.objects.filter(pk__in=entry_ids_batch).update(bucket=None)

        return in_list, out_list, in_list_count, out_list_count, next_offset

    def optimize_signature(self, unbucketed_entries):
        buckets = Bucket.objects.all()

        signature = self.get_signature()

        entries = unbucketed_entries

        optimized_signature = None
        matching_entries = []

        # Avoid hitting the database multiple times when looking for the first
        # entry of a bucket. Keeping these in memory is less expensive.
        first_entry_per_bucket_cache = {}

        for entry in entries:
            entry.reportinfo = entry.get_report()

            # For optimization, disregard any issues that directly match since those
            # could be incoming new issues and we don't want these to block the
            # optimization.
            if signature.matches(entry.reportinfo):
                continue

            optimized_signature = signature.fit(entry.reportinfo)
            if optimized_signature:
                # We now try to determine how this signature will behave in other
                # buckets. If the signature matches lots of other buckets as well, it is
                # likely too broad and we should not consider it (or later rate it worse
                # than others).
                matches_in_other_buckets = False
                non_matches_in_other_buckets = 0  # noqa
                other_matching_bucket_ids = []  # noqa
                for other_bucket in buckets:
                    if other_bucket.pk == self.pk:
                        continue

                    if (
                        self.bug
                        and other_bucket.bug
                        and self.bug.pk == other_bucket.bug.pk
                    ):
                        # Allow matches in other buckets if they are both linked to the
                        # same bug
                        continue

                    if other_bucket.pk not in first_entry_per_bucket_cache:
                        c = ReportEntry.objects.filter(
                            bucket=other_bucket
                        ).select_related("app", "breakage_category", "os")
                        c = c.first()
                        first_entry_per_bucket_cache[other_bucket.pk] = c
                        if c:
                            first_entry_per_bucket_cache[other_bucket.pk] = (
                                c.get_report()
                            )

                    first_entry_report = first_entry_per_bucket_cache[other_bucket.pk]
                    if first_entry_report and optimized_signature.matches(
                        first_entry_report
                    ):
                        matches_in_other_buckets = True
                        break

                if matches_in_other_buckets:
                    # Reset, we don't actually have an optimized signature if it's
                    # matching some other bucket as well.
                    optimized_signature = None
                else:
                    for other_entry in entries:
                        other_entry.reportinfo = other_entry.get_report()
                        if optimized_signature.matches(other_entry.reportinfo):
                            matching_entries.append(other_entry)

                    # Fallback for when the optimization algorithm failed for some
                    # reason
                    if not matching_entries:
                        optimized_signature = None

                    break

        return (optimized_signature, matching_entries)

    def get_centroid_text(self):
        if self.cluster and self.cluster.centroid:
            return self.cluster.centroid.comments_preprocessed
        return None


@receiver(post_save, sender=Bucket)
def Bucket_save(sender, instance, created, **kwargs):
    if not created or not instance.domain_normalized:
        return

    if getattr(settings, "USE_CELERY", None):
        bucket_pk = instance.pk

        def enqueue_label_bucket() -> None:
            from reportmanager.tasks import label_bucket

            label_bucket.apply_async((bucket_pk,))

        transaction.on_commit(enqueue_label_bucket)
    else:
        transaction.on_commit(
            lambda: call_command("label_buckets", bucket_id=instance.pk)
        )


class BucketColor(models.Model):
    name: models.CharField = models.CharField(max_length=255, unique=True)
    value: models.IntegerField = models.IntegerField(
        unique=True, validators=(MinValueValidator(0), MaxValueValidator(0xFFFFFF))
    )

    class Meta(TypedModelMeta):
        constraints = (
            models.CheckConstraint(
                condition=models.Q(value__gte=0) & models.Q(value__lte=0xFFFFFF),
                name="value_range",
            ),
        )


class BugProvider(models.Model):
    classname: models.CharField = models.CharField(max_length=255, blank=False)
    hostname: models.CharField = models.CharField(max_length=255, blank=False)

    # This is used to annotate bugs with the URL linking to them
    url_template: models.CharField = models.CharField(max_length=1023, blank=False)

    def get_instance(self):
        # Dynamically instantiate the provider as requested
        provider_module = __import__(
            f"reportmanager.Bugtracker.{self.classname}", fromlist=[self.classname]
        )
        provider_cls = getattr(provider_module, self.classname)
        return provider_cls(self.pk, self.hostname)

    def __str__(self):
        return self.hostname


class Bug(models.Model):
    external_id: models.CharField = models.CharField(max_length=255, blank=True)
    external_type: models.ForeignKey = models.ForeignKey(
        BugProvider, on_delete=models.deletion.CASCADE
    )
    closed: models.DateTimeField = models.DateTimeField(blank=True, null=True)


def buckethit_default_range_begin():
    return timezone.now().replace(microsecond=0, second=0, minute=0)


class BucketHit(models.Model):
    bucket: models.ForeignKey = models.ForeignKey(
        Bucket, on_delete=models.deletion.CASCADE
    )
    begin: models.DateTimeField = models.DateTimeField(
        default=buckethit_default_range_begin
    )
    count: models.IntegerField = models.IntegerField(default=0)

    @classmethod
    @transaction.atomic
    def decrement_count(cls, bucket_id, begin):
        begin = begin.replace(microsecond=0, second=0, minute=0)
        counter = (
            cls.objects.select_for_update()
            .filter(
                bucket_id=bucket_id,
                begin=begin,
            )
            .first()
        )
        if counter is not None and counter.count > 0:
            counter.count -= 1
            counter.save()

    @classmethod
    @transaction.atomic
    def increment_count(cls, bucket_id, begin):
        begin = begin.replace(microsecond=0, second=0, minute=0)
        counter, _ = cls.objects.select_for_update().get_or_create(
            bucket_id=bucket_id, begin=begin
        )
        counter.count += 1
        counter.save()

    @classmethod
    @transaction.atomic
    def bulk_increment_counts(cls, bucket_hits: list[tuple[int, datetime]]) -> None:
        """Bulk increment BucketHit counts for multiple reports."""
        if not bucket_hits:
            return

        # Aggregate counts of reports per bucket_id per hour
        buckethit_updates: dict[tuple[int, datetime], int] = defaultdict(int)
        bucket_ids: set[int] = set()
        begins: set[datetime] = set()

        for bucket_id, reported_at in bucket_hits:
            normalized_time = reported_at.replace(microsecond=0, second=0, minute=0)
            buckethit_updates[(bucket_id, normalized_time)] += 1
            bucket_ids.add(bucket_id)
            begins.add(normalized_time)

        existing = {
            (h.bucket_id, h.begin): h  # type: ignore[attr-defined]
            for h in cls.objects.select_for_update().filter(
                bucket_id__in=bucket_ids, begin__in=begins
            )
        }

        to_update: list = []
        to_create: list = []

        for (bucket_id, begin), count in buckethit_updates.items():
            if (bucket_id, begin) in existing:
                hit = existing[(bucket_id, begin)]
                hit.count += count
                to_update.append(hit)
            else:
                to_create.append(cls(bucket_id=bucket_id, begin=begin, count=count))

        if to_update:
            cls.objects.bulk_update(to_update, ["count"])
        if to_create:
            cls.objects.bulk_create(to_create)

    class Meta(TypedModelMeta):
        constraints = (
            models.UniqueConstraint(
                fields=["bucket", "begin"],
                name="unique_buckethits",
            ),
        )


class BucketWatch(models.Model):
    user: models.ForeignKey = models.ForeignKey(
        "User", on_delete=models.deletion.CASCADE
    )
    bucket: models.ForeignKey = models.ForeignKey(
        Bucket, on_delete=models.deletion.CASCADE
    )
    # This is the primary key of last crash marked viewed by the user
    # Store as an integer to prevent problems if the particular crash
    # is deleted later. We only care about its place in the ordering.
    last_report: models.IntegerField = models.IntegerField(default=0)


class Cluster(models.Model):
    """Represents a similarity-based cluster of reports within a domain.

    Clusters are created by the similarity clustering algorithm and group
    reports that have semantically similar comments.
    """

    domain: models.CharField = models.CharField(max_length=255)
    centroid: models.ForeignKey = models.ForeignKey(
        "ReportEntry",
        null=True,
        on_delete=models.deletion.SET_NULL,
        related_name="centroid_of",
    )

    class Meta:
        indexes = [
            models.Index(fields=["domain"]),
        ]


@dataclass
class ClusteringStatus:
    """Status of clustering jobs."""

    in_progress: bool
    has_successful_run: bool


class ClusteringJobType(models.TextChoices):
    FULL = "full", "Full Clustering"
    INCREMENTAL = "incremental", "Incremental Triage"


class ClusteringJob(models.Model):
    """Tracks clustering job execution status."""

    job_type: models.CharField = models.CharField(
        max_length=20,
        choices=ClusteringJobType.choices,
        default=ClusteringJobType.FULL,
    )
    started_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)
    completed_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    is_ok: models.BooleanField = models.BooleanField(default=False)
    domain: models.CharField = models.CharField(max_length=255, null=True, blank=True)
    buckets_created: models.IntegerField = models.IntegerField(default=0)
    error_message: models.TextField = models.TextField(null=True, blank=True)

    @classmethod
    def get_clustering_status(cls) -> ClusteringStatus:
        latest_job = cls.objects.order_by("-started_at").first()

        if latest_job is None:
            return ClusteringStatus(in_progress=False, has_successful_run=False)

        in_progress = latest_job.completed_at is None

        # If latest job is successful and completed, we know there's a successful run
        # Otherwise, check if there are any other successful runs
        if latest_job.is_ok and latest_job.completed_at is not None:
            has_successful_run = True
        else:
            has_successful_run = cls.objects.filter(
                is_ok=True, completed_at__isnull=False
            ).exists()

        return ClusteringStatus(
            in_progress=in_progress, has_successful_run=has_successful_run
        )


class JobLock(models.Model):
    """Generic lock for coordinating management commands related to clustering.

    Prevents race conditions between operations like clustering and cleanup
    that could interfere with each other (e.g., cleanup deleting reports
    that clustering is about to use as centroids).
    """

    class LockTypes(models.TextChoices):
        CLUSTERING = "clustering", "Clustering"
        CLEANUP = "cleanup", "Cleanup"
        BACKFILL = "backfill", "Backfill"

    # Locks older than 3 hours are considered stale
    STALE_LOCK_HOURS = 3

    singleton_key: models.PositiveSmallIntegerField = models.PositiveSmallIntegerField(
        default=1,
        unique=True,
        editable=False,
        help_text="Singleton key constrained to value 1 by check constraint",
    )

    lock_name: models.CharField = models.CharField(
        max_length=50,
        blank=True,
        choices=LockTypes.choices,
        help_text="Name of operation holding the lock",
    )
    acquired_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    acquired_by: models.CharField = models.CharField(
        max_length=255, blank=True, help_text="hostname:pid of process holding lock"
    )

    class Meta(TypedModelMeta):
        constraints = (
            models.CheckConstraint(
                condition=models.Q(singleton_key=1),
                name="singleton_key_must_be_one",
            ),
        )

    def is_stale(self) -> bool:
        if self.acquired_at is None:
            return False
        cutoff = timezone.now() - timedelta(hours=self.STALE_LOCK_HOURS)
        return self.acquired_at < cutoff

    def acquire(self, lock_name: str, acquired_by: str) -> None:
        self.lock_name = lock_name
        self.acquired_at = timezone.now()
        self.acquired_by = acquired_by
        self.save()

    def release(self) -> None:
        self.lock_name = ""
        self.acquired_at = None
        self.acquired_by = ""
        self.save()


class OS(models.Model):
    name: models.CharField = models.CharField(max_length=63, unique=True)


class ReportHit(models.Model):
    last_update: models.DateTimeField = models.DateTimeField(default=timezone.now)
    count: models.BigIntegerField = models.BigIntegerField(default=0)

    @staticmethod
    def get_period(time):
        """Return the current time if we are on the hour, or the next
        time the hour will change.
        """
        if not time.minute and not time.second and not time.microsecond:
            # we're on the hour. this is the time
            return time
        # next hour
        return time + timedelta(
            hours=1,
            minutes=-time.minute,
            seconds=-time.second,
            microseconds=-time.microsecond,
        )

    class Meta(TypedModelMeta):
        constraints = (
            models.UniqueConstraint(
                fields=["last_update"],
                name="unique_reporthits",
            ),
        )


class ReportEntryManager(models.Manager):
    @transaction.atomic
    def create_from_report(self, report, bucket_id=None, cluster_id=None):
        app = App.objects.get_or_create(
            channel=report.app_channel,
            name=report.app_name,
            version=report.app_version,
        )[0]
        if report.breakage_category is not None:
            breakage = BreakageCategory.objects.get_or_create(
                value=report.breakage_category,
            )[0]
        else:
            breakage = None
        os = OS.objects.get_or_create(name=report.os)[0]

        domain = report.url.hostname or "unknown"
        comments_text = report.comments_translated or report.comments
        preprocessed = preprocess_text(comments_text)

        return self.create(
            app=app,
            breakage_category=breakage,
            url=report.url.geturl(),
            uuid=report.uuid,
            reported_at=report.reported_at,
            os=os,
            details=report.details,
            comments=report.comments,
            comments_translated=report.comments_translated,
            comments_original_language=report.comments_original_language,
            ml_valid_probability=report.ml_valid_probability,
            ml_category=report.ml_category,
            bucket_id=bucket_id,
            cluster_id=cluster_id,
            domain=domain,
            comments_preprocessed=preprocessed,
            country=report.country,
        )


class ReportEntry(models.Model):
    app: models.ForeignKey = models.ForeignKey(App, on_delete=models.deletion.CASCADE)
    breakage_category: models.ForeignKey = models.ForeignKey(
        BreakageCategory, null=True, on_delete=models.deletion.CASCADE
    )
    bucket: models.ForeignKey = models.ForeignKey(
        Bucket, null=True, on_delete=models.deletion.CASCADE
    )
    comments: models.TextField = models.TextField()
    comments_translated: models.TextField = models.TextField(null=True)
    comments_original_language: models.TextField = models.TextField(null=True)
    details: models.JSONField = models.JSONField()
    os: models.ForeignKey = models.ForeignKey(OS, on_delete=models.deletion.CASCADE)
    reported_at: models.DateTimeField = models.DateTimeField()
    url: models.URLField = models.URLField(max_length=8192)
    uuid: models.UUIDField = models.UUIDField(unique=True)
    ml_valid_probability: models.FloatField = models.FloatField(null=True)
    ml_category: models.CharField = models.CharField(max_length=63, null=True)
    cluster: models.ForeignKey = models.ForeignKey(
        Cluster, null=True, on_delete=models.deletion.SET_NULL
    )
    domain: models.CharField = models.CharField(max_length=255, null=True)
    comments_preprocessed: models.TextField = models.TextField(null=True)
    country: models.TextField = models.TextField(max_length=2, null=True)

    objects = ReportEntryManager()

    class Meta:
        indexes = [
            models.Index(fields=["domain"]),
        ]

    def __init__(self, *args, **kwargs):
        self._cached_report = None
        self._original_bucket = None
        super().__init__(*args, **kwargs)

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._original_bucket = instance.bucket_id
        return instance

    def save(self, *args, **kwargs):
        modified = set()

        if self.pk is None and not getattr(settings, "DB_ISUTF8MB4", False):
            # Replace 4-byte UTF-8 characters with U+FFFD if our database
            # doesn't support them. By default, MySQL utf-8 does not support these.
            utf8_4byte_re = re.compile("[^\u0000-\ud7ff\ue000-\uffff]", re.UNICODE)

            def sanitize_utf8(s):
                if not isinstance(s, str):
                    s = str(s, "utf-8")

                return utf8_4byte_re.sub("\ufffd", s)

            comments = sanitize_utf8(self.comments)
            if self.comments != comments:
                self.comments = comments
                modified.add("comments")

        # required in Django 4.2+
        if "update_fields" in kwargs and kwargs["update_fields"] is not None:
            kwargs["update_fields"] = modified.union(kwargs["update_fields"])

        super().save(*args, **kwargs)

    def get_report(self):
        if self._cached_report is None:
            self._cached_report = Report(
                app_channel=self.app.channel,
                app_name=self.app.name,
                app_version=self.app.version,
                comments=self.comments,
                comments_translated=self.comments_translated,
                comments_original_language=self.comments_original_language,
                details=self.details,
                os=self.os.name,
                reported_at=self.reported_at,
                uuid=self.uuid,
                url=urlsplit(self.url),
                breakage_category=(
                    self.breakage_category.value
                    if self.breakage_category is not None
                    else None
                ),
                ml_valid_probability=self.ml_valid_probability,
                ml_category=self.ml_category,
                cluster_id=(
                    str(self.cluster_id) if self.cluster_id is not None else None
                ),
            )
        return self._cached_report

    def reparse_report(self):
        # Purges cached report information and then forces a reparsing
        # of the raw report information. Based on the new report information,
        # the depending fields are also repopulated.
        #
        # This method should only be called if either the raw report information
        # has changed or the implementation parsing it was updated.
        self._cached_report = None
        report = self.get_report()

        # If the entry has a bucket, check if it still fits into
        # this bucket, otherwise remove it.
        if self.bucket is not None:
            sig = self.bucket.get_signature()
            report = self.get_report()
            if not sig.matches(report):
                self.bucket = None

        return self.save()


@receiver(post_delete, sender=ReportEntry)
def ReportEntry_delete(sender, instance, **kwargs):
    if instance.bucket_id is not None:
        BucketHit.decrement_count(instance.bucket_id, instance.reported_at)


class BugzillaTemplateMode(models.TextChoices):
    Bug = "bug"
    Comment = "comment"


class BugzillaTemplate(models.Model):
    mode: models.TextField = models.TextField(
        choices=BugzillaTemplateMode, max_length=30
    )
    name: models.TextField = models.TextField()
    product: models.TextField = models.TextField()
    component: models.TextField = models.TextField()
    summary: models.TextField = models.TextField(blank=True)
    version: models.TextField = models.TextField()
    description: models.TextField = models.TextField(blank=True)
    whiteboard: models.TextField = models.TextField(blank=True)
    keywords: models.TextField = models.TextField(blank=True)
    op_sys: models.TextField = models.TextField(blank=True)
    platform: models.TextField = models.TextField(blank=True)
    priority: models.TextField = models.TextField(blank=True)
    severity: models.TextField = models.TextField(blank=True)
    alias: models.TextField = models.TextField(blank=True)
    cc: models.TextField = models.TextField(blank=True)
    assigned_to: models.TextField = models.TextField(blank=True)
    qa_contact: models.TextField = models.TextField(blank=True)
    target_milestone: models.TextField = models.TextField(blank=True)
    attrs: models.TextField = models.TextField(blank=True)
    security: models.BooleanField = models.BooleanField(blank=False, default=False)
    security_group: models.TextField = models.TextField(blank=True)
    comment: models.TextField = models.TextField(blank=True)
    blocks: models.TextField = models.TextField(blank=True)
    dependson: models.TextField = models.TextField(blank=True)

    def __str__(self):
        return self.name


class DomainSource(models.Model):
    name: models.CharField = models.CharField(max_length=255, unique=True)
    bq_table: models.CharField = models.CharField(max_length=500)
    bq_source_field: models.CharField = models.CharField(max_length=255)
    last_synced_at: models.DateTimeField = models.DateTimeField(null=True)


class DomainEntry(models.Model):
    domain_source: models.ForeignKey = models.ForeignKey(
        DomainSource, on_delete=models.CASCADE, related_name="entries"
    )
    domain: models.CharField = models.CharField(max_length=255, db_index=True)

    class Meta(TypedModelMeta):
        constraints = (
            models.UniqueConstraint(
                fields=("domain_source", "domain"), name="unique_domain_per_source"
            ),
        )


class User(models.Model):
    class Meta(TypedModelMeta):
        permissions = (
            (
                "reportmanager_visible",
                "Can see ReportManager app (required for reportmanager_* perms)",
            ),
            ("reportmanager_write", "Write access to ReportManager"),
            ("reportmanager_read", "Read access to ReportManager"),
        )

    user: models.OneToOneField = models.OneToOneField(
        DjangoUser, on_delete=models.deletion.CASCADE
    )
    # Explicitly do not store this as a ForeignKey to e.g. BugzillaTemplate
    # because the bug provider has to decide how to interpret this ID.
    default_template_id: models.IntegerField = models.IntegerField(default=0)
    default_provider_id: models.IntegerField = models.IntegerField(default=1)
    buckets_watching: models.ManyToManyField = models.ManyToManyField(
        Bucket, through="BucketWatch"
    )

    # Notifications
    bucket_hit: models.BooleanField = models.BooleanField(blank=False, default=False)
    inaccessible_bug: models.BooleanField = models.BooleanField(
        blank=False, default=False
    )


class Label(models.Model):
    name: models.CharField = models.CharField(max_length=50, unique=True)
    description: models.TextField = models.TextField(blank=True, default="")
    domain_source: models.OneToOneField = models.OneToOneField(
        DomainSource,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="label",
    )

    def __str__(self) -> str:
        return self.name


class BucketLabel(models.Model):
    bucket: models.ForeignKey = models.ForeignKey(
        Bucket, on_delete=models.CASCADE, related_name="labels"
    )
    label: models.ForeignKey = models.ForeignKey(
        Label, on_delete=models.CASCADE, related_name="bucket_labels"
    )

    class Meta(TypedModelMeta):
        constraints = (
            models.UniqueConstraint(
                fields=("bucket", "label"), name="unique_bucket_label"
            ),
        )


class BucketCountryRank(models.Model):
    bucket = models.ForeignKey(
        Bucket, on_delete=models.CASCADE, related_name="country_ranks"
    )
    country = models.CharField(max_length=50)  # BQ column name, e.g. "poland_rank"
    rank = models.IntegerField()
    updated_at = models.DateTimeField(default=timezone.now)
    import_id = models.UUIDField(null=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bucket", "country"], name="unique_bucket_country_rank"
            )
        ]


@receiver(post_save, sender=DjangoUser)
def add_default_perms(sender, instance, created, **kwargs):
    if created:
        for perm in getattr(settings, "DEFAULT_PERMISSIONS", []):
            model, perm = perm.split(":", 1)
            module, model = model.rsplit(".", 1)
            module = __import__(
                module, globals(), locals(), [model], 0
            )  # from module import model
            content_type = ContentType.objects.get_for_model(getattr(module, model))
            perm = Permission.objects.get(content_type=content_type, codename=perm)
            instance.user_permissions.add(perm)
            LOG.info("user %s added permission %s:%s", instance.username, model, perm)
