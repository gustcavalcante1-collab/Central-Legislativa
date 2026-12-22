"""
Coletor do SAPL da Câmara Municipal de Manaus -> banco Supabase.

Roda sozinho no GitHub Actions (veja .github/workflows/coletor.yml).
Variáveis de ambiente (cadastradas como "secrets" no GitHub):
  SUPABASE_URL          https://xxxx.supabase.co
  SUPABASE_SERVICE_KEY  chave "secret" (sb_secret_...) ou "service_role" do Supabase (nunca coloque no aplicativo)
  WHATSAPP_NUMERO       opcional: seu número de WhatsApp com +55 e DDD (ex.: +5592999999999)
  WHATSAPP_CHAVE        opcional: a chave (apikey) que o CallMeBot mandou no seu WhatsApp
  TELEGRAM_TOKEN        opcional (reserva): token do bot do Telegram
  TELEGRAM_CHAT_ID      opcional (reserva): id do chat que recebe os alertas
  MONITORAR             opcional: ids de autor no SAPL separados por vírgula (ex.: 49)
  DESDE                 opcional: data inicial, padrão 2025-01-01
  SAPL_BASE             opcional: padrão https://sapl.cmm.am.gov.br
"""
import os, sys, time, datetime as dt
import requests

SAPL = os.environ.get("SAPL_BASE", "https://sapl.cmm.am.gov.br").rstrip("/")
SUPA = os.environ.get("SUPABASE_URL", "").strip().rstrip("/").removesuffix("/rest/v1").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "").strip()
DESDE = os.environ.get("DESDE", "2025-01-01")
MONITORAR = {int(x) for x in os.environ.get("MONITORAR", "").replace(" ", "").split(",") if x.isdigit()}
WA_NUMERO = os.environ.get("WHATSAPP_NUMERO", "").replace(" ", "").replace("-", "")
WA_CHAVE = os.environ.get("WHATSAPP_CHAVE", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
PAUSA = float(os.environ.get("PAUSA", "0.25"))  # segundos entre chamadas ao SAPL

http = requests.Session()
http.headers["User-Agent"] = "CentralLegislativa/1.0 (coletor de dados publicos)"
erros = []


# ---------------------------------------------------------------- SAPL
VERIFICAR_SSL = True  # o certificado do SAPL da CMM vem incompleto; se falhar, segue sem verificar (só no SAPL)


def sapl(path, params=None, tentativas=4):
    global VERIFICAR_SSL
    url = SAPL + path
    for i in range(tentativas):
        try:
            r = http.get(url, params=params, timeout=60, verify=VERIFICAR_SSL)
            time.sleep(PAUSA)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(5 * (i + 1))
                continue
            raise RuntimeError(f"HTTP {r.status_code} em {r.url}")
        except requests.exceptions.SSLError:
            if VERIFICAR_SSL:
                VERIFICAR_SSL = False
                requests.packages.urllib3.disable_warnings()
                print("AVISO: certificado do SAPL incompleto; lendo o SAPL sem verificar o certificado.")
                continue
            raise
        except requests.RequestException as e:
            if i == tentativas - 1:
                raise RuntimeError(f"Falha ao ler {url}: {e}")
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"SAPL indisponível: {url}")


def paginas(path, params=None):
    """Percorre todas as páginas de uma lista da API do SAPL."""
    params = dict(params or {})
    params.setdefault("page_size", 100)
    pagina = 1
    while True:
        params["page"] = pagina
        dados = sapl(path, params)
        if isinstance(dados, list):  # alguns endpoints devolvem lista simples
            yield from dados
            return
        yield from dados.get("results", [])
        pag = dados.get("pagination") or {}
        total = pag.get("total_pages") or 1
        if pagina >= total or not dados.get("results"):
            return
        pagina += 1


