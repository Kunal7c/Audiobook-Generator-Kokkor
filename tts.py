#!/usr/bin/env python3
"""
epub_to_audiobook.py
Convert an EPUB file to chapter-wise audiobook WAV files using Kokoro TTS.

Usage:
    python epub_to_audiobook.py book.epub
    python epub_to_audiobook.py book.epub --voice af_heart --lang a --output ./audiobook
    python epub_to_audiobook.py book.epub --list-voices

Requirements:
    pip install kokoro>=0.9.4 soundfile ebooklib beautifulsoup4 numpy
    apt-get install espeak-ng   # Linux only, needed by kokoro
"""

import argparse
import os
import queue
import re
import sys
import threading
import unicodedata
from pathlib import Path
import zipfile

import ebooklib
import numpy as np
import soundfile as sf
from bs4 import BeautifulSoup
from ebooklib import epub
from kokoro import KPipeline

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SAMPLE_RATE = 24000
SILENCE_BETWEEN_SEGMENTS = 0.4  # seconds of silence to stitch between chunks
SILENCE_BETWEEN_PARAGRAPHS = 0.4  # seconds of silence between paragraphs

AVAILABLE_VOICES = [
    "af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky",
    "am_adam", "am_michael",
    "bf_emma", "bf_isabella",
    "bm_george", "bm_lewis",
]


def _device():
    """Return the KPipeline device from $KOKORO_DEVICE, or None (auto).

    None lets KPipeline pick cuda if available else cpu — so CPU builds are
    untouched unless KOKORO_DEVICE is explicitly set (e.g. KOKORO_DEVICE=cuda).
    """
    return os.environ.get("KOKORO_DEVICE") or None


def batch_size_from_env() -> int:
    """Max chunks to combine per model call. From $KOKORO_BATCH_SIZE (default 10).

    0 disables batching (legacy per-chunk behaviour).
    """
    try:
        return max(0, int(os.environ.get("KOKORO_BATCH_SIZE", "10")))
    except (TypeError, ValueError):
        return 10


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------

def html_to_text(html_content: str) -> str:
    """Extract clean plain text from an HTML/XHTML chapter."""
    soup = BeautifulSoup(html_content, "html.parser")

    # Remove non-content tags entirely
    for tag in soup(["script", "style", "meta", "link", "head",
                     "nav", "aside", "figure", "figcaption", "sup", "sub"]):
        tag.decompose()

    # Only collect LEAF block elements — ones that contain no further block
    # descendants. This prevents text from being emitted multiple times when
    # tags are nested (e.g. <div><p>text</p></div> would otherwise produce
    # "text" twice: once for the div and once for the p).
    BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6",
                  "li", "blockquote", "td", "th", "pre",
                  "div", "section", "article"}

    blocks = []
    for tag in soup.find_all(BLOCK_TAGS):
        # Skip container tags that have block-level children —
        # the children will be visited and will emit the same text.
        if tag.find(BLOCK_TAGS):
            continue
        text = tag.get_text(separator=" ", strip=True)
        if text:
            blocks.append(text)

    # Fallback: no block structure found (e.g. plain-text EPUB items)
    if not blocks:
        body = soup.find("body") or soup
        raw = body.get_text(separator="\n")
        blocks = [line.strip() for line in raw.splitlines() if line.strip()]

    return "\n\n".join(blocks)


