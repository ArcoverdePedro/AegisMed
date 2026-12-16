#!/usr/bin/env python3
"""
auditar.py — procura código inútil, repetido ou bugado em projetos
Python/Django que seguem o AGENTS.md (YAGNI + FBV-first + Python-first).

Uso:
    python auditar.py                      # projeto inteiro (diretório atual)
    python auditar.py apps/pedidos         # só um caminho
    python auditar.py --alterados          # só arquivos alterados no git (vs HEAD)
    python auditar.py --alterados main     # alterados em relação a outra ref
    python auditar.py --json               # saída estruturada para agentes
    python auditar.py --django --testes    # + manage.py check, migrações pendentes e testes
    python auditar.py --listar-regras

Sem dependências obrigatórias (só stdlib). Se o `ruff` estiver instalado, ele é
usado para as checagens que ele faz melhor (imports/variáveis não usados etc.).

Supressão na própria linha (sempre com motivo):
    x = algo()  # audit: ignore[ARQ003] CBV existente e estável

Códigos de saída: 0 = ok · 1 = há erros (ou avisos, com --estrito) · 2 = uso inválido.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

# --------------------------------------------------------------------------- #
# Regras
# --------------------------------------------------------------------------- #

REGRAS = {
    # Código inútil
    "INU001": ("aviso", "Import não usado"),
    "INU002": ("aviso", "Função/classe nunca referenciada no projeto (código morto)"),
    "INU003": ("erro", "Código inalcançável após return/raise/continue/break"),
    "INU004": ("info", "Código comentado"),
    "INU005": ("info", "Função vazia (só pass/.../docstring)"),
    "INU006": ("info", "TODO/FIXME/XXX/HACK pendente"),
    "INU008": ("aviso", "Variável local atribuída e nunca lida"),
    # Código repetido
    "DUP001": ("aviso", "Função com corpo idêntico a outra"),
    "DUP002": ("info", "Função com a mesma estrutura de outra (só mudam os nomes)"),
    "DUP003": ("aviso", "Bloco de linhas repetido"),
    # Bugs
    "BUG000": ("erro", "Arquivo não compila"),
    "BUG001": ("erro", "Exceção engolida em silêncio (except ...: pass)"),
    "BUG002": ("aviso", "except Exception/except: amplo sem log nem re-raise"),
    "BUG003": ("erro", "Argumento default mutável"),
    "BUG004": ("erro", "Comparação com 'is' contra literal / '== None'"),
    "BUG005": ("erro", "Chave duplicada em dict literal"),
    "BUG006": ("erro", "Função/classe redefinida no mesmo escopo"),
    "BUG007": ("aviso", "datetime ingênuo (sem timezone)"),
    "BUG008": ("erro", "eval/exec"),
    "BUG009": ("aviso", "assert em código de aplicação (some com python -O)"),
    # AGENTS.md
    "ARQ001": ("aviso", "print() em código de aplicação"),
    "ARQ002": ("erro", "pytz em código"),
    "ARQ003": ("info", "CBV — exceção consciente, precisa de justificativa"),
    "ARQ004": ("aviso", "CBV com muitos overrides (FBV provavelmente fica mais clara)"),
    "ARQ005": ("aviso", "Mixin usado uma vez ou nenhuma"),
    "ARQ006": ("aviso", "Classe que deveria ser função (Service/Factory/um método só)"),
    "ARQ007": ("aviso", "ABC/abstração com menos de 2 implementações"),
    "ARQ008": ("info", ".as_view() em urls"),
    "ARQ009": ("aviso", "path()/re_path() sem name="),
    "ARQ010": ("aviso", "URL interna hardcoded"),
    "ARQ011": ("aviso", "Validação manual via request.POST na view (use Form)"),
    "ARQ012": ("info", "try/except DoesNotExist em view (use get_object_or_404)"),
    "ARQ013": ("info", "os.path (prefira pathlib)"),
    "ARQ014": ("info", ".format()/% em string (prefira f-string)"),
    "ARQ015": ("info", "View/função gorda ou aninhada demais"),
    "ARQ016": ("info", "JavaScript próprio — confirme que Django/HTMX/Alpine não resolvem"),
    "ARQ017": ("aviso", "Dependência desaconselhada pelo AGENTS.md"),
    "ARQ018": ("info", "FBV sem decorator de autenticação (confirme se é pública)"),
    "ARQ019": ("aviso", "Camada de arquitetura (services/selectors/...) sem uso real"),
    # Django
    "DJ001": ("aviso", "Query ORM dentro de loop (N+1)"),
    "DJ002": ("info", ".save()/.create()/.delete() em loop (considere bulk_*)"),
    "DJ003": ("info", "Possível N+1 em template"),
    "DJ004": ("info", "Campo de texto com null=True"),
    "DJ005": ("info", "Model sem __str__"),
    "DJ006": ("info", "count()/len() onde exists()/count() resolve"),
    "DJ007": ("erro", "manage.py check falhou"),
    "DJ008": ("erro", "Migrações pendentes"),
    "TST001": ("erro", "Testes falhando"),
    # Segurança
    "SEC001": ("erro", "SECRET_KEY literal no código"),
    "SEC002": ("aviso", "DEBUG = True literal em settings"),
    "SEC003": ("aviso", "csrf_exempt"),
    "SEC004": ("aviso", "mark_safe / |safe / autoescape off"),
    "SEC005": ("erro", "SQL montado com string formatada (SQL injection)"),
    "SEC006": ("info", "SQL manual (raw/extra/cursor.execute) — o ORM resolve?"),
}

# Regras que o ruff cobre; só rodam quando o ruff não está disponível.
SO_SEM_RUFF = {"INU001", "INU004", "INU008", "BUG004", "BUG005", "BUG006", "BUG007", "ARQ014"}

RUFF_SELECT = "F,E9,B,DJ,DTZ,ERA,PIE,SIM,RET,PERF,C4,PLE,UP031,UP032"
RUFF_IGNORE = "B006,E722,B904,SIM108,RET504,RET505,DJ001,DJ008,DJ012"
RUFF_ERRO = ("F8", "F6", "F7", "E9", "PLE", "B0", "B9")
RUFF_AVISO = ("F4", "F5", "F84", "ERA", "B", "DJ", "DTZ", "PERF")

IGNORAR_DIRS = {
    ".git", ".hg", ".venv", "venv", "env", ".env", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox", "staticfiles",
    "dist", "build", "htmlcov", "media", "site-packages",
}
JS_VENDOR = re.compile(r"(^|/)(vendor|vendors|lib|libs|dist|admin|node_modules)(/|$)|\.min\.js$")

GENERIC_VIEWS = {
    "View", "TemplateView", "RedirectView", "ListView", "DetailView", "CreateView",
    "UpdateView", "DeleteView", "FormView", "ArchiveIndexView", "YearArchiveView",
    "MonthArchiveView", "DayArchiveView", "DateDetailView", "APIView", "GenericAPIView",
    "ListAPIView", "RetrieveAPIView", "CreateAPIView", "ViewSet", "ModelViewSet",
}
OVERRIDES_CBV = {"dispatch", "get", "post", "put", "form_valid", "form_invalid",
                 "get_context_data", "get_queryset", "get_object", "get_form_kwargs",
                 "get_success_url"}
METODOS_QS = {"get", "filter", "exclude", "all", "count", "exists", "first", "last",
              "aggregate", "annotate", "values", "values_list", "get_or_create",
              "update_or_create", "create", "update", "delete", "order_by", "in_bulk"}
CAMPOS_TEXTO = {"CharField", "TextField", "SlugField", "EmailField", "URLField"}
CAMADAS = {"services", "selectors", "repositories", "repository", "interfaces",
           "dtos", "use_cases", "usecases"}
DEPS_RUINS = {
    "pytz": "use zoneinfo / django.utils.timezone",
    "celery": "use a solução já existente; django-q2/huey se necessário",
    "redis": "só com necessidade medida (cache/fila real)",
    "kafka": "só com requisito explícito",
    "confluent-kafka": "só com requisito explícito",
    "jinja2": "use DTL, salvo motivo forte",
}
DEPS_JS_RUINS = {"react", "vue", "@angular/core", "jquery", "svelte"}

PROPRIO_ARQUIVO = Path(__file__).resolve()

# --------------------------------------------------------------------------- #
# Estrutura de achados
# --------------------------------------------------------------------------- #


@dataclass
class Achado:
    codigo: str
    severidade: str
    arquivo: str
    linha: int
    mensagem: str
    sugestao: str = ""


ACHADOS: list[Achado] = []


def achar(codigo, arquivo, linha, mensagem, sugestao="", severidade=None):
    ACHADOS.append(Achado(codigo, severidade or REGRAS.get(codigo, ("info",))[0],
                          arquivo, int(linha or 1), mensagem, sugestao))


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #


def listar_arquivos(raiz: Path, alvos: list[str]) -> list[Path]:
    arquivos = []
    for alvo in alvos:
        caminho = (raiz / alvo).resolve()
        candidatos = [caminho] if caminho.is_file() else caminho.rglob("*")
        for p in candidatos:
            if not p.is_file() or p.resolve() == PROPRIO_ARQUIVO:
                continue
            if any(parte in IGNORAR_DIRS for parte in p.relative_to(raiz).parts[:-1]):
                continue
            arquivos.append(p)
    return sorted(set(arquivos))


def relativo(p: Path, raiz: Path) -> str:
    try:
        return p.resolve().relative_to(raiz).as_posix()
    except ValueError:
        return p.as_posix()


def classificar(rel: str) -> dict:
    partes = rel.split("/")
    nome = partes[-1]
    return {
        "teste": nome.startswith("test") or nome.endswith("_test.py")
        or "tests" in partes or nome == "conftest.py",
        "migracao": "migrations" in partes,
        "view": nome == "views.py" or "views" in partes[:-1],
        "urls": nome == "urls.py",
        "settings": nome.startswith("settings") or "settings" in partes[:-1],
        "models": nome == "models.py" or "models" in partes[:-1],
    }


def anexar_pais(arvore):
    for no in ast.walk(arvore):
        for filho in ast.iter_child_nodes(no):
            filho._pai = no


def nome_de(no) -> str:
    """'models.Model' -> 'Model', 'login_required(...)' -> 'login_required'."""
    if isinstance(no, ast.Call):
        no = no.func
    if isinstance(no, ast.Attribute):
        return no.attr
    if isinstance(no, ast.Name):
        return no.id
    return ""


def texto_de(no) -> str:
    try:
        return ast.unparse(no)
    except Exception:  # noqa: BLE001 — unparse é só para exibição
        return ""


def cadeia_attrs(no) -> list[str]:
    nomes = []
    while True:
        if isinstance(no, ast.Call):
            no = no.func
        elif isinstance(no, ast.Attribute):
            nomes.append(no.attr)
            no = no.value
        elif isinstance(no, ast.Subscript):
            no = no.value
        else:
            if isinstance(no, ast.Name):
                nomes.append(no.id)
            return nomes


def eh_query(call) -> bool:
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
        return False
    if call.func.attr not in METODOS_QS:
        return False
    nomes = cadeia_attrs(call.func.value)
    return "objects" in nomes or any(n.endswith("_set") for n in nomes)


def em_loop(no) -> bool:
    filho, pai = no, getattr(no, "_pai", None)
    while pai is not None:
        if isinstance(pai, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            return False
        if isinstance(pai, (ast.For, ast.AsyncFor)):
            if filho is not pai.iter and filho is not pai.target and filho not in pai.orelse:
                return True
        elif isinstance(pai, ast.While):
            if filho not in pai.orelse:
                return True
        elif isinstance(pai, ast.comprehension):
            comp = pai._pai
            if not (filho is pai.iter and comp.generators[0] is pai):
                return True
        elif isinstance(pai, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            if not isinstance(filho, ast.comprehension):
                return True
        filho, pai = pai, getattr(pai, "_pai", None)
    return False


def funcao_envolvente(no):
    pai = getattr(no, "_pai", None)
    while pai is not None and not isinstance(pai, (ast.FunctionDef, ast.AsyncFunctionDef)):
        pai = getattr(pai, "_pai", None)
    return pai


def corpo_sem_docstring(fn):
    corpo = fn.body
    if corpo and isinstance(corpo[0], ast.Expr) and isinstance(corpo[0].value, ast.Constant) \
            and isinstance(corpo[0].value.value, str):
        corpo = corpo[1:]
    return corpo


def profundidade(no, nivel=0) -> int:
    blocos = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)
    maior = nivel
    for filho in ast.iter_child_nodes(no):
        if isinstance(filho, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        maior = max(maior, profundidade(filho, nivel + isinstance(filho, blocos)))
    return maior


PARECE_CODIGO = re.compile(
    r"^(\w+(\.\w+)*\s*(=|\+=|-=)[^=]|\w+(\.\w+)*\(.*\)$|"
    r"(import|from|return|def|class|if|elif|for|while|print|raise)\b)")


def parece_codigo(s: str) -> bool:
    if not s or s.endswith(".") or not PARECE_CODIGO.match(s):
        return False
    try:
        ast.parse(s.rstrip(":") + (":\n    pass" if s.endswith(":") else ""))
        return True
    except SyntaxError:
        return False


# --------------------------------------------------------------------------- #
# Índice global (para morto/duplicado/camadas)
# --------------------------------------------------------------------------- #


def caminho_modulo(rel: str) -> list[str]:
    partes = rel[:-3].split("/")
    return partes[:-1] if partes[-1] == "__init__" else partes


def construir_indice(fontes: dict) -> dict:
    uso = Counter()
    herdeiros = Counter()
    importados = defaultdict(set)  # "apps/x/services" -> {arquivo que importa}
    for rel, (_, arvore) in fontes.items():
        pacote = rel.split("/")[:-1]
        for no in ast.walk(arvore):
            if isinstance(no, ast.Name):
                uso[no.id] += 1
            elif isinstance(no, ast.Attribute):
                uso[no.attr] += 1
            elif isinstance(no, ast.Constant) and isinstance(no.value, str):
                uso.update(re.findall(r"\w+", no.value))
            elif isinstance(no, ast.ClassDef):
                for base in no.bases:
                    herdeiros[nome_de(base)] += 1
            elif isinstance(no, ast.Import):
                for a in no.names:
                    uso[a.name.split(".")[-1]] += 1
                    importados["/".join(a.name.split("."))].add(rel)
            elif isinstance(no, ast.ImportFrom):
                base = pacote[: len(pacote) - (no.level - 1)] if no.level else []
                mod = base + (no.module.split(".") if no.module else [])
                for a in no.names:
                    uso[a.name] += 1
                    importados["/".join(mod)].add(rel)
                    importados["/".join(mod + [a.name])].add(rel)
    return {"uso": uso, "herdeiros": herdeiros, "importados": importados}


# --------------------------------------------------------------------------- #
# Análise de arquivos Python
# --------------------------------------------------------------------------- #


def analisar_comentarios(rel, texto, ruff_ok):
    for n, linha in enumerate(texto.splitlines(), 1):
        if re.search(r"#\s*(TODO|FIXME|XXX|HACK)\b", linha):
            achar("INU006", rel, n, linha.strip()[:100])
        s = linha.strip()
        if not ruff_ok and s.startswith("#") and not s.startswith("#!") \
                and "audit:" not in s and "noqa" not in s and parece_codigo(s.lstrip("#").strip()):
            achar("INU004", rel, n, f"Parece código comentado: {s[:80]}",
                  "Apague; o histórico está no git.")


def checar_inalcancavel(rel, arvore):
    for no in ast.walk(arvore):
        for campo in ("body", "orelse", "finalbody", "handlers"):
            stmts = getattr(no, campo, None)
            if not isinstance(stmts, list):
                continue
            for i, stmt in enumerate(stmts[:-1]):
                if isinstance(stmt, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                    achar("INU003", rel, stmts[i + 1].lineno,
                          f"Linha após '{type(stmt).__name__.lower()}' nunca executa.",
                          "Remova o código morto ou corrija o fluxo.")
                    break


def checar_imports_nao_usados(rel, arvore):
    if rel.endswith("__init__.py"):
        return
    importados = {}
    for no in arvore.body:
        if isinstance(no, ast.Import):
            for a in no.names:
                if a.asname != a.name:
                    importados[a.asname or a.name.split(".")[0]] = no.lineno
        elif isinstance(no, ast.ImportFrom) and no.module != "__future__":
            for a in no.names:
                if a.name != "*" and a.asname != a.name:
                    importados[a.asname or a.name] = no.lineno
    usados = set()
    for no in ast.walk(arvore):
        if isinstance(no, ast.Name):
            usados.add(no.id)
        elif isinstance(no, ast.Constant) and isinstance(no.value, str):
            usados.update(re.findall(r"\w+", no.value))
    for nome, linha in importados.items():
        if nome not in usados:
            achar("INU001", rel, linha, f"'{nome}' é importado e não usado.", "Remova o import.")


def checar_locais_nao_usadas(rel, fn):
    gravadas, lidas = {}, set()
    for no in ast.walk(fn):
        if isinstance(no, (ast.Global, ast.Nonlocal)):
            return
        if isinstance(no, ast.Name) and isinstance(no.ctx, ast.Load):
            lidas.add(no.id)
    for stmt in ast.walk(fn):
        if isinstance(stmt, ast.Assign):
            for alvo in stmt.targets:
                if isinstance(alvo, ast.Name) and not alvo.id.startswith("_"):
                    gravadas.setdefault(alvo.id, stmt.lineno)
    for nome, linha in gravadas.items():
        if nome not in lidas:
            achar("INU008", rel, linha, f"'{nome}' recebe valor e nunca é lida.",
                  "Remova a atribuição (ou use o valor).")


def checar_redefinicoes(rel, corpo):
    vistos = {}
    for no in corpo:
        if not isinstance(no, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        decs = {texto_de(d) for d in no.decorator_list}
        if any(d.endswith((".setter", ".deleter", ".register")) or "overload" in d for d in decs):
            continue
        if no.name in vistos:
            achar("BUG006", rel, no.lineno,
                  f"'{no.name}' redefinido (primeira definição na linha {vistos[no.name]}) — "
                  "a primeira versão é descartada.", "Remova ou renomeie uma das definições.")
        vistos[no.name] = no.lineno


def checar_classe(rel, no, f, indice):
    bases = [nome_de(b) for b in no.bases]
    metodos = [m for m in no.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
    nomes_metodos = {m.name for m in metodos}
    herdeiros = indice["herdeiros"][no.name]

    # CBV
    if any(b in GENERIC_VIEWS for b in bases) or (f["view"] and any(b.endswith("View") for b in bases)):
        achar("ARQ003", rel, no.lineno,
              f"CBV '{no.name}'. Se é código novo, prefira FBV; se é CBV existente, pequena "
              "e estável, não converta.",
              "Justifique: # audit: ignore[ARQ003] <motivo>")
        overrides = nomes_metodos & OVERRIDES_CBV
        if len(overrides) >= 3:
            achar("ARQ004", rel, no.lineno,
                  f"CBV '{no.name}' sobrescreve {len(overrides)} métodos ({', '.join(sorted(overrides))}).",
                  "Uma FBV explícita provavelmente fica menor e mais legível.")
        mixins = [b for b in bases if b.endswith("Mixin")]
        if len(mixins) >= 3:
            achar("ARQ004", rel, no.lineno, f"CBV '{no.name}' com {len(mixins)} mixins.",
                  "Cadeia grande de mixins esconde o fluxo; prefira decorators numa FBV.")

    # Mixin de uso único
    if no.name.endswith("Mixin") and herdeiros <= 1:
        achar("ARQ005", rel, no.lineno, f"Mixin '{no.name}' usado por {herdeiros} classe(s).",
              "Mixin de uso único: incorpore na classe/função que usa (YAGNI).")

    # ABC com < 2 implementações
    abstrata = "ABC" in bases or any(
        k.arg == "metaclass" and nome_de(k.value) == "ABCMeta" for k in no.keywords) or any(
        "abstractmethod" in texto_de(d) for m in metodos for d in m.decorator_list)
    if abstrata and herdeiros < 2:
        achar("ARQ007", rel, no.lineno,
              f"Abstração '{no.name}' tem {herdeiros} implementação(ões).",
              "ABC sem múltiplas implementações reais é cerimônia: use a classe/função concreta.")

    # Classe que deveria ser função
    if f["teste"] or no.name == "Meta" or any("Error" in b or "Exception" in b for b in bases):
        return
    if re.search(r"(Service|UseCase|Repository|Strategy|Factory|Executor|Processor)$", no.name) \
            and not any(b.endswith(("Factory", "Manager", "QuerySet")) for b in bases):
        achar("ARQ006", rel, no.lineno, f"Classe '{no.name}' com nome de camada genérica.",
              "Prefira funções simples (ex.: def confirmar_pagamento(...)) em services.py.")
        return
    publicos = [m for m in metodos if not m.name.startswith("_")]
    tem_estado = "__init__" in nomes_metodos or any(
        isinstance(s, (ast.Assign, ast.AnnAssign)) for s in no.body)
    if not bases and len(publicos) == 1 and not tem_estado and len(metodos) == 1:
        achar("ARQ006", rel, no.lineno,
              f"Classe '{no.name}' sem estado e com um único método '{publicos[0].name}'.",
              "Transforme em uma função.")

    # Models
    if "Model" in bases and f["models"]:
        abstrato = any(isinstance(s, ast.ClassDef) and s.name == "Meta" and "abstract" in texto_de(s)
                       for s in no.body)
        if "__str__" not in nomes_metodos and not abstrato:
            achar("DJ005", rel, no.lineno, f"Model '{no.name}' sem __str__.",
                  "Defina __str__ com uma representação útil.")


def checar_funcao(rel, fn, f, ruff_ok):
    # default mutável
    for d in fn.args.defaults + [d for d in fn.args.kw_defaults if d is not None]:
        if isinstance(d, (ast.List, ast.Dict, ast.Set)) or (
                isinstance(d, ast.Call) and nome_de(d) in {"list", "dict", "set"}):
            achar("BUG003", rel, d.lineno,
                  f"Default mutável em '{fn.name}': compartilhado entre chamadas.",
                  "Use None e crie o objeto dentro da função.")
    if not ruff_ok:
        checar_locais_nao_usadas(rel, fn)
    if f["teste"]:
        return

    corpo = corpo_sem_docstring(fn)
    abstrata = any("abstract" in texto_de(d) or "overload" in texto_de(d) for d in fn.decorator_list)
    eh_metodo = isinstance(getattr(fn, "_pai", None), ast.ClassDef)
    if not eh_metodo and not abstrata and all(
            isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
            for s in corpo):
        achar("INU005", rel, fn.lineno, f"Função '{fn.name}' vazia.",
              "Remova se não é usada (YAGNI) ou implemente.")

    tamanho = (fn.end_lineno or fn.lineno) - fn.lineno + 1
    limite = 50 if f["view"] else 80
    if tamanho > limite:
        achar("ARQ015", rel, fn.lineno, f"'{fn.name}' tem {tamanho} linhas.",
              "Extraia funções específicas (não classes genéricas).")
    nivel = profundidade(fn)
    if nivel > 4:
        achar("ARQ015", rel, fn.lineno, f"'{fn.name}' tem {nivel} níveis de aninhamento.",
              "Use early returns para reduzir o nesting.")

    # FBV sem auth
    args = [a.arg for a in fn.args.args]
    if f["view"] and not eh_metodo and args[:1] == ["request"]:
        decs = " ".join(texto_de(d) for d in fn.decorator_list)
        if not re.search(r"login|permission|user_passes_test|staff|superuser", decs) \
                and "is_authenticated" not in texto_de(fn):
            achar("ARQ018", rel, fn.lineno, f"View '{fn.name}' sem @login_required/@permission_required.",
                  "Se a página é pública, suprima com # audit: ignore[ARQ018] pública.")


def checar_chamada(rel, no, f, ruff_ok):
    nome = nome_de(no)
    func_txt = texto_de(no.func)

    if nome in {"eval", "exec"} and isinstance(no.func, ast.Name):
        achar("BUG008", rel, no.lineno, f"Uso de {nome}().", "Quase sempre há alternativa segura.")
    if nome == "print" and isinstance(no.func, ast.Name) and not f["teste"]:
        achar("ARQ001", rel, no.lineno, "print() em código de aplicação.",
              "Use logging (ou self.stdout.write em management commands).")
    if not ruff_ok and func_txt in {"datetime.now", "datetime.datetime.now", "datetime.utcnow",
                                   "datetime.datetime.utcnow", "datetime.today", "date.today",
                                   "datetime.date.today"} and not no.args and not no.keywords:
        achar("BUG007", rel, no.lineno, f"{func_txt}() devolve data/hora sem timezone.",
              "Use django.utils.timezone.now() / timezone.localdate().")
    if func_txt.startswith("os.path."):
        achar("ARQ013", rel, no.lineno, f"{func_txt}()", "Use pathlib.Path.")
    if not ruff_ok and nome == "format" and isinstance(no.func, ast.Attribute) \
            and isinstance(no.func.value, ast.Constant) and isinstance(no.func.value.value, str):
        achar("ARQ014", rel, no.lineno, "str.format() em literal.", "Use f-string.")

    # Segurança
    if nome == "mark_safe":
        achar("SEC004", rel, no.lineno, "mark_safe() desliga o escape de HTML.",
              "Garanta que o conteúdo nunca vem do usuário; prefira format_html().")
    if nome == "csrf_exempt":
        achar("SEC003", rel, no.lineno, "csrf_exempt.", "Justifique ou remova.")
    if nome in {"execute", "executemany", "raw", "extra", "RawSQL"}:
        arg = no.args[0] if no.args else None
        formatado = isinstance(arg, ast.JoinedStr) or (
            isinstance(arg, ast.BinOp) and isinstance(arg.op, (ast.Mod, ast.Add))) or (
            isinstance(arg, ast.Call) and nome_de(arg) == "format")
        if formatado:
            achar("SEC005", rel, no.lineno, f"SQL montado com string formatada em {nome}().",
                  "Passe parâmetros separados: execute(sql, [param]).")
        elif nome != "executemany" and (nome != "execute" or "cursor" in func_txt):
            achar("SEC006", rel, no.lineno, f"SQL manual via {nome}().",
                  "O ORM (filter/annotate/F/Q/Subquery) resolve?")

    # URLs
    if nome in {"redirect", "HttpResponseRedirect", "HttpResponsePermanentRedirect"} and no.args:
        a = no.args[0]
        if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.startswith("/") \
                and not a.value.startswith("//"):
            achar("ARQ010", rel, no.lineno, f"URL interna hardcoded: {a.value!r}.",
                  "Use redirect('app:nome') / reverse().")
    if f["urls"]:
        if nome == "as_view":
            achar("ARQ008", rel, no.lineno, f"{func_txt}()",
                  "Se uma FBV resolve, passe a função direto no path().")
        if nome in {"path", "re_path"} and isinstance(no.func, ast.Name) \
                and not any(k.arg == "name" for k in no.keywords) \
                and not (len(no.args) > 1 and nome_de(no.args[1]) == "include"):
            achar("ARQ009", rel, no.lineno, f"{nome}() sem name=.",
                  "Toda rota precisa de name= para reverse()/{% url %}.")

    # ORM
    if eh_query(no) and em_loop(no):
        achar("DJ001", rel, no.lineno, f"Query dentro de loop: {func_txt}(...)",
              "Busque antes do loop (filter(...__in=), select_related, prefetch_related, annotate).")
    elif nome in {"save", "delete"} and not no.args and isinstance(no.func, ast.Attribute) \
            and em_loop(no):
        achar("DJ002", rel, no.lineno, f".{nome}() dentro de loop.",
              "Considere bulk_create/bulk_update/queryset.update()/queryset.delete().")
    if nome == "len" and no.args and eh_query(no.args[0]):
        achar("DJ006", rel, no.lineno, "len(queryset) carrega todos os objetos.",
              "Use .count() (ou .exists() para checar se há algum).")

    # Models
    if f["models"] and nome in CAMPOS_TEXTO and any(
            k.arg == "null" and isinstance(k.value, ast.Constant) and k.value.value is True
            for k in no.keywords):
        achar("DJ004", rel, no.lineno, f"{nome} com null=True (dois 'vazios': None e '').",
              "Use blank=True, default=''.")


def checar_except(rel, no):
    tipo = texto_de(no.type) if no.type else ""
    amplo = tipo in {"", "Exception", "BaseException"}
    corpo = no.body
    silencioso = all(isinstance(s, (ast.Pass, ast.Continue)) or (
        isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)) for s in corpo)
    if silencioso:
        achar("BUG001", rel, no.lineno,
              f"'except {tipo or ''}' engole o erro em silêncio.".replace("except :", "except:"),
              "Capture a exceção específica e trate, ou registre com logger.exception().")
        return
    if amplo:
        txt = " ".join(texto_de(s) for s in corpo)
        if not re.search(r"\braise\b|logger\.|logging\.|log\.|exception\(|capture_exception", txt):
            achar("BUG002", rel, no.lineno, f"'except {tipo or ''}' amplo sem log nem re-raise.",
                  "Capture só o que sabe tratar; se for falha operacional, logger.exception().")


def analisar_python(rel, texto, arvore, f, indice, ruff_ok):
    analisar_comentarios(rel, texto, ruff_ok)
    checar_inalcancavel(rel, arvore)
    if f["migracao"]:
        return
    if not ruff_ok:
        checar_imports_nao_usados(rel, arvore)
        checar_redefinicoes(rel, arvore.body)

    for no in ast.walk(arvore):
        if isinstance(no, ast.ClassDef):
            if not ruff_ok:
                checar_redefinicoes(rel, no.body)
            checar_classe(rel, no, f, indice)
        elif isinstance(no, (ast.FunctionDef, ast.AsyncFunctionDef)):
            checar_funcao(rel, no, f, ruff_ok)
        elif isinstance(no, ast.Call):
            checar_chamada(rel, no, f, ruff_ok)
        elif isinstance(no, ast.ExceptHandler):
            checar_except(rel, no)
        elif isinstance(no, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in no.names] + ([no.module] if getattr(no, "module", None) else [])
            if any(m.split(".")[0] == "pytz" for m in mods):
                achar("ARQ002", rel, no.lineno, "Import de pytz.", "Use zoneinfo / django.utils.timezone.")
        elif isinstance(no, ast.Assert) and not f["teste"]:
            achar("BUG009", rel, no.lineno, "assert em código de aplicação.",
                  "Use if/raise com exceção específica (ou validação no Form).")
        elif isinstance(no, ast.Compare) and not ruff_ok:
            for op, direita in zip(no.ops, no.comparators):
                if isinstance(op, (ast.Is, ast.IsNot)) and isinstance(direita, ast.Constant) \
                        and isinstance(direita.value, (str, bytes, int, float)) \
                        and not isinstance(direita.value, bool):
                    achar("BUG004", rel, no.lineno, f"'is' com literal: {texto_de(no)}", "Use ==.")
                if isinstance(op, (ast.Eq, ast.NotEq)) and isinstance(direita, ast.Constant) \
                        and direita.value is None:
                    achar("BUG004", rel, no.lineno, f"Comparação com None via ==: {texto_de(no)}",
                          "Use 'is None' / 'is not None'.")
        elif isinstance(no, ast.Dict) and not ruff_ok:
            vistas = set()
            for k in no.keys:
                if isinstance(k, ast.Constant):
                    if k.value in vistas:
                        achar("BUG005", rel, k.lineno, f"Chave {k.value!r} duplicada no dict.",
                              "A última sobrescreve a primeira; remova uma.")
                    vistas.add(k.value)
        elif isinstance(no, ast.BinOp) and isinstance(no.op, ast.Mod) and not ruff_ok \
                and isinstance(no.left, ast.Constant) and isinstance(no.left.value, str) \
                and "%" in no.left.value:
            achar("ARQ014", rel, no.lineno, "Formatação com %.", "Use f-string.")

        if f["teste"]:
            continue
        if isinstance(no, ast.Compare) and len(no.ops) == 1:
            esq, dir_ = no.left, no.comparators[0]
            if isinstance(esq, ast.Call) and nome_de(esq) == "count" and eh_query(esq) \
                    and isinstance(dir_, ast.Constant) and dir_.value in (0, 1):
                achar("DJ006", rel, no.lineno, f"{texto_de(no)}",
                      "Para saber se existe, use .exists().")
        if f["view"] and isinstance(no, ast.Subscript) and texto_de(no.value) == "request.POST":
            achar("ARQ011", rel, no.lineno, f"Leitura manual: {texto_de(no)}",
                  "Valide entrada com um Form/ModelForm.")
        if f["view"] and isinstance(no, ast.Call) and texto_de(no.func) == "request.POST.get":
            achar("ARQ011", rel, no.lineno, f"Leitura manual: {texto_de(no)}",
                  "Valide entrada com um Form/ModelForm.")
        if f["view"] and isinstance(no, ast.ExceptHandler) and no.type is not None \
                and re.search(r"DoesNotExist", texto_de(no.type)):
            achar("ARQ012", rel, no.lineno, "try/except DoesNotExist.", "Use get_object_or_404().")
        if isinstance(no, ast.Assign) and any(texto_de(t) == "success_url" for t in no.targets) \
                and isinstance(no.value, ast.Constant) and str(no.value.value).startswith("/"):
            achar("ARQ010", rel, no.lineno, f"success_url hardcoded: {no.value.value!r}",
                  "Use reverse_lazy('app:nome').")

    if f["settings"]:
        for no in arvore.body:
            if isinstance(no, ast.Assign) and isinstance(no.value, ast.Constant):
                alvos = {texto_de(t) for t in no.targets}
                if "SECRET_KEY" in alvos and isinstance(no.value.value, str) and no.value.value:
                    achar("SEC001", rel, no.lineno, "SECRET_KEY literal no código.",
                          "Leia de variável de ambiente (django-environ, se já usado).")
                if "DEBUG" in alvos and no.value.value is True:
                    achar("SEC002", rel, no.lineno, "DEBUG = True literal.",
                          "Leia de variável de ambiente.")


# --------------------------------------------------------------------------- #
# Checagens de projeto (código morto, duplicação, camadas)
# --------------------------------------------------------------------------- #

ISENTOS_MORTO = {"main", "application", "urlpatterns", "handler404", "handler500",
                 "handler403", "handler400", "ready", "setup", "teardown"}
ARQUIVOS_ISENTOS = {"settings.py", "wsgi.py", "asgi.py", "manage.py", "apps.py", "conftest.py",
                    "__init__.py", "celery.py"}


def checar_codigo_morto(fontes, indice):
    uso = indice["uso"]
    for rel, (_, arvore) in fontes.items():
        f = classificar(rel)
        nome_arq = rel.split("/")[-1]
        if f["teste"] or f["migracao"] or f["settings"] or nome_arq in ARQUIVOS_ISENTOS \
                or "templatetags" in rel or "management" in rel:
            continue
        for no in arvore.body:
            if not isinstance(no, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if no.name.startswith("__") or no.name in ISENTOS_MORTO:
                continue
            decs = " ".join(texto_de(d) for d in no.decorator_list)
            if re.search(r"register|receiver|task|admin|hook|fixture|command|route|api\.", decs):
                continue
            if isinstance(no, ast.ClassDef):
                bases = " ".join(texto_de(b) for b in no.bases)
                if re.search(r"AppConfig|Migration|BaseCommand|TestCase|Middleware", bases):
                    continue
            if uso[no.name] == 0:
                tipo = "Classe" if isinstance(no, ast.ClassDef) else "Função"
                achar("INU002", rel, no.lineno, f"{tipo} '{no.name}' não é referenciada em lugar nenhum.",
                      "Se não tem uso atual e concreto, apague (YAGNI).")


def checar_funcoes_duplicadas(fontes) -> dict:
    exatas, estruturais = defaultdict(list), defaultdict(list)
    for rel, (_, arvore) in fontes.items():
        f = classificar(rel)
        if f["teste"] or f["migracao"]:
            continue
        for fn in ast.walk(arvore):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            corpo = corpo_sem_docstring(fn)
            n_stmts = sum(isinstance(n, ast.stmt) for s in corpo for n in ast.walk(s))
            tamanho = (fn.end_lineno or fn.lineno) - fn.lineno + 1
            if n_stmts < 4 or tamanho < 5:
                continue
            dump = "\n".join(ast.dump(s) for s in corpo)
            local = (rel, fn.lineno, fn.end_lineno or fn.lineno, fn.name)
            exatas[hashlib.sha1(dump.encode()).hexdigest()].append(local)
            norm = re.sub(r"\b(id|arg)='[^']*'", r"\1='_'", dump)
            estruturais[hashlib.sha1(norm.encode()).hexdigest()].append(local)

    cobertos = defaultdict(list)
    ja_exatos = set()
    for grupo in exatas.values():
        if len(grupo) < 2:
            continue
        for rel, ini, fim, nome in grupo:
            outros = ", ".join(f"{r}:{i} ({n})" for r, i, _, n in grupo if (r, i) != (rel, ini))
            achar("DUP001", rel, ini, f"'{nome}' tem corpo idêntico a: {outros}",
                  "Mantenha uma só e reutilize (import).")
            cobertos[rel].append((ini, fim))
            ja_exatos.add((rel, ini))
    for grupo in estruturais.values():
        if len(grupo) < 2 or all((r, i) in ja_exatos for r, i, _, _ in grupo):
            continue
        for rel, ini, fim, nome in grupo:
            outros = ", ".join(f"{r}:{i} ({n})" for r, i, _, n in grupo if (r, i) != (rel, ini))
            achar("DUP002", rel, ini, f"'{nome}' tem a mesma estrutura de: {outros}",
                  "Se a regra é a mesma, extraia uma função com parâmetros.")
            cobertos[rel].append((ini, fim))
    return cobertos


TRIVIAL = re.compile(
    r"^([\)\]\}],?:?|pass|else:|try:|finally:|return|\"\"\"|'''|</?\w+>|"
    r"\{%\s*end\w*\s*%\}|\{%\s*else\s*%\}|@\w+)$")


def linhas_significativas(texto, eh_py):
    saida = []
    for n, bruta in enumerate(texto.splitlines(), 1):
        s = bruta.strip()
        if not s or TRIVIAL.match(s):
            continue
        if eh_py and (s.startswith("#") or s.startswith(("import ", "from "))):
            continue
        saida.append((n, re.sub(r"\s+", " ", s)))
    return saida


def checar_blocos_duplicados(textos: dict, janela_py: int, cobertos: dict):
    for eh_py, janela in ((True, janela_py), (False, janela_py + 4)):
        linhas = {rel: linhas_significativas(t, eh_py) for rel, t in textos.items()
                  if rel.endswith(".py") == eh_py}
        grupos = defaultdict(list)
        for rel, ls in linhas.items():
            for i in range(len(ls) - janela + 1):
                chave = hashlib.sha1("\n".join(t for _, t in ls[i:i + janela]).encode()).hexdigest()
                grupos[chave].append((rel, i))
        duplicados = set()
        validos = []
        for ocorrencias in grupos.values():
            filtradas = []
            for rel, i in ocorrencias:
                if not any(r == rel and abs(i - j) < janela for r, j in filtradas):
                    filtradas.append((rel, i))
            if len(filtradas) >= 2:
                duplicados.update(filtradas)
                validos.append(filtradas)
        for ocorrencias in validos:
            rel0, i0 = ocorrencias[0]
            if all((r, i - 1) in duplicados for r, i in ocorrencias):
                continue  # meio de um bloco já reportado
            extra = 0
            while all((r, i + extra + 1) in duplicados for r, i in ocorrencias):
                extra += 1
            ls0 = linhas[rel0]
            ini = ls0[i0][0]
            fim = ls0[min(i0 + janela - 1 + extra, len(ls0) - 1)][0]
            if any(a <= ini <= b for a, b in cobertos.get(rel0, [])):
                continue
            outros = ", ".join(f"{r}:{linhas[r][i][0]}" for r, i in ocorrencias[1:])
            dica = ("Extraia uma função." if eh_py
                    else "Extraia para _partials/ e use {% include %}.")
            achar("DUP003", rel0, ini,
                  f"Bloco de {janela + extra} linhas (até a linha {fim}) repetido em: {outros}", dica)


def checar_camadas(fontes, indice):
    importados = indice["importados"]
    for rel in fontes:
        partes = caminho_modulo(rel)
        camada = next((p for p in partes if p in CAMADAS), None)
        if not camada or classificar(rel)["teste"]:
            continue
        idx = partes.index(camada)
        alvo = "/".join(partes[: idx + 1])
        if rel.endswith("__init__.py") is False and partes[-1] != camada:
            continue  # reporta só o módulo/pacote da camada, uma vez
        importadores = {
            r for imp, quem in importados.items()
            if imp == alvo or alvo.endswith("/" + imp) or imp.startswith(alvo + "/")
            or ("/" + imp).endswith("/" + alvo)
            for r in quem if not r.startswith(alvo)
        }
        if len(importadores) < 2:
            achar("ARQ019", rel, 1,
                  f"'{camada}' importado por {len(importadores)} módulo(s).",
                  "Só crie services/selectors quando houver reuso real (≥2 entradas). "
                  "Senão, deixe a função na view/model.")


# --------------------------------------------------------------------------- #
# Templates, JS e dependências
# --------------------------------------------------------------------------- #

RE_URL_HTML = re.compile(
    r"""\b(href|action|hx-(?:get|post|put|patch|delete)|data-url)\s*=\s*["'](/(?!/|static/|media/)[^"'{]*)["']""")
RE_SCRIPT_INLINE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(?!\s*</script>)", re.I)
RE_FOR = re.compile(r"\{%\s*for\s+([\w, ]+?)\s+in\s+[\w.]+")
RE_ENDFOR = re.compile(r"\{%\s*endfor\s*%\}")


def analisar_template(rel, texto):
    pilha = []
    for n, linha in enumerate(texto.splitlines(), 1):
        for m in RE_URL_HTML.finditer(linha):
            achar("ARQ010", rel, n, f"URL interna hardcoded: {m.group(1)}=\"{m.group(2)}\"",
                  "Use {% url 'app:nome' %}.")
        if RE_SCRIPT_INLINE.search(linha):
            achar("ARQ016", rel, n, "<script> inline.",
                  "HTMX (hx-*) ou Alpine (x-data) resolvem?")
        if re.search(r"\son(click|change|submit|input)\s*=", linha, re.I):
            achar("ARQ016", rel, n, "Handler JS inline (on...=).", "HTMX/Alpine resolvem?")
        if re.search(r"\|\s*safe\b|\{%\s*autoescape\s+off", linha):
            achar("SEC004", rel, n, "Escape de HTML desligado (|safe / autoescape off).",
                  "Garanta que o conteúdo nunca vem do usuário.")
        for m in RE_FOR.finditer(linha):
            pilha.extend(v.strip() for v in m.group(1).split(","))
        for var in set(pilha):
            if re.search(rf"\b{re.escape(var)}\.\w+_set\b", linha) or \
                    re.search(rf"\{{\{{\s*{re.escape(var)}\.\w+\.\w+", linha):
                achar("DJ003", rel, n, f"Acesso a relação de '{var}' dentro de {{% for %}}.",
                      "Confirme select_related()/prefetch_related() na view.")
        if RE_ENDFOR.search(linha) and pilha:
            pilha.pop()


def analisar_js(rel, texto):
    if JS_VENDOR.search(rel):
        return
    n = len([l for l in texto.splitlines() if l.strip()])
    achar("ARQ016", rel, 1, f"Arquivo JS próprio ({n} linhas).",
          "Confirme que Django no servidor, HTML nativo, HTMX ou Alpine não resolvem.")


def analisar_dependencias(rel, texto):
    nome = rel.split("/")[-1]
    if nome == "package.json":
        try:
            dados = json.loads(texto)
        except json.JSONDecodeError:
            return
        deps = {**dados.get("dependencies", {}), **dados.get("devDependencies", {})}
        for d in sorted(set(deps) & DEPS_JS_RUINS):
            achar("ARQ017", rel, 1, f"Dependência JS '{d}'.",
                  "SPA/framework só com requisito explícito; jQuery raramente se justifica.")
        return
    encontrados = {}
    for n, linha in enumerate(texto.splitlines(), 1):
        s = linha.strip().lower()
        if s.startswith("#"):
            continue
        for pacote, motivo in DEPS_RUINS.items():
            if re.match(rf"^[\"']?{re.escape(pacote)}([\[<>=~!;\s\"',]|$)", s):
                achar("ARQ017", rel, n, f"Dependência '{pacote}'.", motivo)
        for pacote in ("djangorestframework", "django-ninja"):
            if re.match(rf"^[\"']?{pacote}([\[<>=~!;\s\"',]|$)", s):
                encontrados[pacote] = n
    if len(encontrados) == 2:
        achar("ARQ017", rel, encontrados["django-ninja"],
              "DRF e Django Ninja ao mesmo tempo.", "Não mantenha alternativas concorrentes.")


# --------------------------------------------------------------------------- #
# Ferramentas externas (opcionais)
# --------------------------------------------------------------------------- #


def rodar_ruff(raiz: Path, alvos: list[Path]) -> bool:
    exe = shutil.which("ruff")
    if not exe or not alvos:
        return False
    cmd = [exe, "check", "--no-cache", "--exit-zero", "--output-format", "json",
           "--select", RUFF_SELECT, "--ignore", RUFF_IGNORE,
           "--extend-exclude", "**/migrations/**", *map(str, alvos)]
    try:
        r = subprocess.run(cmd, cwd=raiz, capture_output=True, text=True, timeout=300)
        dados = json.loads(r.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return False
    for item in dados:
        codigo = item.get("code") or "ruff"
        sev = "erro" if codigo.startswith(RUFF_ERRO) else (
            "aviso" if codigo.startswith(RUFF_AVISO) else "info")
        if codigo in {"F401", "F841", "F811"}:
            sev = "aviso" if codigo != "F811" else "erro"
        achar(f"RUFF:{codigo}", relativo(Path(item["filename"]), raiz),
              item["location"]["row"], item["message"],
              "Corrigível com `ruff check --fix`." if item.get("fix") else "", sev)
    return True


def rodar(cmd, raiz, timeout=600):
    try:
        r = subprocess.run(cmd, cwd=raiz, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as erro:
        return 1, str(erro)


def rodar_django(raiz: Path):
    manage = next(iter(sorted(raiz.glob("manage.py")) or sorted(raiz.glob("*/manage.py"))), None)
    if not manage:
        achar("DJ007", ".", 1, "manage.py não encontrado; checagens Django puladas.", severidade="info")
        return
    rel = relativo(manage, raiz)
    codigo, saida = rodar([sys.executable, str(manage), "check"], manage.parent)
    if codigo:
        achar("DJ007", rel, 1, "manage.py check: " + saida[-800:])
    codigo, saida = rodar([sys.executable, str(manage), "makemigrations", "--check", "--dry-run"],
                          manage.parent)
    if codigo:
        achar("DJ008", rel, 1, "Há alterações de model sem migração: " + saida[-800:],
              "Rode makemigrations e revise a migração.")


def rodar_testes(raiz: Path):
    tem_pytest = subprocess.run([sys.executable, "-c", "import pytest"],
                                capture_output=True).returncode == 0
    if tem_pytest:
        cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"]
    else:
        manage = next(iter(sorted(raiz.glob("manage.py"))), None)
        if not manage:
            return
        cmd = [sys.executable, str(manage), "test"]
    codigo, saida = rodar(cmd, raiz, timeout=1800)
    if codigo and codigo != 5:  # 5 = pytest sem testes
        achar("TST001", ".", 1, "Testes falhando:\n" + saida[-1500:],
              "Corrija a regressão antes de finalizar.")


# --------------------------------------------------------------------------- #
# Filtros, saída e main
# --------------------------------------------------------------------------- #


def arquivos_alterados(raiz: Path, ref: str) -> set[str] | None:
    if not shutil.which("git"):
        return None
    saidas = []
    for cmd in (["git", "diff", "--name-only", ref], ["git", "ls-files", "--others", "--exclude-standard"]):
        r = subprocess.run(cmd, cwd=raiz, capture_output=True, text=True)
        if r.returncode:
            return None
        saidas.append(r.stdout)
    return {l.strip() for s in saidas for l in s.splitlines() if l.strip()}


def suprimido(a: Achado, textos: dict) -> bool:
    linhas = textos.get(a.arquivo)
    if linhas is None or not (0 < a.linha <= len(linhas)):
        return False
    m = re.search(r"audit:\s*ignore(?:\[([^\]]+)\])?", linhas[a.linha - 1])
    if not m:
        return False
    if not m.group(1):
        return True
    codigos = {c.strip() for c in m.group(1).split(",")}
    return a.codigo in codigos or a.codigo.split(":")[-1] in codigos


def imprimir_texto(achados, resumo, cor):
    estilos = {"erro": "\033[31m", "aviso": "\033[33m", "info": "\033[36m"} if cor else {}
    fim = "\033[0m" if cor else ""
    print(f"\nAUDITORIA — {resumo['erro']} erro(s) · {resumo['aviso']} aviso(s) · "
          f"{resumo['info']} info  ({resumo['arquivos_python']} .py, {resumo['templates']} templates; "
          f"ruff: {'sim' if resumo['ruff'] else 'não'})")
    atual = None
    for a in achados:
        if a.severidade != atual:
            atual = a.severidade
            print(f"\n{estilos.get(atual, '')}{atual.upper()}S{fim}")
        print(f"  {a.arquivo}:{a.linha}  {a.codigo}  {a.mensagem}")
        if a.sugestao:
            print(f"      → {a.sugestao}")
    if not achados:
        print("\nNada encontrado. 👍")
    print()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Auditoria de código inútil, repetido e bugado (Django/AGENTS.md).")
    p.add_argument("alvos", nargs="*", default=["."], help="arquivos/pastas (padrão: .)")
    p.add_argument("--raiz", default=".", help="raiz do projeto (padrão: .)")
    p.add_argument("--alterados", nargs="?", const="HEAD", metavar="REF",
                   help="reporta só arquivos alterados no git (padrão: HEAD)")
    p.add_argument("--json", action="store_true", help="saída JSON para agentes")
    p.add_argument("--min-severidade", choices=["erro", "aviso", "info"], default="info")
    p.add_argument("--ignorar", default="", help="códigos/prefixos separados por vírgula (ex.: ARQ014,RUFF:SIM)")
    p.add_argument("--estrito", action="store_true", help="avisos também fazem sair com código 1")
    p.add_argument("--sem-ruff", action="store_true", help="não usar ruff mesmo se instalado")
    p.add_argument("--django", action="store_true", help="roda manage.py check e makemigrations --check")
    p.add_argument("--testes", action="store_true", help="roda pytest (ou manage.py test)")
    p.add_argument("--janela", type=int, default=6, help="linhas mínimas para bloco duplicado (padrão: 6)")
    p.add_argument("--listar-regras", action="store_true")
    args = p.parse_args(argv)

    if args.listar_regras:
        for codigo, (sev, titulo) in REGRAS.items():
            print(f"{codigo}  {sev:<5}  {titulo}")
        print(f"RUFF:*  —      Regras do ruff ({RUFF_SELECT}), se instalado")
        return 0

    raiz = Path(args.raiz).resolve()
    if not raiz.is_dir():
        print(f"Raiz inválida: {raiz}", file=sys.stderr)
        return 2

    arquivos = listar_arquivos(raiz, args.alvos)
    textos, fontes = {}, {}
    for caminho in arquivos:
        rel = relativo(caminho, raiz)
        if caminho.suffix not in {".py", ".html", ".htm", ".js", ".txt", ".toml", ".cfg", ".json"} \
                and caminho.name not in {"Pipfile"}:
            continue
        try:
            texto = caminho.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        textos[rel] = texto
        if caminho.suffix == ".py":
            try:
                arvore = ast.parse(texto, filename=rel)
            except SyntaxError as erro:
                achar("BUG000", rel, erro.lineno or 1, f"SyntaxError: {erro.msg}")
                continue
            anexar_pais(arvore)
            fontes[rel] = (texto, arvore)

    ruff_ok = False if args.sem_ruff else rodar_ruff(raiz, [raiz / r for r in fontes])
    indice = construir_indice(fontes)

    for rel, (texto, arvore) in fontes.items():
        analisar_python(rel, texto, arvore, classificar(rel), indice, ruff_ok)
    for rel, texto in textos.items():
        nome = rel.split("/")[-1]
        if rel.endswith((".html", ".htm")) and "templates" in rel:
            analisar_template(rel, texto)
        elif rel.endswith(".js") and "static" in rel:
            analisar_js(rel, texto)
        elif re.match(r"requirements.*\.txt$", nome) or "requirements/" in rel \
                or nome in {"pyproject.toml", "Pipfile", "setup.cfg", "package.json"}:
            analisar_dependencias(rel, texto)

    checar_codigo_morto(fontes, indice)
    cobertos = checar_funcoes_duplicadas(fontes)
    textos_dup = {r: t for r, t in textos.items()
                  if (r.endswith(".py") and not classificar(r)["teste"] and not classificar(r)["migracao"])
                  or (r.endswith((".html", ".htm")) and "templates" in r)}
    checar_blocos_duplicados(textos_dup, args.janela, cobertos)
    checar_camadas(fontes, indice)

    if args.django:
        rodar_django(raiz)
    if args.testes:
        rodar_testes(raiz)

    # Filtros
    linhas = {r: t.splitlines() for r, t in textos.items()}
    ignorar = [c.strip() for c in args.ignorar.split(",") if c.strip()]
    limite = {"erro": 0, "aviso": 1, "info": 2}
    alterados = arquivos_alterados(raiz, args.alterados) if args.alterados else None
    if args.alterados and alterados is None:
        print("Aviso: git indisponível; auditando tudo.", file=sys.stderr)

    vistos, finais = set(), []
    for a in ACHADOS:
        chave = (a.codigo, a.arquivo, a.linha)
        if chave in vistos or any(a.codigo.startswith(c) for c in ignorar) or suprimido(a, linhas):
            continue
        if limite[a.severidade] > limite[args.min_severidade]:
            continue
        if alterados is not None and a.arquivo not in alterados and a.arquivo != ".":
            continue
        vistos.add(chave)
        finais.append(a)
    finais.sort(key=lambda a: (limite[a.severidade], a.arquivo, a.linha, a.codigo))

    resumo = {s: sum(a.severidade == s for a in finais) for s in ("erro", "aviso", "info")}
    resumo |= {"arquivos_python": len(fontes),
               "templates": sum(r.endswith((".html", ".htm")) for r in textos),
               "ruff": ruff_ok}

    if args.json:
        print(json.dumps({
            "resumo": resumo,
            "instrucoes_agente": (
                "Corrija todos os 'erro'. Para cada 'aviso', corrija ou justifique na linha com "
                "'# audit: ignore[CODIGO] motivo'. 'info' é para avaliar; não refatore em massa "
                "sem pedido (AGENTS.md §14.10). Rode o script de novo até zerar os erros."),
            "achados": [asdict(a) | {"titulo": REGRAS.get(a.codigo, ('', a.codigo))[1]} for a in finais],
        }, ensure_ascii=False, indent=2))
    else:
        imprimir_texto(finais, resumo, sys.stdout.isatty())

    if resumo["erro"] or (args.estrito and resumo["aviso"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())