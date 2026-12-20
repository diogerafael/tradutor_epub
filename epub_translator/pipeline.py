import os
import tempfile
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import epub_io
from .api import DeepSeekClient, TranslationError, translate_chunk, valid_translation
from .cache import Cache, cache_key, chunk_hash, context_hash
from .glossary import load_glossary, render
from .html import (
    chunk_pieces,
    est_tokens,
    extract_document,
    prepare_pieces,
    reconstruct,
    unmask,
)
from .prompt import load_prompt


def load_context(cfg):
    glossary_entries = load_glossary(cfg.glossary_file)
    glossary_text = render(glossary_entries)
    prompt_text = load_prompt(cfg.prompt_file)
    return prompt_text, glossary_text, glossary_entries


def extract_report(zf, content_files, cfg):
    report = {"files": [], "total_segments": 0, "total_pieces": 0,
              "total_chunks": 0, "total_est_tokens": 0}
    samples = []
    for name in content_files:
        raw = zf.read(name)
        html = raw.decode("utf-8", errors="replace")
        doc = extract_document(html)
        n_segs = len(doc["segs"])
        pieces = prepare_pieces(doc["segs"], cfg.MAX_CHUNK_TOKENS)
        chunks = chunk_pieces(pieces, cfg.MAX_CHUNK_TOKENS)
        toks = sum(est_tokens(p["masked"]) for p in pieces)
        report["files"].append({
            "name": name,
            "segments": n_segs,
            "pieces": len(pieces),
            "chunks": len(chunks),
            "est_tokens": toks,
        })
        report["total_segments"] += n_segs
        report["total_pieces"] += len(pieces)
        report["total_chunks"] += len(chunks)
        report["total_est_tokens"] += toks
        if len(samples) < 5 and pieces:
            samples.append({"file": name, "sample": pieces[0]["masked"][:160]})
    report["samples"] = samples
    report["images"] = sorted(epub_io.image_hashes(zf).keys())
    report["image_count"] = len(report["images"])
    return report


def _translate_one_chunk(name, ci, key, expected_hash, chunk, client, cache):
    """Traduz um chunk e grava no cache. Retorna (resultados, erro)."""
    try:
        results = translate_chunk(client, chunk)
        cache.save(key, {"file": name, "chunk": ci,
                         "input_hash": expected_hash, "items": results})
        return results, None
    except TranslationError as e:
        return [p["masked"] for p in chunk], f"{name} (chunk {ci}): {e}"


def translate_chunks(name, chunks, client, cache, stats, context, workers=1, dry_run=False,
                     retry_rounds=2):
    """Traduz os chunks de um arquivo, reaproveitando o cache.

    Com workers > 1, os chunks pendentes sao enviados em paralelo. Nesse
    escopo as chaves de cache sao unicas, entao nao ha corrida na escrita.
    Chunks que falham sao reprocessados em rodadas extras, sequencialmente.
    """
    results = [None] * len(chunks)
    failed = {}
    pending = []

    for ci, chunk in enumerate(chunks):
        key = cache_key(name, ci)
        h = chunk_hash(chunk, context)
        cached = cache.load(key)
        items = cached.get("items") if isinstance(cached, dict) else None
        if (isinstance(items, list) and cached.get("input_hash") == h
                and len(items) == len(chunk)
                and all(valid_translation(p["masked"], t) for p, t in zip(chunk, items))):
            results[ci] = cached["items"]
            stats["chunks_cached"] += 1
        elif dry_run:
            results[ci] = [p["masked"] for p in chunk]
            stats["chunks_pending"] += 1
        else:
            pending.append((ci, key, h, chunk))

    if pending and workers <= 1:
        for ci, key, h, chunk in pending:
            res, err = _translate_one_chunk(name, ci, key, h, chunk, client, cache)
            results[ci] = res
            if err:
                failed[ci] = (key, h, chunk, err)
            else:
                stats["chunks_translated"] += 1
    elif pending:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_translate_one_chunk, name, ci, key, h, chunk,
                            client, cache): (ci, key, h, chunk)
                for ci, key, h, chunk in pending
            }
            for fut in as_completed(futures):
                ci, key, h, chunk = futures[fut]
                res, err = fut.result()
                results[ci] = res
                if err:
                    failed[ci] = (key, h, chunk, err)
                else:
                    stats["chunks_translated"] += 1
                print(f"  {name} chunk {ci + 1}/{len(chunks)}",
                      file=sys.stderr, flush=True)

    for rnd in range(1, max(0, retry_rounds) + 1):
        if not failed:
            break
        print(f"  {name}: reprocessando {len(failed)} chunk(s) com falha "
              f"(rodada {rnd}/{retry_rounds})", file=sys.stderr, flush=True)
        time.sleep(min(10, 2 * rnd))
        for ci in sorted(failed):
            key, h, chunk, _ = failed[ci]
            res, err = _translate_one_chunk(name, ci, key, h, chunk, client, cache)
            if err is None:
                results[ci] = res
                failed.pop(ci)
                stats["chunks_translated"] += 1
                stats["chunks_recovered"] += 1
                print(f"  {name} chunk {ci + 1}: recuperado na rodada {rnd}",
                      file=sys.stderr, flush=True)

    for ci, (_, _, _, err) in sorted(failed.items()):
        stats["chunks_failed"] += 1
        stats["errors"].append(err)
        print(f"AVISO: falha ao traduzir, mantendo original: {err}",
              file=sys.stderr, flush=True)

    return results