def clean_text(text: str) -> str:
    """Normalise Unicode, collapse whitespace, remove TTS-hostile characters."""
    text = unicodedata.normalize("NFKC", text)
    # Replace various dashes with a regular hyphen-space for better TTS
    text = re.sub(r"[—–]", " - ", text)
    # Remove soft hyphens
    text = text.replace("\xad", "")
    # Collapse multiple spaces
    text = re.sub(r" {2,}", " ", text)
    # Collapse 3+ newlines to 2
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# EPUB parsing
# ---------------------------------------------------------------------------
def get_chapters(epub_path: str) -> list[dict]:
    """
    Return a list of chapters as dicts with keys: title, text.
    Chapters are ordered by spine order (reading order).
    """
    import zipfile

    # Patch ZipFile.read to skip missing entries (handles broken EPUBs)
    original_read = zipfile.ZipFile.read
    def safe_read(self, name, *args, **kwargs):
        try:
            return original_read(self, name, *args, **kwargs)
        except KeyError:
            print(f"  ⚠  Missing archive entry skipped: {name}")
            return b""
    zipfile.ZipFile.read = safe_read

    try:
        book = epub.read_epub(epub_path)
    finally:
        zipfile.ZipFile.read = original_read

    # Build a map of href → document
    docs_by_href = {}
    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        docs_by_href[item.get_name()] = item

    # Follow spine order
    chapters = []
    for spine_id, _ in book.spine:
        item = book.get_item_with_id(spine_id)
        if item is None:
            continue
        # Skip non-document spine entries (ncx / nav / metadata items)
        if not hasattr(item, "get_body_content"):
            continue

        raw_html = item.get_body_content()
        if isinstance(raw_html, bytes):
            raw_html = raw_html.decode("utf-8", errors="replace")

        text = html_to_text(raw_html)
        text = clean_text(text)

        if len(text) < 50:
            continue

        soup = BeautifulSoup(raw_html, "html.parser")
        heading = soup.find(["h1", "h2", "h3"])
        title = heading.get_text(strip=True) if heading else item.get_name()
        if not title:
            title = Path(item.get_name()).stem

        word_count = len(re.findall(r"\b\w+\b", text))
        chapters.append({"title": title, "text": text, "word_count": word_count})

    return chapters

# ---------------------------------------------------------------------------
# TTS synthesis
# ---------------------------------------------------------------------------

def text_to_silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SAMPLE_RATE), dtype=np.float32)


class StopRequested(Exception):
    """Raised internally to propagate a Ctrl+C cleanly up the call stack."""
    pass


def _to_np_audio(audio):
    """Normalise a kokoro audio chunk (torch tensor or ndarray) to np.float32.

    Returns None for empty/None chunks.
    """
    if audio is None or len(audio) == 0:
        return None
    if hasattr(audio, "detach"):
        audio = audio.detach().cpu().numpy()
    return np.asarray(audio, dtype=np.float32)


def _entry_end_ts(entry: dict):
    """Seconds at which the entry's last phoneme-bearing token ends.

    From end_ts set by KPipeline.join_timestamps (seconds). None if the
    timestamps were never joined (caller must treat as unsplittable).
    """
    for t in reversed(entry["tokens"]):
        if t.phonemes:
            return t.end_ts
    return None


def _chapter_entries(pipeline: KPipeline, paragraphs: list[str]) -> list[tuple]:
    """Split a whole chapter into sentence entries for batched synthesis.

    Returns [(para_idx, entry)] where entry = {"tokens", "chunks", "cost"}.
    An entry is a sentence run (tokens up to terminal punctuation). cost is
    the phoneme char count, which is exactly the KModel input-ids budget
    (spaces are vocab tokens too, so raw char length == input-ids count).
    """
    SENT_END = set("!.?…:;")
    entries: list[tuple] = []

    def make_entry(tokens: list):
        chunks = [(gs, ps, tks) for gs, ps, tks in pipeline.en_tokenize(tokens) if ps]
        if not chunks:
            return None
        return {
            "tokens": list(tokens),
            "chunks": chunks,
            "cost": sum(len(ps) for _, ps, _ in chunks),
        }

    for para_idx, paragraph in enumerate(paragraphs):
        for piece in re.split(r"\n+", paragraph.strip()):
            if not piece.strip():
                continue
            _, tokens = pipeline.g2p(piece)
            group: list = []
            group_cost = 0
            for t in tokens:
                group.append(t)
                group_cost += len(t.phonemes or "")
                if (t.phonemes or "") in SENT_END or group_cost > 510:
                    e = make_entry(group)
                    if e:
                        entries.append((para_idx, e))
                    group, group_cost = [], 0
            if group:
                e = make_entry(group)
                if e:
                    entries.append((para_idx, e))
    return entries


