"""
agy.py - FONTE DA VERDADE para chamar o agy (Antigravity CLI do Google) de forma confiavel.

Tres capacidades + dois helpers de composicao:
    1. call_agy / call_agy_result   -> chamada unica robusta (transporte JSON)
    2. call_agy_parallel            -> N jobs concorrentes (cap + retry/backoff, ordem preservada)
    3. pipeline                     -> encadeamento sequencial (saida de A vira entrada de B)
    +. fanout_synthesize            -> fan-out (N modelos no mesmo prompt) -> reduce/sintese
    +. call_agy_handoff             -> handoff JSON estruturado (contrato da skill `orchestrate`)
    +. generate_image               -> UMA imagem via tool nativa, amarrada a conversa (brain/<id>)

TRANSPORTE:
    `agy -p "prompt" --output-format json` por subprocess comum. O envelope entrega, alem do texto:
        conversation_id, status (SUCCESS|ERROR), error, duration_seconds, num_turns,
        usage{input/output/thinking/cache_read/total_tokens}, structured_output (com --json-schema)
    `agy models` TRAVA fora de TTY: known_models(refresh=True) usa o probe de modelo invalido
    (~4 s, zero tokens). transport="pty" (pywinpty) so para agy antigo.
    Sem `model`, o modulo usa DEFAULT_MODEL (nunca o default do settings.json, que pode ser Claude).
    Cota esgotada vira status QUOTA_EXHAUSTED e NUNCA e retentada.

PROMPT VIA ARGV (seguro):
    Passamos argv como LISTA com shell=False -> o cmd.exe nunca ve o prompt. Verificado: chaves,
    pipes, `%`, `&`, `<>`, crases e `$HOME` chegam intactos ao modelo. A "regra de ouro" da skill
    `orchestrate` (nao usar -p com {}|% no Windows) vale para chamada VIA SHELL; nao se aplica
    aqui. Limite pratico: 32767 chars por argv (CreateProcess), nao os 8191 do cmd.exe.

Requisito:
    Nenhum no caminho padrao (so a stdlib). pywinpty e OPCIONAL, apenas para transport="pty".

CLI:
    python agy.py single   -p "prompt" [--model "ID"] [--timeout N]
    python agy.py image    -p "prompt" --dest saida.png [--ref foto.png]
    python agy.py parallel --jobs jobs.json [--max-concurrency 4] [--retries 2] [--timeout 180]
    python agy.py pipeline --steps steps.json [--timeout 180] [--no-fail-fast]
    python agy.py fanout   -p "prompt" --models "A;B;C" [--synth-model "ID"] [--timeout 180]
    python agy.py handoff  -p "prompt" [--model "ID"]        # contrato JSON do `orchestrate`
    python agy.py models   [--refresh]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

# --------------------------------------------------------------------------- Constantes publicas

# Os 14 IDs literais aceitos por --model, na ordem em que o agy os lista (mais novo primeiro).
#
# PAPEL MUDOU: esta tupla NAO e mais a unica defesa contra modelo errado. Com --output-format json
# o agy REJEITA modelo invalido explicitamente (rc=1, status="ERROR", error com a lista completa
# dos IDs validos) — nao ha mais fallback silencioso. A validacao pre-call sobreviveu por um motivo
# menor: economizar o round-trip de ~3.6s por job num fanout com typo. Se a tupla ficar velha,
# o pior caso hoje e um falso negativo local, nao um council rodando o modelo errado em silencio.
#
# Fonte da verdade = known_models(refresh=True). Ver "Manutencao do catalogo" no SKILL.md.
KNOWN_MODELS: tuple[str, ...] = (
    # 03/12/2026: as 4 secundarias do pool so tem o Gemini 4 Hydrogen (catalogo lido pelo octane em cada conta).
    "Gemini 4 Hydrogen (High)",
    "Gemini 4 Hydrogen (XHigh)",
    "Gemini 4 Hydrogen (Medium)",
    "Gemini 4 Hydrogen (Low)",
    "Gemini 3.8 Flash (High)",
    "Gemini 3.8 Flash (Medium)",
    "Gemini 3.8 Flash (Low)",
    "Claude Sonnet 4.6 (Thinking)",
    "Claude Opus 4.6 (Thinking)",
    "GPT-OSS 120B (Medium)",
)

# Data (ISO) da ultima verificacao do catalogo, e a janela de revalidacao.
# Sem historico: sobrescreva a data a cada checagem, mude ou nao a lista.
CATALOG_CHECKED = "2026-12-03"
CATALOG_RECHECK_DAYS = 15

# Modelos usados quando quem chama NAO passa `model`. Quem escolhe e o ambiente (cada conta tem um catalogo diferente):
#   AGY_DEFAULT_MODEL  padrao geral        AGY_SYNTH_MODEL  chairman/sintese       AGY_PROBE_MODEL  probes e triagem
#   AGY_IMAGE_MODEL    modelo da imagem    AGY_IMAGE_TIMEOUT  segundos da imagem
# O agy cru usaria o default do settings.json (~/.gemini/antigravity-cli/settings.json), que e do usuario e pode ser um
# Claude (balde de cota menor); por isso o modulo nunca omite --model. Sem variavel, vale o padrao abaixo; confira o
# catalogo da sua conta com `python agy.py models --refresh`.
def _env(nome: str, padrao: str) -> str:
    return (os.environ.get(nome) or "").strip() or padrao


DEFAULT_MODEL = _env("AGY_DEFAULT_MODEL", "Gemini 4 Hydrogen (High)")
# Chairman/sintese: tier de raciocinio, NAO segue o default do settings.json de proposito
# (rebaixar a sintese para um Flash degradaria o fanout/council).
SYNTH_MODEL = _env("AGY_SYNTH_MODEL", "Gemini 4 Hydrogen (XHigh)")   # 03/12: Claude Opus saiu do catalogo das secundarias
# Modelo rapido/terse para probes e triagem.
PROBE_MODEL = _env("AGY_PROBE_MODEL", "Gemini 4 Hydrogen (Low)")

# Busca na web: sem teto o agy entra em laco de search_web (medido em 2026-11-10: 30 a 138
# buscas em 600 s, nenhuma resposta final; com teto de 12, o mesmo prompt fechou em 159 s).
SEARCH_BUDGET_TEMPLATE = (
    "REGRA DE ORCAMENTO (obrigatoria): faca no maximo {n} buscas na web no total. "
    "Ao chegar na {n}a busca, ou antes se ja tiver o suficiente, PARE de pesquisar e escreva "
    "a resposta final com o que coletou; o que faltar, escreva 'nao encontrado'. "
    "Nunca termine sem a resposta final.\n\n"
)

# RESGATE (medido em 2026-11-10 nos eventos do painel-vivo): job de pesquisa estoura o tempo no meio
# de buscas e de `run_command` (python abrindo URL), sem nunca escrever a resposta; matar jogava fora
# 5 a 9 minutos de trabalho. Ao estourar, retoma a MESMA conversa e pede a resposta com o que ja foi
# coletado. A conversa e achada no evento `init` do stream-json (o modulo agora usa stream-json sempre).
RESCUE_TIMEOUT = 150
RESCUE_PROMPT = ("O tempo acabou. PARE de pesquisar e de executar comandos agora. Escreva a resposta "
                 "final completa, no formato pedido, SO com o que ja coletou; o que faltar, marque "
                 "'nao encontrado'. Nao faca mais nenhuma busca nem comando.")

DEFAULT_TIMEOUT = 180
FLASH_TIMEOUT = 90  # tier rapido (Flash Low/Medium)
THINK_TIMEOUT = 300   # tier lento (Pro High, Sonnet/Opus Thinking)

# ID sentinela usado so para arrancar do agy a lista oficial de modelos (ele responde rc=1 com
# "Available models:" e a lista). Custa 0 tokens e ~4 s — nao consome inferencia.
_CATALOG_PROBE_ID = "__agy_py_catalog_probe__"

# Guarda de memoria do leitor (defesa em profundidade; nunca atingida em uso normal).
_MAX_OUTPUT_BYTES = 16 * 1024 * 1024

# Logger do modulo (sem handler proprio -> herda a config do app; warning vai p/ stderr).
_LOG = logging.getLogger("agy")

# Cache opcional populado por known_models(refresh=True).
_MODELS_CACHE: tuple[str, ...] | None = None

# Linhas de "chrome"/ruido (usado so no fallback ConPTY, que ainda captura a TUI inteira).
_NOISE_RE = re.compile(
    r"No hook installed|Fetching available|exec @upstash|context7-mcp|^\s*$",
    re.IGNORECASE,
)

# Ruido INOFENSIVO no stderr — nunca trate stderr como sinal de falha por si so
# (padrao herdado da skill `orchestrate`, secao "FILTRO DE STDERR").
_STDERR_NOISE_RE = re.compile(
    r"IDEClient|cached credentials|companion extension|mcp:|No hook installed",
    re.IGNORECASE,
)

# Sintomas transitorios (rate-limit / sobrecarga / cota de janela curta) -> dispara retry.
_RATE_RE = re.compile(
    r"\b(429|rate.?limit|too many requests|quota|resource.?exhausted|overloaded|timeout)\b",
    re.IGNORECASE,
)

# Mensagens de cota do agy. A MESMA frase aparece com janela curta e longa — nos logs reais:
# "Individual quota reached ... Resets in 16s" (volta sozinha) e "... Resets in 4h12m" (so volta
# trocando a conta). O que decide e o tempo de reset (ver _is_quota_exhausted).
_QUOTA_RE = re.compile(
    r"quota (?:has been )?(?:reached|exceeded|exhausted)|resets in \d|daily (?:limit|quota)|billing quota",
    re.IGNORECASE,
)
_RESET_RE = re.compile(r"resets in\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?", re.IGNORECASE)
# Cota que so volta depois disto e tratada como esgotada (parar e avisar); abaixo, e retentada.
QUOTA_FATAL_SECONDS = 600

# Heuristica de falta de autenticacao. Pode ser TRANSITORIO (cota mascarada de auth).
_AUTH_RE = re.compile(r"login|auth|unauthorized|sign in|not logged", re.IGNORECASE)

# Conta barrada pelo Google (03/12/2026, sec-1 e sec-2): "Eligibility check failed: Your current account is not
# eligible for Antigravity. Verify your account to continue." Nao passa sozinho: a delegacao troca de conta.
_INELIGIBLE_RE = re.compile(r"eligibility check failed|not eligible for antigravity", re.IGNORECASE)

# Assinatura do erro de modelo invalido no envelope JSON do agy.
_INVALID_MODEL_RE = re.compile(r"invalid model selection|is not recognized as a known model",
                               re.IGNORECASE)

# Contrato de handoff da skill `orchestrate`: o JSON que um executor devolve ao planejador.
# Usado com --json-schema para que o agy PREENCHA o contrato em vez de a gente extrair na marra.
HANDOFF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["OK", "ERRO", "PARCIAL"]},
        "task_summary": {"type": "string"},
        "changed_files": {"type": "array", "items": {"type": "string"}},
        "tests_run": {"type": "boolean"},
        "risks": {"type": "array", "items": {"type": "string"}},
        "analyst_summary": {"type": "string"},
        "next_action": {
            "type": "string",
            "enum": ["DONE", "NEEDS_VALIDATION", "NEEDS_RETRY", "ESCALATE"],
        },
    },
    "required": ["status", "task_summary", "next_action"],
}


class AgyError(RuntimeError):
    """Falha ao chamar o agy: spawn falhou, modelo invalido, ou erro fatal."""


@dataclass
class CallResult:
    """
    Resultado estruturado de UMA chamada. `text` so e confiavel quando ok and status == "OK".

    Campos vindos do envelope JSON do agy (ausentes/zerados no fallback ConPTY):
        conversation_id  -> reaproveite em `conversation=` para continuar a mesma sessao
        structured       -> dict ja parseado quando a chamada usou json_schema (nao precisa regex)
        usage            -> {input_tokens, output_tokens, thinking_tokens, cache_read_tokens, total_tokens}
        num_turns        -> quantos turnos o agy gastou internamente
        agy_duration_s   -> duracao medida PELO agy (elapsed_s e a medida por nos, inclui spawn)
    """

    ok: bool
    text: str
    model: str | None
    status: str  # "OK" | "EMPTY" | "INVALID_MODEL" | "AUTH_ERROR" | "QUOTA_EXHAUSTED" | "TIMEOUT" | "ERROR"
    error: str | None
    elapsed_s: float
    attempts: int = 1
    raw_len: int = 0
    conversation_id: str | None = None
    structured: dict | None = None
    usage: dict = field(default_factory=dict)
    num_turns: int = 0
    agy_duration_s: float = 0.0
    transport: str = "json"  # "json" | "pty"
    rescued: bool = False    # True: estourou o tempo e a resposta veio do RESGATE (conversa retomada)


# --------------------------------------------------------------------------- Localizacao


def _find_agy() -> str:
    """Localiza o binario do agy no PATH ou no caminho padrao do instalador Windows."""
    path = shutil.which("agy") or shutil.which("agy.exe")
    if path:
        return path
    default = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if default.exists():
        return str(default)
    raise FileNotFoundError(
        "agy.exe nao encontrado no PATH nem em AppData/Local/agy/bin. "
        "Instale em: https://antigravity.google/cli"
    )


_POOL_TOKEN = Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token"


_OCTANE_DELEGA = Path(os.environ.get("OCTANE_ROOT") or r"D:\MovedFromC\Users\marce\Diego\octane") / "scripts" / "agy-delega.ps1"
_DELEGA_CACHE: dict[str, tuple[float, dict]] = {}
_DELEGA_CACHE_S = 120.0
_DELEGA_LOCK = threading.Lock()
_INELEGIVEIS: set[str] = set()      # slots que o agy recusou; vao ao octane na proxima escolha (-Ineligible)
_TLS = threading.local()            # _TLS.pasta = pasta da secundaria usada na ultima chamada desta thread


def _octane_delega(slot: str, model: str | None = None) -> dict | None:
    """
    Pede ao octane a secundaria para delegar (03/12/2026, pedido do usuario: "chamou agy, ja direciona").
    O octane escolhe a de mais cota, nunca a principal nem a conta viva, e monta a pasta dela a partir do
    login feito com 'l' no painel (um login so por conta). Com `model`, so vale conta que tem o modelo
    (o octane le o catalogo de cada conta). Devolve o ambiente da pasta, ou None se o
    octane nao esta instalado aqui. Recusa do octane vira AgyError. Reusa a escolha por 120 s (lote).
    """
    script = Path(os.environ.get("AGY_DELEGA_SCRIPT") or _OCTANE_DELEGA)
    pwsh = shutil.which("pwsh")
    if not script.is_file() or not pwsh:
        return None
    with _DELEGA_LOCK:
        chave = f"{slot}|{model or ''}"
        visto = _DELEGA_CACHE.get(chave)
        if visto and time.monotonic() - visto[0] < _DELEGA_CACHE_S:
            return dict(visto[1])
        args = [pwsh, "-NoProfile", "-File", str(script)] + (["-Slot", slot] if slot else []) + (["-Model", model] if model else [])
        if _INELEGIVEIS:
            args += ["-Ineligible", ",".join(sorted(_INELEGIVEIS))]
        try:
            r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=120, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise AgyError("octane nao respondeu em 120 s ao escolher a conta secundaria do agy")
        _INELEGIVEIS.clear()   # o octane ja gravou a marca no estado dele (antes de escolher)
        linhas = [l for l in (r.stdout or "").splitlines() if l.strip().startswith("{")]
        try:
            dado = json.loads(linhas[-1]) if linhas else {}
        except json.JSONDecodeError:
            dado = {}
        if "error" in dado or not dado.get("folder"):
            motivo = (dado.get("error") or f"saida inesperada (codigo {r.returncode})").rstrip(". ")
            dica = "" if "Barradas pelo Google" in motivo else " Se faltar login: tecla l numa secundaria no painel (octane)."
            raise AgyError(f"octane recusou a delegacao ao agy: {motivo}.{dica}")
        pasta = str(dado["folder"])
        env = {"AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "true", "USERPROFILE": pasta, "HOME": pasta}
        _LOG.info("agy delegado a %s (%s)", dado.get("slot"), dado.get("sync"))
        _DELEGA_CACHE[chave] = (time.monotonic(), env)
        return dict(env)


def _pool_env(model: str | None = None) -> dict:
    """
    Conta SECUNDARIA (decisao do usuario em 02/12/2026: a delegacao nao usa a principal).

    Caminho normal (03/12/2026): o octane escolhe a secundaria e monta a pasta dela a partir do login
    do painel (`_octane_delega`). Com AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true e USERPROFILE/HOME = a pasta,
    o agy usa o login dela e nao toca no cofre. AGY_POOL_SLOT fixa o slot ('viva' = conta do cofre,
    que pode ser a principal: so de proposito). Sem octane instalado: a primeira pasta de
    ~/.agy-pool com login. Sem nenhuma: RECUSA. Aqui so se testa se o arquivo de login existe; nunca o le.
    """
    escolha = (os.environ.get("AGY_POOL_SLOT") or "").strip()
    if escolha.lower() == "viva":
        return {}
    if model == _CATALOG_PROBE_ID:
        model = None   # a consulta do catalogo usa um modelo que nao existe de proposito
    try:
        env = _octane_delega(escolha, model)
    except AgyError as exc:
        if "agy_delega_sem_modelo" not in str(exc):
            raise
        # Nenhuma conta tem o modelo: segue pela cota, e o proprio agy responde INVALID_MODEL com a lista da conta.
        _LOG.warning("%s", exc)
        env = _octane_delega(escolha, None)
    if env is not None:
        return env
    raiz = Path(os.environ.get("AGY_POOL_ROOT") or (Path.home() / ".agy-pool"))
    if escolha:
        slots = [escolha]
    else:
        slots = sorted(p.name for p in raiz.iterdir() if p.is_dir()) if raiz.is_dir() else []
    for s in slots:
        if s == "principal" or not re.fullmatch(r"[A-Za-z0-9_-]+", s):
            continue
        pasta = raiz / s
        if (pasta / _POOL_TOKEN).is_file():
            return {"AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "true", "USERPROFILE": str(pasta), "HOME": str(pasta)}
    if escolha:
        raise AgyError(f"AGY_POOL_SLOT={escolha}: pasta sem login ({raiz / escolha}). Rode: octane agy pasta-login {escolha}")
    raise AgyError(
        f"nenhuma secundaria logada em {raiz} e octane ausente: a delegacao nao usa a conta do cofre (pode ser a principal). "
        "Rode: octane agy pasta-login sec-1"
    )


def _looks_rate_limited(text: str | None) -> bool:
    """True se o texto/erro casar com sintoma transitorio de rate-limit/sobrecarga."""
    return bool(text) and bool(_RATE_RE.search(text))


def _reset_seconds(text: str | None) -> int | None:
    """Segundos ate a cota voltar, lidos de "Resets in 4h12m" / "Resets in 16s"; None se ausente."""
    m = _RESET_RE.search(text or "")
    if not m or not any(m.groups()):
        return None
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s


def _is_quota_exhausted(*texts: str | None) -> bool:
    """True se algum texto indicar cota esgotada DE VERDADE (volta em >= QUOTA_FATAL_SECONDS).

    Janela curta ("Resets in 16s") ou cota por minuto e transitoria: fica para o retry.
    """
    for t in texts:
        if not t or not _QUOTA_RE.search(t):
            continue
        segundos = _reset_seconds(t)
        if segundos is not None:
            if segundos >= QUOTA_FATAL_SECONDS:
                return True
            continue
        if re.search(r"per.?minute", t, re.IGNORECASE):
            continue
        return True
    return False


def _model_family(model: str | None) -> str:
    """Balde de cota do modelo: 'claude' ou 'gemini' (cada um esgota separado)."""
    m = (model or DEFAULT_MODEL).strip().lower()
    return "claude" if m.startswith("claude") else ("gemini" if m.startswith("gemini") else m)


def _is_auth_error(raw: str | None) -> bool:
    """True se a saida sugerir erro de autenticacao (pode ser transitorio — ver _AUTH_RE)."""
    return bool(raw) and bool(_AUTH_RE.search(raw.lower()))


def _clean_stderr(stderr: str) -> str:
    """Remove o ruido inofensivo do stderr; o que sobrar e sinal de verdade."""
    lines = [ln for ln in (stderr or "").splitlines()
             if ln.strip() and not _STDERR_NOISE_RE.search(ln)]
    return "\n".join(lines).strip()


# --------------------------------------------------------------------------- Extracao de JSON


def extract_json(text: str) -> dict | list | None:
    """
    Extrai um objeto/array JSON de texto misto, em 3 niveis (padrao da skill `orchestrate`).

    PREFIRA `json_schema=` a esta funcao: com schema, o agy devolve `structured_output` ja
    parseado e esta extracao vira desnecessaria. Use aqui so quando a resposta e prosa+JSON
    e voce nao pode/quer impor schema.

    Niveis:
        1. json.loads no texto inteiro (resposta ja limpa);
        2. bloco markdown ```json ... ``` (ou ``` ... ```);
        3. varredura caracter a caracter com contador de profundidade, respeitando strings e
           escapes. Isto e o que um `grep -oP '\\{.*\\}'` GULOSO erra: ele casa do primeiro '{'
           ao ultimo '}' do texto inteiro e devolve lixo.

    Returns:
        dict | list decodificado, ou None se nada valido for encontrado.
    """
    if not text:
        return None

    # Nivel 1: texto puro.
    try:
        return json.loads(text.strip())
    except (json.JSONDecodeError, ValueError):
        pass

    # Nivel 2: bloco markdown cercado.
    fence = re.search(r"```(?:json)?\s*\n(.*?)\n\s*```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        try:
            return json.loads(fence.group(1).strip())
        except (json.JSONDecodeError, ValueError):
            pass

    # Nivel 3: varredura balanceada. Retorna o PRIMEIRO bloco que decodifica.
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        while start != -1:
            depth = 0
            in_string = False
            escaped = False
            for i in range(start, len(text)):
                ch = text[i]
                if escaped:
                    escaped = False
                    continue
                if ch == "\\":
                    escaped = True
                    continue
                if ch == '"':
                    in_string = not in_string
                    continue
                if in_string:
                    continue
                if ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(text[start:i + 1])
                        except (json.JSONDecodeError, ValueError):
                            break  # bloco balanceado mas invalido -> tenta o proximo opener
            start = text.find(opener, start + 1)
    return None


# --------------------------------------------------------------------------- Transporte (subprocess)


def _build_argv(
    agy_exe: str,
    prompt: str,
    *,
    model: str | None,
    effort: str | None,
    conversation: str | None,
    continue_last: bool,
    schema_path: str | None,
    skip_permissions: bool,
    sandbox: bool,
    mode: str | None,
    add_dirs: list[str] | None,
    agent: str | None,
    print_timeout: int,
) -> list[str]:
    """Monta o argv do agy. LISTA, nunca string de shell (o prompt nunca passa pelo cmd.exe)."""
    argv = [agy_exe, "-p", prompt, "--output-format", "json"]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    if conversation:
        argv += ["--conversation", conversation]
    elif continue_last:
        argv += ["--continue"]
    if schema_path:
        argv += ["--json-schema", schema_path]
    if skip_permissions:
        argv += ["--dangerously-skip-permissions"]
    if sandbox:
        argv += ["--sandbox"]
    if mode:
        argv += ["--mode", mode]
    for d in add_dirs or []:
        argv += ["--add-dir", d]
    if agent:
        argv += ["--agent", agent]
    # Mantem o timeout interno do agy alinhado ao nosso (default do agy e 5m).
    argv += ["--print-timeout", f"{print_timeout}s"]
    return argv


def _kill_tree(proc: subprocess.Popen) -> None:
    """
    Mata a ARVORE de processos, nao so o filho direto.

    Padrao herdado da skill `orchestrate` ("WINDOWS: KILL DE ARVORE DE PROCESSO"): no Windows
    `proc.kill()` mata apenas o pai; netos (servidores MCP que o agy sobe) sobrevivem, seguram os
    pipes e um timeout de 120s vira 279s+. `taskkill /F /T` resolve a arvore inteira.
    """
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        else:
            proc.kill()
    except Exception as exc:  # pragma: no cover - best effort
        _LOG.warning("kill da arvore de processos falhou (pid=%s): %s", proc.pid, exc)
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _run_agy(argv: list[str], timeout: int, cwd: str, env: dict | None,
             stdout_path: Path | None = None) -> tuple[int | None, str, str, bool]:
    """
    Executa o agy e devolve (returncode, stdout, stderr, timed_out).

    Popen + CREATE_NEW_PROCESS_GROUP (Windows) para que o kill da arvore alcance os netos.
    Nunca levanta TimeoutExpired: sinaliza via timed_out e devolve o que ja saiu dos pipes.
    Com stdout_path, a saida vai direto para o arquivo (lido ao vivo por quem acompanha) e e
    relida no fim.
    """
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    modelo = argv[argv.index("--model") + 1] if "--model" in argv[:-1] else None
    pool = _pool_env(modelo)
    _TLS.pasta = pool.get("USERPROFILE")
    full_env = {**os.environ, **pool, **(env or {})}

    out_file = open(stdout_path, "w", encoding="utf-8") if stdout_path else None
    proc = subprocess.Popen(
        argv,
        stdout=out_file or subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,   # agy nunca deve esperar input em modo print
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=full_env,
        creationflags=creationflags,
    )
    def _out(out: str | None) -> str:
        if out_file is None:
            return out or ""
        out_file.close()
        return stdout_path.read_text(encoding="utf-8", errors="replace")

    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, _out(out), err or "", False
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except Exception:
            out, err = "", ""
        return proc.returncode, _out(out), err or "", True


def _stream_conversation_id(stdout: str) -> str | None:
    """conversation_id do evento `init` (primeira linha do stream-json), ou None."""
    for line in stdout.splitlines()[:5]:
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(ev, dict) and ev.get("conversation_id"):
            return str(ev["conversation_id"])
    return None


def _stream_to_envelope(stdout: str) -> str:
    """
    Converte a saida stream-json (um evento por linha) no envelope do modo json: o campo
    `result` do evento final. Sem evento final, devolve o texto como veio (o chamador ja trata
    envelope ausente).
    """
    for line in reversed(stdout.splitlines()):
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(ev, dict) and ev.get("event") == "result" and isinstance(ev.get("result"), dict):
            return json.dumps(ev["result"], ensure_ascii=False)
    return stdout


def _parse_envelope(stdout: str) -> dict | None:
    """
    Decodifica o envelope JSON do print mode. Tolerante a lixo de TUI antes/depois do JSON:
    cai no extract_json (varredura balanceada) se o json.loads direto falhar.
    """
    if not stdout.strip():
        return None
    try:
        obj = json.loads(stdout.strip())
    except (json.JSONDecodeError, ValueError):
        obj = extract_json(stdout)
    return obj if isinstance(obj, dict) and "status" in obj else None


# --------------------------------------------------------------------------- Fallback ConPTY (legado)


def _strip_ansi(text: str) -> str:
    """
    Remove ANSI/CSI/OSC e descarta frames de spinner de forma CR-AWARE. So usado no fallback PTY.

    O strip ingenuo `text.replace('\\r','')` CONCATENA as frames do spinner Braille numa linha so e
    GRUDA no primeiro conteudo real. Ordem correta: OSC -> CSI -> outros ESC -> e SO ENTAO, por
    LINHA FISICA, `line.split('\\r')` ficando com o ULTIMO segmento NAO-vazio.
    """
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"\x1b[@-Z\\-_]", "", text)

    out_lines: list[str] = []
    for line in text.split("\n"):
        if "\r" not in line:
            out_lines.append(line)
            continue
        last_non_empty = ""
        for seg in line.split("\r"):
            if seg.strip():
                last_non_empty = seg
        out_lines.append(last_non_empty)
    return "\n".join(out_lines)


def _clean_text(raw: str) -> str:
    """strip ANSI/CR -> descarta linhas vazias e de chrome -> junta o texto do modelo."""
    clean = _strip_ansi(raw)
    lines = [ln for ln in clean.splitlines() if ln.strip() and not _NOISE_RE.search(ln)]
    return "\n".join(lines).strip()


def _call_via_pty(prompt: str, model: str | None, timeout: int, cwd: str) -> CallResult:
    """
    Transporte LEGADO via ConPTY (pywinpty), para agy antigo com o bug TTY #76 no print mode.

    Nao devolve envelope: sem conversation_id, usage nem structured. Use so como fallback.
    """
    import threading  # local: so o caminho legado precisa

    try:
        import winpty  # noqa: PLC0415
    except ImportError as exc:
        raise ImportError(
            "transport='pty' exige pywinpty (pip install pywinpty). "
            "O transporte padrao ('json') nao precisa dele."
        ) from exc

    agy_exe = _find_agy()
    cmd = [agy_exe, "-p", prompt]
    if model:
        cmd += ["--model", model]

    start = time.monotonic()
    try:
        p = winpty.PtyProcess.spawn(cmd, dimensions=(50, 220), cwd=cwd, env={**os.environ, **_pool_env()})
    except Exception as exc:
        raise AgyError(f"Falha ao spawnar o agy via ConPTY: {exc}") from exc

    chunks: list[str] = []
    done = threading.Event()

    def _reader() -> None:
        total = 0
        errors = 0
        while True:
            try:
                chunk = p.read(4096)
                errors = 0
                if chunk:
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > _MAX_OUTPUT_BYTES:
                        break
            except EOFError:
                break
            except Exception:
                errors += 1
                if errors >= 5 or not p.isalive():
                    break
                time.sleep(0.05)
        done.set()

    finished = False
    alive_after = False
    t: threading.Thread | None = None
    try:
        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        finished = done.wait(timeout=timeout)
        try:
            alive_after = p.isalive()
        except Exception:
            pass
    finally:
        try:
            p.close(force=True)
        except Exception:
            pass
        if t is not None:
            t.join(timeout=0.5)

    dur = time.monotonic() - start
    raw = "".join(chunks)
    clean = _clean_text(raw)

    if (not finished) or alive_after:
        return CallResult(False, clean, model, "TIMEOUT",
                          f"Timeout de {timeout}s no transporte PTY.", dur, 1, len(raw),
                          transport="pty")
    if _is_auth_error(raw):
        return CallResult(False, "", model, "AUTH_ERROR",
                          "Saida sugere falta de autenticacao. Rode `agy` interativo p/ logar.",
                          dur, 1, len(raw), transport="pty")
    if not clean:
        return CallResult(False, "", model, "EMPTY",
                          f"Saida limpa vazia no transporte PTY (raw_len={len(raw)}).",
                          dur, 1, len(raw), transport="pty")
    return CallResult(True, clean, model, "OK", None, dur, 1, len(raw), transport="pty")


# --------------------------------------------------------------------------- Nucleo


def _marca_inelegivel(pasta: str) -> str:
    """Anota o slot da pasta para o octane marcar na proxima escolha e esquece as escolhas guardadas."""
    slot = Path(pasta).name
    with _DELEGA_LOCK:
        _INELEGIVEIS.add(slot)
        _DELEGA_CACHE.clear()
    return slot


def call_agy_result(prompt: str, model: str | None = None, timeout: int = DEFAULT_TIMEOUT, **kwargs) -> CallResult:
    """
    Igual a `_call_agy_result_once` (ver la os argumentos), mais uma regra: se o Google barrar a conta
    secundaria escolhida ("not eligible for Antigravity"), avisa o octane e tenta a proxima conta, ate
    MAX_INELIGIBLE_SWITCHES vezes. Com AGY_POOL_SLOT fixo ou USERPROFILE em `env`, nao troca: devolve o erro.
    """
    trocas: list[str] = []
    while True:
        _TLS.pasta = None
        r = _call_agy_result_once(prompt, model, timeout, **kwargs)
        pasta = getattr(_TLS, "pasta", None)
        fixa = bool((os.environ.get("AGY_POOL_SLOT") or "").strip()) or "USERPROFILE" in (kwargs.get("env") or {})
        if r.ok or fixa or not pasta or not _INELIGIBLE_RE.search(r.error or ""):
            return r
        slot = _marca_inelegivel(pasta)
        trocas.append(slot)
        if len(trocas) > MAX_INELIGIBLE_SWITCHES:
            r.error = f"{r.error} [contas barradas pelo Google: {', '.join(trocas)}; o dono verifica a conta no navegador]"
            return r
        _LOG.warning("conta %s barrada pelo Google (nao elegivel para o Antigravity): tentando a proxima", slot)


MAX_INELIGIBLE_SWITCHES = 4


def _call_agy_result_once(
    prompt: str,
    model: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    validate_model: bool = True,
    cwd: str | None = None,
    effort: str | None = None,
    conversation: str | None = None,
    continue_last: bool = False,
    json_schema: dict | str | None = None,
    skip_permissions: bool = False,
    sandbox: bool = False,
    mode: str | None = None,
    add_dirs: list[str] | None = None,
    agent: str | None = None,
    transport: str = "auto",
    env: dict | None = None,
    max_searches: int | None = None,
    rescue: bool = True,
) -> CallResult:
    """
    Superficie ESTRUTURADA (usada por parallel/pipeline). NUNCA levanta por EMPTY/TIMEOUT/AUTH/
    INVALID_MODEL vindos do agy: devolve CallResult(ok=False, ...). Levanta AgyError so em
    validacao pre-call e falha de spawn.

    Args:
        prompt: prompt enviado ao agy (vai por argv, sem passar pelo shell).
        model: ID literal (ver KNOWN_MODELS). None usa DEFAULT_MODEL (Flash High, balde Gemini) —
            nunca o default do settings.json, que pode ser um Claude de cota pequena.
        timeout: tempo maximo em segundos (use o tier do modelo; nunca <60s).
        validate_model: checa o ID contra KNOWN_MODELS antes de gastar o round-trip.
        cwd: diretorio de trabalho do agy. Default = home (workspace confiavel).
        effort: "low" | "medium" | "high" | "max" — so para modelo SEM tier no nome; com tier
            (todos os IDs do catalogo hoje) levanta AgyError, porque o agy responderia INVALID_MODEL.
        conversation: conversation_id de uma chamada anterior -> continua AQUELA sessao.
        continue_last: usa --continue (ultima conversa). Ignorado se `conversation` for dado.
        json_schema: dict (serializado p/ arquivo temporario) ou caminho de arquivo .json.
            Forca saida estruturada -> CallResult.structured vem parseado. A raiz precisa ser
            {"type": "object", ...} (exigido pelo agy desde a 1.2.14).
        skip_permissions: --dangerously-skip-permissions (auto-aprova tool calls).
        sandbox: --sandbox (restricoes de terminal).
        mode: "accept-edits" | "plan".
        add_dirs: diretorios extras no workspace (--add-dir, repetivel).
        agent: nome do agente (--agent).
        transport: "auto" (json, com auto-heal p/ pty em 0 bytes) | "json" | "pty".
        env: variaveis extras de ambiente (mescladas sobre os.environ).
        max_searches: PROMPT DE BUSCA NA WEB: teto de buscas (12 e um bom valor). Obrigatorio na
            pratica para pesquisa aberta; sem ele o agy pode buscar sem parar ate o timeout.
        rescue: se estourar o tempo (ou o agy morrer sem resposta) e a conversa for conhecida,
            retoma a mesma conversa por ate RESCUE_TIMEOUT s pedindo a resposta com o que ja foi
            coletado. CallResult.rescued=True nesse caso. Soma ate RESCUE_TIMEOUT ao tempo total.

    Returns:
        CallResult com status/ok/text/structured/usage/conversation_id para diagnostico.

    Raises:
        AgyError: modelo invalido na validacao pre-call, transport desconhecido, ou falha de spawn.
        FileNotFoundError: agy nao encontrado.
    """
    if transport not in {"auto", "json", "pty"}:
        raise AgyError(f"transport invalido: {transport!r}. Use 'auto', 'json' ou 'pty'.")

    if model is None:
        model = DEFAULT_MODEL
    if effort and re.search(r"\((?:High|Medium|Low|Thinking)\)\s*$", model):
        raise AgyError(f"effort={effort!r} nao combina com {model!r}, que ja traz o tier no nome "
                       "(o agy responderia INVALID_MODEL). Escolha o tier trocando o ID.")

    if validate_model and model is not None and model not in KNOWN_MODELS:
        # KNOWN_MODELS e so um instantaneo; o catalogo muda com o plano da conta. Confere ao vivo antes de recusar.
        vivos = known_models(refresh=True)
        if model not in vivos:
            raise AgyError(
                f"Modelo desconhecido: {model!r}. IDs validos nesta conta: {', '.join(vivos)}. "
                "Escolha um deles (ou AGY_DEFAULT_MODEL), ou passe validate_model=False para deixar o proprio agy validar."
            )

    if max_searches:
        prompt = SEARCH_BUDGET_TEMPLATE.format(n=int(max_searches)) + prompt

    workdir = cwd if cwd is not None else str(Path.home())

    if transport == "pty":
        return _call_via_pty(prompt, model, timeout, workdir)

    agy_exe = _find_agy()

    # json_schema: dict -> arquivo temporario; str -> caminho ja existente.
    schema_path: str | None = None
    tmp_schema: Path | None = None
    if json_schema is not None:
        if isinstance(json_schema, dict):


            fd, name = tempfile.mkstemp(suffix=".json", prefix="agy_schema_")
            os.close(fd)
            tmp_schema = Path(name)
            tmp_schema.write_text(json.dumps(json_schema, ensure_ascii=False), encoding="utf-8")
            schema_path = str(tmp_schema)
        else:
            schema_path = str(json_schema)

    argv = _build_argv(
        agy_exe, prompt,
        model=model, effort=effort, conversation=conversation, continue_last=continue_last,
        schema_path=schema_path, skip_permissions=skip_permissions, sandbox=sandbox,
        mode=mode, add_dirs=add_dirs, agent=agent, print_timeout=timeout,
    )

    # AGY_EVENTS_DIR (opcional): grava os passos do agy ao vivo, um arquivo por chamada, para um
    # painel acompanhar. O resultado devolvido e o mesmo do modo json.
    # Sempre stream-json: so ele traz o conversation_id no evento `init`, que o RESGATE precisa
    # quando a chamada estoura o tempo. Com AGY_EVENTS_DIR os eventos ficam la, para o painel; sem
    # ela, vao para um arquivo temporario apagado no fim.
    events_dir = os.environ.get("AGY_EVENTS_DIR")
    events_path = None
    events_tmp = False
    try:
        if events_dir:
            Path(events_dir).mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="agy-", suffix=".jsonl", dir=events_dir or None)
        os.close(fd)
        events_path = Path(name)
        events_tmp = not events_dir
        argv[argv.index("--output-format") + 1] = "stream-json"
    except OSError as exc:
        _LOG.warning("arquivo de eventos inutilizavel (%s): seguindo em modo json, sem resgate", exc)
        events_path = None

    start = time.monotonic()
    raw_stream = ""
    try:
        if events_path is None:
            rc, stdout, stderr, timed_out = _run_agy(argv, timeout, workdir, env)
        else:
            rc, stdout, stderr, timed_out = _run_agy(argv, timeout, workdir, env, events_path)
            raw_stream = stdout
            stdout = _stream_to_envelope(stdout)
    except FileNotFoundError:
        raise
    except Exception as exc:
        raise AgyError(f"Falha ao executar o agy: {exc}") from exc
    finally:
        if tmp_schema is not None:
            try:
                tmp_schema.unlink()
            except OSError:
                pass
        if events_tmp and events_path is not None:
            try:
                events_path.unlink()
            except OSError:
                pass

    dur = time.monotonic() - start
    raw_len = len(stdout)
    env_json = _parse_envelope(stdout)
    stderr_clean = _clean_stderr(stderr)

    def _mk(ok, text, status, error, **kw) -> CallResult:
        return CallResult(ok, text, model, status, error, dur, 1, raw_len, **kw)

    def _rescue(motivo: str) -> CallResult | None:
        """Retoma a conversa que ficou sem resposta e pede o fechamento. None se nao der."""
        conv = _stream_conversation_id(raw_stream)
        if not (rescue and conv):
            return None
        _LOG.warning("agy sem resposta (%s): resgatando a conversa %s", motivo, conv)
        r2 = call_agy_result(RESCUE_PROMPT, model=model, timeout=RESCUE_TIMEOUT, validate_model=False,
                             cwd=workdir, conversation=conv, json_schema=json_schema,
                             skip_permissions=skip_permissions, sandbox=sandbox, mode=mode,
                             add_dirs=add_dirs, agent=agent, transport=transport, env=env,
                             rescue=False)
        if not r2.ok:
            return None
        r2.rescued = True
        r2.elapsed_s += dur
        return r2

    if timed_out:
        r2 = _rescue(f"timeout de {timeout}s")
        if r2 is not None:
            return r2
        return _mk(False, "", "TIMEOUT",
                   f"Timeout de {timeout}s (arvore de processos encerrada com kill /T).")

    # Envelope ausente -> o agy nao chegou a produzir JSON.
    if env_json is None:
        # Morreu por conta propria (ex.: --print-timeout do agy, rc=1073807364) com trabalho feito.
        if raw_len > 0 and not _is_quota_exhausted(stderr_clean, stdout):
            r2 = _rescue(f"sem envelope, rc={rc}")
            if r2 is not None:
                return r2
        if raw_len == 0 and transport == "auto":
            # Auto-heal: agy antigo com o bug TTY #76 no print mode. Tenta o ConPTY uma vez.
            _LOG.warning(
                "agy devolveu 0 bytes no transporte JSON (agy antigo com bug TTY #76?). "
                "Tentando fallback ConPTY. Considere atualizar o agy: `agy update`."
            )
            try:
                return _call_via_pty(prompt, model, timeout, workdir)
            except (ImportError, AgyError) as exc:
                return _mk(False, "", "EMPTY",
                           f"Saida vazia e fallback PTY indisponivel: {exc}")
        detail = stderr_clean or repr(stdout[:200])
        if _is_quota_exhausted(stderr_clean, stdout):
            return _mk(False, "", "QUOTA_EXHAUSTED", f"Cota do agy esgotada: {detail}")
        return _mk(False, "", "EMPTY" if raw_len == 0 else "ERROR",
                   f"Envelope JSON ausente (rc={rc}, raw_len={raw_len}). Saida: {detail}")

    status_field = str(env_json.get("status", "")).upper()
    response = env_json.get("response") or ""
    structured = env_json.get("structured_output")
    conv_id = env_json.get("conversation_id") or None
    usage = env_json.get("usage") or {}
    num_turns = int(env_json.get("num_turns") or 0)
    agy_dur = float(env_json.get("duration_seconds") or 0.0)
    err_field = env_json.get("error") or ""

    extra = {
        "conversation_id": conv_id,
        "structured": structured if isinstance(structured, dict) else None,
        "usage": usage if isinstance(usage, dict) else {},
        "num_turns": num_turns,
        "agy_duration_s": agy_dur,
    }

    if status_field == "ERROR" or (rc not in (0, None) and err_field):
        # Cota esgotada vem antes de auth: ela as vezes se mascara de erro de auth.
        if _is_quota_exhausted(err_field, stderr_clean):
            return _mk(False, "", "QUOTA_EXHAUSTED", (err_field or stderr_clean).strip(), **extra)
        # O agy AGORA erra explicitamente em modelo invalido — sem fallback silencioso.
        if _INVALID_MODEL_RE.search(err_field):
            return _mk(False, "", "INVALID_MODEL", err_field.strip(), **extra)
        if _is_auth_error(err_field):
            return _mk(False, "", "AUTH_ERROR", err_field.strip(), **extra)
        return _mk(False, "", "ERROR", (err_field or stderr_clean or "erro sem detalhe").strip(),
                   **extra)

    text = response.strip()
    if not text and not extra["structured"]:
        if _is_quota_exhausted(err_field, stderr_clean):
            return _mk(False, "", "QUOTA_EXHAUSTED",
                       f"Cota do agy esgotada: {err_field or stderr_clean}", **extra)
        return _mk(False, "", "EMPTY",
                   f"status={status_field} mas response vazio (raw_len={raw_len}).", **extra)

    return _mk(True, text, "OK", None, **extra)


def call_agy(
    prompt: str,
    model: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    validate_model: bool = True,
    raise_on_empty: bool = False,
    cwd: str | None = None,
    **kwargs,
) -> str:
    """
    Superficie SIMPLES. Wrapper fino sobre call_agy_result; aceita os mesmos kwargs extras
    (effort, conversation, json_schema, transport, ...).

    Levanta AgyError em INVALID_MODEL e em TIMEOUT (mesmo com texto PARCIAL: devolver resposta
    truncada como se fosse completa corrompe pipelines downstream). Saida vazia "legitima" volta
    "" salvo raise_on_empty=True.
    """
    r = call_agy_result(prompt, model=model, timeout=timeout,
                        validate_model=validate_model, cwd=cwd, **kwargs)
    if r.status == "INVALID_MODEL":
        raise AgyError(r.error or "Modelo invalido.")
    if r.status == "QUOTA_EXHAUSTED":
        raise AgyError("Cota do agy esgotada: pare e avise o usuario para trocar a conta. "
                       + (r.error or ""))
    if raise_on_empty and r.status in {"EMPTY", "AUTH_ERROR", "TIMEOUT", "ERROR"}:
        raise AgyError(r.error or f"agy retornou {r.status}.")
    if r.status == "TIMEOUT":
        parcial = f" (texto parcial de {len(r.text)} chars descartado)" if r.text else ""
        raise AgyError(r.error or f"Timeout de {timeout}s sem resposta do agy.{parcial}")
    return r.text


# --------------------------------------------------------------------------- (2) Paralelo


# Chaves de job repassadas direto a call_agy_result.
_JOB_KEYS = (
    "model", "timeout", "effort", "conversation", "continue_last", "json_schema",
    "skip_permissions", "sandbox", "mode", "add_dirs", "agent", "transport", "cwd", "env",
    "max_searches",
)


def _normalize_job(job: dict | tuple) -> dict:
    """Normaliza um job tupla (prompt, model[, timeout]) ou dict para dict."""
    if isinstance(job, dict):
        if "prompt" not in job:
            raise KeyError("prompt")
        d: dict = {"prompt": job["prompt"]}
        for k in _JOB_KEYS:
            if job.get(k) is not None:
                d[k] = job[k]
        return d
    seq = list(job)
    d = {"prompt": seq[0]}
    if len(seq) > 1 and seq[1] is not None:
        d["model"] = seq[1]
    if len(seq) > 2 and seq[2] is not None:
        d["timeout"] = seq[2]
    return d


def call_agy_parallel(
    jobs: list[dict | tuple],
    max_concurrency: int = 4,
    retries: int = 2,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    retry_backoff: float = 2.0,
    cwd: str | None = None,
    validate_model: bool = True,
) -> list[CallResult]:
    """
    Roda N jobs do agy em paralelo. Cada chamada e um processo agy.exe isolado; o
    communicate() bloqueante libera o GIL -> threads bastam.

    Retorno ALINHADO 1:1 e NA ORDEM dos jobs de entrada. Falha parcial NUNCA aborta o lote.
    Por job, independente:
        retry  -> status in {EMPTY, TIMEOUT, AUTH_ERROR} OU erro/texto casa _looks_rate_limited.
        fatal  -> INVALID_MODEL (o agy agora reporta explicitamente; retentar so queima tempo).
        fatal  -> QUOTA_EXHAUSTED (reset >= QUOTA_FATAL_SECONDS), e os jobs do MESMO balde
                  (Gemini ou Claude) que ainda nao comecaram voltam QUOTA_EXHAUSTED sem chamar o
                  agy. Cota de janela curta e retentada esperando o reset (ate 120 s).
        backoff = retry_backoff * attempt + jitter(0..1s).

    Args:
        jobs: dict {"prompt", + qualquer kwarg de call_agy_result} OU tupla (prompt, model[, timeout]).
        max_concurrency: cap de chamadas simultaneas (default 4; ver SKILL.md para o teto medido).
        retries: tentativas EXTRAS por job em sintoma transitorio.
        timeout: timeout por job (sobrescrito por job["timeout"]).
        retry_backoff: base do backoff linear.
        cwd: diretorio de trabalho default de todos os jobs.
        validate_model: valida o ID de cada job pre-call.

    Returns:
        list[CallResult] alinhada a `jobs`.
    """
    results: list[CallResult | None] = [None] * len(jobs)
    # Cota esgotada num job vale para os jobs do MESMO balde (Gemini ou Claude): os que ainda nao
    # comecaram nem tentam — senao um lote de 20 gastaria 20 round-trips para ouvir a mesma
    # resposta. O outro balde segue normal (council misto nao perde as respostas dele).
    esgotadas: set[str] = set()
    trava = threading.Lock()

    def _run_one(raw_job: dict | tuple) -> CallResult:
        try:
            job = _normalize_job(raw_job)
        except Exception as exc:
            return CallResult(False, "", None, "ERROR",
                              f"Job invalido: {exc!r} (job={raw_job!r})", 0.0, 1, 0)
        prompt = job.pop("prompt")
        model = job.get("model")
        job.setdefault("timeout", timeout)
        job.setdefault("cwd", cwd)
        attempt = 0
        last: CallResult | None = None
        try:
            while attempt <= retries:
                attempt += 1
                with trava:
                    ja_esgotou = _model_family(model) in esgotadas
                if ja_esgotou:
                    return CallResult(False, "", model or DEFAULT_MODEL, "QUOTA_EXHAUSTED",
                                      "nao executado: cota deste balde esgotada em outro job do lote",
                                      0.0, attempt, 0)
                try:
                    r = call_agy_result(prompt, validate_model=validate_model, **job)
                except AgyError as exc:
                    st = "INVALID_MODEL" if "Modelo desconhecido" in str(exc) else "ERROR"
                    return CallResult(False, "", model, st, str(exc), 0.0, attempt, 0)
                except FileNotFoundError as exc:
                    return CallResult(False, "", model, "ERROR", str(exc), 0.0, attempt, 0)
                r.attempts = attempt
                last = r
                if r.status == "OK":
                    return r
                if r.status == "QUOTA_EXHAUSTED":  # fatal: parar e avisar, nunca retentar
                    with trava:
                        esgotadas.add(_model_family(r.model))
                    return r
                # AUTH_ERROR entra no conjunto retryavel: cota/rate-limit transitorio se
                # mascara de auth. Se for auth genuino, esgota os retries e retorna AUTH_ERROR.
                transient = r.status in {"EMPTY", "TIMEOUT", "AUTH_ERROR"} \
                    or _looks_rate_limited(r.error) or _looks_rate_limited(r.text)
                if transient and attempt <= retries:
                    espera = retry_backoff * attempt + random.random()
                    reset = _reset_seconds(r.error)   # cota de janela curta: esperar o reset
                    if reset is not None:
                        espera = max(espera, min(reset + 1, 120))
                    time.sleep(espera)
                    continue
                return r
            return last if last is not None else CallResult(
                False, "", model, "ERROR", "sem tentativas", 0.0, attempt, 0
            )
        except Exception as exc:
            return CallResult(False, "", model, "ERROR",
                              f"Erro inesperado: {exc!r}", 0.0, max(1, attempt), 0)

    with ThreadPoolExecutor(max_workers=max(1, max_concurrency)) as pool:
        futures = {pool.submit(_run_one, job): i for i, job in enumerate(jobs)}
        for fut in futures:
            idx = futures[fut]
            try:
                results[idx] = fut.result()  # ORDEM vem do indice, nao da conclusao
            except Exception as exc:
                results[idx] = CallResult(False, "", None, "ERROR",
                                          f"Future falhou: {exc!r}", 0.0, 1, 0)

    return [
        r if r is not None else CallResult(False, "", None, "ERROR", "sem resultado", 0.0, 1, 0)
        for r in results
    ]


# --------------------------------------------------------------------------- (3) Pipeline


_TEMPLATE_TOKEN_RE = re.compile(r"\{(prev|all|step_\d+)\}")


def _render_template(fmt: str, prev_outputs: list[CallResult]) -> str:
    """
    Renderiza {prev}=ultimo.text, {step_i}=prev[i].text, {all}=join.

    Substituicao LITERAL e segura: SO os tokens conhecidos sao trocados via regex. Chaves '{'/'}'
    literais (JSON, codigo, LaTeX) ficam intactas e NUNCA levantam (str.format quebraria).
    """
    ctx: dict[str, str] = {"prev": prev_outputs[-1].text if prev_outputs else ""}
    for i, r in enumerate(prev_outputs):
        ctx[f"step_{i}"] = r.text
    ctx["all"] = "\n\n".join(r.text for r in prev_outputs)
    return _TEMPLATE_TOKEN_RE.sub(lambda m: ctx.get(m.group(1), ""), fmt)


def template(fmt: str) -> Callable[[list[CallResult]], str]:
    """Acucar: builder que renderiza `fmt` substituindo SO {prev}/{step_i}/{all}."""
    def _builder(prev_outputs: list[CallResult]) -> str:
        return _render_template(fmt, prev_outputs)

    return _builder


def pipeline(
    steps: list[dict],
    initial: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    fail_fast: bool = True,
    cwd: str | None = None,
    chain_conversation: bool = False,
) -> dict:
    """
    Encadeamento sequencial: executa os steps em ordem acumulando CallResult em prev_outputs.

    Cada step e um dict com kwargs de call_agy_result (model, timeout, effort, json_schema, ...)
    + EXATAMENTE UM de:
        "builder": Callable[[list[CallResult]], str] -> recebe TODAS as saidas anteriores e devolve
                   o prompt. Contrato canonico: robusto a '{'/'}' literais e permite
                   anonimizar/concatenar N saidas.
        "prompt":  str com placeholders {prev}/{step_i}/{all} (acucar p/ casos triviais).

    chain_conversation=True propaga o conversation_id do step anterior, mantendo UMA sessao viva no
    agy em vez de N sessoes independentes — o modelo lembra dos turnos anteriores sem voce reenviar
    o texto no prompt. So faz sentido quando todos os steps usam o MESMO modelo.

    initial != None vira um CallResult sintetico {ok:True, text:initial} no indice 0 do historico.
    fail_fast=True (default): para no 1o step nao-ok. fail_fast=False: segue e o builder decide
    (CallResult.ok e load-bearing: nunca alimente texto de erro como resposta valida).

    Returns:
        {"ok": bool, "results": list[CallResult], "final": str, "failed_step": int|None}
    """
    for i, step in enumerate(steps):
        has_builder = step.get("builder") is not None
        has_prompt = step.get("prompt") is not None
        if has_builder == has_prompt:
            raise AgyError(
                f"Step {i}: forneca EXATAMENTE UM de 'builder' (Callable) ou 'prompt' (str template)."
            )

    prev_outputs: list[CallResult] = []
    if initial is not None:
        prev_outputs.append(CallResult(True, initial, None, "OK", None, 0.0, 1, len(initial)))

    last_conv: str | None = None
    for i, step in enumerate(steps):
        if step.get("builder") is not None:
            prompt = step["builder"](prev_outputs)
        else:
            prompt = _render_template(step["prompt"], prev_outputs)

        kwargs = {k: v for k, v in step.items()
                  if k in _JOB_KEYS and k not in ("timeout", "cwd") and v is not None}
        if chain_conversation and last_conv and "conversation" not in kwargs:
            kwargs["conversation"] = last_conv

        try:
            r = call_agy_result(prompt, timeout=step.get("timeout", timeout),
                                cwd=step.get("cwd", cwd), **kwargs)
        except AgyError as exc:
            # Modelo invalido / falha de spawn vira CallResult de erro, nao excecao crua
            # (consistente com call_agy_parallel).
            st = "INVALID_MODEL" if "Modelo desconhecido" in str(exc) else "ERROR"
            r = CallResult(False, "", step.get("model"), st, str(exc), 0.0, 1, 0)

        prev_outputs.append(r)
        if r.conversation_id:
            last_conv = r.conversation_id

        # Cota esgotada para o pipeline mesmo com fail_fast=False: os proximos steps ouviriam o mesmo.
        if not r.ok and (fail_fast or r.status == "QUOTA_EXHAUSTED"):
            return {"ok": False, "results": prev_outputs, "final": "", "failed_step": i}

    ok = bool(prev_outputs) and prev_outputs[-1].ok
    return {"ok": ok, "results": prev_outputs,
            "final": prev_outputs[-1].text if ok else "", "failed_step": None}


# --------------------------------------------------------------------------- Fan-out -> reduce


def _default_synth_builder(seed: int | None) -> Callable[[str, list[CallResult]], str]:
    """Builder padrao do chairman: anonimiza/embaralha as respostas ok como 'Response A..N'."""

    def _builder(question: str, advisor_results: list[CallResult]) -> str:
        good = [r for r in advisor_results if r.ok and r.text.strip()]
        shuffled = good[:]
        random.Random(seed).shuffle(shuffled)
        anon = "\n\n".join(
            f"Response {chr(ord('A') + i)}:\n{r.text}" for i, r in enumerate(shuffled)
        )
        return (
            "You are the chairman of an advisory council. Several advisors independently answered "
            "the question below. Their answers are anonymized as Response A..N (order shuffled).\n\n"
            f"QUESTION:\n{question}\n\n"
            f"ANONYMIZED RESPONSES:\n{anon}\n\n"
            "Synthesize a single, decisive verdict: where they agree, where they clash, blind spots, "
            "a clear recommendation, and the one thing to do first. Be direct; do not hedge."
        )

    return _builder


def fanout_synthesize(
    prompt: str,
    models: list[str],
    synth_model: str | None = SYNTH_MODEL,
    synth_prompt_builder: Callable[[str, list[CallResult]], str] | None = None,
    *,
    max_concurrency: int = 5,
    retries: int = 2,
    timeout: int = DEFAULT_TIMEOUT,
    seed: int | None = None,
    cwd: str | None = None,
) -> CallResult:
    """
    Fan-out + reduce (motor base do council). Roda os N models em paralelo sobre o MESMO prompt,
    depois faz UMA chamada de sintese (chairman).

    Esta skill NAO implementa as 5 personas/peer-review do `llm-council`; fornece so o motor.

    Returns:
        CallResult da sintese (a saida do chairman).
    """
    builder = synth_prompt_builder or _default_synth_builder(seed)
    jobs: list[dict | tuple] = [{"prompt": prompt, "model": m} for m in models]
    advisors = call_agy_parallel(
        jobs, max_concurrency=max_concurrency, retries=retries, timeout=timeout, cwd=cwd
    )
    # Nenhum advisor respondeu e a causa e cota: nao gastar o chairman sintetizando o vazio.
    if not any(a.ok for a in advisors):
        cota = next((a for a in advisors if a.status == "QUOTA_EXHAUSTED"), None)
        if cota is not None:
            return cota
    synth_prompt = builder(prompt, advisors)
    # Chairman via call_agy_parallel (1 job) para herdar retry/backoff.
    [chairman] = call_agy_parallel(
        [{"prompt": synth_prompt, "model": synth_model}],
        max_concurrency=1, retries=retries, timeout=timeout, cwd=cwd,
    )
    return chairman


# --------------------------------------------------------------------------- Handoff (orchestrate)


def call_agy_handoff(
    prompt: str,
    model: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    schema: dict | None = None,
    **kwargs,
) -> CallResult:
    """
    Executa uma tarefa e devolve o HANDOFF JSON do contrato da skill `orchestrate`
    (status / task_summary / changed_files / tests_run / risks / analyst_summary / next_action).

    Por que via --json-schema e nao "peca JSON no prompt": o agy preenche `structured_output` no
    envelope, ja parseado. Isso elimina de vez a classe de bug que o `orchestrate` documenta —
    preambulo antes do JSON, resposta embrulhada em ```json, e o `grep -oP '{.*}'` guloso.
    O campo `.text` continua trazendo a prosa do modelo; o contrato vive em `.structured`.

    Returns:
        CallResult com .structured preenchido conforme HANDOFF_SCHEMA (ou ok=False).
    """
    r = call_agy_result(
        prompt + "\n\nAo terminar, preencha o schema de handoff exigido.",
        model=model, timeout=timeout, json_schema=schema or HANDOFF_SCHEMA, **kwargs,
    )
    # Rede de seguranca: se o agy nao preencheu structured_output, tenta extrair do texto.
    if r.ok and r.structured is None:
        extracted = extract_json(r.text)
        if isinstance(extracted, dict):
            r.structured = extracted
        else:
            r.ok = False
            r.status = "ERROR"
            r.error = "Resposta sem structured_output e sem JSON extraivel do texto."
    return r


# --------------------------------------------------------------------------- (5) Imagem


# Onde o agy grava o que gera: uma pasta por conversa (conversation_id do envelope).
BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
# Subpastas do brain que NAO sao saida: copia de trabalho, entradas do usuario, artefatos do sistema.
_BRAIN_SKIP = {".tempmediastorage", ".user_uploaded", ".system_generated", "scratch"}
_IMG_EXT = (".png", ".jpg", ".jpeg", ".webp")
# Quem escreve o prompt da tool generate_image; a imagem vem do gerador do proprio agy.
IMAGE_MODEL = _env("AGY_IMAGE_MODEL", DEFAULT_MODEL)   # medido em 2026-11-18: Flash 3.8 High gerou 1024x1024 em 228 s sem plano pago
IMAGE_TIMEOUT = int(_env("AGY_IMAGE_TIMEOUT", "420"))   # sem plano pago a geracao passou de 200 s; 300 s ja ficava justo


@dataclass
class ImageResult:
    """Resultado de generate_image. `path` so e confiavel com ok=True.

    status: "OK" | "RAW_ONLY" (so a saida crua; o PNG pedido nao foi salvo) | "NO_IMAGE" (nenhuma
    imagem: recusa ou falha — o texto do agy fica em call.text) | qualquer status do CallResult
    (QUOTA_EXHAUSTED, TIMEOUT, ...).
    """

    ok: bool
    path: str | None
    status: str
    error: str | None
    width: int | None = None
    height: int | None = None
    raw_path: str | None = None
    call: CallResult | None = None


def _image_size(path: str | Path) -> tuple[int, int] | None:
    """(largura, altura) de PNG ou JPEG lendo so o cabecalho (stdlib; None se nao reconhecer)."""
    try:
        with open(path, "rb") as f:
            head = f.read(26)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if head[:2] != b"\xff\xd8":
                return None
            f.seek(2)
            while True:
                b = f.read(1)
                while b and b != b"\xff":
                    b = f.read(1)
                while b == b"\xff":
                    b = f.read(1)
                if not b:
                    return None
                marker = b[0]
                if marker in (0xD9, 0xDA):  # fim da imagem / inicio dos dados sem ter achado o SOF
                    return None
                raw_len = f.read(2)
                seg_len = int.from_bytes(raw_len, "big")
                if len(raw_len) < 2 or seg_len < 2:  # truncado: sem isto o seek voltava e o laco nao saia
                    return None
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    f.read(1)
                    h = int.from_bytes(f.read(2), "big")
                    w = int.from_bytes(f.read(2), "big")
                    return (w, h) if w and h else None
                f.seek(seg_len - 2, 1)
    except (OSError, ValueError):
        return None


def _find_generated_image(conv_dir: Path) -> tuple[Path | None, Path | None]:
    """(png_nomeado, saida_crua) mais novos dentro da pasta de UMA conversa do brain.

    Ignora as subpastas que nao sao saida (_BRAIN_SKIP) e arquivos reference_image* (entrada).
    PNG e o artefato que o prompt pediu; qualquer outro formato conta como saida crua.
    """
    png = raw = None
    for base, dirs, files in os.walk(conv_dir):
        dirs[:] = [d for d in dirs if d.lower() not in _BRAIN_SKIP]
        for name in files:
            low = name.lower()
            if not low.endswith(_IMG_EXT) or low.startswith("reference_image"):
                continue
            p = Path(base) / name
            if low.endswith(".png"):
                if png is None or p.stat().st_mtime > png.stat().st_mtime:
                    png = p
            elif raw is None or p.stat().st_mtime > raw.stat().st_mtime:
                raw = p
    return png, raw


def _brain_conversations(brain: Path) -> set[str]:
    try:
        return {d.name for d in brain.iterdir() if d.is_dir()}
    except OSError:
        return set()


def generate_image(
    prompt: str,
    dest: str | Path,
    *,
    refs: list[str | Path] | tuple = (),
    model: str = IMAGE_MODEL,
    timeout: int = IMAGE_TIMEOUT,
    cwd: str | None = None,
    brain: Path | None = None,
) -> ImageResult:
    """
    Gera UMA imagem com a tool nativa generate_image do agy e copia o PNG para `dest`.

    A imagem e amarrada a ESTA chamada pelo conversation_id do envelope (pasta brain/<id>/), nao
    por "o arquivo mais novo" — duas geracoes simultaneas nao trocam de arquivo. Sem id no
    envelope, cai no snapshot: so as pastas de conversa que apareceram durante a chamada.

    Args:
        prompt: descricao da imagem (ver o gabarito em references/imagem.md). O modulo acrescenta
            o pedido de salvar em PNG — e isso que produz o artefato colhido.
        dest: arquivo .png de destino, ou pasta (mantem o nome gerado).
        refs: imagens de referencia (entrada). Vao por caminho absoluto no texto do prompt, e as
            pastas delas entram como --add-dir. Influenciam a identidade; nao a garantem.
        model: quem orquestra a tool (Gemini Flash High por padrao: balde Gemini).
        timeout: por chamada (geracoes medidas: 41-86 s; 300 s de teto).
        cwd, brain: diretorio de trabalho do agy e pasta brain (testes).

    Returns:
        ImageResult. TIMEOUT nao significa que nao gerou: a pasta da conversa e varrida mesmo assim.
    """
    auto = brain is None
    if auto:  # a conversa nasce no perfil que o agy usou: a pasta da secundaria, se houver
        casa = _pool_env(model).get("USERPROFILE")
        brain = Path(casa) / ".gemini" / "antigravity-cli" / "brain" if casa else BRAIN_DIR
    refs_abs = [str(Path(r).resolve()) for r in refs]
    texto = prompt.rstrip()
    if refs_abs:
        texto += "\n\nReference image(s) — read them from disk: " + "; ".join(refs_abs)
    texto += "\n\nUse the generate_image tool to create ONE image. Save the generated image as a PNG."
    add_dirs = sorted({str(Path(r).parent) for r in refs_abs}) or None

    antes = _brain_conversations(brain)
    r = call_agy_result(texto, model=model, timeout=timeout, cwd=cwd, add_dirs=add_dirs)
    usada = getattr(_TLS, "pasta", None)
    if auto and usada and Path(usada) / ".gemini" / "antigravity-cli" / "brain" != brain:
        # a chamada trocou de conta (ex.: a primeira estava barrada pelo Google): a conversa esta na pasta usada
        brain, antes = Path(usada) / ".gemini" / "antigravity-cli" / "brain", set()
    if r.status in {"QUOTA_EXHAUSTED", "INVALID_MODEL", "AUTH_ERROR"}:
        return ImageResult(False, None, r.status, r.error, call=r)

    pastas: list[Path] = []
    if r.conversation_id and (brain / r.conversation_id).is_dir():
        pastas = [brain / r.conversation_id]
    else:
        novas = _brain_conversations(brain) - antes
        pastas = [brain / n for n in novas] if len(novas) == 1 else []

    png, raw = _find_generated_image(pastas[0]) if pastas else (None, None)

    if png is None:
        if raw is not None:  # erro alto: nao entregar a saida crua no lugar do PNG pedido
            return ImageResult(False, None, "RAW_ONLY",
                               f"o agy gerou {raw.name} mas nao salvou o PNG pedido",
                               raw_path=str(raw), call=r)
        st = "NO_IMAGE" if r.ok else r.status
        motivo = (r.text or r.error or "sem imagem e sem explicacao").strip()[:500]
        return ImageResult(False, None, st, f"nenhuma imagem gerada: {motivo}", call=r)

    destino = Path(dest)
    try:
        if destino.is_dir() or (not destino.suffix and not destino.exists()):
            destino.mkdir(parents=True, exist_ok=True)   # pasta: mantem o nome gerado
            destino = destino / png.name
        else:
            if destino.suffix.lower() != ".png":        # o conteudo e PNG: o nome diz a verdade
                destino = destino.with_suffix(".png")
            destino.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(png, destino)
    except OSError as exc:
        return ImageResult(False, None, "ERROR", f"gerou {png} mas nao copiou para {dest}: {exc}",
                           raw_path=str(raw) if raw else None, call=r)
    tam = _image_size(destino) or (None, None)
    return ImageResult(True, str(destino), "OK", None, tam[0], tam[1], raw_path=str(raw) if raw else None, call=r)


# --------------------------------------------------------------------------- Catalogo de modelos


def _probe_model_catalog(timeout: int = 60) -> tuple[str, ...]:
    """
    Arranca do agy a lista oficial de modelos SEM gastar inferencia.

    Truque: `--model <id-inexistente>` faz o agy responder rc=1 com
    status="ERROR" e um `error` que lista os IDs validos apos "Available models:".
    Medido: ~3.6s, usage.total_tokens == 0.

    Por que nao `agy models`: aquele subcomando AINDA sofre o bug TTY #76 — trava com 0 bytes
    fora de um TTY (rc=124 em timeout de 45s). Este probe usa o print mode, que foi corrigido.
    """
    agy_exe = _find_agy()
    argv = [agy_exe, "-p", "x", "--model", _CATALOG_PROBE_ID, "--output-format", "json"]
    for _ in range(MAX_INELIGIBLE_SWITCHES + 1):
        _TLS.pasta = None
        _rc, stdout, _stderr, timed_out = _run_agy(argv, timeout, str(Path.home()), None)
        if timed_out:
            raise AgyError(f"Probe de catalogo estourou {timeout}s.")
        env_json = _parse_envelope(stdout)
        if not env_json:
            raise AgyError(f"Probe de catalogo sem envelope JSON (raw_len={len(stdout)}).")
        err = env_json.get("error") or ""
        pasta = getattr(_TLS, "pasta", None)
        if not (pasta and _INELIGIBLE_RE.search(err) and not (os.environ.get("AGY_POOL_SLOT") or "").strip()):
            break
        _LOG.warning("conta %s barrada pelo Google: catalogo pela proxima", _marca_inelegivel(pasta))
    if "Available models:" not in err:
        raise AgyError(f"Probe de catalogo sem lista de modelos. error={err[:200]!r}")
    block = err.split("Available models:", 1)[1]
    models = tuple(
        dict.fromkeys(ln.strip() for ln in block.splitlines() if ln.strip())
    )
    if not models:
        raise AgyError("Probe de catalogo devolveu lista vazia.")
    return models


def known_models(refresh: bool = False) -> tuple[str, ...]:
    """
    Devolve os IDs de modelo conhecidos. Por padrao usa a tupla estatica KNOWN_MODELS.

    Com refresh=True, consulta o agy via _probe_model_catalog e cacheia. Se falhar, faz fallback
    para KNOWN_MODELS com um warning (nunca levanta).
    """
    global _MODELS_CACHE
    if not refresh:
        return _MODELS_CACHE or KNOWN_MODELS
    try:
        models = _probe_model_catalog()
        _MODELS_CACHE = models
        return models
    except Exception as exc:
        _LOG.warning("known_models(refresh=True) falhou (%s); usando fallback estatico.", exc)
    return _MODELS_CACHE or KNOWN_MODELS


# --------------------------------------------------------------------------- CLI


def _serialize(obj) -> str:
    if isinstance(obj, CallResult):
        return json.dumps(asdict(obj), ensure_ascii=False, indent=2)
    if isinstance(obj, list):
        return json.dumps([asdict(o) for o in obj], ensure_ascii=False, indent=2)
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _common_call_kwargs(args: argparse.Namespace) -> dict:
    return {
        "effort": getattr(args, "effort", None),
        "conversation": getattr(args, "conversation", None),
        "transport": getattr(args, "transport", "auto"),
    }


def _rc(results) -> int:
    """0 tudo ok; 3 se algum esgotou a cota (parar e avisar); 1 outra falha."""
    results = results if isinstance(results, list) else [results]
    if any(getattr(r, 'status', '') == 'QUOTA_EXHAUSTED' for r in results):
        return 3
    return 0 if all(r.ok for r in results) else 1


def _cmd_single(args: argparse.Namespace) -> int:
    r = call_agy_result(args.prompt, model=args.model, timeout=args.timeout,
                        validate_model=not args.no_validate, max_searches=args.max_searches,
                        **_common_call_kwargs(args))
    if args.json:
        print(_serialize(r))
    else:
        if not r.ok:
            print(f"ERRO ({r.status}): {r.error}", file=sys.stderr)
        print(r.text)
    return _rc(r)


def _cmd_parallel(args: argparse.Namespace) -> int:
    jobs = json.loads(Path(args.jobs).read_text(encoding="utf-8"))
    if args.max_searches:
        jobs = [{"max_searches": args.max_searches, **j} if isinstance(j, dict)
                else {"prompt": j[0], "model": j[1] if len(j) > 1 else None,
                      "max_searches": args.max_searches} for j in jobs]
    results = call_agy_parallel(jobs, max_concurrency=args.max_concurrency,
                                retries=args.retries, timeout=args.timeout)
    print(_serialize(results))
    return _rc(results)


def _cmd_pipeline(args: argparse.Namespace) -> int:
    steps = json.loads(Path(args.steps).read_text(encoding="utf-8"))
    result = pipeline(steps, timeout=args.timeout, fail_fast=not args.no_fail_fast,
                      chain_conversation=args.chain_conversation)
    print(json.dumps({
        "ok": result["ok"], "final": result["final"], "failed_step": result["failed_step"],
        "results": [asdict(r) for r in result["results"]],
    }, ensure_ascii=False, indent=2))
    if any(r.status == "QUOTA_EXHAUSTED" for r in result["results"]):
        return 3
    return 0 if result["ok"] else 1


def _cmd_fanout(args: argparse.Namespace) -> int:
    models = [m.strip() for m in args.models.split(";") if m.strip()]
    r = fanout_synthesize(args.prompt, models, synth_model=args.synth_model, timeout=args.timeout)
    print(_serialize(r))
    return _rc(r)


def _cmd_handoff(args: argparse.Namespace) -> int:
    r = call_agy_handoff(args.prompt, model=args.model, timeout=args.timeout)
    # Stdout comeca com '{' e termina com '}' -> parse direto via jq/Python, como manda o
    # contrato de handoff do `orchestrate`.
    print(json.dumps(r.structured if r.ok and r.structured else {
        "status": "ERRO", "task_summary": r.error or "falha ao chamar o agy",
        "changed_files": [], "tests_run": False, "risks": [],
        "analyst_summary": r.status, "next_action": "ESCALATE",
    }, ensure_ascii=False, indent=2))
    return _rc(r)


def _cmd_image(args: argparse.Namespace) -> int:
    r = generate_image(args.prompt, args.dest, refs=args.ref or (), model=args.model, timeout=args.timeout)
    d = asdict(r)
    d['call'] = None if r.call is None else {k: getattr(r.call, k) for k in ('status', 'conversation_id', 'elapsed_s', 'usage')}
    print(json.dumps(d, ensure_ascii=False, indent=2))
    return 3 if r.status == 'QUOTA_EXHAUSTED' else (0 if r.ok else 1)


def _cmd_models(args: argparse.Namespace) -> int:
    for m in known_models(refresh=args.refresh):
        print(m)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agy.py",
        description="Chama o agy (Antigravity CLI): single / parallel / pipeline / fanout / handoff / image / models. "
                    "Saida: 0 ok, 1 falha, 2 erro de uso/ambiente, 3 cota do agy esgotada.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("single", help="Uma chamada do agy.")
    sp.add_argument("-p", "--prompt", required=True)
    sp.add_argument("--model", default=None, help='ID literal (ex: "Gemini 3.8 Flash (Low)"). Sem ele: DEFAULT_MODEL.')
    sp.add_argument("--effort", default=None, choices=["low", "medium", "high", "max"],
                    help="So para modelo SEM tier no nome (hoje nenhum do catalogo).")
    sp.add_argument("--conversation", default=None, help="conversation_id para continuar a sessao.")
    sp.add_argument("--transport", default="auto", choices=["auto", "json", "pty"])
    sp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    sp.add_argument("--no-validate", action="store_true", help="Nao validar o ID do modelo.")
    sp.add_argument("--max-searches", type=int, default=None,
                    help="Prompt de BUSCA NA WEB: teto de buscas (use 12). Evita o laco sem fim.")
    sp.add_argument("--json", action="store_true", help="Imprime o CallResult completo.")
    sp.set_defaults(func=_cmd_single)

    pp = sub.add_parser("parallel", help="N jobs em paralelo (JSON; imprime CallResult[]).")
    pp.add_argument("--jobs", required=True, help="JSON: [{prompt, model?, timeout?, ...}, ...]")
    pp.add_argument("--max-concurrency", type=int, default=4)
    pp.add_argument("--retries", type=int, default=2)
    pp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    pp.add_argument("--max-searches", type=int, default=None,
                    help="Teto de buscas na web aplicado a todo job sem max_searches proprio (use 12).")
    pp.set_defaults(func=_cmd_parallel)

    cp = sub.add_parser("pipeline", help="Encadeia passos (JSON; so 'prompt'/template via CLI).")
    cp.add_argument("--steps", required=True)
    cp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    cp.add_argument("--no-fail-fast", action="store_true")
    cp.add_argument("--chain-conversation", action="store_true",
                    help="Propaga o conversation_id entre os steps (uma sessao so).")
    cp.set_defaults(func=_cmd_pipeline)

    fp = sub.add_parser("fanout", help="Fan-out N modelos no mesmo prompt -> sintese.")
    fp.add_argument("-p", "--prompt", required=True)
    fp.add_argument("--models", required=True, help='IDs separados por ";".')
    fp.add_argument("--synth-model", default=SYNTH_MODEL)
    fp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    fp.set_defaults(func=_cmd_fanout)

    hp = sub.add_parser("handoff", help="Executa e imprime o handoff JSON do `orchestrate`.")
    hp.add_argument("-p", "--prompt", required=True)
    hp.add_argument("--model", default=None)
    hp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    hp.set_defaults(func=_cmd_handoff)

    ip = sub.add_parser("image", help="Gera UMA imagem (generate_image) e copia o PNG para --dest.")
    ip.add_argument("-p", "--prompt", required=True)
    ip.add_argument("--dest", required=True, help="arquivo .png ou pasta")
    ip.add_argument("--ref", action="append", help="imagem de referencia (repetivel)")
    ip.add_argument("--model", default=IMAGE_MODEL)
    ip.add_argument("--timeout", type=int, default=IMAGE_TIMEOUT)
    ip.set_defaults(func=_cmd_image)

    mp = sub.add_parser("models", help="Lista KNOWN_MODELS (--refresh consulta o agy).")
    mp.add_argument("--refresh", action="store_true")
    mp.set_defaults(func=_cmd_models)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (AgyError, FileNotFoundError, ImportError) as exc:
        print(f"ERRO: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