# ---------------------------------------------------------------- Supabase
def supa_headers(extra=None):
    h = {"apikey": KEY, "Content-Type": "application/json"}
    if KEY.startswith("eyJ"):  # chave antiga (service_role); a nova (sb_secret_...) vai só em apikey
        h["Authorization"] = f"Bearer {KEY}"
    h.update(extra or {})
    return h


def supa_upsert(tabela, linhas, conflito):
    for i in range(0, len(linhas), 500):
        r = http.post(f"{SUPA}/rest/v1/{tabela}?on_conflict={conflito}", json=linhas[i:i + 500],
                      headers=supa_headers({"Prefer": "resolution=merge-duplicates,return=minimal"}), timeout=120)
        if r.status_code >= 300:
            raise RuntimeError(f"Supabase recusou {tabela}: {r.status_code} {r.text[:300]}")


def supa_insert(tabela, linhas):
    if not linhas:
        return
    r = http.post(f"{SUPA}/rest/v1/{tabela}", json=linhas,
                  headers=supa_headers({"Prefer": "return=minimal"}), timeout=120)
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase recusou {tabela}: {r.status_code} {r.text[:300]}")


def supa_select(tabela, colunas):
    out, ini = [], 0
    while True:
        r = http.get(f"{SUPA}/rest/v1/{tabela}?select={colunas}",
                     headers=supa_headers({"Range": f"{ini}-{ini + 999}"}), timeout=120)
        if r.status_code >= 300:
            raise RuntimeError(f"Supabase recusou leitura de {tabela}: {r.status_code} {r.text[:300]}")
        lote = r.json()
        out += lote
        if len(lote) < 1000:
            return out
        ini += 1000


# ---------------------------------------------------------------- regras
def categoria(descricao):
    d = (descricao or "").lower()
    if "requerimento" in d:
        return "Requerimento"
    if "indica" in d:
        return "Indicação"
    if "moç" in d or "moc" in d:
        return "Moção"
    if "projeto" in d or "proposta de emenda" in d or "emenda à lei orgânica" in d:
        return "Projeto"
    return "Outros"


def situacao(m, status, norma):
    s = (status or "").lower()
    if norma:
        return "Aprovada (norma publicada)"
    if "veto" in s:
        return "Veto pendente"
    if "sanção" in s or "sancao" in s or "autógrafo" in s:
        return "Aguardando sanção"
    if "arquiv" in s or ("retirad" in s and not m.get("em_tramitacao")):
        return "Arquivada"
    if m.get("em_tramitacao"):
        return "Em tramitação"
    return "Encerrada"


def sigla_unidade(nome):
    """'2ª Comissão de Constituição, Justiça e Redação - CCJR' -> 'CCJR' quando houver sigla."""
    if not nome:
        return ""
    for sep in (" - ", " – ", "("):
        if sep in nome:
            fim = nome.split(sep)[-1].strip(" )")
            if 2 <= len(fim) <= 12 and fim.replace(".", "").isupper():
                return fim
    return nome[:60]


def avisar(texto):
    """Manda o aviso para o WhatsApp (CallMeBot) e/ou Telegram, conforme o que estiver configurado."""
    if WA_NUMERO and WA_CHAVE:
        partes, atual = [], ""
        for linha in texto.split("\n"):          # o WhatsApp recebe em pedaços de até ~900 letras
            if len(atual) + len(linha) > 900 and atual:
                partes.append(atual)
                atual = ""
            atual += linha + "\n"
        partes.append(atual)
        for parte in partes[:5]:
            try:
                r = http.get("https://api.callmebot.com/whatsapp.php",
                             params={"phone": WA_NUMERO, "text": parte.strip(), "apikey": WA_CHAVE}, timeout=60)
                if r.status_code >= 300:
                    erros.append(f"WhatsApp: HTTP {r.status_code} {r.text[:120]}")
                time.sleep(3)
            except requests.RequestException as e:
                erros.append(f"WhatsApp: {e}")
    if TG_TOKEN and TG_CHAT:
        try:
            http.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      json={"chat_id": TG_CHAT, "text": texto[:4000], "disable_web_page_preview": True}, timeout=30)
        except requests.RequestException as e:
            erros.append(f"Telegram: {e}")