def _synth_chapter_batched(
    pipeline: KPipeline,
    paragraphs: list[str],
    voice: str,
    batch_size: int,
):
    """Batched synthesis of a whole chapter. Yields:

      ("seg", audio)             — one raw model output (debug seg file)
      ("para", para_idx, pieces)  — one completed paragraph's audio pieces

    Sentences from ALL paragraphs are greedily packed into batches of
    ≤510 phoneme chars (KModel's hard ALBERT cap) and ≤batch_size
    sentences, so small paragraphs share model calls. Each batch is one
    KModel.forward call; its audio is split back at paragraph boundaries via
    token timestamps (pred_dur). A failed batch retries per-sentence
    (legacy behaviour) so one odd batch never kills the chapter.
    """
    model = pipeline.model
    pack = pipeline.load_voice(voice).to(model.device)
    entries = _chapter_entries(pipeline, paragraphs)

    # --- pack entries into batches (≤510 cost, ≤batch_size entries) ------
    batches: list[list] = []
    cur: list = []
    cur_cost = 0
    for entry in entries:
        c = entry[1]["cost"]
        new_cost = cur_cost + c + (1 if cur else 0)  # +1 space per join
        if cur and (new_cost > 510 or len(cur) >= batch_size):
            batches.append(cur)
            cur, cur_cost = [], 0
            new_cost = c
        cur.append(entry)
        cur_cost = new_cost
    if cur:
        batches.append(cur)

    n_paras = len(paragraphs)
    remaining = [0] * n_paras
    for para_idx, _ in entries:
        remaining[para_idx] += 1
    para_pieces: list[list] = [[] for _ in range(n_paras)]
    next_para = 0

    for batch in batches:
        for para_idx, _ in batch:
            remaining[para_idx] -= 1
        try:
            all_tokens = [t for _, e in batch for t in e["tokens"]]
            combined_ps = KPipeline.tokens_to_ps(all_tokens)
            # KPipeline.infer is safe here: batches are capped at 510 chars,
            # so its ref index pack[len(ps)-1] stays in range (<= 509) and the
            # voice behaviour matches the legacy path exactly.
            output = KPipeline.infer(model, combined_ps, pack, 1)
            audio = _to_np_audio(output.audio)
            if audio is not None:
                yield ("seg", audio)
                # Group the batch's entries into consecutive para runs
                runs: list[tuple] = []
                for para_idx, e in batch:
                    if runs and runs[-1][0] == para_idx:
                        runs[-1][1].append(e)
                    else:
                        runs.append((para_idx, [e]))
                if len(runs) == 1:
                    para_pieces[runs[0][0]].append(audio)
                else:
                    if output.pred_dur is not None:
                        KPipeline.join_timestamps(all_tokens, output.pred_dur)
                    cuts = []
                    for para_idx, run_entries in runs[:-1]:
                        ts = _entry_end_ts(run_entries[-1])
                        if ts is None:
                            raise RuntimeError("timestamps unavailable — cannot split batch")
                        cuts.append(int(round(ts * SAMPLE_RATE)))
                    if not all(0 <= s < len(audio) for s in cuts) or cuts != sorted(cuts):
                        raise RuntimeError(f"bad split points {cuts} for {len(audio)} samples")
                    starts = [0] + cuts
                    ends = cuts + [len(audio)]
                    for (para_idx, _), s, e in zip(runs, starts, ends):
                        if e > s:
                            para_pieces[para_idx].append(audio[s:e])
        except Exception as exc:  # noqa: BLE001 — fall back, don't lose the para
            yield ("warn", f"Batch of {len(batch)} sentence(s) failed ({exc}); retrying per-sentence")
            for para_idx, e in batch:
                for chunk in e["chunks"]:
                    chunk_output = KPipeline.infer(model, chunk[1], pack, 1)
                    chunk_audio = _to_np_audio(chunk_output.audio)
                    if chunk_audio is not None:
                        yield ("seg", chunk_audio)
                        para_pieces[para_idx].append(chunk_audio)
        # Emit the paragraphs this batch completed, in order
        while next_para < n_paras and remaining[next_para] == 0:
            yield ("para", next_para, para_pieces[next_para])
            next_para += 1


