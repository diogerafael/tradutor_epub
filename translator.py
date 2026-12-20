import argparse
import json
import os
import zipfile

from epub_translator import epub_io, pipeline
from epub_translator.config import load_config


def resolve_output(input_path, output):
    if output:
        return output
    stem = os.path.splitext(input_path)[0]
    return f"{stem}.pt-BR.epub"


def same_file(a, b):
    return (os.path.realpath(a) == os.path.realpath(b)
            or (os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b)))


def main():
    parser = argparse.ArgumentParser(
        description="Tradutor de EPUB (ingles -> portugues do Brasil) via DeepSeek"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("extract", "translate"):
        sp = sub.add_parser(name, help=f"{name} conteudo do EPUB")
        sp.add_argument("--input", "-i", required=True, help="caminho do EPUB de origem")
        sp.add_argument("--output", "-o", help="caminho do EPUB de saida (default: <nome>.pt-BR.epub)")
        sp.add_argument("--config", "-c", default="config.json", help="caminho do config.json (default: config.json)")
        sp.add_argument("--limit", type=int, help="processa apenas os N primeiros arquivos")
        sp.add_argument("--report", help="salva relatorio JSON neste caminho")
        sp.add_argument("--dry-run", action="store_true",
                        help="nao chama a API e nao grava EPUB (so planeja)")
        if name == "translate":
            sp.add_argument("--workers", "-j", type=int, default=1,
                            help="chunks traduzidos em paralelo dentro do mesmo livro (default: 1)")
            sp.add_argument("--retry-rounds", type=int, default=None,
                            help="rodadas extras para chunks com falha (default: config, 2)")

    args = parser.parse_args()
    cfg = load_config(args.config)

    if args.cmd == "translate":
        if args.workers < 1:
            print("ERRO: --workers deve ser >= 1")
            return 1
        if args.retry_rounds is None:
            args.retry_rounds = cfg.retry_rounds
        if args.retry_rounds < 0:
            print("ERRO: --retry-rounds deve ser >= 0")
            return 1

    if not os.path.exists(args.input):
        print(f"ERRO: arquivo nao encontrado: {args.input}")
        return 1

    if args.limit is not None and args.limit < 1:
        parser.error("--limit deve ser >= 1")
    out_path = None
    if args.cmd == "translate" and not args.dry_run:
        out_path = resolve_output(args.input, args.output)
    protected = [args.input, args.config, cfg.prompt_file, cfg.glossary_file]
    for dest in (out_path, args.report):
        if dest:
            if any(same_file(dest, path) for path in protected if path):
                parser.error(f"destino conflita com outro arquivo: {dest}")
            protected.append(dest)

    with zipfile.ZipFile(args.input) as zf:
        content_files = epub_io.get_content_files(zf)
        if args.limit:
            content_files = content_files[: args.limit]

        report = pipeline.extract_report(zf, content_files, cfg)

        if args.cmd == "extract":
            pipeline.print_report(report)
            if args.report:
                with open(args.report, "w", encoding="utf-8") as f:
                    json.dump(report, f, ensure_ascii=False, indent=2)
            return 0

        if not args.dry_run and not cfg.api_key:
            print("ERRO: defina a variavel de ambiente DEEPSEEK_API_KEY para traduzir.")
            return 1

        pipeline.print_report(report)
        print(f"\nIniciando traducao (dry_run={args.dry_run})...")
        _, stats = pipeline.translate(zf, content_files, cfg,
                                      out_path=out_path, dry_run=args.dry_run,
                                      workers=args.workers,
                                      retry_rounds=args.retry_rounds)
        if args.report:
            report["stats"] = stats
            with open(args.report, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
        if args.dry_run:
            print(f"Chunks pendentes: {stats['chunks_pending']}")
        print(f"Chunks em cache: {stats['chunks_cached']}")
        print(f"Chunks traduzidos: {stats['chunks_translated']}")
        if stats.get("chunks_recovered"):
            print(f"Chunks recuperados em reprocessamento: {stats['chunks_recovered']}")
        if stats.get("chunks_failed"):
            print(f"Chunks com falha (mantidos no original): {stats['chunks_failed']}")
        if out_path:
            print(f"EPUB gerado: {out_path}")
            print(f"Imagens validadas: {stats.get('images_validated', 0)}")

    return 2 if stats["chunks_failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
