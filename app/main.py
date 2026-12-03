import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from .converter import DEFAULT_SCAN_WORKERS, AudioTrack, MediaFile, MediaLibrary
from .films import ConvertedFilm, FilmAction, MoveProgress, manage_film, staged_without_originals


logger = logging.getLogger(__name__)


class Selection(BaseModel):
    source: str
    track_index: int = Field(ge=0)
    make_default: bool = False


class FilmSelection(BaseModel):
    output: str
    source: str | None


class FilmRequest(FilmSelection):
    action: FilmAction


class FilmBatchRequest(BaseModel):
    action: FilmAction
    films: list[FilmSelection] = Field(min_length=1)


@dataclass
class FilmFailure:
    output: str
    source: str | None
    error: str


@dataclass
class FilmBatch:
    id: str
    action: FilmAction
    total: int
    processed: int = 0
    current: str | None = None
    failures: list[FilmFailure] = field(default_factory=list)

    @property
    def running(self) -> bool:
        return self.processed < self.total


@dataclass
class Job:
    source: str
    output: str
    track_index: int
    status: str = "queued"
    message: str | None = None
    progress: int | None = None


class AppState:
    def __init__(self, library: MediaLibrary, *, manage_originals: bool = False):
        self.library = library
        self.manage_originals = manage_originals
        self.staged_only: set[str] = set()
        self.media: dict[str, MediaFile] = {}
        self.scan_errors: list[str] = []
        self.scanned = False
        self.jobs: list[Job] = []
        self.move_progress: MoveProgress | None = None
        self.film_batch: FilmBatch | None = None
        self.active_outputs: set[Path] = set()
        self.recent_outputs: dict[str, float] = {}
        self.lock = Lock()
        self.scan_lock = Lock()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conversion")

    def enqueue(self, selections: list[Selection]) -> dict[str, int]:
        if not selections:
            raise HTTPException(422, "Select a DTS track for at least one file.")

        queued = 0
        already_active = 0
        with self.lock:
            batch = []
            for selection in selections:
                media = self.media.get(selection.source)
                if not media or media.error:
                    raise HTTPException(422, f"Scan for a readable source file: {selection.source}")
                track = next(
                    (track for track in media.tracks if track.index == selection.track_index and track.is_dts),
                    None,
                )
                if track is None:
                    raise HTTPException(422, f"Select a DTS track for {selection.source}.")
                batch.append((media, track, selection.make_default))

            for media, track, make_default in batch:
                output = Path(media.output)
                if output in self.active_outputs:
                    already_active += 1
                    continue
                job = Job(media.source, media.output, track.index)
                self.active_outputs.add(output)
                self.jobs.append(job)
                self.worker.submit(self._run_job, job, media, track, make_default)
                queued += 1
        return {"queued": queued, "already_active": already_active}

    def _run_job(self, job: Job, media: MediaFile, track: AudioTrack, make_default: bool) -> None:
        def report_progress(percent: int) -> None:
            with self.lock:
                job.progress = percent

        with self.lock:
            job.status = "running"
        try:
            published = self.library.convert(media, track, make_default, report_progress=report_progress)
            status, message = ("completed", None) if published else ("skipped", "Output already exists.")
        except Exception as exc:
            status, message = "failed", str(exc) or type(exc).__name__
        with self.lock:
            job.status = status
            job.message = message
            if status == "completed":
                job.progress = 100
            if status in ("completed", "skipped"):
                self.recent_outputs[job.source] = monotonic()
            self.active_outputs.remove(Path(job.output))

    def library_view(self) -> tuple[dict[str, int], list[MediaFile], list[str]]:
        """Collect dashboard counts and conversion rows with the state lock held."""
        statuses = {job.source: job.status for job in self.jobs}
        active = {source for source, status in statuses.items() if status in ("queued", "running")}
        stats = {
            "found": len(self.media),
            "needs_attention": 0,
            "completed": 0,
            "in_progress": len(active),
        }
        conversion_files = []
        pending_sources = []
        for source, file in self.media.items():
            has_output = file.output_exists or file.output_in_library or source in self.recent_outputs
            can_convert = not file.error and not has_output and any(track.is_dts for track in file.tracks)
            if can_convert:
                # Keep active rows available to show again if their job fails.
                conversion_files.append(file)
            if source in active:
                continue
            if can_convert:
                pending_sources.append(source)
            if file.error or statuses.get(source) == "failed" or can_convert:
                stats["needs_attention"] += 1
            elif has_output:
                stats["completed"] += 1
        return stats, conversion_files, pending_sources

    def _converted_film(self, media: MediaFile) -> ConvertedFilm | None:
        staged = media.output_exists or (media.source in self.recent_outputs and not media.output_in_library)
        if not media.error and (staged or media.output_in_library):
            return ConvertedFilm(media.output, media.source, staged, media.output_in_library)
        return None

    def converted_films(self) -> list[ConvertedFilm]:
        if not self.manage_originals:
            return []
        films = [film for media in self.media.values() if (film := self._converted_film(media)) is not None]
        films.extend(ConvertedFilm(output, None, True, False) for output in sorted(self.staged_only))
        return films

    def start_film_batch(self, request: FilmBatchRequest, tasks: BackgroundTasks) -> FilmBatch:
        if not self.manage_originals:
            raise HTTPException(403, "The media library is read-only.")
        films = {(film.output, film.source): film for film in request.films}
        with self.lock:
            if self.film_batch and self.film_batch.running:
                raise HTTPException(409, "A bulk film action is already in progress.")
            batch = FilmBatch(uuid4().hex, request.action, len(films))
            self.film_batch = batch
        tasks.add_task(self._run_film_batch, batch, list(films.values()))
        return batch

    def _run_film_batch(self, batch: FilmBatch, films: list[FilmSelection]) -> None:
        for film in films:
            change = FilmRequest(action=batch.action, output=film.output, source=film.source)
            error = None
            try:
                self.manage(change, batch=batch)
            except HTTPException as exc:
                error = exc.detail
            except Exception:
                logger.exception("Film action %s failed for %s", batch.action, film.output)
                error = "An unexpected error occurred. See the server logs."
            with self.lock:
                if error is not None:
                    batch.failures.append(FilmFailure(film.output, film.source, error))
                batch.processed += 1
                batch.current = None
                self.move_progress = None

    def manage(self, change: FilmRequest, *, batch: FilmBatch | None = None) -> None:
        if not self.manage_originals:
            raise HTTPException(403, "The media library is read-only.")
        output = Path(change.output)
        moving = change.action == "move"

        def report(progress: MoveProgress) -> None:
            with self.lock:
                self.move_progress = progress

        with self.scan_lock:
            with self.lock:
                if batch is None and self.film_batch and self.film_batch.running:
                    raise HTTPException(409, "A bulk film action is already in progress.")
                if batch is not None:
                    batch.current = change.output if moving else change.source or change.output
                film = None
                if change.source is None:
                    if change.output in self.staged_only:
                        film = ConvertedFilm(change.output, None, True, False)
                else:
                    media = self.media.get(change.source)
                    if media is not None and media.output == change.output:
                        film = self._converted_film(media)
                if film is None:
                    raise HTTPException(404, "Scan media to locate this converted film.")
                if output in self.active_outputs:
                    raise HTTPException(409, "This film is already busy.")
                if moving and not film.in_output:
                    raise HTTPException(409, "The converted file is already in the library.")
                if change.action == "delete_original" and film.source is None:
                    raise HTTPException(409, "The original has already been removed.")
                if batch is None:
                    self.film_batch = None
                self.active_outputs.add(output)
                self.move_progress = MoveProgress(change.output, "checking") if moving else None
            try:
                manage_film(self.library, film, change.action, report_progress=report if moving else None)
                with self.lock:
                    self.recent_outputs.pop(film.source, None)
                    if change.action == "delete_original":
                        del self.media[film.source]
                        if film.in_output:
                            self.staged_only.add(film.output)
                    else:
                        self.staged_only.discard(film.output)
                        if film.source is not None:
                            self.media[film.source] = replace(
                                self.media[film.source], output_exists=False, output_in_library=True,
                            )
                        self.move_progress = MoveProgress(change.output, "completed", 100)
            except Exception as exc:
                if moving:
                    report(MoveProgress(change.output, "failed", error=str(exc) or type(exc).__name__))
                if isinstance(exc, (OSError, ValueError, RuntimeError)):
                    raise HTTPException(409, str(exc)) from exc
                raise
            finally:
                with self.lock:
                    self.active_outputs.discard(output)