def synthesise_chapter(
    pipeline: KPipeline,
    text: str,
    voice: str,
    chapter_dir: Path,
    chapter_index: int,
    verbose: bool = True,
    progress_cb=None,
    stop_event: threading.Event | None = None,
    batch_size: int | None = None,
) -> Path:
    """
    Synthesise one chapter.
    - Splits text into paragraphs.
    - Generates TTS for each paragraph (Kokoro auto-chunks long text).
    - Merges all segments into a single chapter WAV.
    Returns path to the merged chapter WAV (None if no audio was produced).
    Raises StopRequested if Ctrl+C is pressed (or stop_event is set).

    Print-free: all progress flows through progress_cb only (errors raise).
    Optional extras (used by the GUI):
    - progress_cb: callable(dict) invoked with
        {"type": "para", "para": n, "total_paras": t, "preview": str}
        after each paragraph completes, with
        {"type": "chapter_done", "path": str, "duration_min": float}
        when the chapter WAV is written, with
        {"type": "chapter_partial", ...} when stopped mid-chapter, and with
        {"type": "warn", "msg": str} for non-fatal warnings.
    - stop_event: anything with .is_set() (threading.Event or
        multiprocessing.Event); if set, the chapter aborts cleanly at the
        next batch boundary (partial audio is saved, StopRequested raised).
    - batch_size: max phoneme-chunks to combine per KModel call (0 = legacy
        one-call-per-chunk). None → $KOKORO_BATCH_SIZE (default 10).
    - verbose: kept for backward compatibility; output now flows via
        progress_cb regardless of this flag.
    """
    chapter_dir.mkdir(parents=True, exist_ok=True)

    if batch_size is None:
        batch_size = batch_size_from_env()
    use_batch = (
        batch_size > 0
        and pipeline.model is not None
        and getattr(pipeline, "lang_code", "a") in "ab"
    )

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    all_audio: list[np.ndarray] = []
    seg_index = 0

    def add_paragraph(para_audio: list[np.ndarray]):
        """Stitch a paragraph's audio pieces (tiny silence) into all_audio."""
        if not para_audio:
            return
        para_combined = np.concatenate(
            [chunk for pair in zip(
                para_audio,
                [text_to_silence(SILENCE_BETWEEN_SEGMENTS)] * len(para_audio)
            ) for chunk in pair]
        )
        all_audio.append(para_combined)
        # Silence between paragraphs
        all_audio.append(text_to_silence(SILENCE_BETWEEN_PARAGRAPHS))

    def para_progress(para_num: int, paragraph: str):
        if progress_cb:
            progress_cb({
                "type": "para",
                "para": para_num + 1,
                "total_paras": len(paragraphs),
                "preview": paragraph[:60].replace("\n", " "),
            })

    try:
        if use_batch:
            # Chapter-level batching: small paragraphs share model calls
            for event in _synth_chapter_batched(pipeline, paragraphs, voice, batch_size):
                if stop_event is not None and stop_event.is_set():
                    raise StopRequested
                if event[0] == "seg":
                    # Optionally save individual segment for debugging
                    seg_path = chapter_dir / f"seg_{seg_index:04d}.wav"
                    sf.write(str(seg_path), event[1], SAMPLE_RATE)
                    seg_index += 1
                    continue
                if event[0] == "warn":
                    if progress_cb:
                        progress_cb({"type": "warn", "msg": event[1]})
                    continue
                _, para_num, para_audio = event
                add_paragraph(para_audio)
                para_progress(para_num, paragraphs[para_num])
        else:
            for para_num, paragraph in enumerate(paragraphs):
                if stop_event is not None and stop_event.is_set():
                    raise StopRequested
                para_audio: list[np.ndarray] = []
                for _, _, audio in pipeline(paragraph, voice=voice):
                    audio = _to_np_audio(audio)
                    if audio is None:
                        continue
                    para_audio.append(audio)
                    # Optionally save individual segment for debugging
                    seg_path = chapter_dir / f"seg_{seg_index:04d}.wav"
                    sf.write(str(seg_path), audio, SAMPLE_RATE)
                    seg_index += 1

                add_paragraph(para_audio)
                para_progress(para_num, paragraph)

    except (KeyboardInterrupt, StopRequested):
        # Save whatever audio was completed before the interrupt
        if all_audio:
            merged = np.concatenate(all_audio).astype(np.float32)
            output_path = chapter_dir.parent / f"chapter_{chapter_index + 1:03d}_partial.wav"
            sf.write(str(output_path), merged, SAMPLE_RATE)
            duration_min = len(merged) / SAMPLE_RATE / 60
            if progress_cb:
                progress_cb({"type": "chapter_partial", "path": str(output_path), "duration_min": duration_min})
        raise StopRequested

    if not all_audio:
        return None

    merged = np.concatenate(all_audio).astype(np.float32)
    output_path = chapter_dir.parent / f"chapter_{chapter_index + 1:03d}.wav"
    sf.write(str(output_path), merged, SAMPLE_RATE)

    duration_min = len(merged) / SAMPLE_RATE / 60
    if progress_cb:
        progress_cb({"type": "chapter_done", "path": str(output_path), "duration_min": duration_min})
    return output_path


