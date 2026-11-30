#!/usr/bin/env python3
"""Converte um EPUB em texto simples, na ordem do spine (so stdlib).

Uso basico:
    ./.venv/bin/python epub_para_txt.py ENTRADA.epub SAIDA.txt

Cada titulo de secao (h1-h6) vira uma linha `## <titulo>`, o formato que o
`indexar.py` entende: `chunks_de_txt` divide o `.txt` nesses cabecalhos e repete
o titulo em cada trecho (melhora a busca). A navegacao (nav/NCX) e o sumario sao
pulados automaticamente.

Edicoes comentadas:
    Com `--comentario-marcador REGEX`, as secoes cujo titulo casar com REGEX
    (comparado sem espacos e sem acentos, em minusculas) passam a ir para um
    arquivo separado (`--saida-comentario`), junto com o que as segue ate um
    titulo que casar com `--comentario-primario REGEX` (retorno ao texto
    principal). O SAIDA.txt fica so com o texto principal — util para nao
    atribuir ao autor o que e do comentador.

Recorte por arquivos do spine:
    `--de HREF` e `--ate HREF` limitam o intervalo (inclusive) na ordem de
    leitura, pelo nome do arquivo (ex.: `s9.xhtml`). Sem eles, le tudo.

Exemplo (Aforismos, edicao comentada):
    ./.venv/bin/python epub_para_txt.py livro.epub aforismos.txt \\
        --de s9.xhtml --ate s17.xhtml \\
        --comentario-marcador '^comentario\\d+$' \\
        --comentario-primario '^(capitulo[ivx]+|introducao|...)$' \\
        --saida-comentario comentarios.txt
"""
import argparse
import html
import re
import sys
import unicodedata
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
BLOCKS = HEADINGS | {"p", "blockquote", "li", "dd", "dt"}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _norm(texto: str) -> str:
    """Minusculas, sem acentos e sem espacos (para casar cabecalhos espacados)."""
    t = unicodedata.normalize("NFKD", texto or "")
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", "", t).lower()


def _junta_espacado(titulo: str) -> str:
    """Cola titulos escritos letra a letra: 'C A P Í T U L O I I' -> 'CAPITULOII'.

    So age quando o titulo inteiro e formado por caracteres soltos, para nao
    estragar titulos normais (ex.: 'Capítulo V, máximas 4 a 8: ...').
    """
    tokens = titulo.split()
    if tokens and all(len(t) == 1 for t in tokens):
        return "".join(tokens)
    return titulo


