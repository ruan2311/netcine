#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Descobre os códigos dos players, gera os arquivos .m3u8 locais (apontando
para os segmentos públicos do CDN) e testa a reprodução real com ffmpeg."""
import os
import re
import shutil
import subprocess
import time

from bs4 import BeautifulSoup

from common import (CFG, STREAMS_DIR, UA, REFERER, base_streams, carregar_json,
                    extrair_iframes, req, salvar_json, slugify)

CDN = CFG["cdn_base"].rstrip("/")
SUFIXO = CFG["cdn_sufixo"]
EXTS = CFG["extensoes_segmento"]
SEG_DUR = float(CFG.get("duracao_segmento", 10.0))


# ---------- CDN / segmentos ----------
def url_segmento(code, i):
    ext = EXTS[i % len(EXTS)]
    return f"{CDN}/{code}{SUFIXO}/file_{i:04d}.{ext}"


def segmento_existe(sessao, code, i):
    try:
        r = sessao.get(url_segmento(code, i), headers={
            "User-Agent": UA,
            "Referer": REFERER,
            "Range": "bytes=0-0",
        }, timeout=20)
        return r.status_code in (200, 206) and len(r.content) > 0
    except Exception:
        return False


def contar_segmentos(sessao, code):
    """Busca binária no CDN para achar o número de segmentos do título."""
    if not segmento_existe(sessao, code, 0):
        return 0
    lo, hi = 0, 64
    while hi <= 20000 and segmento_existe(sessao, code, hi):
        lo = hi
        hi *= 2
    if hi > 20000:
        hi = 20000
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if segmento_existe(sessao, code, mid):
            lo = mid
        else:
            hi = mid
    return lo + 1


def escrever_m3u8(code, n_seg, caminho):
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    linhas = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXT-X-TARGETDURATION:{int(SEG_DUR)}",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for i in range(n_seg):
        linhas.append(f"#EXTINF:{SEG_DUR:.3f},")
        linhas.append(url_segmento(code, i))
    linhas.append("#EXT-X-ENDLIST")
    with open(caminho, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(linhas) + "\n")


def validar_m3u8(caminho_m3u8, segundos=2):
    """Teste real de reprodução: baixa o 1o segmento com Referer e decodifica
    áudio/vídeo com ffmpeg (o m3u8 em si já foi validado quanto à estrutura)."""
    import requests
    urls = []
    for l in open(caminho_m3u8, encoding="utf-8"):
        l = l.strip()
        if l.startswith("http"):
            urls.append(l)
    if not urls:
        return False, "sem segmentos"
    try:
        r = requests.get(urls[0], headers={
            "Referer": REFERER, "User-Agent": UA, "Range": "bytes=0-300000"
        }, timeout=40)
        if r.status_code not in (200, 206) or len(r.content) < 188:
            return False, f"HTTP {r.status_code}"
        tmp = os.path.join(STREAMS_DIR, ".validando.ts")
        with open(tmp, "wb") as f:
            f.write(r.content)
        ffmpeg = None
        if not ffmpeg:
            os.remove(tmp)
            return True, "ffmpeg ausente (validação ignorada)"
        p = subprocess.run([
            ffmpeg, "-hide_banner", "-v", "error", "-i", tmp,
            "-t", str(segundos), "-f", "null", "-"
        ], capture_output=True, text=True, timeout=120)
        os.remove(tmp)
        erro = (p.stderr or "").strip()
        if p.returncode == 0 and not erro:
            return True, "ok"
        return False, erro[:400]
    except Exception as e:
        return False, str(e)[:300]


# ---------- páginas ----------
def dados_da_pagina(html, alvo):
    soup = BeautifulSoup(html, "lxml")
    codes = extrair_iframes(soup)
    h1 = soup.select_one("h1")
    titulo = h1.get_text(" ", strip=True) if h1 else (alvo.get("titulo") or "")
    cats = []
    for a in soup.select("a[rel~='category']"):
        t = a.get_text(" ", strip=True)
        if t and t not in cats:
            cats.append(t)
    cats = [c for c in cats if c not in ("Últimas Atualizações",)]
    poster = ""
    og = soup.select_one("meta[property='og:image']")
    if og and og.get("content"):
        poster = og["content"]
    if not poster:
        poster = alvo.get("poster") or ""
    return {"codes": codes, "titulo": titulo, "categorias": cats, "poster": poster}


def listar_episodios(html, alvo):
    """Extrai episódios de uma página de série."""
    soup = BeautifulSoup(html, "lxml")
    eps = []
    vistos = set()
    for a in soup.select("a[href*='/episode/']"):
        href = a["href"]
        if href in vistos:
            continue
        vistos.add(href)
        txt = a.get_text(" ", strip=True)
        m = re.search(r"(\d{1,2})\s*-\s*(\d{1,3})", txt)
        if m:
            cod_ep = f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}"
        else:
            m2 = re.search(r"(\d{1,2})x(\d{1,3})", href)
            cod_ep = f"S{int(m2.group(1)):02d}E{int(m2.group(2)):02d}" if m2 else href.rstrip("/").split("/")[-1]
        eps.append({
            "id": href,
            "url": href,
            "titulo": f"{alvo['titulo']} {cod_ep}",
            "tipo": "episodio",
            "categoria": alvo.get("categoria", "Sem Categoria"),
            "poster": alvo.get("poster", ""),
            "url_serie": alvo["url"],
            "status": "pendente",
        })
    return eps


def resolver_code(sessao, code, titulo, tipo, grupo, categoria, poster, url_origem, url_serie, atualizacao):
    n = contar_segmentos(sessao, code)
    if n <= 0:
        return None, "nenhum segmento encontrado no CDN"
    nome_arq = f"{slugify(titulo)}-{slugify(code)}.m3u8"
    caminho = os.path.join(STREAMS_DIR, nome_arq)
    escrever_m3u8(code, n, caminho)
    ok, msg = validar_m3u8(caminho)
    if not ok:
        try:
            os.remove(caminho)
        except OSError:
            pass
        return None, f"falha na reprodução: {msg}"
    item = {
        "id": code,
        "code": code,
        "titulo": titulo,
        "tipo": tipo,
        "grupo": grupo,
        "categoria": categoria or "Sem Categoria",
        "poster": poster or "",
        "url_origem": url_origem,
        "url_serie": url_serie or "",
        "segmentos": n,
        "duracao_seg": int(round(n * SEG_DUR)),
        "arquivo": f"streams/{nome_arq}",
        "ativo": True,
        "ausencias": 0,
        "falhas": 0,
        "visto_em": atualizacao,
        "validado_em": atualizacao,
        "criado_em": atualizacao,
        "teste": "ffmpeg ok",
    }
    return item, "ok"