@asynccontextmanager
async def lifespan(app: FastAPI):
    library = MediaLibrary(
        Path(os.getenv("MEDIA_PATH", "/data")),
        Path(os.getenv("OUTPUT_PATH", "/output")),
        scan_workers=int(os.getenv("SCAN_WORKERS", str(DEFAULT_SCAN_WORKERS))),
    )
    state = AppState(library, manage_originals=os.getenv("MEDIA_READ_ONLY", "true").lower() == "false")
    app.state.ac3fixer = state
    try:
        yield
    finally:
        state.worker.shutdown(wait=False, cancel_futures=True)


app = FastAPI(title="AC3Fixer", lifespan=lifespan)
app_dir = Path(__file__).parent
static_dir = app_dir / "static"
asset_versions = {
    name: sha256((static_dir / name).read_bytes()).hexdigest()[:16]
    for name in ("app.js", "styles.css", "theme.js")
}
app.mount("/static", StaticFiles(directory=static_dir), name="static")
templates = Jinja2Templates(directory=app_dir / "templates")


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    state: AppState = request.app.state.ac3fixer
    with state.lock:
        stats, conversion_files, pending_sources = state.library_view()
        context = {
            "media_path": state.library.source,
            "output_path": state.library.output,
            "media": conversion_files,
            "pending_sources": set(pending_sources),
            "scanned": state.scanned,
            "scan_errors": state.scan_errors,
            "file_errors": [file for file in state.media.values() if file.error],
            "stats": stats,
            "manage_originals": state.manage_originals,
        }
    context["assets"] = {
        name: request.url_for("static", path=name).include_query_params(v=version)
        for name, version in asset_versions.items()
    }
    return templates.TemplateResponse(
        request=request, name="index.html", context=context, headers={"Cache-Control": "no-cache"},
    )