class _Extrator(HTMLParser):
    """Acumula blocos de texto na ordem do documento, marcando cabecalhos."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocos: list[tuple[str, int, str]] = []  # (tipo, nivel, texto)
        self._tag: str | None = None
        self._nivel = 0
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in BLOCKS:
            if self._tag is not None:
                self._flush()
            self._tag = t
            self._nivel = int(t[1]) if t in HEADINGS else 0
            self._buf = []

    def handle_endtag(self, tag):
        if self._tag is not None and tag.lower() == self._tag:
            self._flush()

    def handle_data(self, data):
        if self._tag is not None:
            self._buf.append(data)

    def _flush(self):
        texto = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        if texto:
            tipo = "h" if self._tag in HEADINGS else "p"
            self.blocos.append((tipo, self._nivel, texto))
        self._tag = None
        self._buf = []

    def close(self):
        super().close()
        if self._tag is not None:
            self._flush()


def _ler_opf(zf: zipfile.ZipFile) -> tuple[list[str], dict[str, str], set[str]]:
    """Devolve (ordem do spine, mapa id->href, ids de navegacao)."""
    container = ElementTree.fromstring(zf.read("META-INF/container.xml"))
    opf_path = None
    for raiz in container.iter():
        if _local(raiz.tag) == "rootfile":
            opf_path = raiz.attrib.get("full-path")
    if not opf_path:
        raise SystemExit("container.xml sem rootfile")
    base = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""
    opf = ElementTree.fromstring(zf.read(opf_path))

    href_de: dict[str, str] = {}
    nav_ids: set[str] = set()
    for item in opf.iter():
        if _local(item.tag) != "item":
            continue
        iid = item.attrib.get("id", "")
        href = item.attrib.get("href", "")
        href_de[iid] = f"{base}/{href}" if base else href
        if "nav" in item.attrib.get("properties", "").split():
            nav_ids.add(iid)

    ordem: list[str] = []
    for ref in opf.iter():
        if _local(ref.tag) == "itemref":
            ordem.append(ref.attrib.get("idref", ""))
    return ordem, href_de, nav_ids


def _secoes_do_documento(zf: zipfile.ZipFile, href: str) -> list[tuple[str, str]]:
    """Le um XHTML e devolve a lista de (titulo, corpo) na ordem do documento."""
    try:
        dados = zf.read(href).decode("utf-8", errors="replace")
    except KeyError:
        return []
    ex = _Extrator()
    ex.feed(dados)
    ex.close()

    secoes: list[tuple[str, str]] = []
    titulo: str | None = None
    corpo: list[str] = []
    for tipo, _nivel, texto in ex.blocos:
        if tipo == "h":
            if titulo is not None or corpo:
                secoes.append((titulo or "", "\n\n".join(corpo)))
            titulo = _junta_espacado(texto)
            corpo = []
        else:
            corpo.append(texto)
    if titulo is not None or corpo:
        secoes.append((titulo or "", "\n\n".join(corpo)))
    return secoes


def converter(
    epub: Path,
    saida: Path,
    saida_comentario: Path | None,
    marcador: str | None,
    primario: str | None,
    de: str | None,
    ate: str | None,
) -> None:
    with zipfile.ZipFile(epub) as zf:
        ordem, href_de, nav_ids = _ler_opf(zf)
        hrefs = [href_de.get(i, "") for i in ordem if i not in nav_ids and href_de.get(i, "")]

        if de or ate:
            nomes = [Path(h).name for h in hrefs]
            ini = nomes.index(Path(de).name) if de else 0
            fim = nomes.index(Path(ate).name) + 1 if ate else len(hrefs)
            hrefs = hrefs[ini:fim]

        secoes: list[tuple[str, str]] = []
        for href in hrefs:
            secoes.extend(_secoes_do_documento(zf, href))

    prim: list[tuple[str, str]] = []
    com: list[tuple[str, str]] = []
    em_comentario = False
    for titulo, corpo in secoes:
        n = _norm(titulo)
        if marcador and n and re.match(marcador, n):
            em_comentario = True
        elif em_comentario and primario and n and re.match(primario, n):
            em_comentario = False
        destino = com if (em_comentario and saida_comentario) else prim
        if titulo or corpo:
            destino.append((titulo, corpo))

    saida.parent.mkdir(parents=True, exist_ok=True)
    saida.write_text(_render(prim), encoding="utf-8")
    print(f"{saida} | {len(prim)} secoes | {saida.stat().st_size} bytes")
    if saida_comentario:
        saida_comentario.write_text(_render(com), encoding="utf-8")
        print(f"{saida_comentario} | {len(com)} secoes | {saida_comentario.stat().st_size} bytes")


def _render(secoes: list[tuple[str, str]]) -> str:
    partes = []
    for titulo, corpo in secoes:
        if titulo:
            partes.append(f"## {titulo}")
        if corpo:
            partes.append(corpo)
    return "\n\n".join(partes).strip() + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description="Converte EPUB em texto (## titulos).")
    ap.add_argument("epub", type=Path)
    ap.add_argument("saida", type=Path)
    ap.add_argument("--saida-comentario", type=Path, default=None,
                    help="arquivo para as secoes de comentario (com --comentario-marcador)")
    ap.add_argument("--comentario-marcador", default=None,
                    help="regex (sem espacos/acentos) que inicia um bloco de comentario")
    ap.add_argument("--comentario-primario", default=None,
                    help="regex (sem espacos/acentos) que encerra o comentario")
    ap.add_argument("--de", default=None, help="href inicial (inclusive) no spine")
    ap.add_argument("--ate", default=None, help="href final (inclusive) no spine")
    args = ap.parse_args()

    if not args.epub.exists():
        raise SystemExit(f"nao encontrei {args.epub}")
    converter(args.epub, args.saida, args.saida_comentario,
              args.comentario_marcador, args.comentario_primario, args.de, args.ate)


if __name__ == "__main__":
    main()