def worker_main(
    lang_code: str,
    voice: str,
    output_dir: str,
    chapter_texts: dict,
    chapter_queue,
    out_queue,
    stop_event,
    keep_segments: bool = False,
    batch_size: int | None = None,
):
    """Multi-worker synthesis entry point — runs in a spawned Process.

    Module-level so it is picklable by multiprocessing (spawn context).
    Builds its own KPipeline (device from $KOKORO_DEVICE), then loops:
    pull a chapter index off ``chapter_queue`` → synthesise quietly
    (stop_event checked at each batch boundary via synthesise_chapter) →
    post progress events to ``out_queue`` → clean up segment files unless
    ``keep_segments`` (the worker owns its own cleanup, mirroring CLI/GUI).

    Every progress event (para / chapter_done / chapter_partial, plus the
    extra chapter_start / chapter_error types) is augmented with "index":
    the chapter index it belongs to. A final {"type": "worker_done"} event
    is posted on a clean exit.

    Args:
        lang_code: Kokoro language code ("a"/"b").
        voice: Kokoro voice ID.
        output_dir: str path; chapter WAVs land in it as chapter_NNN.wav.
        chapter_texts: {chapter_index: chapter_text} for everything queued.
        chapter_queue: multiprocessing.Queue of 0-based chapter indices.
        out_queue: multiprocessing.Queue this worker posts events to.
        stop_event: Event with .is_set(); checked at batch boundaries.
        keep_segments: keep per-segment debug WAVs when True.
        batch_size: as synthesise_chapter (None → $KOKORO_BATCH_SIZE).
    """
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    pipeline = KPipeline(lang_code=lang_code, device=os.environ.get("KOKORO_DEVICE") or None)

    while True:
        try:
            idx = chapter_queue.get(timeout=1)
        except queue.Empty:
            break
        chapter_dir = out / f"chapter_{idx + 1:03d}_segments"

        def cb(ev: dict, _idx=idx):
            out_queue.put({**ev, "index": _idx})

        out_queue.put({"type": "chapter_start", "index": idx})
        try:
            synthesise_chapter(
                pipeline=pipeline,
                text=chapter_texts[idx],
                voice=voice,
                chapter_dir=chapter_dir,
                chapter_index=idx,
                verbose=False,
                progress_cb=cb,
                stop_event=stop_event,
                batch_size=batch_size,
            )
        except StopRequested:
            break  # partial (if any) already saved + reported via the cb
        except Exception as exc:  # noqa: BLE001 — report, keep pulling
            out_queue.put({
                "type": "chapter_error", "index": idx,
                "error": f"{type(exc).__name__}: {exc}",
            })
        finally:
            if not keep_segments and chapter_dir.exists():
                for seg_file in chapter_dir.glob("seg_*.wav"):
                    try:
                        seg_file.unlink()
                    except OSError:
                        pass
                try:
                    chapter_dir.rmdir()
                except OSError:
                    pass  # not empty, leave it

    out_queue.put({"type": "worker_done"})


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_chapter_selection(selection: str, total: int) -> list[int]:
    """
    Parse a chapter selection string into a sorted list of 0-based indices.

    Supports:
      "5"         → [4]
      "1,3,5"     → [0, 2, 4]
      "5-10"      → [4, 5, 6, 7, 8, 9]
      "5 - 10"    → [4, 5, 6, 7, 8, 9]   (spaces around dash are fine)
      "1,3,5-8"   → [0, 2, 4, 5, 6, 7]
      "last"      → [total - 1]
    """
    indices = set()
    # Normalise spaces around hyphens so "5 - 10" → "5-10"
    selection = re.sub(r"\s*-\s*", "-", selection)

    for token in selection.split(","):
        token = token.strip()
        if not token:
            continue
        if token.lower() == "last":
            indices.add(total - 1)
        elif "-" in token:
            parts = token.split("-", 1)
            try:
                start = int(parts[0].strip())
                end = int(parts[1].strip())
            except ValueError:
                raise ValueError(f"Invalid range: '{token}'. Use format like '5-10'.")
            if start < 1 or end > total or start > end:
                raise ValueError(
                    f"Range {start}-{end} is out of bounds (book has {total} chapters)."
                )
            indices.update(range(start - 1, end))
        else:
            try:
                n = int(token)
            except ValueError:
                raise ValueError(f"Invalid chapter number: '{token}'.")
            if n < 1 or n > total:
                raise ValueError(f"Chapter {n} is out of bounds (book has {total} chapters).")
            indices.add(n - 1)

    return sorted(indices)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Convert an EPUB to chapter-wise audiobook WAVs using Kokoro TTS."
    )
    parser.add_argument("epub", nargs="?", help="Path to the .epub file")
    parser.add_argument(
        "--voice", default="am_adam",
        help=f"Kokoro voice ID (default: am_adam). Use --list-voices to see options."
    )
    parser.add_argument(
        "--lang", default="a",
        help="Kokoro language code: 'a' = American English, 'b' = British English (default: a)"
    )
    parser.add_argument(
        "--output", default="./audiobook",
        help="Output directory (default: ./audiobook)"
    )
    parser.add_argument(
        "--chapters", default=None,
        help=(
            "Chapters to process. Supports individual numbers, ranges, or a mix. "
            "Examples: '5'  '1,3,5'  '5-10'  '5 - 10'  '1,3,5-8'  'last'  (default: all)"
        )
    )
    parser.add_argument(
        "--keep-segments", action="store_true",
        help="Keep individual TTS segment WAVs (useful for debugging)"
    )
    parser.add_argument(
        "--list-voices", action="store_true",
        help="Print available voice IDs and exit"
    )
    parser.add_argument(
        "--list-chapters", action="store_true",
        help="Print chapter list from EPUB and exit (no TTS)"
    )
    parser.add_argument(
        "--batch-size", type=int, default=None,
        help=(
            "Max phoneme-chunks to combine per model call (default: $KOKORO_BATCH_SIZE or 10; "
            "0 disables batching). Batching cuts per-call overhead on GPU."
        )
    )
    parser.add_argument(
        "--quiet", action="store_true",
        help="Suppress paragraph-level progress output"
    )
    return parser.parse_args()


