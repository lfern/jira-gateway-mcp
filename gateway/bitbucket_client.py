"""
Todo lo que este módulo NO expone, el agente no puede hacerlo: nada de
merge, approve, decline ni push de PRs; nada de parar, cancelar ni relanzar
pipelines. Solo crear/leer PRs (con revisores explícitos opcionales) y
leer sus comentarios (nunca escribirlos),
lanzar pipelines custom que ya estén en su allowlist (confirmación en dos
pasos en server.py para lo que escribe) y leer pipelines (estado, pasos y
el final del log del paso que falla).
"""
import re
from datetime import datetime, timezone

import requests

from .config import Config

# Regex conservadora para nombres de rama: empieza por alfanumérico, sigue
# con alfanumérico/._- y '/' (para prefijos tipo feature/REF-432-x). Los
# controles adicionales (sin "..", sin barra final, sin dobles barras) se
# hacen aparte porque son más legibles fuera de la regex.
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")

# Nombre de pipeline custom (clave en `custom:` de bitbucket-pipelines.yml):
# más restrictivo que un nombre de rama, no necesita '/'.
_PIPELINE_PATTERN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")

# Revisor tal como lo pasa el agente: account_id (ej. "557058:abc-..."),
# {uuid} o nickname. Nunca va en una URL (se compara contra los miembros del
# workspace), pero se acota igual para no arrastrar basura a los mensajes.
_REVIEWER_RE = re.compile(r"^[A-Za-z0-9{}:._@+-]{1,128}$")
_MAX_REVIEWERS = 10
# Tope de páginas al listar miembros/default reviewers (100 por página).
_MAX_PAGES = 20


# Estados de PR que admite list_pull_requests (los de Bitbucket Cloud).
PR_STATES = ("OPEN", "MERGED", "DECLINED", "SUPERSEDED")
_PR_LIST_PAGELEN = 50
_PR_LIST_MAX_LIMIT = 500
# list_pull_request_comments: tope de comentarios por llamada.
_PR_COMMENTS_PAGELEN = 100
_PR_COMMENTS_MAX = 500


# get_pipeline: resultados de paso que cuentan como fallo, y cuánto log se
# lee de un paso (solo el final, con Range).
_FAILED_STEP_RESULTS = ("FAILED", "ERROR")
_DEFAULT_LOG_LINES = 80
_MAX_LOG_LINES = 300
_LOG_TAIL_BYTES = 64 * 1024
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class BitbucketError(Exception):
    pass


def validate_repo_slug(repo_slug: str, cfg: Config) -> None:
    if not cfg.bitbucket_allowed_repos:
        raise BitbucketError(
            "no hay repos permitidos configurados (BITBUCKET_ALLOWED_REPOS "
            "vacío en el .env del servicio)."
        )
    if repo_slug not in cfg.bitbucket_allowed_repos:
        raise BitbucketError(
            f"repo no permitido: {repo_slug!r}. Permitidos: {list(cfg.bitbucket_allowed_repos)}"
        )


def validate_branch_name(name: str) -> None:
    if not name or not _BRANCH_RE.match(name):
        raise BitbucketError(f"nombre de rama con formato inválido: {name!r}")
    if ".." in name or "//" in name or name.endswith("/") or name.endswith(".lock"):
        raise BitbucketError(f"nombre de rama con formato inválido: {name!r}")


def validate_pr_id(pr_id: int) -> int:
    if isinstance(pr_id, bool) or not isinstance(pr_id, int) or pr_id <= 0:
        raise BitbucketError(f"pr_id inválido: {pr_id!r}")
    return pr_id


def validate_pipeline_pattern(pattern: str, cfg: Config) -> None:
    if not cfg.bitbucket_allowed_pipelines:
        raise BitbucketError(
            "no hay pipelines permitidos configurados (BITBUCKET_ALLOWED_PIPELINES "
            "vacío en el .env del servicio)."
        )
    if not pattern or not _PIPELINE_PATTERN_RE.match(pattern):
        raise BitbucketError(f"nombre de pipeline con formato inválido: {pattern!r}")
    if pattern not in cfg.bitbucket_allowed_pipelines:
        raise BitbucketError(
            f"pipeline no permitido: {pattern!r}. Permitidos: {list(cfg.bitbucket_allowed_pipelines)}"
        )


