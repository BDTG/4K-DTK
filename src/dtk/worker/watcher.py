"""The loop that turns a watchlist into a time series.

It does very little on purpose. Once a minute it asks which entries are due,
submits each as an ordinary task, and writes back when the next run is. The
fetching, signing, identity selection, archiving and snapshot writing all
happen where they already happened - in :class:`dtk.worker.main.TaskWorker`,
through the same queue an API caller's request goes through.

That is the whole design. Scheduled collection queues *behind* interactive
requests because somebody is waiting on those; it spends the same identity pool
under the same scheduler, so it cannot outrun the rate limits; and every run is
a task row an operator can open in the console like any other. A second
collection path would have been a second set of limits to get wrong.

Three things it refuses to do:

* **collect while the disk is full.** The capacity guard's whole purpose is to
  stand down the writers nobody is waiting on, and this is the clearest example
  of one. Interactive reads carry on.
* **queue everything at once.** A hundred entries that all come due on the
  minute would be a hundred tasks in front of whoever is using the API. A batch
  ceiling spreads them over the following ticks; they stay due, they are not
  dropped.
* **retry a broken entry at full rate.** A watched id that was mistyped fails
  every run forever otherwise. The interval doubles to a ceiling and the row
  keeps its error where someone will see it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from sqlalchemy import select

from dtk.core.db import session_scope
from dtk.core.logging import get_logger
from dtk.core.types import Platform, TaskState
from dtk.db.models import ArchivedContent, MediaDownload
from dtk.db.models import Task as TaskRow
from dtk.ops import capacity
from dtk.services import download_requests, downloads, tasks, watchlist

log = get_logger(__name__)

SessionFactory = Callable[[], Any]


@dataclass(frozen=True, slots=True)
class WatcherConfig:
    #: A minute. The entries carry their own intervals, so this only bounds how
    #: late a run can be, and a shorter tick would be a query per second for a
    #: table that changes hourly.
    interval_seconds: float = 60.0
    #: How often to queue an availability recheck. Six hours, because the pass
    #: itself only verifies `archive.recheck_batch` posts and the question it
    #: answers - has this been deleted - moves on the scale of days.
    availability_every_seconds: float = 6 * 3600


#: Most posts a watched author's catch-up download may queue in one
#: reconciliation. A run that archived nothing new queues nothing; this bounds
#: the backfill case where an entry was added after the author had a history.
MISSING_DOWNLOAD_BATCH: int = 20

#: Ceiling on one reconciliation's catch-up across passes. Without it, watching
#: an author with a hundred archived posts would submit the whole hundred on the
#: first tick, in front of whoever is waiting on the API.
MAX_DOWNLOADS_PER_RECONCILE: int = 100


@dataclass(slots=True)
class WatcherReport:
    due: int = 0
    submitted: int = 0
    reconciled: int = 0
    availability_queued: bool = False
    skipped_capacity: bool = False
    disabled: bool = False
    downloads_started: int = 0
    errors: list[str] = field(default_factory=list)
    submitted_ids: list[str] = field(default_factory=list)


class Watcher:
    """Submits due watchlist entries as tasks."""

    def __init__(
        self,
        *,
        config: Callable[[], Any] | Any,
        options: WatcherConfig | None = None,
        session_factory: SessionFactory = session_scope,
        downloader_configured: bool = False,
    ) -> None:
        self._config: Callable[[], Any] = config if callable(config) else (lambda: config)
        self._options = options or WatcherConfig()
        self._session_factory = session_factory
        #: Whether this deployment runs the media sidecar at all. The
        #: watchlist's media download is refused by the API layer when it is
        #: off, so the flag travels with the watcher instead of being guessed.
        self._downloader_configured = downloader_configured
        #: Monotonic stamp of the last availability sweep queued by this
        #: process. In memory rather than in the database because a missed
        #: sweep costs nothing - the posts stay due - and a restart re-checking
        #: a few hours early is not a problem worth a row to prevent.
        self._last_availability: float | None = None

    async def tick(self) -> WatcherReport:
        report = WatcherReport()
        config = self._config()

        if not bool(config.get("watchlist.enabled")):
            report.disabled = True
            return report

        # Read back last tick's outcomes first, so an entry that failed at the
        # platform is backed off before it is considered for another run.
        await self.reconcile(report)

        verdict = capacity.evaluate(
            warn_percent=float(config.get("capacity.warn_percent")),
            hard_stop_percent=float(config.get("capacity.hard_stop_percent")),
        )
        if verdict.paused:
            # Nothing is waiting on this. Standing down is the whole point of
            # the guard, and the alert has already been raised by maintenance.
            report.skipped_capacity = True
            log.warning(
                "worker.watchlist.paused",
                reason=verdict.detail,
                action="scheduled collection stands down",
            )
            return report

        await self.queue_availability(report, config)

        batch = int(config.get("watchlist.batch_size"))
        # Collected inside the transaction, published after it commits. This is
        # the widest instance of the ordering bug in the codebase: one session
        # wraps the whole due batch, so under the old code the first id was
        # claimable through nine more submits and nine writes before anything
        # committed - and a raise anywhere in the loop rolled back rows whose
        # ids were already on the queue, leaving the workers pointers to tasks
        # that never existed.
        publish: list[tuple[uuid.UUID, str]] = []
        async with self._session_factory() as session:
            entries = await watchlist.due(session, limit=batch)
            report.due = len(entries)
            for entry in entries:
                try:
                    endpoint, params = watchlist.task_for(entry)
                except KeyError as exc:
                    # A kind this build does not know, from a row written by a
                    # newer version. Backed off rather than retried in a loop.
                    await watchlist.mark_failed(session, entry.id, f"unknown kind: {exc}")
                    report.errors.append(str(exc))
                    continue
                try:
                    task_id = await tasks.create(session, endpoint, params)
                    # Inside the same try as the create: a failure here used to
                    # escape the loop and roll back every row in the batch.
                    await watchlist.mark_submitted(session, entry.id, task_id)
                except Exception as exc:
                    message = f"{type(exc).__name__}: {exc}"[:200]
                    await watchlist.mark_failed(session, entry.id, message)
                    report.errors.append(message)
                    log.warning(
                        "worker.watchlist.submit_failed",
                        entry_id=str(entry.id),
                        platform=entry.platform,
                        error=message,
                    )
                    continue
                publish.append((task_id, endpoint))
                report.submitted += 1
                report.submitted_ids.append(str(entry.id))

        for task_id, endpoint in publish:
            await tasks.enqueue(task_id, endpoint=endpoint)

        if report.submitted:
            log.info(
                "worker.watchlist.submitted",
                due=report.due,
                submitted=report.submitted,
                batch=batch,
            )
        return report

    async def queue_availability(self, report: WatcherReport, config: Any) -> None:
        """Queue a recheck pass, at most one every few hours.

        Submitted as a task like everything else rather than run inline: the
        pass makes one real request per post, and a maintenance tick is not the
        place to hold a worker for a minute.

        Only ever one in flight from this process. Queueing a second while the
        first is still walking would double the request rate against a limit
        the operator set once.
        """
        if int(config.get("archive.recheck_after_days")) <= 0:
            return
        now = monotonic()
        if (
            self._last_availability is not None
            and now - self._last_availability < self._options.availability_every_seconds
        ):
            return
        await tasks.submit_now("archive.availability", {})
        self._last_availability = now
        report.availability_queued = True
        log.info("worker.watchlist.availability_queued")

    async def reconcile(self, report: WatcherReport) -> None:
        """Read back how each submitted run turned out.

        Here rather than in the task worker on purpose: the worker knows
        nothing about watchlists and should not have to. An entry records which
        task it queued, and this reads that task's own row - which is also why
        a run whose result has already been evicted is treated as a success
        rather than a failure. The row surviving without its payload means the
        task finished long enough ago for retention to reach it, and inventing
        a failure from that would back off an entry that is working.

        With ``watchlist.download_media`` on, a successful author run also
        queues a download for every post of that author which is not on disk
        yet: the watchlist exists so a post someone later deletes is still
        here, and metadata alone does not survive that.
        """
        config = self._config()
        want_downloads = (
            bool(config.get("watchlist.download_media")) and self._downloader_configured
        )
        finished_authors: list[tuple[str, str]] = []
        async with self._session_factory() as session:
            entries = await watchlist.unreconciled(session)
            for entry in entries:
                task = await session.get(TaskRow, entry.last_task_id)
                if task is None:
                    # The task row itself is gone. Nothing to learn, and leaving
                    # the entry unreconciled forever would re-query it every
                    # tick, so it is settled without a verdict.
                    await watchlist.mark_result(session, entry.id)
                    report.reconciled += 1
                    continue
                if task.state not in (TaskState.DONE.value, TaskState.FAILED.value):
                    continue
                error = None
                if task.state == TaskState.FAILED.value:
                    detail = task.error if isinstance(task.error, dict) else {}
                    error = str(detail.get("code") or detail.get("message") or "task failed")
                await watchlist.mark_result(
                    session,
                    entry.id,
                    label=watchlist.label_from_result(task.result),
                    error=error,
                )
                report.reconciled += 1
                if error is None and want_downloads and entry.kind == "author":
                    finished_authors.append((entry.platform, entry.target_id))

        for platform, author_id in finished_authors:
            await self._start_missing_downloads(report, config, platform, author_id)
            if bool(config.get("watchlist.scan_stories")) and platform == Platform.DOUYIN.value:
                # Stories are invisible to the web feed this run read; the app
                # story list is a second, small request per author, queued as
                # its own task because it needs the logged-in identity's cookie
                # and the app device that a worker operation owns.
                try:
                    await tasks.submit_now(
                        "archive.stories", {"platform": platform, "author_id": author_id}
                    )
                except Exception as exc:
                    message = f"stories: {type(exc).__name__}: {exc}"[:200]
                    report.errors.append(message)
                    log.warning(
                        "worker.watchlist.story_submit_failed",
                        platform=platform,
                        author_id=author_id,
                        error=message,
                    )

    async def _start_missing_downloads(
        self, report: WatcherReport, config: Any, platform: str, author_id: str
    ) -> list[str]:
        """Queue one media download per known post of this author not on disk.

        Goes through :mod:`dtk.services.download_requests` so the watchlist
        spends the same checks the API does: the capacity guard, the one-live
        download index, and the per-file ceiling. A post whose media cannot be
        planned (nothing fetchable) is skipped with a log line, not an error
        that backs the watch entry off.
        """
        missing = await self._missing_media(platform, author_id)
        started: list[str] = []
        while missing and len(started) < MAX_DOWNLOADS_PER_RECONCILE:
            progressed = 0
            for content_id in missing:
                if len(started) >= MAX_DOWNLOADS_PER_RECONCILE:
                    break
                async with self._session_factory() as session:
                    try:
                        result = await download_requests.start(
                            session,
                            config=config,
                            downloader_configured=self._downloader_configured,
                            url=None,
                            platform=Platform(platform),
                            content_id=content_id,
                            skip_existing=True,
                        )
                    except Exception as exc:  # one refused post must not stop the rest
                        reason = f"{type(exc).__name__}: {exc}"[:200]
                        log.warning(
                            "worker.watchlist.download_skipped",
                            platform=platform,
                            author_id=author_id,
                            content_id=content_id,
                            error=reason,
                        )
                        report.errors.append(reason)
                        continue
                report.downloads_started += 1
                started.append(content_id)
                progressed += 1
                log.info(
                    "worker.watchlist.download_started",
                    platform=platform,
                    author_id=author_id,
                    content_id=content_id,
                    download_id=str(result.download_id),
                    reused=result.reused,
                )
            if progressed == 0 or len(missing) < MISSING_DOWNLOAD_BATCH:
                break
            missing = await self._missing_media(platform, author_id)
        return started

    async def _missing_media(self, platform: str, author_id: str) -> list[str]:
        """Posts of this author with no live and no stored download yet."""
        stored = (
            select(MediaDownload.id)
            .where(
                MediaDownload.platform == ArchivedContent.platform,
                MediaDownload.content_id == ArchivedContent.content_id,
                MediaDownload.state == "done",
                MediaDownload.files_removed_at.is_(None),
            )
            .exists()
        )
        live = (
            select(MediaDownload.id)
            .where(
                MediaDownload.platform == ArchivedContent.platform,
                MediaDownload.content_id == ArchivedContent.content_id,
                MediaDownload.state.in_(tuple(downloads.LIVE_STATES)),
            )
            .exists()
        )
        statement = (
            select(ArchivedContent.content_id)
            .where(
                ArchivedContent.platform == platform,
                ArchivedContent.author_uid == author_id,
                ArchivedContent.kind.in_(("video", "image_album")),
                ~stored,
                ~live,
            )
            .order_by(ArchivedContent.first_seen_at.desc())
            .limit(MISSING_DOWNLOAD_BATCH)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).scalars().all()
        return list(rows)


__all__ = ["Watcher", "WatcherConfig", "WatcherReport"]