def main():
    # ROCm / MIOpen tuning (AMD GPU) — must be set before torch loads.
    # See studio/main.py for the rationale.
    if os.environ.get("KOKORO_DEVICE") == "cuda":
        os.environ.setdefault("MIOPEN_FIND_MODE", "FAST")
        os.environ.setdefault("HCC_ENABLE", "0")

    args = parse_args()

    if args.list_voices:
        print("Available Kokoro voices:")
        for v in AVAILABLE_VOICES:
            print(f"  {v}")
        return

    if not args.epub:
        print("Error: please provide a path to an .epub file.")
        sys.exit(1)

    epub_path = Path(args.epub)
    if not epub_path.exists():
        print(f"Error: file not found: {epub_path}")
        sys.exit(1)

    print(f"📖 Parsing EPUB: {epub_path.name}")
    chapters = get_chapters(str(epub_path))
    print(f"   Found {len(chapters)} chapter(s).")

    if args.list_chapters:
        for i, ch in enumerate(chapters):
            print(f"  [{i + 1:03d}] {ch['title']}  ({ch['word_count']:,} words)")
        return

    # Filter chapters if requested
    if args.chapters:
        try:
            indices = parse_chapter_selection(args.chapters, len(chapters))
        except ValueError as e:
            print(f"Error in --chapters: {e}")
            sys.exit(1)
        chapters = [(i, chapters[i]) for i in indices]
    else:
        chapters = list(enumerate(chapters))

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"🎙  Initialising Kokoro TTS  (lang={args.lang}, voice={args.voice})")
    pipeline = KPipeline(lang_code=args.lang, device=_device())

    print(f"🔊 Synthesising {len(chapters)} chapter(s) → {output_dir}/\n")

    def make_cli_cb(verbose: bool):
        """CLI progress callback — keeps terminal output after the
        print-free synthesise_chapter refactor (ticket 01)."""
        def cb(ev: dict):
            if ev["type"] == "para" and verbose:
                print(f"    Para {ev['para']}/{ev['total_paras']}: {ev['preview']}…")
            elif ev["type"] == "warn":
                print(f"    ⚠  {ev['msg']}")
            elif ev["type"] == "chapter_done":
                print(f"  ✓  Saved → {Path(ev['path']).name}  ({ev['duration_min']:.1f} min)")
            elif ev["type"] == "chapter_partial":
                print(f"  ✓  Partial saved → {Path(ev['path']).name}  ({ev['duration_min']:.1f} min)")
        return cb

    try:
        for chapter_index, chapter in chapters:
            title = chapter["title"]
            word_count = chapter["word_count"]
            print(f"── Chapter {chapter_index + 1}: {title}  ({word_count:,} words)")

            chapter_dir = output_dir / f"chapter_{chapter_index + 1:03d}_segments"
            try:
                output_path = synthesise_chapter(
                    pipeline=pipeline,
                    text=chapter["text"],
                    voice=args.voice,
                    chapter_dir=chapter_dir,
                    chapter_index=chapter_index,
                    verbose=not args.quiet,
                    progress_cb=make_cli_cb(not args.quiet),
                    batch_size=args.batch_size,
                )
            except StopRequested:
                raise  # bubble up to outer handler

            # Clean up segment files unless --keep-segments
            if not args.keep_segments and chapter_dir.exists():
                for seg_file in chapter_dir.glob("seg_*.wav"):
                    seg_file.unlink()
                try:
                    chapter_dir.rmdir()
                except OSError:
                    pass  # not empty, leave it

    except (KeyboardInterrupt, StopRequested):
        print(f"\n🛑  Stopped. Any completed chapters have been saved to: {output_dir.resolve()}")
        sys.exit(0)

    print(f"\n✅ Done! Audio files saved to: {output_dir.resolve()}")


if __name__ == "__main__":
    main()