def validate_ref_type(ref_type: str) -> None:
    if ref_type not in ("branch", "tag"):
        raise BitbucketError(f"ref_type inválido: {ref_type!r} (debe ser 'branch' o 'tag')")


def parse_updated_since(value: str) -> datetime:
    """Fecha ISO 8601 a datetime con zona, en UTC. Solo fecha
    (`2026-12-03`) = medianoche UTC; fecha y hora sin zona = UTC."""
    if not isinstance(value, str) or not value.strip():
        raise BitbucketError(f"updated_since inválido: {value!r} (usa una fecha ISO 8601, ej. 2026-12-03)")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise BitbucketError(
            f"updated_since inválido: {value!r} (usa una fecha ISO 8601, ej. 2026-12-03 "
            "o 2026-12-03T00:00:00+01:00)"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_pr_states(states: list[str] | None) -> list[str]:
    """None = todos. Pasa a mayúsculas, quita repetidos y rechaza estados
    que no existen (así nada raro llega a la query BBQL)."""
    if states is None:
        return list(PR_STATES)
    if isinstance(states, str) or not states:
        raise BitbucketError(f"states inválido: {states!r}. Usa una lista con alguno de {list(PR_STATES)}")
    result: list[str] = []
    for raw in states:
        value = raw.strip().upper() if isinstance(raw, str) else raw
        if value not in PR_STATES:
            raise BitbucketError(f"estado de PR inválido: {raw!r}. Válidos: {list(PR_STATES)}")
        if value not in result:
            result.append(value)
    return result


def validate_pr_limit(limit: int) -> int:
    """Entre 1 y 500; por encima de 500 se recorta a 500."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise BitbucketError(f"limit inválido: {limit!r} (entero entre 1 y {_PR_LIST_MAX_LIMIT})")
    return min(limit, _PR_LIST_MAX_LIMIT)


def _parse_api_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def validate_log_step(log_step: str | int | None) -> str | int | None:
    """Nombre del paso o su número (desde 1). None = el paso fallido."""
    if log_step is None:
        return None
    if isinstance(log_step, str) and log_step.strip():
        return log_step.strip()
    if isinstance(log_step, int) and not isinstance(log_step, bool) and log_step >= 1:
        return log_step
    raise BitbucketError(
        f"log_step inválido: {log_step!r} (nombre del paso o su número, empezando en 1)."
    )


def validate_log_lines(log_lines: int) -> int:
    """Entre 0 y 300; 0 = sin log; por encima de 300 se recorta a 300."""
    if isinstance(log_lines, bool) or not isinstance(log_lines, int) or log_lines < 0:
        raise BitbucketError(f"log_lines inválido: {log_lines!r} (entero entre 0 y {_MAX_LOG_LINES})")
    return min(log_lines, _MAX_LOG_LINES)


def validate_build_number(build_number: int) -> int:
    if isinstance(build_number, bool) or not isinstance(build_number, int) or build_number <= 0:
        raise BitbucketError(f"build_number inválido: {build_number!r}")
    return build_number


def normalize_reviewers(reviewers: list[str] | None) -> list[str]:
    """Limpia la lista que pasa el agente: quita espacios, vacíos y
    repetidos (conservando el orden) y valida el formato. El email no se
    admite: Bitbucket no expone el email de otros usuarios, así que no hay
    contra qué resolverlo."""
    result: list[str] = []
    for raw in reviewers or []:
        if not isinstance(raw, str):
            raise BitbucketError(f"revisor inválido: {raw!r}")
        value = raw.strip()
        if not value or value in result:
            continue
        if "@" in value:
            raise BitbucketError(
                f"revisor {value!r}: Bitbucket no permite buscar usuarios por email. "
                "Usa su account_id, su {uuid} o su nickname."
            )
        if not _REVIEWER_RE.match(value):
            raise BitbucketError(f"revisor con formato inválido: {value!r}")
        result.append(value)
    if len(result) > _MAX_REVIEWERS:
        raise BitbucketError(f"demasiados revisores ({len(result)}); máximo {_MAX_REVIEWERS}.")
    return result


def _compact_user(user: dict) -> dict:
    return {"display_name": user.get("display_name", "?"), "account_id": user.get("account_id")}


def _raise_for_status(resp: requests.Response, action: str) -> None:
    if resp.ok:
        return
    try:
        body = resp.json()
        message = body.get("error", {}).get("message") or resp.text[:300]
    except ValueError:
        message = resp.text[:300]
    raise BitbucketError(f"Bitbucket {resp.status_code} al {action}: {message}")


def _raise_for_pipeline_status(resp: requests.Response, action: str) -> None:
    """Como _raise_for_status, pero con pista explícita en 401/403: el fallo
    más habitual al añadir Pipelines es que el token siga sin ese scope."""
    if resp.status_code in (401, 403):
        raise BitbucketError(
            f"Bitbucket {resp.status_code} al {action}: el token no tiene permiso "
            "para Pipelines (probablemente falta el scope de escritura de "
            "Pipelines en BITBUCKET_API_TOKEN). Revisa los scopes del token en "
            "id.atlassian.com y actualízalo en el .env del servicio."
        )
    _raise_for_status(resp, action)


def _raise_for_scope_status(resp: requests.Response, action: str, scope: str) -> None:
    """Como _raise_for_pipeline_status, para las lecturas que solo hacen
    falta al pedir revisores explícitos (miembros, usuario actual)."""
    if resp.status_code in (401, 403):
        raise BitbucketError(
            f"Bitbucket {resp.status_code} al {action}: el token no tiene permiso "
            f"(probablemente falta el scope {scope} en BITBUCKET_API_TOKEN). Revisa "
            "los scopes del token en id.atlassian.com y actualízalo en el .env del "
            "servicio."
        )
    _raise_for_status(resp, action)


class BitbucketClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _headers(self) -> dict:
        return {"Authorization": self.cfg.bitbucket_auth_header, "Content-Type": "application/json"}

    def _repo_url(self, repo_slug: str) -> str:
        return f"{self.cfg.bitbucket_api_base}/repositories/{self.cfg.bitbucket_workspace}/{repo_slug}"

    def _compact_pr(self, pr: dict) -> dict:
        return {
            "id": pr["id"],
            "title": pr["title"],
            "source": pr["source"]["branch"]["name"],
            "destination": pr["destination"]["branch"]["name"],
            "author": pr.get("author", {}).get("display_name", "?"),
            "state": pr.get("state"),
            "url": pr["links"]["html"]["href"],
        }

    def create_pull_request(
        self,
        repo_slug: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        close_source_branch: bool,
        reviewers: list[str] | None = None,
    ) -> dict:
        """Crea el PR de verdad. Requiere que el llamante ya haya
        confirmado y comprobado que no hay uno abierto ya para esa rama —
        esta función no pregunta nada, solo ejecuta.

        `reviewers`, si se pasa, es la lista FINAL de account_ids ya
        resueltos con resolve_reviewers (explícitos + default reviewers):
        Bitbucket toma ese campo tal cual. Si se omite, no se manda el campo
        y Bitbucket aplica los default reviewers configurados en el repo."""
        validate_repo_slug(repo_slug, self.cfg)
        validate_branch_name(source_branch)
        validate_branch_name(target_branch)

        payload = {
            "title": title,
            "description": description,
            "source": {"branch": {"name": source_branch}},
            "destination": {"branch": {"name": target_branch}},
            "close_source_branch": close_source_branch,
        }
        if reviewers:
            payload["reviewers"] = [{"account_id": r} for r in reviewers]

        resp = requests.post(
            f"{self._repo_url(repo_slug)}/pullrequests",
            headers=self._headers(),
            json=payload,
            timeout=15,
        )
        _raise_for_status(resp, f"crear PR en {repo_slug}")

        pr = resp.json()
        return {
            "id": pr["id"],
            "url": pr["links"]["html"]["href"],
            "state": pr.get("state"),
            "source": pr["source"]["branch"]["name"],
            "destination": pr["destination"]["branch"]["name"],
            "reviewers": [_compact_user(r) for r in pr.get("reviewers", [])],
        }

    def list_open_pull_requests(self, repo_slug: str, source_branch: str | None = None) -> list[dict]:
        """Solo lectura. Devuelve como mucho los primeros 50 PR abiertos
        (límite de página de Bitbucket) — suficiente para el uso normal de
        un repo de equipo. Con `source_branch`, el filtro lo hace Bitbucket
        (BBQL), así que no le afecta ese límite. Ojo: con `q`, Bitbucket
        ignora el parámetro `state`, así que el estado va también dentro de
        la query. El nombre de rama ya viene validado por _BRANCH_RE (sin
        comillas), así que no puede romper la query."""
        validate_repo_slug(repo_slug, self.cfg)
        params = {"state": "OPEN", "pagelen": 50}
        if source_branch is not None:
            validate_branch_name(source_branch)
            params["q"] = f'source.branch.name = "{source_branch}" AND state = "OPEN"'

        resp = requests.get(
            f"{self._repo_url(repo_slug)}/pullrequests",
            headers=self._headers(),
            params=params,
            timeout=15,
        )
        _raise_for_status(resp, f"listar PRs de {repo_slug}")

        return [self._compact_pr(pr) for pr in resp.json().get("values", [])]

    def get_pull_request(self, repo_slug: str, pr_id: int) -> dict:
        """Solo lectura."""
        validate_repo_slug(repo_slug, self.cfg)
        pr_id = validate_pr_id(pr_id)

        resp = requests.get(
            f"{self._repo_url(repo_slug)}/pullrequests/{pr_id}",
            headers=self._headers(),
            timeout=15,
        )
        _raise_for_status(resp, f"leer PR {pr_id} de {repo_slug}")

        pr = resp.json()
        return {
            "id": pr["id"],
            "title": pr["title"],
            "description": pr.get("description", ""),
            "state": pr.get("state"),
            "source": pr["source"]["branch"]["name"],
            "destination": pr["destination"]["branch"]["name"],
            "author": pr.get("author", {}).get("display_name", "?"),
            "close_source_branch": pr.get("close_source_branch", False),
            "reviewers": [_compact_user(r) for r in pr.get("reviewers", [])],
            "url": pr["links"]["html"]["href"],
            "created_on": pr.get("created_on"),
            "updated_on": pr.get("updated_on"),
        }

    def list_pull_requests(
        self,
        repo_slug: str,
        updated_since: str,
        states: list[str] | None = None,
        limit: int = 100,
    ) -> dict:
        """Solo lectura. PR de cualquier estado con updated_on >=
        updated_since, del más reciente al más antiguo, en una sola llamada
        a la tool (pagina con `next`). Todo se valida antes de tocar
        Bitbucket. Como con `q` Bitbucket ignora el parámetro `state`, los
        estados van también dentro de la query; y por si acaso se vuelve a
        filtrar aquí por estado y fecha. No pide cada PR aparte: la
        descripción solo sale si el listado ya la trae."""
        validate_repo_slug(repo_slug, self.cfg)
        since = parse_updated_since(updated_since)
        wanted_states = normalize_pr_states(states)
        limit = validate_pr_limit(limit)

        since_text = since.isoformat()
        state_query = " OR ".join(f'state = "{st}"' for st in wanted_states)
        params: dict | None = {
            "state": wanted_states,
            "q": f"({state_query}) AND updated_on >= {since_text}",
            "sort": "-updated_on",
            "pagelen": _PR_LIST_PAGELEN,
        }
        url = f"{self._repo_url(repo_slug)}/pullrequests"
        action = f"listar PRs de {repo_slug}"

        found: list[dict] = []
        # Se busca uno de más para saber si hay truncado.
        max_pages = limit // _PR_LIST_PAGELEN + 2
        has_more = False
        for _ in range(max_pages):
            resp = requests.get(url, headers=self._headers(), params=params, timeout=15)
            _raise_for_status(resp, action)
            body = resp.json()
            for pr in body.get("values", []):
                if pr.get("state") not in wanted_states:
                    continue
                updated = _parse_api_datetime(pr.get("updated_on"))
                if updated is not None and updated < since:
                    continue
                found.append(pr)
            url = body.get("next")
            if len(found) > limit:
                break
            if not url:
                break
            params = None  # `next` ya trae la query completa
        else:
            has_more = bool(url)

        return {
            "repo_slug": repo_slug,
            "updated_since": since_text,
            "truncated": has_more or len(found) > limit,
            "result": [self._listed_pr(pr) for pr in found[:limit]],
        }

    def _listed_pr(self, pr: dict) -> dict:
        closed_by = pr.get("closed_by")
        compact = self._compact_pr(pr)
        url = compact.pop("url")
        return {
            **compact,
            "created_on": pr.get("created_on"),
            "updated_on": pr.get("updated_on"),
            "closed_by": closed_by.get("display_name") if isinstance(closed_by, dict) else None,
            "description": pr.get("description"),
            "url": url,
        }

    def list_pull_request_comments(self, repo_slug: str, pr_id: int) -> dict:
        """Solo lectura. Comentarios de un PR, del más antiguo al más nuevo,
        hasta _PR_COMMENTS_MAX (si hay más, `truncated`). Se quitan los
        borrados y los borradores (`pending`). El texto lo escriben otras
        personas: el llamante lo trata como datos."""
        validate_repo_slug(repo_slug, self.cfg)
        pr_id = validate_pr_id(pr_id)

        url: str | None = f"{self._repo_url(repo_slug)}/pullrequests/{pr_id}/comments"
        params: dict | None = {"pagelen": _PR_COMMENTS_PAGELEN}
        action = f"leer los comentarios del PR {pr_id} de {repo_slug}"
        raw: list[dict] = []
        for _ in range(_PR_COMMENTS_MAX // _PR_COMMENTS_PAGELEN):
            resp = requests.get(url, headers=self._headers(), params=params, timeout=15)
            _raise_for_status(resp, action)
            body = resp.json()
            raw.extend(body.get("values", []))
            url = body.get("next")
            if not url:
                break
            params = None  # `next` ya trae la query completa

        comments = [
            _compact_comment(c) for c in raw if not c.get("deleted") and not c.get("pending")
        ]
        comments.sort(key=lambda c: (c["created_on"] or "", c["id"]))
        return {
            "repo_slug": repo_slug,
            "pr_id": pr_id,
            "truncated": bool(url),
            "comments": comments,
        }

    def find_open_pr_for_branch(self, repo_slug: str, source_branch: str) -> dict | None:
        """Usado para no duplicar PR: busca entre los PR abiertos uno cuya
        rama origen coincida exactamente."""
        validate_repo_slug(repo_slug, self.cfg)
        validate_branch_name(source_branch)

        for pr in self.list_open_pull_requests(repo_slug, source_branch):
            if pr["source"] == source_branch and pr["state"] == "OPEN":
                return pr
        return None

    def _get_all_pages(self, url: str, action: str, scope: str) -> list[dict]:
        values: list[dict] = []
        params: dict | None = {"pagelen": 100}
        for _ in range(_MAX_PAGES):
            resp = requests.get(url, headers=self._headers(), params=params, timeout=15)
            _raise_for_scope_status(resp, action, scope)
            body = resp.json()
            values.extend(body.get("values", []))
            url = body.get("next")
            if not url:
                break
            params = None  # `next` ya trae la query completa
        return values

    def list_workspace_members(self) -> list[dict]:
        """Solo lectura. Usuarios (display_name, account_id, uuid,
        nickname) del workspace configurado."""
        members = self._get_all_pages(
            f"{self.cfg.bitbucket_api_base}/workspaces/{self.cfg.bitbucket_workspace}/members",
            "listar los miembros del workspace",
            "read:workspace:bitbucket",
        )
        return [m["user"] for m in members if m.get("user")]

    def get_current_user(self) -> dict:
        """Solo lectura. El dueño del token, que es quien firma los PR."""
        resp = requests.get(f"{self.cfg.bitbucket_api_base}/user", headers=self._headers(), timeout=15)
        _raise_for_scope_status(resp, "leer tu usuario de Bitbucket", "read:user:bitbucket")
        return resp.json()

    def list_default_reviewers(self, repo_slug: str) -> list[dict]:
        """Solo lectura. Default reviewers efectivos del repo (los del repo
        y los heredados del proyecto)."""
        validate_repo_slug(repo_slug, self.cfg)
        entries = self._get_all_pages(
            f"{self._repo_url(repo_slug)}/effective-default-reviewers",
            f"leer los default reviewers de {repo_slug}",
            "read:pullrequest:bitbucket",
        )
        return [e["user"] for e in entries if e.get("user")]

    def resolve_reviewers(self, repo_slug: str, reviewers: list[str]) -> dict:
        """Solo lectura. Convierte lo que pasa el agente (account_id, {uuid}
        o nickname) en usuarios del workspace y calcula la lista final para
        el PR. Lanza BitbucketError, sin crear nada, si algún revisor no
        existe o está fuera de BITBUCKET_ALLOWED_REVIEWERS.

        Devuelve:
        - `reviewers`: los explícitos ya resueltos (sin el autor).
        - `default_reviewers`: los default del repo que se suman (sin el
          autor ni los ya explícitos).
        - `account_ids`: la unión, en ese orden, para el POST. Al mandar el
          campo `reviewers`, Bitbucket no añade los default por su cuenta,
          así que van aquí para que se sigan sumando.
        - `warnings`: avisos para la respuesta (ej. autor quitado)."""
        validate_repo_slug(repo_slug, self.cfg)
        wanted = normalize_reviewers(reviewers)

        index: dict[str, dict] = {}
        for user in self.list_workspace_members():
            for key in (user.get("account_id"), user.get("uuid"), user.get("nickname")):
                if key:
                    index.setdefault(key.lower(), user)

        resolved: list[dict] = []
        unknown: list[str] = []
        for value in wanted:
            key = value.lower()
            if key not in index and not key.startswith("{"):
                key = "{" + key + "}"  # uuid pasado sin llaves
            user = index.get(key)
            if user is None:
                unknown.append(value)
            elif all(u.get("account_id") != user.get("account_id") for u in resolved):
                resolved.append(user)
        if unknown:
            raise BitbucketError(
                f"revisor(es) no encontrado(s) en el workspace {self.cfg.bitbucket_workspace}: "
                f"{unknown}. Usa su account_id, su {{uuid}} o su nickname."
            )

        allowed = self.cfg.bitbucket_allowed_reviewers
        if allowed:
            rejected = [
                f"{u.get('display_name', '?')} ({u.get('account_id')})"
                for u in resolved
                if u.get("account_id") not in allowed
            ]
            if rejected:
                raise BitbucketError(
                    f"revisor(es) no permitido(s): {rejected}. Solo se aceptan los de "
                    "BITBUCKET_ALLOWED_REVIEWERS."
                )

        warnings: list[str] = []
        author_id = self.get_current_user().get("account_id")
        if any(u.get("account_id") == author_id for u in resolved):
            resolved = [u for u in resolved if u.get("account_id") != author_id]
            warnings.append(
                "Se ha quitado al autor del PR de la lista de revisores: Bitbucket no "
                "permite que el autor revise su propio PR."
            )

        explicit_ids = {u.get("account_id") for u in resolved}
        defaults: list[dict] = []
        for user in self.list_default_reviewers(repo_slug):
            account_id = user.get("account_id")
            if account_id and account_id != author_id and account_id not in explicit_ids:
                if all(d.get("account_id") != account_id for d in defaults):
                    defaults.append(user)

        return {
            "reviewers": [_compact_user(u) for u in resolved],
            "default_reviewers": [_compact_user(u) for u in defaults],
            "account_ids": [u["account_id"] for u in resolved + defaults],
            "warnings": warnings,
        }

    def run_pipeline(self, repo_slug: str, pattern: str, ref_name: str, ref_type: str) -> dict:
        """Lanza el pipeline custom de verdad. Requiere que el llamante ya
        haya confirmado — esta función no pregunta nada, solo ejecuta. NUNCA
        para, cancela ni relanza pipelines: solo dispara uno nuevo cada vez
        que se llama."""
        validate_repo_slug(repo_slug, self.cfg)
        validate_pipeline_pattern(pattern, self.cfg)
        validate_ref_type(ref_type)
        validate_branch_name(ref_name)

        payload = {
            "target": {
                "type": "pipeline_ref_target",
                "ref_type": ref_type,
                "ref_name": ref_name,
                "selector": {"type": "custom", "pattern": pattern},
            }
        }
        resp = requests.post(
            f"{self._repo_url(repo_slug)}/pipelines/",
            headers=self._headers(),
            json=payload,
            timeout=15,
        )
        _raise_for_pipeline_status(resp, f"lanzar el pipeline {pattern!r} en {repo_slug}")

        pipeline = resp.json()
        build_number = pipeline["build_number"]
        return {
            "build_number": build_number,
            "uuid": pipeline["uuid"],
            "state": (pipeline.get("state") or {}).get("name"),
            "url": (
                f"https://bitbucket.org/{self.cfg.bitbucket_workspace}/"
                f"{repo_slug}/pipelines/results/{build_number}"
            ),
        }

    def get_pipeline(
        self,
        repo_slug: str,
        build_number: int,
        log_lines: int = _DEFAULT_LOG_LINES,
        log_step: str | int | None = None,
    ) -> dict:
        """Solo lectura. Estado del pipeline más lo necesario para
        diagnosticarlo sin abrir Bitbucket: rama/tag o PR, commit, pipeline
        custom, pasos y, si un paso ha fallado, el final de su log
        (`log_lines` líneas; 0 = sin log). Con `log_step` (nombre o número
        de paso) se lee el log de ese paso, haya salido bien o mal, en vez
        del fallido. Si fallan las llamadas de pasos o log, o el paso no
        existe, se devuelve igual lo principal con `warnings`."""
        validate_repo_slug(repo_slug, self.cfg)
        build_number = validate_build_number(build_number)
        log_lines = validate_log_lines(log_lines)
        log_step = validate_log_step(log_step)

        resp = requests.get(
            f"{self._repo_url(repo_slug)}/pipelines/{build_number}",
            headers=self._headers(),
            timeout=15,
        )
        _raise_for_pipeline_status(resp, f"leer el pipeline {build_number} de {repo_slug}")

        pipeline = resp.json()
        state = pipeline.get("state") or {}
        creator = pipeline.get("creator")
        result = {
            "build_number": pipeline["build_number"],
            "uuid": pipeline["uuid"],
            "state": state.get("name"),
            "result": (state.get("result") or {}).get("name"),
            **_pipeline_target(pipeline.get("target") or {}),
            "trigger": (pipeline.get("trigger") or {}).get("name"),
            "creator": creator.get("display_name") if isinstance(creator, dict) else None,
            "created_on": pipeline.get("created_on"),
            "completed_on": pipeline.get("completed_on"),
            "duration_seconds": pipeline.get("duration_in_seconds"),
            "url": (
                f"https://bitbucket.org/{self.cfg.bitbucket_workspace}/"
                f"{repo_slug}/pipelines/results/{pipeline['build_number']}"
            ),
        }

        warnings: list[str] = []
        pipeline_url = f"{self._repo_url(repo_slug)}/pipelines/{pipeline['uuid']}"
        try:
            raw_steps = self._get_all_pages(
                f"{pipeline_url}/steps/",
                f"leer los pasos del pipeline {build_number} de {repo_slug}",
                "read:pipeline:bitbucket",
            )
        except (BitbucketError, requests.RequestException) as e:
            raw_steps = None
            warnings.append(f"No se pudieron leer los pasos: {e}")

        if raw_steps is not None:
            result["steps"] = [_compact_step(s, n) for n, s in enumerate(raw_steps, 1)]
            failed = next(
                (s for s in raw_steps if _step_result(s) in _FAILED_STEP_RESULTS), None
            )
            result["failed_step"] = None
            if failed is not None:
                result["failed_step"] = {"name": failed.get("name"), "result": _step_result(failed)}

            # Solo se lee un log: el del paso pedido o, si no, el del fallido.
            log_source, log_target = failed, result["failed_step"]
            if log_step is not None:
                log_source = log_target = None
                try:
                    number = _find_step(raw_steps, log_step)
                    log_source = raw_steps[number - 1]
                    log_target = {
                        "number": number,
                        "name": log_source.get("name"),
                        "result": _step_result(log_source),
                    }
                except BitbucketError as e:
                    warnings.append(str(e))
                result["log_step"] = log_target
            if log_source is not None and log_lines:
                try:
                    log_target["log_tail"] = self._step_log_tail(
                        f"{pipeline_url}/steps/{log_source['uuid']}/log", log_lines
                    )
                except (BitbucketError, requests.RequestException) as e:
                    warnings.append(f"No se pudo leer el log del paso {log_source.get('name')!r}: {e}")

        if warnings:
            result["warnings"] = warnings
        return result

    def _step_log_tail(self, url: str, lines: int) -> str:
        """Últimas `lines` líneas del log de un paso. Pide solo el final con
        Range (Bitbucket redirige a otro host para el fichero y requests no
        reenvía la cabecera Authorization en ese salto). Sin colores ANSI."""
        headers = {**self._headers(), "Range": f"bytes=-{_LOG_TAIL_BYTES}"}
        resp = requests.get(url, headers=headers, timeout=30)
        if resp.status_code == 416:  # log vacío: no hay bytes que pedir
            return ""
        _raise_for_scope_status(resp, "leer el log del paso", "read:pipeline:bitbucket")
        text = _ANSI_RE.sub("", resp.content[-_LOG_TAIL_BYTES:].decode("utf-8", errors="replace"))
        all_lines = text.splitlines()
        if len(resp.content) >= _LOG_TAIL_BYTES:
            all_lines = all_lines[1:]  # trozo final de un log largo: la primera puede venir cortada
        return "\n".join(all_lines[-lines:])


def _compact_comment(comment: dict) -> dict:
    user = comment.get("user")
    parent = comment.get("parent")
    inline = comment.get("inline")
    return {
        "id": comment.get("id"),
        "author": user.get("display_name", "?") if isinstance(user, dict) else "?",
        "created_on": comment.get("created_on"),
        "updated_on": comment.get("updated_on"),
        "body": (comment.get("content") or {}).get("raw", ""),
        "parent_id": parent.get("id") if isinstance(parent, dict) else None,
        "inline": (
            {"path": inline.get("path"), "from": inline.get("from"), "to": inline.get("to")}
            if isinstance(inline, dict)
            else None
        ),
        "resolved": bool(comment.get("resolution")),
        "url": ((comment.get("links") or {}).get("html") or {}).get("href"),
    }


def _step_result(step: dict) -> str | None:
    return ((step.get("state") or {}).get("result") or {}).get("name")


def _find_step(steps: list[dict], wanted: str | int) -> int:
    """Número (desde 1) del paso pedido. Un texto se busca primero como
    nombre, sin distinguir mayúsculas, y si son solo dígitos, como número."""
    if isinstance(wanted, str):
        matches = [
            n for n, s in enumerate(steps, 1)
            if (s.get("name") or "").strip().casefold() == wanted.casefold()
        ]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise BitbucketError(
                f"Hay varios pasos con el nombre {wanted!r}: usa su número en log_step {matches}."
            )
    number = int(wanted) if isinstance(wanted, int) or re.fullmatch(r"[0-9]{1,6}", wanted) else 0
    if 1 <= number <= len(steps):
        return number
    available = ", ".join(f"{n}: {s.get('name')!r}" for n, s in enumerate(steps, 1)) or "ninguno"
    raise BitbucketError(f"No existe el paso {wanted!r} en este pipeline. Pasos: {available}.")


def _compact_step(step: dict, number: int) -> dict:
    return {
        "number": number,
        "name": step.get("name"),
        "state": (step.get("state") or {}).get("name"),
        "result": _step_result(step),
        "duration_seconds": step.get("duration_in_seconds"),
    }


def _pipeline_target(target: dict) -> dict:
    """Qué se ha construido: rama/tag (o PR), commit y pipeline elegido."""
    selector = target.get("selector") or {}
    out = {
        "ref_type": target.get("ref_type"),
        "ref_name": target.get("ref_name"),
        "commit": (target.get("commit") or {}).get("hash"),
        "selector_type": selector.get("type"),
        "pattern": selector.get("pattern"),
        "pull_request": None,
    }
    if target.get("type") == "pipeline_pullrequest_target":
        source = target.get("source")
        out["ref_type"] = out["ref_type"] or "branch"
        out["ref_name"] = out["ref_name"] or source
        out["pull_request"] = {
            "id": (target.get("pullrequest") or {}).get("id"),
            "source": source,
            "destination": target.get("destination"),
        }
    return out