# ---------------------------------------------------------------- coleta
def main():
    if os.environ.get("SO_TESTAR_AVISO") == "sim":
        avisar("Central Legislativa: teste de aviso. Se você recebeu esta mensagem, os alertas estão funcionando.")
        print("Mensagem de teste enviada.", *erros)
        return
    if not (SUPA and KEY):
        sys.exit("Defina SUPABASE_URL e SUPABASE_SERVICE_KEY.")
    inicio = dt.datetime.now(dt.timezone.utc)
    ano0, ano1 = int(DESDE[:4]), inicio.year
    print(f"Coleta iniciada {inicio:%d/%m/%Y %H:%M} UTC — desde {DESDE}")

    # 1. Tabelas de apoio
    tipos = {t["id"]: t for t in paginas("/api/materia/tipomaterialegislativa/")}
    unidades = {u["id"]: u.get("__str__") or u.get("nome") or "" for u in paginas("/api/materia/unidadetramitacao/")}
    print(f"{len(tipos)} tipos de matéria, {len(unidades)} unidades de tramitação")

    # 2. Vereadores (autores do tipo Parlamentar)
    def norm(x):
        import unicodedata
        x = unicodedata.normalize("NFKD", str(x or "")).encode("ascii", "ignore").decode().upper()
        return " ".join(x.replace(".", " ").split())
    vereadores = {}
    try:
        for p in paginas("/api/parlamentares/parlamentar/"):
            vereadores[p["id"]] = p
    except Exception as e:
        erros.append(f"Lista de parlamentares: {e}")
    ativos = {pid for pid, p in vereadores.items() if p.get("ativo")}
    nomes_parl = {norm(p.get("nome_parlamentar") or p.get("__str__")) for p in vereadores.values()}
    tipo_parl = [t["id"] for t in paginas("/api/base/tipoautor/")
                 if any(k in norm(t.get("descricao") or t.get("__str__")).lower() for k in ("parlament", "vereador"))]
    autores = []
    for a in paginas("/api/base/autor/"):
        e_parl = a.get("tipo") in tipo_parl
        if not e_parl and a.get("object_id") in vereadores:
            p = vereadores[a["object_id"]]
            e_parl = norm(a.get("nome") or a.get("__str__")) in (norm(p.get("nome_parlamentar")), norm(p.get("nome_completo")))
        if not e_parl and norm(a.get("nome") or a.get("__str__")) in nomes_parl:
            e_parl = True
        if e_parl:
            autores.append(a)
    parl = [{"autor_id": a["id"], "nome": a.get("nome") or a.get("__str__"), "parlamentar_id": a.get("object_id"),
             "ativo": (a.get("object_id") in ativos) if vereadores else None} for a in autores]
    print(f"{len(parl)} vereadores encontrados ({len(ativos)} em exercício no SAPL)")
    if not parl:
        sys.exit("Nenhum vereador encontrado no SAPL — mande este registro para o Claude.")
    supa_upsert("parlamentares", parl, "autor_id")

    # 3. Normas (leis, decretos, resoluções) ligadas a matérias
    normas = {}
    try:
        tipos_norma = {t["id"]: t.get("descricao") or t.get("sigla") for t in paginas("/api/norma/tiponormajuridica/")}
        for ano in range(ano0, ano1 + 1):
            for n in paginas("/api/norma/normajuridica/", {"ano": ano}):
                if n.get("materia"):
                    d = n.get("data") or ""
                    quando = f"{d[8:10]}/{d[5:7]}/{d[:4]}" if len(d) >= 10 else n.get("ano")
                    normas[n["materia"]] = f"{tipos_norma.get(n.get('tipo'), 'Norma')} nº {n.get('numero')}, de {quando}"
    except Exception as e:
        erros.append(f"Normas: {e}")
    print(f"{len(normas)} normas ligadas a matérias")

    # 4. Estado anterior (para detectar mudanças)
    antes = {m["id"]: m for m in supa_select("materias", "id,situacao,etapa,unidade,ultima_tramitacao,status_texto,primeiro_autor_id")}
    primeira_carga = not antes

    # 5. Matérias e autorias de cada vereador
    materias, autorias, ordem_autoria = {}, {}, {}
    for a in autores:
        aid = a["id"]
        try:
            for au in paginas("/api/materia/autoria/", {"autor": aid}):
                if au.get("autor") not in (None, aid):  # filtro ignorado pela API
                    continue
                autorias[(au["materia"], aid)] = bool(au.get("primeiro_autor"))
                ordem_autoria[(au["materia"], aid)] = au.get("id") or 0
            for ano in range(ano0, ano1 + 1):
                for m in paginas("/api/materia/materialegislativa/", {"autores": aid, "ano": ano}):
                    if (m.get("data_apresentacao") or "") >= DESDE:
                        materias[m["id"]] = m
            # projetos de anos anteriores que ainda tramitam também entram
            for m in paginas("/api/materia/materialegislativa/", {"autores": aid, "em_tramitacao": "True"}):
                materias.setdefault(m["id"], m)
        except Exception as e:
            erros.append(f"Autor {aid} ({a.get('nome')}): {e}")
    # Projetos antigos que viraram norma no período também entram (ex.: lei de 2026 vinda de PL de 2022)
    autores_de = {mid for (mid, _a) in autorias}
    for mid in normas:
        if mid in autores_de and mid not in materias:
            try:
                materias[mid] = sapl(f"/api/materia/materialegislativa/{mid}/")
            except Exception as e:
                erros.append(f"Matéria {mid}: {e}")
    # Primeiro autor: quem o SAPL marcou como primeiro; se ninguém (ou mais de um) foi marcado,
    # vale quem foi cadastrado primeiro na matéria.
    primeiro = {}
    for (mid, aid), p in autorias.items():
        chave = (0 if p else 1, ordem_autoria.get((mid, aid), 0))
        if mid not in primeiro or chave < primeiro[mid][0]:
            primeiro[mid] = (chave, aid)
    primeiro = {mid: aid for mid, (_, aid) in primeiro.items()}
    print(f"{len(materias)} matérias desde {DESDE}; {len(autorias)} autorias")

    # 6. Última tramitação dos projetos ainda abertos (ou ainda sem situação)
    linhas, eventos, alertas = [], [], []
    hoje = inicio.date()
    for mid, m in materias.items():
        t = tipos.get(m.get("tipo"), {})
        cat = categoria(t.get("descricao"))
        ant = antes.get(mid, {})
        row = {"id": mid, "tipo": t.get("sigla") or "", "tipo_descricao": t.get("descricao") or "", "categoria": cat,
               "numero": m.get("numero"), "ano": m.get("ano"), "ementa": (m.get("ementa") or "").strip(),
               "data_apresentacao": m.get("data_apresentacao"), "em_tramitacao": m.get("em_tramitacao"),
               "primeiro_autor_id": primeiro.get(mid), "norma": normas.get(mid),
               "sapl_atualizado_em": m.get("data_ultima_atualizacao"),
               "atualizado_em": inicio.isoformat(),
               # todas as linhas levam as mesmas colunas; sem nova leitura, fica o valor anterior
               "situacao": ant.get("situacao"), "etapa": ant.get("etapa") or "",
               "status_texto": ant.get("status_texto"), "ultima_tramitacao": ant.get("ultima_tramitacao"),
               "unidade": ant.get("unidade") or ""}
        if row["primeiro_autor_id"] is None:
            row["primeiro_autor_id"] = ant.get("primeiro_autor_id")
        if row["data_apresentacao"] and row["data_apresentacao"] < DESDE and not m.get("em_tramitacao") and mid not in normas:
            continue  # antiga e já encerrada: fica de fora
        precisa = cat == "Projeto" and (m.get("em_tramitacao") or not ant.get("situacao") or mid in normas)
        if precisa:
            try:
                tr = next(iter(paginas("/api/materia/tramitacao/", {"materia": mid, "o": "-data_tramitacao", "page_size": 1})), None)
            except Exception as e:
                tr = None
                erros.append(f"Tramitação {mid}: {e}")
            if tr:
                partes = (tr.get("__str__") or "").split(" | ")
                status = partes[1] if len(partes) >= 3 else (tr.get("texto") or "")[:200]
                row.update({"status_texto": status, "ultima_tramitacao": tr.get("data_tramitacao"),
                            "etapa": sigla_unidade(unidades.get(tr.get("unidade_tramitacao_destino"), "")),
                            "unidade": unidades.get(tr.get("unidade_tramitacao_destino"), "")})
                row["situacao"] = situacao(m, status, row["norma"])
            else:
                row["situacao"] = ant.get("situacao") or situacao(m, "", row["norma"])
        elif cat == "Projeto":
            row["situacao"] = situacao(m, "", row["norma"]) if row["norma"] else ant.get("situacao")
        else:
            row["situacao"] = "Apresentada"
        if row.get("situacao") != "Em tramitação":
            row["etapa"] = ""
            row["unidade"] = ""
        linhas.append(row)

        # mudanças
        rotulo = f"{row['tipo']} {row['numero']}/{row['ano']}"
        desc = None
        if not ant:
            recente = row["data_apresentacao"] and (hoje - dt.date.fromisoformat(row["data_apresentacao"][:10])).days <= 7
            if not primeira_carga and recente:
                desc = f"Nova proposição: {rotulo} — {row['ementa'][:140]}"
        elif cat == "Projeto":
            if row.get("situacao") and row.get("situacao") != ant.get("situacao"):
                desc = f"{rotulo}: {ant.get('situacao') or '—'} → {row['situacao']}"
            elif row.get("etapa") and row.get("etapa") != ant.get("etapa"):
                desc = f"{rotulo}: foi para {row['etapa']} ({row.get('status_texto') or ''})"
            elif row.get("ultima_tramitacao") and row.get("ultima_tramitacao") != ant.get("ultima_tramitacao"):
                desc = f"{rotulo}: nova tramitação — {row.get('status_texto') or ''}"
        if desc:
            eventos.append({"materia_id": mid, "autor_id": row["primeiro_autor_id"], "descricao": desc})
            if row["primeiro_autor_id"] in MONITORAR:
                alertas.append("• " + desc)

    # 7. Gravar
    supa_upsert("materias", linhas, "id")
    supa_upsert("autorias", [{"materia_id": mid, "autor_id": aid, "primeiro_autor": p}
                             for (mid, aid), p in autorias.items() if mid in materias], "materia_id,autor_id")
    supa_insert("eventos", eventos)
    fim = dt.datetime.now(dt.timezone.utc)
    supa_insert("coletas", [{"inicio": inicio.isoformat(), "fim": fim.isoformat(), "materias": len(linhas),
                             "mudancas": len(eventos), "erros": "\n".join(erros)[:5000] or None}])
    if alertas:
        avisar("Central Legislativa — novidades:\n" + "\n".join(alertas[:40]))
    if erros and MONITORAR:
        avisar(f"Central Legislativa: coleta terminou com {len(erros)} aviso(s). Veja a aba Ações no GitHub.")
    print(f"Fim: {len(linhas)} matérias gravadas, {len(eventos)} mudanças, {len(erros)} avisos, {(fim - inicio).seconds // 60} min")
    for e in erros[:30]:
        print("AVISO:", e)
    if not linhas:
        sys.exit("Nenhuma matéria coletada — verifique o acesso ao SAPL.")


if __name__ == "__main__":
    main()