@app.post("/scan")
def scan(request: Request):
    state: AppState = request.app.state.ac3fixer
    with state.scan_lock:
        started_at = monotonic()
        media, errors = state.library.scan()
        staged_only = set()
        if state.manage_originals:
            staged_only = staged_without_originals(
                state.library.output, {Path(file.output) for file in media.values()}, errors,
            )
        with state.lock:
            state.media = media
            state.staged_only = staged_only
            state.scan_errors = errors
            state.scanned = True
            # The scan replaces older output state. Keep jobs that finished while it ran.
            state.recent_outputs = {
                source: finished_at for source, finished_at in state.recent_outputs.items()
                if finished_at >= started_at
            }
    return RedirectResponse(url="/", status_code=303)


@app.post("/convert", status_code=202)
def enqueue(request: Request, selections: list[Selection]):
    state: AppState = request.app.state.ac3fixer
    return state.enqueue(selections)


@app.post("/films/action")
def film_action(request: Request, change: FilmRequest):
    state: AppState = request.app.state.ac3fixer
    state.manage(change)
    return {"action": change.action, "output": change.output, "source": change.source}


@app.post("/films/batch", status_code=202)
def film_batch(request: Request, change: FilmBatchRequest, tasks: BackgroundTasks):
    state: AppState = request.app.state.ac3fixer
    return asdict(state.start_film_batch(change, tasks))


@app.get("/jobs")
def jobs(request: Request):
    state: AppState = request.app.state.ac3fixer
    with state.lock:
        return [asdict(job) for job in state.jobs]


@app.get("/dashboard")
def dashboard(request: Request):
    state: AppState = request.app.state.ac3fixer
    with state.lock:
        stats, _, pending_sources = state.library_view()
        return {
            "stats": stats,
            "jobs": [asdict(job) for job in state.jobs],
            "pending_sources": pending_sources,
            "converted_films": [asdict(film) for film in state.converted_films()],
            "move_progress": asdict(state.move_progress) if state.move_progress is not None else None,
            "film_batch": asdict(state.film_batch) if state.film_batch is not None else None,
        }