def translate(zf, content_files, cfg, out_path=None, dry_run=False, workers=1,
              retry_rounds=2):
    prompt_text, glossary_text, _ = load_context(cfg)
    client = None if dry_run else DeepSeekClient(cfg, glossary_text, prompt_text)
    context = context_hash(cfg, prompt_text, glossary_text)
    cache = Cache(cfg.cache_dir)
    translated = {}
    stats = {"chunks_pending": 0, "chunks_cached": 0, "chunks_translated": 0, "chunks_failed": 0,
             "chunks_recovered": 0, "segments": 0, "errors": []}

    for name in content_files:
        original_bytes = zf.read(name)
        html = original_bytes.decode("utf-8", errors="replace")
        doc = extract_document(html)
        if not doc["segs"]:
            translated[name] = original_bytes
            continue

        pieces = prepare_pieces(doc["segs"], cfg.MAX_CHUNK_TOKENS)
        chunks = chunk_pieces(pieces, cfg.MAX_CHUNK_TOKENS)
        stats["segments"] += len(doc["segs"])

        results = translate_chunks(name, chunks, client, cache, stats, context,
                                   workers=workers, dry_run=dry_run,
                                   retry_rounds=retry_rounds)

        for chunk, chunk_results in zip(chunks, results):
            for p, r in zip(chunk, chunk_results):
                p["translated"] = r

        for seg in doc["segs"]:
            for p in seg["pieces"]:
                p["fragment"] = unmask(p["translated"], p["placeholders"])

        translated[name] = reconstruct(doc).encode("utf-8")

    if not dry_run and out_path:
        directory = os.path.dirname(os.path.abspath(out_path))
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            candidate = os.path.join(tmp, "book.epub")
            epub_io.write_epub(zf, translated, candidate)
            stats["images_validated"] = epub_io.validate_images(zf, candidate)
            os.replace(candidate, out_path)

    return translated, stats


def print_report(report):
    print(f"Arquivos de conteudo: {len(report['files'])}")
    print(f"Segmentos traduziveis: {report['total_segments']}")
    print(f"Blocos (pieces): {report['total_pieces']}")
    print(f"Chunks de API: {report['total_chunks']}")
    print(f"Tokens estimados: {report['total_est_tokens']}")
    print(f"Imagens preservadas: {report['image_count']}")
    print()
    print(f"{'ARQUIVO':32} {'SEG':>5} {'PIECES':>7} {'CHUNKS':>7} {'TOKENS':>8}")
    for f in report["files"]:
        print(f"{f['name']:32} {f['segments']:>5} {f['pieces']:>7} "
              f"{f['chunks']:>7} {f['est_tokens']:>8}")
    if report.get("samples"):
        print("\nAmostras de segmentos mascarados:")
        for s in report["samples"]:
            print(f"  [{s['file']}] {s['sample']}")
